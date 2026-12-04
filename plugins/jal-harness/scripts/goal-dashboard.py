"""등록된 로컬 프로젝트의 목표 배치와 사건 이력을 읽는 HTTP 서버."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import sys
from threading import Thread
import webbrowser
from urllib.parse import parse_qs, urlsplit

from goal_runtime import dashboard, store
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
        projects = self.server.projects
        if route.path == "/api/projects":
            entries = []
            for alias, path in projects.items():
                try:
                    goals = read_project(path, lambda db: ["FBX-01"] if db is None else
                                         [r[0] for r in db.execute("SELECT goal_id FROM events GROUP BY goal_id ORDER BY MIN(rowid)")])
                    entries.append(dict(project=alias, name=store.repository_name(path) if path else alias, goals=goals))
                except (GoalError, sqlite3.Error, OSError) as exc:
                    entries.append(dict(project=alias, goals=[], error=error_response(exc)[1]))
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
    parser.add_argument("--demo", action="store_true", help="FBX 예시 목표 등록")
    parser.add_argument("--project", action="append", default=[], metavar="별칭=경로")
    parser.add_argument("--open", action="store_true", help="기본 브라우저에서 열기")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    projects = {"demo": None} if args.demo else {}
    for spec in args.project:
        alias, sep, path = spec.partition("=")
        if not sep or not path or not re.fullmatch(r"[\w-]+", alias) or alias in projects or alias == "demo":
            parser.error("중복되지 않은 별칭=경로를 지정하세요. demo는 예시 전용입니다.")
        try:
            projects[alias] = store.common_directory(path)
        except GoalError:
            parser.error("등록할 Git 프로젝트를 확인하세요.")
    if not projects:
        parser.error("--demo 또는 --project 별칭=경로를 지정하세요.")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.projects = projects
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
