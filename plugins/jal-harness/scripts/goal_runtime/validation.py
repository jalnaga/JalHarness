"""프로젝트 장비 용량과 버전별 검증 영수증을 관리한다."""
import hashlib
import json
import math
from pathlib import Path
import re
import time
from uuid import uuid4

from . import changes, workers
from .plan import GoalError, fields, integer, text
from knowledge_check import safe_relative


DEFINITION = ("criterion_id", "task_id", "mode", "environment", "gate_ref", "method",
              "instructions", "scene_version", "script_version")
OPERATIONS = {
    "check.define": (DEFINITION, ("frames", "tolerance_cm", "reviewer")),
    "check.request": (("criterion_id", "target_sha"), ()),
    "check.reserve": (("run_id", "ttl_seconds"), ()),
    "check.start": (("run_id", "lease_id"), ()),
    "check.report": (("run_id", "target_sha", "outcome", "evidence_ref"),
                     ("lease_id", "environment", "scene_version", "script_version", "unit", "measurements", "event_id")),
    "resource.register": (("resource_id", "capabilities", "slots", "license_capacity", "available"),
                          ("active_run_ids", "executor")),
}
CONTROL = ("goal_id", "operation_id", "actor", "lead_generation")


def environment(value):
    if not isinstance(value, dict) or not all(isinstance(v, (str, bool, int)) for v in value.values()):
        raise GoalError("invalid_environment")


def matches(actual, expected):
    return all(k in actual and type(actual[k]) is type(v) and actual[k] == v for k, v in expected.items())


def validate(op, req):
    required, optional = OPERATIONS[op]
    fields(req, (*CONTROL[:3], *required), (*optional, "lead_generation"))
    for key, value in req.items():
        if key in ("lead_generation", "slots", "license_capacity", "ttl_seconds"):
            integer(value, 0 if key in ("slots", "license_capacity") else 1)
        elif key in ("environment", "capabilities"):
            environment(value)
        elif key == "available":
            if type(value) is not bool:
                raise GoalError("invalid_availability")
        elif key == "frames":
            if not isinstance(value, list) or not value or not all(type(f) is int for f in value) or len(set(value)) != len(value):
                raise GoalError("invalid_frames")
        elif key == "tolerance_cm":
            magnitude(value)
        elif key == "active_run_ids":
            if not isinstance(value, list) or not all(isinstance(r, str) and r for r in value):
                raise GoalError("invalid_inventory")
        elif key != "measurements":
            text(value)


def magnitude(value):
    if type(value) not in (float, int) or not 0 <= value < math.inf:
        raise GoalError("invalid_measurement")


def commit(checkout, sha):
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha) or changes.git(
            checkout, "cat-file", "-t", sha).strip() != b"commit":
        raise GoalError("invalid_sha")


def evidence_hash(checkout, ref):
    root = Path(checkout).resolve()
    path = (root / ref).resolve()
    if not safe_relative(ref) or not path.is_relative_to(root) or ".git" in (
            p.casefold() for p in path.relative_to(root).parts) or not path.is_file():
        raise GoalError("missing_evidence")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def latest(state, definition, sha):
    return next((r for r in reversed(state.get("check_runs", []))
                 if r["definition_id"] == definition["definition_id"] and r["target_sha"] == sha), {})


def gate(checkout, state, ref, sha, task=None):
    checked = set()
    required = {c["criterion_id"] for c in state["criteria"] if c["required"]}
    for key, definition in state.get("check_definitions", {}).items():
        if key not in required:
            continue
        if task is not None and (definition["gate_ref"] != ref or
                (ref == state["target_ref"] and definition["task_id"] != task)):
            continue
        run = latest(state, definition, sha)
        if run.get("status") != "passed" or evidence_hash(checkout, run["evidence_ref"]) != run["evidence_sha256"]:
            raise GoalError("missing_check_evidence")
        checked.add(key)
    return checked


