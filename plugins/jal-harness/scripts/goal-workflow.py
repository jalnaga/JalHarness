#!/usr/bin/env python3
"""목표 작업 하나를 표준 입력의 JSON 요청으로 실행한다."""

import json
from pathlib import Path
import sqlite3
import sys

from goal_runtime.plan import GoalError
from goal_runtime.store import execute


def distinct_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GoalError("invalid_request", field=key, expected="JSON 객체에 한 번만 등장하는 필드",
                            correction="같은 이름의 필드를 하나만 남기세요.")
        result[key] = value
    return result


def help_text(operation=None):
    from goal_runtime import changes, knowledge, project_review, validation, workers
    from goal_runtime.plan import WRITE_FIELDS

    identity = ("goal_id", "actor")
    review_control = project_review.CONTROL
    run_fields = (("goal_id", "request"), ("actor", "delivery", "model", "effort", "plan_only", "draft_approvals"))
    contracts = {
        "goal.run": run_fields,
        "goal.open": ((*WRITE_FIELDS, "title", "scope", "target_ref"), ("final_ref",)),
        "plan.revise": ((*WRITE_FIELDS, "expected_revision", "tasks", "dependencies", "reason"),
                        ("evidence_ref", "lead_generation")),
        "goal.snapshot": (("goal_id",), ("cursor",)),
        "goal.resume": (("goal_id",), ("after", "limit")),
        "goal.events": (("goal_id",), ("after", "limit")),
        "review.doctor": (("commands",), ()),
        "check.get": (("goal_id", "run_id"), ()),
        "delivery.prepare": ((*run_fields[0], "actor", "delivery"), ("model", "effort", "plan_only")),
        "delivery.status": (("goal_id",), ()),
        "delivery.commit": (identity, ()),
        "delivery.complete": ((*identity, "knowledge"), ("evidence_approval", "candidate_key")),
        "delivery.resume": (identity, ("evidence_approval",)),
        "delivery.review_refresh": (identity, ("version",)),
    }
    contracts.update({key: ((*review_control, *required), ()) for key, required in
                      (project_review.OPERATIONS | changes.OPERATIONS).items()})
    contracts.update({key: ((*identity, "operation_id", *required),
                            {"task.claim": ("context",), "note.respond": ("disposition",)}.get(key, ()))
                      for key, required in workers.OPERATIONS.items()})
    contracts["goal.decide"] = contracts["decision.resolve"]
    contracts.update({key: ((*identity, "operation_id", *required), (*optional, "lead_generation"))
                      for key, (required, optional) in validation.OPERATIONS.items()})
    contracts.update({key: ((*validation.CONTROL, *required), optional)
                      for key, (required, optional) in knowledge.OPERATIONS.items()})
    required, optional = knowledge.OPERATIONS["knowledge.search"]
    contracts["knowledge.search"] = (("goal_id", *required), (*optional, *validation.CONTROL[1:]))

    print("사용법  python goal-workflow.py <checkout> <operation> [--request-file <파일>]")
    print("UTF-8 JSON 객체를 표준 입력(stdin)으로 보내거나 --request-file로 읽습니다.")
    print('PowerShell 예시  python goal-workflow.py "C:\\작업 폴더\\프로젝트" goal.run --request-file "요청.json"')
    if not operation:
        print("연산별 필수 필드와 JSON 예시  goal-workflow.py <checkout> <operation> --help")
        print("지원 연산\n  " + "\n  ".join(sorted(contracts)))
        return
    if operation not in contracts:
        raise GoalError("unknown_operation")

    examples = dict.fromkeys("scope criteria tasks dependencies recipients prior_evidence draft_approvals required_checks commands "
                            "active_run_ids frames affected_tasks evidence_refs restricted_evidence refutes".split(), [])
    examples.update(dict.fromkeys("lead_generation expected_generation generation expected_revision cursor after limit "
                                  "job_id pr_id slots license_capacity ttl_seconds version".split(), 1))
    examples.update(dict.fromkeys("context delivery evidence_approval environment capabilities measurements".split(), {}))
    examples.update(dict.fromkeys(("required", "available", "include_history", "plan_only"), True))
    examples.update(goal_id="example", actor="lead", operation_id="review-example", request="프로젝트 결과를 검토합니다.",
                    checkout=r"C:\작업 폴더\검토", access="read-only", task_id="check", target_ref="refs/heads/main",
                    head_sha="a" * 40, disposition="applied", knowledge=None, tolerance_cm=0.01)
    types = {str: "문자열 (string)", int: "정수", bool: "불리언", dict: "객체", list: "배열",
             float: "숫자", type(None): "객체 또는 null"}
    required, optional = contracts[operation]
    print(f"\n{operation}")
    for marker, names in (("필수", required), ("선택", optional)):
        for name in names:
            print(f"  {marker}  {name}  {types[type(examples.get(name, ''))]}")
    print("\nUTF-8 요청 파일 예시\n" + json.dumps({k: examples.get(k, k + "-example") for k in required},
                                                  ensure_ascii=False, indent=2))
    if operation in ("goal.run", "delivery.prepare"):
        print("\n배정 실행에는 actor와 delivery 객체가 필요합니다. delivery 예시")
        print(json.dumps(dict(repository="owner/repo", scope=["src"], publish_product=False), indent=2))
        print("repository는 문자열, scope는 경로 문자열 배열, publish_product는 불리언입니다.")


