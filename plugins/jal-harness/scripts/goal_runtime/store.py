"""Git 공통 디렉터리에서 목표별 사건과 해당 시점의 상태를 함께 보관한다."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import workers, host, changes, validation, knowledge_review
from .plan import DELIVERY_PLAN_HOSTS, GoalError, plan_graph, validate, validate_delivery_plan


SCHEMA_VERSION = 1
EVENT_VERSION = 1


def common_directory(checkout):
    env = {k: v for k, v in os.environ.items()
           if k not in {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"}}
    result = subprocess.run(
        ["git", "-C", checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, env=env,
    )
    if result.returncode:
        raise GoalError("repository_not_found")
    return Path(os.fsdecode(result.stdout.rstrip(b"\r\n"))).resolve()


def repository_name(common):
    remote = subprocess.run(["git", "--git-dir", str(common), "config", "--get", "remote.origin.url"],
                            capture_output=True)
    address = os.fsdecode(remote.stdout).strip().rstrip("/\\")
    name = address.replace("\\", "/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
    return name or (common.parent.name if common.name == ".git" else common.stem)


def present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def authority(common, *, create=False):
    legacy = common / "jal-harness-goals.sqlite3"
    if common.name != ".git":
        return legacy
    directory = common.parent / ".jal-goal-state"
    local = directory / legacy.name
    if directory.resolve() != directory or local.resolve() != local:
        raise GoalError("storage_path_redirected")
    def existing():
        has_legacy = present(legacy)
        if present(local):
            if has_legacy:
                raise GoalError("storage_authority_conflict")
            return local
        return legacy if has_legacy else None

    selected = existing()
    if selected == legacy or (selected is None and not create):
        return legacy
    if changes.git(common.parent, "ls-files", "--", directory.name):
        raise GoalError("storage_path_tracked")

    # 임시 디렉터리를 완성한 뒤 공개해야 경쟁 호출이 빈 표식을 읽지 않는다.
    marker = b"# JalHarness goal storage v1\n*\n"
    if not present(directory):
        with TemporaryDirectory(dir=common.parent) as temporary:
            prepared = Path(temporary) / "state"
            prepared.mkdir(mode=0o700)
            (prepared / ".gitignore").write_bytes(marker)
            try:
                prepared.rename(directory)
            except OSError:
                if not present(directory):
                    raise
    ignore = directory / ".gitignore"
    if not present(ignore) or ignore.resolve() != ignore or ignore.read_bytes() != marker:
        raise GoalError("storage_directory_conflict")
    if selected:
        return selected
    # 최초 생성만 양쪽 실행 환경이 볼 수 있는 동일 잠금 아래에서 결정한다.
    with host.attempt_lock(local, "database-selection", wait=True):
        selected = existing()
        if selected:
            return selected
        try:
            legacy.touch(exist_ok=False)
        except PermissionError:
            local.touch(exist_ok=False)
            return local
        return legacy


def database_path(checkout, *, create=False):
    return authority(common_directory(checkout), create=create)


@contextmanager
def transaction(path, write):
    if not write and not present(path):
        raise GoalError("goal_not_found")
    uri = path.as_uri() + ("?mode=rwc" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                check_schema(db, write)
            except sqlite3.OperationalError as exc:
                if write or getattr(exc, "sqlite_errorname", None) != "SQLITE_READONLY_ROLLBACK":
                    raise
                db.rollback()
                # 중단된 쓰기의 저널 복구만 SQLite에 맡긴 뒤 읽기 스냅숏을 다시 엽니다.
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)) as recovery:
                    recovery.execute("PRAGMA query_only=ON")
                    recovery.execute("PRAGMA user_version").fetchone()
                db.execute("BEGIN")
                check_schema(db, False)
            yield db


def check_schema(db, write, schema="main"):
    version = db.execute(f"PRAGMA {schema}.user_version").fetchone()[0]
    if version in (SCHEMA_VERSION, 2):
        return
    if version != 0 or db.execute(f"SELECT 1 FROM {schema}.sqlite_master LIMIT 1").fetchone():
        raise GoalError("unsupported_schema_version")
    if not write:
        raise GoalError("goal_not_found")
    db.execute(f"CREATE TABLE {schema}.project (project_id TEXT PRIMARY KEY NOT NULL)")
    db.execute(f"INSERT INTO {schema}.project VALUES (?)", (str(uuid4()),))
    db.execute(f"""
        CREATE TABLE {schema}.events (
            goal_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            operation_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            request TEXT NOT NULL,
            metadata TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            PRIMARY KEY (goal_id, sequence),
            UNIQUE (goal_id, operation_id)
        )
    """)
    db.execute(f"PRAGMA {schema}.user_version = {SCHEMA_VERSION}")


def snapshot(db, goal_id, cursor=None):
    if cursor is None:
        row = db.execute("""SELECT snapshot FROM events WHERE goal_id = ?
                            ORDER BY sequence DESC LIMIT 1""", (goal_id,)).fetchone()
    else:
        row = db.execute("SELECT snapshot FROM events WHERE goal_id = ? AND sequence = ?",
                         (goal_id, cursor)).fetchone()
    if row is None:
        if cursor is not None and latest_cursor(db, goal_id):
            raise GoalError("cursor_not_found")
        raise GoalError("goal_not_found")
    state = json.loads(row["snapshot"])
    if cursor is None:
        workers.close_information_notes(state)
    return state


def latest_cursor(db, goal_id):
    return db.execute("SELECT MAX(sequence) FROM events WHERE goal_id = ?", (goal_id,)).fetchone()[0]


def events(db, goal_id, after, limit):
    latest = latest_cursor(db, goal_id)
    if latest is None:
        raise GoalError("goal_not_found")
    if after > latest:
        raise GoalError("cursor_not_found")
    rows = db.execute("""SELECT metadata, request FROM events WHERE goal_id = ? AND sequence > ?
                         ORDER BY sequence LIMIT ?""", (goal_id, after, limit))
    page = [{**json.loads(row["metadata"]), "payload": json.loads(row["request"])} for row in rows]
    return {"events": page, "next_cursor": page[-1]["sequence"] if page else after}


def receipt(state):
    return {key: state[key] for key in ("goal_id", "revision", "cursor")}


def previous(db, operation, request):
    row = db.execute("""SELECT kind, request, metadata, snapshot FROM events
                        WHERE goal_id = ? AND operation_id = ?""",
                     (request["goal_id"], request["operation_id"])).fetchone()
    if row is None:
        return None
    if row["kind"] != operation or json.loads(row["request"]) != request:
        raise GoalError("operation_conflict")
    if operation in ("change.merge", "change.reconcile"):
        observed = db.execute("""SELECT metadata, snapshot FROM events WHERE goal_id=?
                                 AND kind='change.observed' AND json_extract(request,'$.requested_operation')=?
                                 ORDER BY sequence DESC LIMIT 1""",
                              (request["goal_id"], request["operation_id"])).fetchone()
        if observed is not None:
            row = observed
    return {**receipt(json.loads(row["snapshot"])), **json.loads(row["metadata"]).get("result", {})}


def append_event(db, operation, request, state, result):
    workers.close_information_notes(state)
    if operation in ("goal.close", "goal.run_completed"):
        state["knowledge_candidates"] = knowledge_review.summarize(state)
    state["cursor"] += 1
    metadata = {key: request[key] for key in ("goal_id", "operation_id", "actor")}
    for key in ("reason", "evidence_ref"):
        if key in request:
            metadata[key] = request[key]
    metadata.update(event_id=str(uuid4()), project_id=state["project_id"],
                    sequence=state["cursor"], revision=state["revision"], kind=operation,
                    schema_version=EVENT_VERSION, occurred_at=workers.now(), result=result)
    db.execute("""INSERT INTO events
                  (goal_id, sequence, operation_id, kind, request, metadata, snapshot)
                  VALUES (?, ?, ?, ?, ?, ?, ?)""",
               (state["goal_id"], state["cursor"], request["operation_id"], operation,
                json.dumps(request, sort_keys=True), json.dumps(metadata), json.dumps(state)))
    return {**receipt(state), **result}


def recover_attempts(db, state):
    workers.retire_cancelled(state)
    if state.get("host_receipt_version") == 1:
        return
    # 이전 제품은 종료 영수증을 이후 조회 결과로 덮어쓸 수 있었다.
    # 현재 판정만 복구하고 저장된 과거 커서와 요청별 응답은 그대로 둔다.
    attempts = {a["attempt_id"]: a for a in state.get("attempts", []) if "launch_key" in a}
    if attempts:
        rows = db.execute("""SELECT metadata FROM events WHERE goal_id = ?
                             AND kind IN ('worker.launch', 'worker.reconcile', 'worker.host_observed')
                             AND json_extract(metadata, '$.result.launch_status') IN ('completed', 'failed')
                             ORDER BY sequence""", (state["goal_id"],))
        for row in rows:
            event = json.loads(row["metadata"])
            result = event["result"]
            attempt = attempts.pop(result["attempt_id"], None)
            if attempt is not None:
                observed = result["host_receipt"]
                if attempt["launch_status"] == result["launch_status"] and attempt.get("host_receipt") == observed:
                    continue
                attempt.update(launch_status=result["launch_status"], host_receipt=observed,
                               last_checked_at=event["occurred_at"])
                if observed.get("session_id"):
                    attempt["session_id"] = observed["session_id"]
    state["host_receipt_version"] = 1


def project_states(db):
    rows = db.execute("""SELECT e.snapshot FROM events e JOIN
                         (SELECT goal_id, MAX(sequence) seq FROM events GROUP BY goal_id) last
                         ON e.goal_id = last.goal_id AND e.sequence = last.seq""")
    for row in rows:
        state = json.loads(row["snapshot"])
        recover_attempts(db, state)
        yield state


def project_attempts(db):
    for state in project_states(db):
        yield from state.get("attempts", [])


def current_state(db, goal_id):
    state = snapshot(db, goal_id)
    if "owner" not in state:
        opened = db.execute("SELECT request FROM events WHERE goal_id=? AND sequence=1",
                            (goal_id,)).fetchone()
        workers.initialize(state, json.loads(opened[0])["actor"])
        first_plan = db.execute("""SELECT request FROM events WHERE goal_id=? AND kind='plan.revise'
                                   ORDER BY sequence LIMIT 1""", (goal_id,)).fetchone()
        if first_plan:
            state["lead"] = json.loads(first_plan[0])["actor"]
    recover_attempts(db, state)
    state.setdefault("final_ref", state["target_ref"])
    state.setdefault("changes", [])
    state.setdefault("merged_pr_count", 0)
    return state


def check_pending(state, operation, request):
    for change in state.get("changes", []):
        pending = change.get("requests", {}).get(request["operation_id"])
        if pending and pending != [operation, request]:
            raise GoalError("operation_conflict")
    for attempt in state["attempts"]:
        pending = attempt.get("host_requests", {}).get(request["operation_id"])
        if pending and pending != [operation, request]:
            raise GoalError("operation_conflict")


def mutate(db, operation, request, checkout=None):
    prior = previous(db, operation, request)
    if prior:
        return prior
    goal_id = request["goal_id"]
    result = {}
    if operation == "goal.open":
        if latest_cursor(db, goal_id) is not None:
            raise GoalError("goal_exists")
        project_id = db.execute("SELECT project_id FROM project").fetchone()[0]
        state = {key: request[key] for key in ("goal_id", "title", "target_ref", "scope", "criteria")}
        state.update(final_ref=request.get("final_ref", request["target_ref"]), changes=[], merged_pr_count=0)
        state.update(project_id=project_id, cursor=0, revision=1, host_receipt_version=1, tasks=[],
                     dependencies=[], unresolved_dependencies=[])
        workers.initialize(state, request["actor"])
    else:
        state = current_state(db, goal_id)
        check_pending(state, operation, request)
        if state.get("status") == "closed" and operation in (
                "plan.revise", "task.claim", "task.handoff", "criterion.report", "goal.close"):
            raise GoalError("goal_closed")
        if operation == "plan.revise":
            if state.get("planning_pending") and state["revision"] == 1 and state["lead_generation"] == 1:
                # 기존 goal.run 기록도 처음 목표를 연 리드의 소유권으로 복구한다.
                state["lead"] = state["owner"]
            workers.require_lead(state, request)
            if state["revision"] != request["expected_revision"]:
                raise GoalError("revision_conflict")
            unresolved = plan_graph(request["tasks"], request["dependencies"])
            if state.get("delivery_worktree") and state.get("run_host") in DELIVERY_PLAN_HOSTS:
                validate_delivery_plan(request["tasks"], request["dependencies"])
            planned_at = state.get("task_planned_at", {})
            before = {row["task_id"]: row for row in state["tasks"]}
            changed_at = workers.now()
            state["task_planned_at"] = {
                row["task_id"]: planned_at.get(row["task_id"], changed_at)
                if before.get(row["task_id"]) == row and state["dependencies"] == request["dependencies"]
                else changed_at for row in request["tasks"]
            }
            if any(edge.get("required_ref", state["target_ref"]) not in (state["target_ref"], state["final_ref"])
                   for edge in request["dependencies"]):
                raise GoalError("invalid_dependency_ref")
            if state["criteria"] != request["criteria"]:
                state["criterion_reports"] = []
                old = {c["criterion_id"]: c for c in state["criteria"]}
                for criterion in request["criteria"]:
                    key = criterion["criterion_id"]
                    definition = state.get("check_definitions", {}).get(key)
                    if definition and old.get(key) != criterion:
                        definition["definition_id"] = str(uuid4())
            state.update(tasks=request["tasks"], dependencies=request["dependencies"],
                         criteria=request["criteria"], unresolved_dependencies=unresolved)
            workers.retire_cancelled(state)
            state["revision"] += 1
        elif operation == "criterion.report":
            workers.require_lead(state, request)
            if request["criterion_id"] in state.get("check_definitions", {}):
                raise GoalError("check_report_required")
            workers.find(state["criteria"], "criterion_id", request["criterion_id"])
            state.setdefault("criterion_reports", []).append(dict(request))
        elif operation == "goal.close":
            workers.require_lead(state, request)
            if state.get("single_repo"):
                raise GoalError("resume_single_repo_for_completion")
            if request["target_ref"] != state["final_ref"]:
                raise GoalError("wrong_final_ref")
            if any(workers.pending_notices(state, t["task_id"]) for t in state["tasks"]):
                raise GoalError("unresolved_notes")
            reports = {r["criterion_id"]: r for r in state.get("criterion_reports", [])
                       if r["target_sha"] == request["final_sha"]}
            checked = validation.gate(checkout, state, request["target_ref"], request["final_sha"])
            if any(c["required"] and c["criterion_id"] not in checked and reports.get(c["criterion_id"], {}).get("outcome") != "passed"
                   for c in state["criteria"]):
                raise GoalError("missing_final_evidence")
            if "knowledge_context" not in state:
                state["knowledge_context"] = dict(mode=knowledge_review.configured_mode(checkout))
            state.update(status="closed", final_sha=request["final_sha"])
            result = {"status": "closed"}
        else:
            result = workers.mutate(state, operation, request, project_attempts(db))
    return append_event(db, operation, request, state, result)


def receipt_digest(receipt):
    return sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()


def launch(path, checkout, operation, req):
    # 같은 시도의 호스트 호출만 직렬화한다. 다른 배정·보고는 DB를 계속 쓸 수 있다.
    with host.attempt_lock(path, req["attempt_id"]):
        with transaction(path, True) as db:
            state = current_state(db, req["goal_id"])
            family = state.get("run_host")
            if not family and "run_request" in state:
                family = "external" if "JAL_GOAL_HOST_ARGV" in os.environ else "orca"
            caps = state.get("capabilities", {})
            workers.require_lead(state, req)
            check_pending(state, operation, req)
            a = workers.attempt_for(state, req, active=False)
            prior = previous(db, operation, req)
            if prior:
                if operation != "worker.launch" or prior["launch_status"] not in ("pending", "unconfirmed", "missing"):
                    return prior
                if a["launch_status"] not in ("pending", "unconfirmed", "missing"):
                    return {**receipt(state), "attempt_id": a["attempt_id"],
                            "launch_status": a["launch_status"], "host_receipt": a["host_receipt"]}
            action = "lookup"
            if "launch_key" not in a:
                if state.get("status") == "closed":
                    raise GoalError("goal_closed")
                if operation != "worker.launch":
                    raise GoalError("launch_not_requested")
                if a["status"] != "assigned":
                    raise GoalError("inactive_attempt")
                task = workers.find(state["tasks"], "task_id", a["task_id"])
                if (workers.plan_block(state, task, workers.latest(state))
                        or not workers.within(a["scope"], task["scope"])):
                    raise GoalError("task_blocked")
                workers.require_available(state, a, project_attempts(db), a["attempt_id"])
                if any(x.get("launch_key") == req["launch_key"] for x in project_attempts(db)):
                    raise GoalError("launch_key_conflict")
                pool = host.shared_pool(family, caps)
                if pool:
                    reservation_key = json.dumps([str(path), req["launch_key"]])
                    if not host.reserve(checkout, family, reservation_key, caps):
                        return {**receipt(state), "attempt_id": a["attempt_id"], "launch_status": "waiting_capacity"}
                    a["host_reservation"] = [pool, reservation_key]
                a.update(launch_key=req["launch_key"], launch_status="unconfirmed")
                action = "start"
            elif a["launch_key"] != req["launch_key"]:
                raise GoalError("launch_key_conflict")
            packet = dict(action=action, launch_key=a["launch_key"], assignment={
                key: a[key] for key in (*workers.ASSIGNMENT, "attempt_id", "generation")})
            if "context" in a:
                packet["assignment"].update(a["context"])
                target = a["context"].get("notice_task", a["task_id"])
                packet["assignment"]["notes"] = workers.pending_notes(state, target)
                if target != a["task_id"]:
                    packet["assignment"]["notes"] = [n for n in packet["assignment"]["notes"] if n.get("notice")]
                if action == "start":
                    a["launch_notes"] = [n["note_id"] for n in packet["assignment"]["notes"]]
                current = workers.latest(state)
                packet["assignment"]["peers"] = [
                    dict(task_id=t["task_id"], name=t["name"], deliverable=t.get("deliverable"),
                         active=current.get(t["task_id"], {}).get("status") == "assigned",
                         finished_survey=current.get(t["task_id"], {}).get("survey_finished", False))
                    for t in state["tasks"] if t["task_id"] != a["task_id"] and t["status"] != "cancelled"]
            packet["assignment"].update(goal_id=state["goal_id"], project_id=state["project_id"])
            if state.get("delivery_worktree"):
                from .delivery import read, ensure_work
                delivery = read(db, state["goal_id"])
                if not delivery or ensure_work(delivery) != Path(checkout).resolve():
                    raise GoalError("delivery_checkout_mismatch")
                packet["assignment"].update(delivery_worktree=delivery["worktree"], delivery_branch=delivery["feature_branch"],
                                            project_id=delivery["project"], lead_id=delivery["lead"])
                if action == "start" and family in ("orca", "claude", "codex"):
                    a["assignment_guide_version"] = 2
                if a.get("assignment_guide_version"):
                    packet["assignment"]["assignment_guide_version"] = a["assignment_guide_version"]
                if a.get("assignment_guide_version") == 2:
                    packet["assignment"].update(mode=delivery.get("mode", "autonomous"),
                                                checkpoints=delivery.get("checkpoints", []))
                if state.get("single_repo"):
                    packet["assignment"]["single_repo"] = True
                    if action == "start" and family == "orca":
                        a["question_session"] = os.environ.get("ORCA_AGENT_SESSION_ID") or os.environ.get("ORCA_TERMINAL_HANDLE")
                    packet["assignment"]["question_session"] = a.get("question_session")
                    if a.get("context", {}).get("workspace") == "separate" and a["scope"]:
                        from .project_review import worker_checkout
                        work, branch = worker_checkout(delivery, a, create=True)
                        packet["assignment"].update(delivery_worktree=str(work), delivery_branch=branch)
                if a["role"] == "accept" and state.get("run_host") in ("claude", "codex"):
                    from .review_units import TEXT_CHECKS

                    current = workers.latest(state)
                    checks = {}
                    for predecessor in a["prior_evidence"]:
                        predecessor_attempt = current.get(predecessor, {})
                        check_receipt = state.get("delivery_review_checks", {}).get(predecessor_attempt.get("attempt_id"))
                        if check_receipt is None:
                            check_receipt = predecessor_attempt.get("host_receipt", {}).get("verification")
                        if (predecessor_attempt.get("status") == "completed" and isinstance(check_receipt, dict)
                                and check_receipt.get("head_sha") == a["base_sha"] and check_receipt.get("exit_code") == 0
                                and isinstance(check_receipt.get("command"), list) and check_receipt["command"]
                                and check_receipt["command"][0] in TEXT_CHECKS):
                            checks[predecessor] = check_receipt
                    if checks:
                        packet["assignment"]["delivery_text_checks"] = checks
                        packet["assignment"]["delivery_text_check_hashes"] = {
                            key: receipt_digest(receipt) for key, receipt in checks.items()}
            # 응답 이전에 중단된 호출도 같은 키·본문으로만 대조할 수 있다.
            outstanding = a.setdefault("host_requests", {})
            old = outstanding.get(req["operation_id"])
            if not old and not prior:
                outstanding[req["operation_id"]] = [operation, req]
                intent = dict(req, operation_id=str(uuid4()), requested_operation=req["operation_id"],
                              host_action=action)
                append_event(db, "worker.host_intent", intent, state, {})
        work = packet["assignment"].get("delivery_worktree", checkout)
        observed = host.call(work, packet, family=family)
        with transaction(path, True) as db:
            state = current_state(db, req["goal_id"])
            a = workers.attempt_for(state, req, active=False)
            status, session = host.interpret(observed, a)
            if session and any(x.get("session_id") == session and x["attempt_id"] != a["attempt_id"]
                               for x in project_attempts(db)):
                status, session = "unconfirmed", None
            if a.get("host_reservation"):
                host.reservation_receipt(*a["host_reservation"], status, observed)
            if prior and a.get("host_receipt") == observed and a["launch_status"] == status:
                return {**receipt(state), "attempt_id": a["attempt_id"], "launch_status": status,
                        "host_action": action, "host_receipt": observed}
            # 종료 뒤에 도착한 관측도 사건에 남기되 확정된 영수증은 보존한다.
            if a["launch_status"] in workers.TERMINAL_HOST:
                status = a["launch_status"]
            else:
                if session and "context" in a and isinstance(observed.get("confirmed"), dict):
                    a["confirmed"] = {key: observed["confirmed"][key] for key in ("model", "effort")
                                      if isinstance(observed["confirmed"].get(key), str)} or None
                if session:
                    a["session_id"] = session
                a.update(launch_status=status, host_receipt=observed, last_checked_at=workers.now())
            a["host_requests"].pop(req["operation_id"], None)
            result = dict(attempt_id=a["attempt_id"], launch_status=status,
                          host_action=action, host_receipt=a["host_receipt"])
            if a["host_receipt"] != observed:
                result["observed_receipt"] = observed
            event = operation
            observation = req
            if prior:
                observation = dict(req, operation_id=str(uuid4()), requested_operation=req["operation_id"])
                event = "worker.host_observed"
            if ("context" in a and a["status"] == "assigned" and status in ("running", "completed")
                    and session and observed == a["host_receipt"]):
                sent = {n["note_id"] for n in packet["assignment"].get("notes", [])}
                record_note_delivery(state, a, sent if family == "orca" else a.get("launch_notes", a.get("launch_notices", [])),
                                     session)
                if observed.get("survey_finished") is True:
                    a["survey_finished"] = True
                a.pop("message_warning", None)
                result = append_event(db, event, observation, state, result)
                db.execute("SAVEPOINT report_messages")
                try:
                    record_messages(db, state, a, observed)
                except (GoalError, KeyError, TypeError) as exc:
                    db.execute("ROLLBACK TO report_messages")
                    updated = current_state(db, req["goal_id"])
                    failed = workers.attempt_for(updated, req, active=False)
                    failed["message_warning"] = str(exc)
                    append_event(db, "worker.message_warning", dict(req, operation_id=str(uuid4())),
                                 updated, {"attempt_id": a["attempt_id"], "reason": str(exc),
                                           "evidence_ref": observed.get("evidence_ref")})
                finally:
                    db.execute("RELEASE report_messages")
                return result
            return append_event(db, event, observation, state, result)


def record_messages(db, state, attempt, report):
    common = dict(goal_id=state["goal_id"], actor=attempt["worker_id"],
                  attempt_id=attempt["attempt_id"], generation=attempt["generation"])
    for finding in report.get("findings", []):
        message = {k: finding[k] for k in ("body", "evidence_ref", "recipients")}
        if not isinstance(message["recipients"], list):
            raise GoalError("invalid_recipients")
        message["recipients"] = sorted(message["recipients"])
        key = sha256(json.dumps([attempt["task_id"], message], sort_keys=True).encode()).hexdigest()
        req = dict(common, **message, operation_id="finding:" + key)
        workers.validate("note.publish", req)
        if not db.execute("SELECT 1 FROM events WHERE goal_id=? AND operation_id=? AND kind='note.publish'",
                          (req["goal_id"], req["operation_id"])).fetchone():
            mutate(db, "note.publish", req)
    replies = [(r, "applied") for r in report.get("applied_notes", [])]
    replies.extend((r, "retained") for r in report.get("ignored_notes", []))
    for response, disposition in replies:
        note = response["note_id"]
        notice = workers.find(state["notes"], "note_id", note)
        for op in ("note.read", "note.respond"):
            req = dict(common, task_id=attempt["task_id"], note_id=note,
                       operation_id=attempt["attempt_id"] + ":" + op + ":" + note)
            if op == "note.respond":
                req.update(body=response["body"], evidence_ref=response["evidence_ref"])
                if notice.get("notice"):
                    req["disposition"] = disposition
            workers.validate(op, req)
            mutate(db, op, req)


def record_note_delivery(state, attempt, sent, session):
    target = attempt["context"].get("notice_task", attempt["task_id"])
    for note in workers.pending_notes(state, target):
        if note["note_id"] not in sent:
            continue
        recipient = workers.find(note["recipients"], "task_id", target)
        recipient.setdefault("deliveries", {}).setdefault(attempt["attempt_id"], dict(
            session_id=session, at=workers.now()))
        if recipient["status"] == "published":
            recipient["status"] = "delivered"


def dependency_state(path, checkout, operation, request):
    goal_id = request["goal_id"]
    with transaction(path, False) as db:
        state = current_state(db, goal_id)
        if operation == "goal.resume":
            page = events(db, goal_id, request.get("after", 0), request.get("limit", 2**63 - 1))
            last = db.execute("SELECT metadata FROM events WHERE goal_id=? AND sequence=?",
                              (goal_id, state["cursor"])).fetchone()
            page["progress"] = workers.progress(state, json.loads(last["metadata"])["occurred_at"])
            attempts = list(project_attempts(db))
    if any("required_ref" in edge for edge in state["dependencies"]):
        changes.check_reachability(checkout, state)
        if operation != "goal.resume":
            if operation == "worker.launch":
                task_id = workers.attempt_for(state, request, active=False)["task_id"]
            else:
                task_id = request["task_id"]
            for dep in state["dependencies"]:
                if dep["successor"] == task_id and "required_ref" in dep and not workers.reached(state, dep):
                    raise GoalError("task_blocked")
    if operation == "goal.resume":
        return workers.resume(state, page, attempts, changes.pending_changes(checkout, state))


def execute(checkout, operation, request, *, path=None):
    if operation == "review.doctor":
        from .review_environment import doctor
        return doctor(checkout, request)
    if operation.startswith("review."):
        from . import project_review
        if operation in project_review.OPERATIONS:
            return project_review.execute(checkout, operation, request)
    if operation == "goal.decide":
        workers.validate("decision.resolve", request)
        return execute(checkout, "decision.resolve", request)
    if operation == "goal.run":
        from .flow import run
        return run(checkout, request)
    if operation.startswith("knowledge."):
        from . import knowledge
        if operation not in knowledge.OPERATIONS:
            raise GoalError("unknown_operation")
        knowledge.validate(operation, request)
        write = operation not in ("knowledge.search", "knowledge.reindex")
        with transaction(database_path(checkout, create=write), write) as db:
            return knowledge.execute(db, checkout, operation, request)
    if operation in validation.OPERATIONS or operation == "check.get":
        if operation == "check.get":
            from .plan import fields, text
            fields(request, ("goal_id", "run_id"))
            for value in request.values():
                text(value)
        else:
            validation.validate(operation, request)
        path = database_path(checkout, create=True)
        with host.attempt_lock(path, "goal-change:" + request["goal_id"]), transaction(path, True) as db:
            return validation.execute(db, checkout, operation, request)
    if operation in changes.OPERATIONS:
        changes.validate(operation, request)
    elif operation in workers.OPERATIONS:
        workers.validate(operation, request)
    else:
        validate(operation, request)
    path = path or database_path(checkout, create=operation not in ("goal.events", "goal.snapshot", "goal.resume"))
    if operation in ("task.claim", "task.handoff", "worker.launch", "goal.resume"):
        result = dependency_state(path, checkout, operation, request)
        if operation == "goal.resume":
            return result
    if operation in ("worker.launch", "worker.reconcile"):
        return launch(path, checkout, operation, request)
    if operation in ("plan.revise", "lead.transfer", "notice.publish", *changes.OPERATIONS):
        with host.attempt_lock(path, "goal-change:" + request["goal_id"]):
            if operation.startswith("change."):
                return changes.change_request(path, checkout, operation, request)
            if operation == "goal.close":
                with transaction(path, False) as db:
                    workers.require_lead(current_state(db, request["goal_id"]), request)
                    prior = previous(db, operation, request)
                    if prior:
                        return prior
                with changes.pin_final_ref(checkout, request["target_ref"], request["final_sha"]):
                    with transaction(path, True) as db:
                        return mutate(db, operation, request, checkout)
            with transaction(path, True) as db:
                return mutate(db, operation, request)
    if operation in ("task.claim", "task.handoff"):
        from task_workflow import locked
        from .ownership import guard_claim
        common = common_directory(checkout)
        lock_root = common if request["scope"] else path.parent
        with locked(lock_root / "jal-harness-task-ownership.lock"), transaction(path, True) as db:
            prior = previous(db, operation, request)
            if prior:
                return prior
            guard_claim(db, common, checkout, request)
            return mutate(db, operation, request)
    read = operation in ("goal.snapshot", "goal.events")
    with transaction(path, not read) as db:
        if not read:
            return mutate(db, operation, request)
        goal_id = request["goal_id"]
        if operation == "goal.snapshot":
            return snapshot(db, goal_id, request.get("cursor"))
        return events(db, goal_id, request.get("after", 0), request.get("limit", 100))