def devices(db):
    db.execute("CREATE TABLE IF NOT EXISTS check_devices (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    return {r[0]: json.loads(r[1]) for r in db.execute("SELECT id,payload FROM check_devices ORDER BY id")}


def reconcile(db, inventory, now, registration=None):
    from . import store
    occupied = {k: set(d.get("unconfirmed", [])) for k, d in inventory.items()}
    for state in store.project_states(db):
        for run in state.get("check_runs", []):
            status = run["status"]
            if status not in ("reserved", "running"):
                continue
            device, rid = run["resource_id"], run["run_id"]
            updated = status
            report = registration if registration and registration["resource_id"] == device else None
            if report and (not report["available"] or not matches(report["capabilities"], run["environment"]) or (status == "running" and
                    "active_run_ids" in report and rid not in report["active_run_ids"])):
                updated = "lost"
            elif status == "reserved" and run["expires_at"] <= now:
                updated = "expired"
            if updated == status:
                occupied[device].add(rid)
            else:
                if status == "running" and report and (not report["available"] or "active_run_ids" not in report):
                    inventory[device].setdefault("unconfirmed", []).append(rid)
                run["status"] = updated
                event = dict(goal_id=state["goal_id"], operation_id=str(uuid4()), actor="resource",
                             run_id=rid, resource_id=device)
                store.append_event(db, "check.reconciled", event, state, dict(status=updated))
    return occupied


def register(db, req, inventory):
    device = req["resource_id"]
    previous = inventory.setdefault(device, {})
    reconcile(db, inventory, time.time(), req)
    pending = set(previous.get("unconfirmed", []))
    if not req["available"]:
        previous["needs_inventory"] = True
    if req["available"] and "active_run_ids" in req:
        pending = set(req["active_run_ids"])
        previous["needs_inventory"] = False
    previous.update({k: req[k] for k in ("capabilities", "slots", "license_capacity", "available")})
    if "executor" in req:
        previous["executor"] = req["executor"]
    previous["unconfirmed"] = sorted(pending)
    db.execute("INSERT OR REPLACE INTO check_devices VALUES (?,?)", (device, json.dumps(previous)))
    return dict(resource_id=device, available=req["available"], needs_inventory=previous.get("needs_inventory", False))


def report(checkout, req, run):
    if req["target_sha"] != run["target_sha"] or req["outcome"] not in ("passed", "failed"):
        raise GoalError("invalid_report")
    if run["mode"] == "manual":
        if run["status"] != "waiting_user" or req["actor"] != run["reviewer"]:
            raise GoalError("user_verdict_required")
    else:
        if (run["status"] != "running" or req.get("lease_id") != run["lease_id"] or
                req["actor"] != run["executor"] or any(req.get(k) != run[k] for k in
                ("scene_version", "script_version")) or not matches(req.get("environment", {}), run["environment"])):
            raise GoalError("stale_report")
        if "frames" in run:
            values = req.get("measurements")
            if not isinstance(values, list) or not all(isinstance(v, dict) for v in values) or [
                    v.get("frame") for v in values] != run["frames"]:
                raise GoalError("invalid_measurement")
            for value in values:
                magnitude(value.get("deviation"))
            if "tolerance_cm" in run and (req.get("unit") != "cm" or
                    (max(v["deviation"] for v in values) <= run["tolerance_cm"]) != (req["outcome"] == "passed")):
                raise GoalError("inconsistent_outcome")
            run["max_deviation"] = max(v["deviation"] for v in values)
    run.update(evidence_sha256=evidence_hash(checkout, req["evidence_ref"]), executor=req["actor"],
               reported_at=workers.now(), status=req["outcome"])
    run.update({k: req[k] for k in ("outcome", "evidence_ref", "unit", "measurements", "environment") if k in req})


def observe_manual(db, checkout, state, req, run):
    from . import final_approval, store

    registry = store.common_directory(checkout) / "jal-harness-task-ownership.json"
    registration = {}
    if registry.is_file():
        ownership = json.loads(registry.read_bytes())
        from . import ownership as registry_authority
        if registry_authority.migrated(ownership):
            current = db.execute("SELECT document FROM compatibility WHERE id=1").fetchone()
            ownership = json.loads(current[0])
        registration = next((row for row in ownership["tasks"] if row["task_id"] == state["goal_id"]), {})
    if not registration and "event_id" not in req and not state.get("checkpoints"):
        return
    event = req.get("event_id")
    expected = dict(source="human", session=run["reviewer"], goal_id=state["goal_id"],
                    criterion_id=run["criterion_id"], source_sha=run["target_sha"],
                    outcome=req["outcome"])
    if event:
        expected["event_id"] = event
    base = Path(ownership["base_checkout"]) if registration else checkout
    _, observed = final_approval.host_response(base, dict(action="uat_observe", run_id=run["run_id"],
                                                          evidence_ref=run["evidence_ref"],
                                                          evidence_sha256=run["evidence_sha256"], **expected))
    if any(observed.get(key) != value for key, value in expected.items()):
        raise GoalError("user_event_unconfirmed")
    event = observed.get("event_id")
    if not isinstance(event, str) or not event.strip():
        raise GoalError("user_event_unconfirmed")
    if any(prior.get("user_event", {}).get("event_id") == event for goal in store.project_states(db)
           for prior in goal.get("check_runs", [])):
        raise GoalError("user_event_consumed")
    run["user_event"] = dict(expected, event_id=event, **{
        key: observed[key] for key in ("host_message_id", "thread_id", "turn_id") if isinstance(observed.get(key), str)})


def archive_uat(base, work, task, sha, run_ids=None):
    from . import store

    goal_id = task["task_id"]
    path = store.database_path(base)
    state = {}
    if path.is_file() and path.stat().st_size:
        with store.transaction(path, False) as db:
            if store.latest_cursor(db, goal_id):
                state = store.current_state(db, goal_id)
    required = set(task.get("checkpoints", []))
    required.update(c["criterion_id"] for c in state.get("criteria", [])
                    if c["required"] and c["method"] == "manual")
    definitions = state.get("check_definitions", {})
    required.update(c["criterion_id"] for c in state.get("criteria", []) if c["required"]
                    and definitions.get(c["criterion_id"], {}).get("mode") == "manual")
    if not required:
        if run_ids:
            raise GoalError("지정한 필수 UAT 검사가 없습니다.")
        return []
    receipts = []
    for key in sorted(required):
        run = latest(state, definitions[key], sha) if key in definitions else {}
        if (run.get("status") != "passed" or not run.get("user_event")
                or (run_ids is not None and run["run_id"] not in run_ids)
                or evidence_hash(work, run["evidence_ref"]) != run["evidence_sha256"]):
            raise GoalError("필수 UAT 사용자 확인 필요: " + key)
        receipts.append({k: run[k] for k in ("criterion_id", "run_id", "target_sha", "evidence_ref",
                                              "evidence_sha256", "user_event")})
    if run_ids is not None and set(run_ids) != {r["run_id"] for r in receipts}:
        raise GoalError("현재 소스의 필수 UAT 검사만 지정하세요.")
    return receipts


def delivery_checkpoints(checkout, path, goal, lead, checkpoints):
    from . import store

    sha = changes.git(checkout, "rev-parse", "HEAD").decode().strip()
    waiting = []
    with store.transaction(path, True) as db:
        state = store.current_state(db, goal)
        definitions = state.setdefault("check_definitions", {})
        criteria = {row["criterion_id"]: row for row in state["criteria"]}
        for key in checkpoints:
            if key not in criteria:
                criterion = dict(criterion_id=key, method="manual", required=True, evidence_ref="사용자 인수 근거")
                state["criteria"].append(criterion)
            definition = definitions.get(key)
            if not definition:
                definition = dict(criterion_id=key, mode="manual", gate_ref=state["target_ref"],
                                  reviewer=state["owner"], definition_id=str(uuid4()))
                definitions[key] = definition
            if definition["mode"] != "manual":
                raise GoalError("invalid_delivery_checkpoint:" + key)
            previous = latest(state, definition, sha)
            if previous.get("status") == "passed" and previous.get("user_event"):
                if evidence_hash(checkout, previous["evidence_ref"]) == previous["evidence_sha256"]:
                    continue
            if previous.get("status") == "failed":
                raise GoalError("user_checkpoint_failed:" + key)
            if previous.get("status") != "waiting_user":
                previous = dict(definition, run_id=str(uuid4()), status="waiting_user", target_sha=sha,
                                requested_at=workers.now())
                state.setdefault("check_runs", []).append(previous)
                store.append_event(db, "check.request",
                                   dict(goal_id=goal, actor=lead, operation_id=previous["run_id"],
                                        criterion_id=key, target_sha=sha), state,
                                   dict(run_id=previous["run_id"], status=previous["status"]))
            waiting.append(previous)
    return waiting


def execute(db, checkout, op, req):
    from . import store
    state = store.current_state(db, req["goal_id"])
    if op not in ("check.start", "check.report", "check.get"):
        workers.require_lead(state, req)
    if op != "check.get":
        prior = store.previous(db, op, req)
        if prior:
            return prior
        if state.get("status") == "closed":
            raise GoalError("goal_closed")
    inventory = devices(db)
    if op == "resource.register":
        result = register(db, req, inventory)
        return store.append_event(db, op, req, store.current_state(db, req["goal_id"]), result)
    occupied = reconcile(db, inventory, time.time())
    state = store.current_state(db, req["goal_id"])
    defs = state.setdefault("check_definitions", {})
    runs = state.setdefault("check_runs", [])
    if op == "check.define":
        workers.find(state["criteria"], "criterion_id", req["criterion_id"])
        workers.find(state["tasks"], "task_id", req["task_id"])
        if req["mode"] not in ("dcc", "automatic", "auto", "manual") or req["gate_ref"] not in (
                state["final_ref"], state["target_ref"]):
            raise GoalError("invalid_definition")
        definition = {k: v for k, v in req.items() if k not in CONTROL}
        definition["definition_id"] = str(uuid4())
        definition.setdefault("reviewer", state["owner"])
        defs[req["criterion_id"]] = definition
        result = dict(definition_id=definition["definition_id"])
    elif op == "check.request":
        definition = defs.get(req["criterion_id"])
        if not definition:
            raise GoalError("unknown_definition")
        commit(checkout, req["target_sha"])
        status = "waiting_user" if definition["mode"] == "manual" else "waiting_environment"
        for earlier in runs:
            if (earlier["criterion_id"] == req["criterion_id"] and earlier["target_sha"] == req["target_sha"]
                    and earlier["status"] in ("waiting_environment", "waiting_user", "reserved")):
                earlier["status"] = "superseded"
        run = dict(definition, run_id=str(uuid4()), status=status, target_sha=req["target_sha"],
                   requested_at=workers.now())
        runs.append(run)
        result = dict(run_id=run["run_id"], status=status)
    else:
        run = workers.find(runs, "run_id", req["run_id"])
        if op == "check.get":
            return run
        if op == "check.reserve":
            if run["status"] != "waiting_environment":
                raise GoalError("run_not_waiting")
            run["wait_reason"] = "no_matching_device"
            for key, device in inventory.items():
                if (not device["available"] or device.get("needs_inventory")
                        or not matches(device["capabilities"], run["environment"])):
                    continue
                run["wait_reason"] = "capacity"
                if len(occupied[key]) < min(device["license_capacity"], device["slots"]):
                    run.update(status="reserved", resource_id=key, lease_id=str(uuid4()),
                               expires_at=time.time() + req["ttl_seconds"], reserved_at=workers.now())
                    del run["wait_reason"]
                    break
        elif op == "check.start":
            if run["status"] != "reserved" or req["lease_id"] != run["lease_id"]:
                raise GoalError("stale_lease")
            executor = inventory[run["resource_id"]].get("executor")
            if executor and req["actor"] != executor:
                raise GoalError("wrong_executor")
            run.update(status="running", executor=req["actor"], started_at=workers.now())
        else:
            definition = defs.get(run["criterion_id"])
            if not definition or latest(state, definition, run["target_sha"]).get("run_id") != run["run_id"]:
                raise GoalError("superseded_run")
            report(checkout, req, run)
            if run["mode"] == "manual":
                observe_manual(db, checkout, state, req, run)
            if run.get("resource_id"):
                device = inventory[run["resource_id"]]
                device["unconfirmed"] = [r for r in device["unconfirmed"] if r != run["run_id"]]
                db.execute("UPDATE check_devices SET payload=? WHERE id=?", (json.dumps(device), run["resource_id"]))
        result = {k: run[k] for k in ("run_id", "status", "lease_id", "resource_id", "wait_reason") if k in run}
    return store.append_event(db, op, req, state, result)
