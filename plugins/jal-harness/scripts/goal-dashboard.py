"""등록된 로컬 프로젝트의 목표 배치와 사건 이력을 읽는 HTTP 서버."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace
import webbrowser
from urllib.parse import parse_qs, urlsplit

from goal_runtime import dashboard, portfolio_discovery, portfolio_delivery, portfolio, store
from goal_runtime.plan import GoalError


def read_project(path, fn):
    if path is None:
        return fn(None)
    path = store.authority(path)
    try:
        path.stat()
    except FileNotFoundError:
        raise GoalError("database_missing") from None
    if not os.access(path, os.R_OK):
        raise PermissionError()
    with store.transaction(path, False) as db:
        return fn(db)


def error_response(exc):
    if isinstance(exc, PermissionError) or getattr(exc, "sqlite_errorcode", 0) in (sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH):
        return 403, "access_denied"
    if isinstance(exc, GoalError):
        code = str(exc)
        if code in ("goal_not_found", "cursor_not_found"):
            return 404, code
        return 503, code
    return 503, "collection_unavailable"


def dashboard_sources(server):
    if hasattr(server, "checkouts"):
        checkouts = dict(server.checkouts)
        central = server.central
        if central is None and len(checkouts) == 1:
            central = connected_central(next(iter(checkouts.values())))
        return checkouts, central
    # goal.run은 기존 goal 별칭과 공통 Git 디렉터리만 전달합니다.
    common = server.projects.get("goal")
    if common is None or common.name != ".git":
        return {}, None
    return {"goal": common.parent}, connected_central(common.parent)


def connected_central(checkout):
    common = store.common_directory(checkout)
    base = common.parent if common.name == ".git" else Path(checkout)
    try:
        manifest = json.loads((base / ".jal-harness/project.json").read_bytes())
    except (ValueError, OSError):
        manifest = {}
    return manifest.get("central_id") if manifest.get("knowledge_mode", "central") == "central" else None


def public_portfolio(item, proof, projects, products):
    observations = {key: {k: value.get(k) for k in ("head_sha", "base_sha", "version")}
                    for key, value in proof.get("observations", {}).items()}
    fields = ("status", "actor", "started_at", "finished_at", "exit_code", "project_id")
    verification = {k: proof[k] for k in fields if k in proof}
    verification.update(reason=portfolio.reason_code(proof.get("reason")), observations=observations)
    members = []
    for member in item["members"]:
        change = member["change"]
        work = projects.get((member["project_id"], member["goal_id"]), {})
        record = work.get("delivery", {})
        pr = record.get("product_pr") or {}
        approval = "unconfirmed"
        coordinator = work.get("archive_coordinator")
        released = record.get("status") == "archived" and record.get("cleanup") == "released"
        if record.get("publish_product") is not None and (coordinator or released):
            approval = "confirmed" if (record["publish_product"] is True and record.get("lead") == member["lead"]
                and (released or coordinator == member["lead"])
                and record.get("repository") == change["repository"] and pr.get("number") == change["pr_id"]
                and record.get("target_branch") == change["target_ref"].removeprefix("refs/heads/")
                and record.get("base_sha") == change["base_sha"] and record.get("head_sha") == change["head_sha"]
                and "merge" in member.get("permissions", [])) else "mismatch"
        authority = dict(approval=approval, scope="product_pr" if approval == "confirmed" else None,
                         status=pr.get("status"), accepted_sha=record.get("accepted_sha"),
                         note_decision=record.get("note_decision"), pr_url=dashboard.public_pr_url(pr.get("url")),
                         verified_sha=record.get("verified_sha"), cleanup=record.get("cleanup"))
        product = products[member["project_id"]]
        next_stage = product.get("next_stage") or "confirm_project_state"
        reason = portfolio.reason_code(product.get("reason"))
        waiting = [first for first, second in item["dependencies"]
                   if second == member["project_id"] and not products[first]["merge_sha"]]
        members.append({k: member.get(k) for k in ("project_id", "goal_id", "task_id", "lead", "head_ref",
                        "head_sha", "version")} | dict(authority=authority,
                        next=dict(action=next_stage, owner=product.get("session") or member["lead"], reason=reason,
                                  waiting_for=waiting),
                        evidence=dict(goal_id=member["goal_id"], source=product.get("evidence"),
                                      verified_sha=(product.get("verification") or {}).get("sha"),
                                      verified=product["verified"], verified_by=product.get("verified_by")),
                        change={k: change.get(k) for k in ("repository", "pr_id", "target_ref", "base_sha")}))
    notes = []
    for row in item["combination_notes"]:
        linked = row.get("delivery_note_id")
        owner = projects.get((item["owner_project_id"], item["owner_goal_id"]), {}).get("delivery", {}).get("completion_note", {})
        submitted = bool(linked and linked == owner.get("note_id") and row.get("delivery_version") == owner.get("version"))
        body = {k: row.get(k) for k in ("note_id", "version", "actor", "submission_status", "delivery_note_id",
                                        "delivery_version", "submission_commit", "created_at", "submitted_at")}
        body.update(url=dashboard.public_pr_url(row.get("url")),
                    observation=dashboard.public_note_text(row.get("note"), item["_restricted"]),
                    conditions=dashboard.public_note_text(row.get("conditions"), item["_restricted"]) or
                        (owner.get("conditions") if submitted else None),
                    limitations=dashboard.public_note_text(row.get("limitations"), item["_restricted"]) or
                        (owner.get("limitations") if submitted else None),
                    validation=row.get("validation") or (owner.get("validation") if submitted else None),
                    confirmed_at=owner.get("confirmed_at") if submitted else None)
        notes.append(body)
    merges = {}
    for key, live in products.items():
        saved = item["merges"].get(key, {})
        merges[key] = dict(status=("merged" if live["merge_sha"] else saved.get("status", "pending")),
                           merge_sha=live["merge_sha"], stage=live.get("next_stage") or saved.get("stage"),
                           session=live.get("session") or saved.get("session"),
                           archive_status=live.get("archive_status") or saved.get("archive_status"),
                           reason=portfolio.reason_code(live.get("reason") or saved.get("reason")))
    return ({k: item[k] for k in ("feature_id", "dependencies", "releases")}
            | dict(merge_status=portfolio.observed_merge_status(item, products), owner=item["actor"], owner_project_id=item["owner_project_id"],
                   owner_goal_id=item["owner_goal_id"], storage_project_id=item.get("storage_project_id", item["owner_project_id"]),
                   revision=item.get("revision"), contract=dashboard.public_note_text(item["contract"], item["_restricted"]),
                   criteria=[dashboard.public_note_text(text, item["_restricted"]) for text in item["criteria"]],
                   verification=verification, merges=merges, members=members, combination_notes=notes,
                   observation_scope="local"))


def catalog_projects(server):
    projects = dict(server.projects)
    checkouts, central = dashboard_sources(server)
    registry, unavailable = {}, {}
    if central:
        try:
            start = next(iter(checkouts.values()), None)
            for entry in portfolio_discovery.projects(central, local_only=True, checkout=start):
                alias = entry["id"]
                registry[alias] = {key: entry.get(key) for key in
                                   ("name", "team_registered", "last_checked_at", "stale")}
                try:
                    checkout = portfolio_discovery.checkout(central, entry)
                    common = store.common_directory(checkout)
                    if alias in projects and projects[alias] != common:
                        raise GoalError("project_alias_conflict")
                    current = next((name for name, path in projects.items() if path == common), None)
                    checkouts[alias] = checkout
                    if current and current != alias:
                        registry[current] = dict(registry.pop(alias), registry_id=alias)
                    elif alias not in projects:
                        projects[alias] = common
                except (ValueError, KeyError, OSError) as exc:
                    if alias in projects:
                        registry.pop(alias, None)
                    else:
                        unavailable[alias] = error_response(exc)[1]
        except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired):
            unavailable[central] = "registry_unavailable"
    server.catalog_projects = projects
    entries = [dict(registry.get(alias, {}), project=alias, goals=[], error=error)
               for alias, error in unavailable.items()]
    restrictions = {}
    has_portfolio_records = False
    for alias, path in projects.items():
        try:
            listing = read_project(path, dashboard.catalog)
        except (ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired, OSError) as exc:
            listing = dict(goals=[], work=[], portfolios=[], error=error_response(exc)[1])
        if alias in checkouts:
            try:
                data = portfolio_delivery.task_state(checkouts[alias], common=path)
                dashboard.registered_work(data["base_checkout"], listing, data["tasks"])
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                listing["archive_error"] = error_response(exc)[1]
        key = registry.get(alias, {}).get("registry_id", alias)
        restrictions[key] = listing.pop("restrictions", {})
        has_portfolio_records |= listing.pop("portfolio_records_present", False)
        entries.append(dict(registry.get(alias, {}), project=alias, **listing,
                            name=registry.get(alias, {}).get("name") or (store.repository_name(path) if path else alias)))
    work = {(p.get("registry_id", p["project"]), w["goal_id"]): w
            for p in entries for w in p.get("work", [])}
    if central and has_portfolio_records:
        # 이전과 조회가 겹쳐도 한 번 결정된 활성 소유 DB에서 조합을 읽습니다.
        panels = {p.get("registry_id", p["project"]): p for p in entries}
        for project in entries:
            project["portfolios"] = []
        rows = [dict(id=key, local_path=str(checkouts[key])) for key in panels if key in checkouts]
        try:
            paths, features, _ = portfolio.index(central, rows)
            for _, item in features.values():
                owner = item["owner_project_id"]
                panel = panels[item.get("storage_project_id", owner)]
                item["_restricted"] = restrictions.get(owner, {}).get(item["owner_goal_id"], set())
                proof = portfolio.freshness(item, paths, local_only=True)
                panel["portfolios"].append(public_portfolio(item, proof, work, portfolio.product_progress(item, paths)))
        except (KeyError, ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            for panel in panels.values():
                panel["portfolio_error"] = error_response(exc)[1]
    return entries


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, content, media="application/json"):
        if media == "application/json":
            content = json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", media + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        host = self.headers.get("Host", "").split(":")[0].lower()
        if host not in ("localhost", "127.0.0.1"):
            return self.respond(403, {"error": "access_denied"})
        route = urlsplit(self.path)
        assets = {"/": ("index.html", "text/html"), "/dashboard.css": ("dashboard.css", "text/css"),
                  "/dashboard.js": ("dashboard.js", "text/javascript")}
        if route.path in assets:
            name, media = assets[route.path]
            return self.respond(200, (dashboard.ASSETS / name).read_bytes(), media)
        if route.path == "/api/projects":
            return self.respond(200, catalog_projects(self.server))
        projects = dict(self.server.projects)
        projects.update(getattr(self.server, "catalog_projects", {}))
        if route.path != "/api/view":
            return self.respond(404, {"error": "not_found"})
        args = parse_qs(route.query, keep_blank_values=True)
        if any(len(v) != 1 for v in args.values()) or set(args) - {"project", "goal", "cursor", "after", "anchor"}:
            return self.respond(400, {"error": "invalid_request"})
        alias = args.get("project", [""])[0]
        goal = args.get("goal", [""])[0]
        if alias not in projects:
            return self.respond(403, {"error": "access_denied"})
        try:
            cursor = int(args["cursor"][0]) if "cursor" in args else None
            view = read_project(projects[alias], lambda db: dashboard.demo_view(goal, cursor) if db is None
                                else dashboard.sql_view(db, goal, cursor, int(args.get("after", [0])[0]),
                                                        args.get("anchor", [None])[0]))
        except (GoalError, sqlite3.Error, OSError) as exc:
            status, code = error_response(exc)
            return self.respond(status, {"error": code})
        except ValueError:
            return self.respond(400, {"error": "invalid_request"})
        self.respond(200, dict(project=alias, **view))

    def log_message(self, format, *args):
        pass


def open_browser(url):
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        print(f"브라우저에서 직접 여세요. {url}", file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--central", help="연결된 중앙 ID 또는 checkout 경로")
    parser.add_argument("--demo", action="store_true", help="FBX 예시 목표 등록")
    parser.add_argument("--project", action="append", default=[], metavar="별칭=경로")
    parser.add_argument("--open", action="store_true", help="기본 브라우저에서 열기")
    parser.add_argument("--status", action="store_true", help="현재 프로젝트와 연결된 작업의 상태를 JSON으로 조회")
    parser.add_argument("--task", help="조회할 기존 작업 ID")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    projects = {"demo": None} if args.demo else {}
    checkouts = {}
    for spec in args.project:
        alias, sep, path = spec.partition("=")
        if not sep or not path or not re.fullmatch(r"[\w-]+", alias) or alias in projects or alias == "demo":
            parser.error("중복되지 않은 별칭=경로를 지정하세요. demo는 예시 전용입니다.")
        try:
            projects[alias] = store.common_directory(path)
            checkouts[alias] = Path(path).resolve()
        except GoalError:
            parser.error("등록할 Git 프로젝트를 확인하세요.")
    if not projects and not args.central:
        parser.error("--demo 또는 --project 별칭=경로를 지정하세요.")
    central = portfolio_discovery.central_id(args.central) if args.central else None
    if args.status:
        rows = catalog_projects(SimpleNamespace(projects=projects, checkouts=checkouts, central=central))
        if args.task:
            for row in rows:
                for key, field in (("work", "goal_id"), ("archives", "task_id"), ("portfolios", "feature_id")):
                    row[key] = [item for item in row.get(key, []) if
                                args.task in (item.get(field), item.get("owner_goal_id"),
                                              *(member[identifier] for member in item.get("members", [])
                                                for identifier in ("goal_id", "task_id")))]
                row["goals"] = [goal for goal in row["goals"] if goal == args.task]
        print(json.dumps(rows, ensure_ascii=True))
        return
    if args.task:
        parser.error("--task에는 --status가 필요합니다.")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.projects = projects
        server.checkouts = checkouts
        server.central = central
        url = f"http://127.0.0.1:{server.server_port}/"
        print(url, flush=True)
        if args.open:
            Thread(target=open_browser, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
