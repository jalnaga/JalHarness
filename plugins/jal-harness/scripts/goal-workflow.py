#!/usr/bin/env python3
"""목표 작업 하나를 표준 입력의 JSON 요청으로 실행한다."""

import json
import sqlite3
import sys

from goal_runtime.plan import GoalError
from goal_runtime.store import execute


def distinct_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GoalError("invalid_request")
        result[key] = value
    return result


def main():
    try:
        if len(sys.argv) != 3:
            raise GoalError("invalid_request")
        request = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=distinct_fields)
        if sys.argv[2] == "goal.run":
            from pathlib import Path
            import runpy
            import webbrowser
            from urllib.parse import urlencode
            from goal_runtime.flow import run
            from goal_runtime.orca_host import can_open_dashboard, dashboard_enabled
            from http.server import ThreadingHTTPServer
            from threading import Thread
            from goal_runtime.store import common_directory, repository_name
            if not dashboard_enabled():
                print(json.dumps(run(sys.argv[1], request)))
                return 0
            handler = runpy.run_path(str(Path(__file__).with_name("goal-dashboard.py")))["Handler"]
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                common = common_directory(sys.argv[1])
                server.projects = {"goal": common}
                Thread(target=server.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{server.server_port}/"
                if isinstance(request, dict) and isinstance(request.get("goal_id"), str):
                    url += "?" + urlencode({"project": "goal", "goal": request["goal_id"]})
                print(url, file=sys.stderr, flush=True)

                def open_dashboard():
                    try:
                        webbrowser.open(url)
                    except (OSError, webbrowser.Error):
                        pass

                name = repository_name(common)
                print(json.dumps({"project_name": name}), file=sys.stderr, flush=True)
                try:
                    callback = open_dashboard if can_open_dashboard(sys.argv[1]) else None
                    result = run(sys.argv[1], request, on_goal_created=callback)
                finally:
                    server.shutdown()
        else:
            result = execute(sys.argv[1], sys.argv[2], request)
    except GoalError as exc:
        result = {"error": str(exc)}
    except (ValueError, RecursionError):
        result = {"error": "invalid_request"}
    except (OSError, sqlite3.Error) as exc:
        result = {"error": "storage_error", "detail": str(exc)}
    print(json.dumps(result))
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