def main():
    request = {}
    args = sys.argv[1:]
    operation = args[1] if len(args) >= 2 else None
    try:
        if args in (["--help"], ["-h"]) or (len(args) == 3 and args[2] in ("--help", "-h")):
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8")
            help_text(operation)
            return 0
        if len(args) == 2:
            raw = sys.stdin.buffer.read()
        elif len(args) == 4 and args[2] == "--request-file":
            raw = Path(args[3]).read_bytes()
        else:
            raise GoalError("invalid_request", correction="goal-workflow.py --help에서 사용법을 확인하세요.")
        request = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=distinct_fields)
        if not isinstance(request, dict):
            raise GoalError("invalid_request", field="request", expected="JSON 객체",
                            correction="필드를 이름과 값으로 이루어진 JSON 객체에 담으세요.")
        if operation == "goal.run":
            import runpy
            import webbrowser
            from urllib.parse import urlencode
            from goal_runtime.flow import run
            from goal_runtime.orca_host import can_open_dashboard, dashboard_enabled
            from http.server import ThreadingHTTPServer
            from threading import Thread
            from goal_runtime.store import common_directory, repository_name
            name = repository_name(common_directory(sys.argv[1]))
            print(json.dumps({"project_name": name, "goal_id": request.get("goal_id") if isinstance(request, dict) else None}),
                  file=sys.stderr, flush=True)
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

                try:
                    callback = open_dashboard if can_open_dashboard(sys.argv[1]) else None
                    result = run(sys.argv[1], request, on_goal_created=callback)
                finally:
                    server.shutdown()
        else:
            if operation.startswith("delivery."):
                from goal_runtime.delivery import execute as deliver
                result = deliver(args[0], operation, request)
            else:
                result = execute(args[0], operation, request)
    except GoalError as exc:
        result = {"error": str(exc), **exc.details}
    except json.JSONDecodeError as exc:
        result = dict(error="invalid_request", field="request", expected="UTF-8 JSON 객체",
                      correction="표시된 줄과 열의 JSON 구문을 수정하세요.", line=exc.lineno, column=exc.colno)
    except UnicodeDecodeError as exc:
        result = dict(error="invalid_request", field="request", expected="UTF-8 JSON 객체",
                      correction="요청을 UTF-8로 저장하세요.", byte_offset=exc.start)
    except (ValueError, RecursionError):
        result = {"error": "invalid_request"}
    except (OSError, sqlite3.Error) as exc:
        result = {"error": "storage_error", "detail": str(exc)}
    except Exception as exc:
        result = {"error": "workflow_error", "detail": str(exc)}
    if operation == "goal.run" and "error" in result and isinstance(request, dict) and isinstance(request.get("goal_id"), str):
        from goal_runtime import store
        result["goal_id"] = request["goal_id"]
        try:
            with store.transaction(store.database_path(sys.argv[1]), False) as db:
                state = store.current_state(db, request["goal_id"])
                result["last_sequence"] = state["cursor"]
                result["pending_decisions"] = [d for d in state.get("decisions", []) if d["status"] == "pending"]
                for attempt in reversed(state.get("attempts", [])):
                    receipt = attempt.get("host_receipt", {})
                    if receipt.get("receipt_dir"):
                        result["receipt_dir"] = receipt["receipt_dir"]
                        break
        except (GoalError, OSError, sqlite3.Error):
            pass
    print(json.dumps(result))
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
