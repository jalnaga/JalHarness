"""등록된 로컬 프로젝트의 목표 배치와 사건 이력을 읽는 HTTP 서버."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import subprocess
import sys
from threading import Thread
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
        return dict(server.checkouts), server.central
    # goal.run은 기존 goal 별칭과 공통 Git 디렉터리만 전달합니다.
    common = server.projects.get("goal")
    if common is None or common.name != ".git":
        return {}, None
    checkout = common.parent
    try:
        manifest = json.loads((checkout / ".jal-harness/project.json").read_bytes())
    except (ValueError, OSError):
        manifest = {}
    central = manifest.get("central_id") if manifest.get("knowledge_mode", "central") == "central" else None
    return {"goal": checkout}, central


def public_reason(value):
    if isinstance(value, str):
        code = value.split(":", 1)[0].removeprefix("[ERROR] ")
        if re.fullmatch(r"[a-z][a-z0-9_]{0,60}", code):
            return code
        return "details_available_in_workflow"


def public_portfolio(item, proof, projects):
    observations = {key: {k: value.get(k) for k in ("head_sha", "base_sha", "version")}
                    for key, value in proof.get("observations", {}).items()}
    fields = ("status", "actor", "started_at", "finished_at", "exit_code", "project_id")
    verification = {k: proof[k] for k in fields if k in proof}
    verification.update(reason=public_reason(proof.get("reason")), observations=observations)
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
        members.append({k: member.get(k) for k in ("project_id", "goal_id", "task_id", "lead", "head_ref",
                        "head_sha", "version")} | dict(authority=authority,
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
    merges = {key: {k: value.get(k) for k in ("status", "merge_sha", "stage", "session", "archive_status")}
              | {"reason": public_reason(value.get("reason"))} for key, value in item["merges"].items()}
    return ({k: item[k] for k in ("feature_id", "dependencies", "merge_status", "releases")}
            | dict(contract=dashboard.public_note_text(item["contract"], item["_restricted"]),
                   criteria=[dashboard.public_note_text(text, item["_restricted"]) for text in item["criteria"]],
                   verification=verification, merges=merges, members=members, combination_notes=notes))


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
        projects = dict(self.server.projects)
        registry = {}
        unavailable = {}
        checkouts, central = dashboard_sources(self.server)
        if central and route.path == "/api/view":
            projects.update(getattr(self.server, "catalog_projects", {}))
        elif central and route.path == "/api/projects":
            try:
                for entry in portfolio_discovery.projects(central):
                    alias = entry["id"]
                    if alias in projects:
                        continue
                    registry[alias] = {key: entry.get(key) for key in
                                       ("name", "team_registered", "last_checked_at", "stale")}
                    try:
                        checkout = portfolio_discovery.checkout(central, entry)
                        common = store.common_directory(checkout)
                        current = next((name for name, path in projects.items() if path == common), None)
                        if current and current != alias:
                            checkouts[alias] = checkout
                            registry[current] = dict(registry.pop(alias), registry_id=alias)
                            continue
                        projects[alias] = common
                        checkouts[alias] = checkout
                    except (ValueError, KeyError, GoalError, OSError) as exc:
                        unavailable[alias] = error_response(exc)[1]
            except (ValueError, KeyError, OSError, subprocess.TimeoutExpired):
                for alias, old in getattr(self.server, "registry_rows", {}).items():
                    registry[alias] = dict(old, stale=True)
                    unavailable[alias] = "registry_unavailable"
                if not registry:
                    unavailable[central] = "registry_unavailable"
            else:
                self.server.registry_rows = registry
        if route.path == "/api/projects":
            self.server.catalog_projects = projects
            entries = [dict(registry.get(alias, {}), project=alias, goals=[], error=error)
                       for alias, error in unavailable.items()]
            for alias, path in projects.items():
                try:
                    listing = read_project(path, lambda db: dashboard.catalog(db, central))
                    if alias in checkouts:
                        try:
                            tasks = portfolio_delivery.task_rows(checkouts[alias])
                        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
                            tasks = []
                            listing["archive_error"] = error_response(exc)[1]
                        by_task = {task["task_id"]: task for task in tasks}
                        for item in listing["work"]:
                            task = by_task.get(item["goal_id"], {})
                            item["branch"] = task.get("branch")
                            if task:
                                item["archive_coordinator"] = task["coordinator"]
                            item["archive"] = {k: task.get("archive", {}).get(k) for k in
                                               ("state", "verified_head", "integrated")}
                            item["archive"]["last_error"] = public_reason(task.get("archive", {}).get("last_error"))
                        listing["archives"] = [dict(task_id=t["task_id"], archive={
                            k: t["archive"][k] for k in ("state", "source", "integrated", "verified_head")
                            if k in t["archive"]}) for t in tasks if t.get("archive")]
                    entries.append(dict(registry.get(alias, {}), project=alias, **listing,
                                        name=registry.get(alias, {}).get("name") or (store.repository_name(path) if path else alias)))
                except (ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired, OSError) as exc:
                    entries.append(dict(registry.get(alias, {}), project=alias, goals=[], error=error_response(exc)[1]))
            work = {(p.get("registry_id", p["project"]), w["goal_id"]): w
                    for p in entries for w in p.get("work", [])}
            for project in entries:
                project["portfolios"] = [public_portfolio(item, portfolio.freshness(item, checkouts), work)
                                         for item in project.get("portfolios", [])]
            return self.respond(200, entries)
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
            checkouts[alias] = path
        except GoalError:
            parser.error("등록할 Git 프로젝트를 확인하세요.")
    if not projects and not args.central:
        parser.error("--demo 또는 --project 별칭=경로를 지정하세요.")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.projects = projects
        server.checkouts = checkouts
        server.central = portfolio_discovery.central_id(args.central) if args.central else None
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
