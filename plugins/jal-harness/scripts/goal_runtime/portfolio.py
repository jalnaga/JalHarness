"""조합 소유 프로젝트의 기존 목표 DB에 조합 정의와 검증·게시 기록을 보관한다."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4

from . import changes, host, native_host, portfolio_discovery as discovery, store, workers
from . import portfolio_verification as verification, portfolio_delivery as delivery
from . import portfolio_archive as archive
from .plan import GoalError, text
from .workers import now


def reason_code(value):
    if isinstance(value, str):
        code = value.split(":", 1)[0].removeprefix("[ERROR] ")
        return code if re.fullmatch(r"[a-z][a-z0-9_]{0,60}", code) else "details_available_in_workflow"


def records(db, central):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_portfolio'").fetchone():
        return []
    return [json.loads(row[0]) for row in db.execute(
        "SELECT body FROM lead_portfolio WHERE central=? ORDER BY feature", (central,))]


def moved_records(db, central):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_portfolio_moves'").fetchone():
        return []
    return [dict(row) for row in db.execute(
        "SELECT feature, destination_project, destination_uuid, plan FROM lead_portfolio_moves WHERE central=?", (central,))]


def prepare_table(db, schema="main"):
    db.execute(f"""CREATE TABLE IF NOT EXISTS {schema}.lead_portfolio
                  (central TEXT, feature TEXT, body TEXT NOT NULL, PRIMARY KEY(central, feature))""")


def save(path, state):
    with store.transaction(path, True) as db:
        prepare_table(db)
        db.execute("INSERT OR REPLACE INTO lead_portfolio VALUES (?,?,?)",
                   (state["central_id"], state["feature_id"], json.dumps(state)))


def index(central, rows):
    paths, features, errors = {}, {}, {}
    candidates, moves = {}, []
    for row in rows:
        key = row["id"]
        if not row.get("local_path"):
            continue
        try:
            path = discovery.checkout(central, row)
            database = store.database_path(path)
            paths[key] = path
            if not database.is_file() or not database.stat().st_size:
                continue
            with store.transaction(database, False) as db:
                for item in records(db, central):
                    if item.get("storage_project_id", item["owner_project_id"]) != key:
                        raise GoalError("portfolio_owner_mismatch")
                    candidates.setdefault(item["feature_id"], {})[key] = (database, item)
                moves.extend((key, move) for move in moved_records(db, central))
        except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
            errors[key] = str(exc)
            continue
    for source, move in moves:
        feature, target = move["feature"], move["destination_project"]
        found = candidates.setdefault(feature, {})
        found.pop(source, None)
        try:
            database = store.database_path(paths[target])
            with store.transaction(database, False) as db:
                if db.execute("SELECT project_id FROM project").fetchone()[0] != move["destination_uuid"]:
                    raise GoalError("portfolio_destination_changed")
                row = db.execute("SELECT body FROM lead_portfolio WHERE central=? AND feature=?", (central, feature)).fetchone()
            if not row:
                raise GoalError("portfolio_destination_missing")
            item = json.loads(row[0])
            if (item.get("storage_project_id"), item.get("previous_storage_project_id")) != (target, source):
                raise GoalError("portfolio_destination_changed")
            found[target] = (database, item)
        except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
            found.pop(target, None)
            errors[target] = str(exc)
    for feature, found in candidates.items():
        relocated = [(key, item) for key, item in found.items() if item[1].get("storage_project_id")]
        if len(relocated) == 1:
            key, (_, item) = relocated[0]
            # 한 조회가 이전 커밋 전의 원본과 커밋 후의 대상을 읽었을 수 있습니다.
            if key == item["storage_project_id"]:
                found.pop(item.get("previous_storage_project_id"), None)
        if len(found) > 1:
            raise GoalError("ambiguous_feature")
        if found:
            features[feature] = next(iter(found.values()))
    return paths, features, errors


def define(central, req, paths, existing=None):
    members = verification.ordered_members(req["members"], req.get("dependencies", []))
    text(req["contract"])
    if not isinstance(req["criteria"], list) or not req["criteria"]:
        raise GoalError("criteria_missing")
    releases = {}
    for member in members:
        key = member["project_id"]
        if member.get("merge_method", "merge") not in ("merge", "fast-forward"):
            raise GoalError("invalid_merge_method")
        verification.observe(member, paths[key])
        releases[key] = {"status": "pending" if member.get("release_required") else "not_required"}
    session_project = discovery.session_project(paths)
    owner_project = (req.get("owner_project_id") or (existing or {}).get("owner_project_id")
                     or session_project or min(m["project_id"] for m in members))
    owner_goal = req.get("owner_goal_id", (existing or {}).get("owner_goal_id", req["feature_id"]))
    if any((m["project_id"], m["goal_id"]) == (owner_project, owner_goal) for m in members):
        raise GoalError("combination_goal_must_be_independent")
    if owner_project not in paths:
        raise GoalError("owner_project_unavailable")
    inputs = verification.dependency_inputs(req.get("dependency_inputs", []), req.get("dependencies", []), members)
    return dict(owner_project_id=owner_project, owner_goal_id=owner_goal, central_id=central, feature_id=req["feature_id"], actor=req["actor"], contract=req["contract"],
                criteria=req["criteria"], dependencies=req.get("dependencies", []), members=members,
                dependency_inputs=inputs,
                verification={"status": "pending"}, merges={}, merge_status="pending", releases=releases,
                combination_notes=[], created_at=now())


def goal_merge_receipt(member, checkout):
    request = member["change"]
    with store.transaction(store.database_path(checkout), False) as db:
        if store.latest_cursor(db, member["goal_id"]) is None:
            return {}
        goal = store.snapshot(db, member["goal_id"])
    for change in goal.get("changes", []):
        if change.get("status") != "merged" or any(change.get(k) != request[k] for k in changes.PINS):
            continue
        merged = change["merge_sha"]
        if changes.git(checkout, "show", "-s", "--format=%P", merged).decode().split() != [
                request["base_sha"], request["head_sha"]]:
            raise GoalError("unexpected_merge_parents")
        changes.git(checkout, "merge-base", "--is-ancestor", merged, request["target_ref"])
        return dict(status="merged", merge_sha=merged, evidence="goal.snapshot", reason=None)
    return {}


def freshness(state, paths, *, capture=False, local_only=False):
    result = state["verification"]
    if result["status"] != "passed":
        return result
    observed = {}
    for member in state["members"]:
        key = member["project_id"]
        expected = dict(result["observations"][key])
        receipt = state["merges"].get(key, {})
        try:
            path = paths[key]
            base = changes.tip(path, member["change"]["target_ref"])
            if receipt.get("status") == "cleanup_pending":
                live = delivery.handoff(member, path)
                if (not (live.get("cleanup_pending") or live.get("archive_status") == "archived")
                        or any(live.get(field) != receipt[field]
                               for field in ("merge_sha", "verified_by", "verification"))):
                    raise GoalError("archive_cleanup_receipt_changed")
                if not local_only:
                    delivery.confirm_cleanup_receipt(path, member, live)
            elif base != expected["base_sha"]:
                receipt = delivery.handoff(member, path)
                if not receipt.get("merge_sha"):
                    receipt = goal_merge_receipt(member, path) or receipt
                    if receipt.get("evidence") == "goal.snapshot":
                        request = member["change"]
                        compared = changes.git_result(path, "diff-tree", "--quiet", request["head_sha"], receipt["merge_sha"])
                        if compared.returncode:
                            raise GoalError("verification_inputs_changed")
                if (not local_only and not member.get("local_product") and receipt.get("stage") == "integrate"
                        and archive.session_id(receipt.get("session"))):
                    remote = delivery.observe_pr(path, member)
                    if remote.get("state") == "merged":
                        receipt = dict(merge_sha=remote.get("merge_sha"))
            if receipt.get("merge_sha"):
                req = member["change"]
                with store.transaction(store.database_path(path), False) as db:
                    identity = db.execute("SELECT project_id FROM project").fetchone()[0]
                base = changes.tip(path, req["target_ref"])
                if identity != expected["project_id"] or base != receipt["merge_sha"]:
                    raise GoalError("merged_product_changed")
                changes.git(path, "merge-base", "--is-ancestor", req["head_sha"], receipt["merge_sha"])
                changes.git(path, "merge-base", "--is-ancestor", req["base_sha"], receipt["merge_sha"])
                if member.get("merge_method") and not verification.approved_merge(
                        path, member["merge_method"], req["base_sha"], req["head_sha"], receipt["merge_sha"]):
                    raise GoalError("approved_merge_method_changed")
                observed[key] = dict(head_sha=req["head_sha"], base_sha=base, merge_sha=receipt["merge_sha"])
            else:
                live = verification.observe(member, path)
                if live != expected:
                    raise GoalError("verification_inputs_changed")
                observed[key] = dict(head_sha=live["head_sha"], base_sha=live["base_sha"], merge_sha=None)
        except (ValueError, KeyError, sqlite3.Error, OSError, subprocess.TimeoutExpired) as exc:
            return dict(result, status="stale", project_id=key, reason=str(exc))
    return dict(result, archive_observations=observed) if capture else result


def dependency_gate(state, paths, vector, project=None, *, probe=False):
    if not state.get("dependency_inputs"):
        return []
    records = state.setdefault("dependency_integration", {})
    pending = []
    for row in state["dependency_inputs"]:
        producer, consumer = row["producer"], row["consumer"]
        if project is not None and consumer != project:
            continue
        actual = vector[producer].get("merge_sha")
        if not actual:
            continue
        key = producer + "->" + consumer
        saved = records.get(key)
        if saved and saved["merge_sha"] == actual:
            observation = saved.get("observation", {})
            if vector.get(consumer, {}).get("merge_sha") or verification.intact(observation):
                continue
        if probe:
            try:
                member = next(m for m in state["members"] if m["project_id"] == producer)
                receipt = verification.equivalent(row, member, actual, paths, state["verification"])
            except (OSError, ValueError, subprocess.TimeoutExpired):
                receipt = None
            if receipt:
                records[key] = receipt
                continue
        pending.append(dict(producer=producer, consumer=consumer, source_sha=row["source_sha"], merge_sha=actual))
    return pending


def require_dependencies(state, paths, project):
    proof = freshness(state, paths, capture=bool(state.get("dependency_inputs")))
    if proof["status"] != "passed":
        raise GoalError("verification_required")
    if dependency_gate(state, paths, proof.get("archive_observations", {}), project):
        raise GoalError("dependency_reverification_required")


def verify_integrated(state, paths, req):
    proof = freshness(state, paths, capture=True)
    if proof["status"] != "passed":
        raise GoalError("verification_required")
    vector = proof.get("archive_observations", {})
    key = req["project_id"]
    integrated = {name: row["merge_sha"] for name, row in vector.items() if row["merge_sha"]}
    rows = [dict(row, source_sha=integrated.get(row["producer"], row["source_sha"]))
            for row in state["dependency_inputs"]]
    if key in integrated or not any(row["consumer"] == key and row["producer"] in integrated for row in rows):
        raise GoalError("dependency_reverification_not_pending")
    result = verification.verify(state["members"], paths, proof["command"], req["actor"], rows, integrated, key)
    state.setdefault("dependency_rechecks", {})[key] = result
    if result["status"] != "passed":
        return "dependency_reverification_failed"
    confirmed = freshness(state, paths, capture=True)
    if confirmed.get("archive_observations") != vector:
        return "dependency_reverification_inputs_changed"
    records = state.setdefault("dependency_integration", {})
    for row in result["dependency_observations"]:
        producer = row["producer"]
        if row["consumer"] != key or producer not in integrated:
            continue
        records[producer + "->" + key] = dict(status="reverified", source_sha=vector[producer]["head_sha"],
                                               merge_sha=integrated[producer], observation=row,
                                               checked_at=result["finished_at"], verify_command=result["command"])
    return None


def next_archive_member(state):
    # 독립 검증까지 확인된 제품의 로컬 정리는 상위 완료 조건으로 남긴다.
    return next((member for member in state["members"]
                 if state["merges"].get(member["project_id"], {}).get("status") not in ("merged", "cleanup_pending")),
                None)


def resume_assigned_stage(state, paths, database, req):
    key = req["project_id"]
    saved = state["merges"].get(key, {})
    member = next_archive_member(state)
    if saved.get("status") == "cleanup_pending" and req["stage"] == "publish":
        member = next(m for m in state["members"] if m["project_id"] == key)
    if not member or member["project_id"] != key:
        raise GoalError("dependency_order_changed")
    if archive.session_id(req["actor"]) or not delivery.local_adapter_session(paths[key], req["actor"]):
        raise GoalError("assigned_archive_session_required")
    if saved.get("session") != req["actor"] or saved.get("stage") != req["stage"]:
        raise GoalError("archive_assignment_changed")
    if lease_active(state):
        raise GoalError("archive_stage_running")

    def validate():
        require_dependencies(state, paths, key)
        live = delivery.handoff(member, paths[key], publish=req["stage"] == "publish")
        if live.get("status") != "waiting_session" or live["session"] != req["actor"] or live["stage"] != req["stage"]:
            raise GoalError("archive_assignment_changed")
    validate()
    try:
        verifier = req.get("verify_command") or saved.get("verify_command")
        result = delivery.archive_stage(paths[key], member, saved, verifier, validate)
    except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
        if saved["status"] != "cleanup_pending":
            saved["status"] = "blocked"
        saved.update(last_error=str(exc), reason=str(exc))
        save(database, state)
        raise
    saved.update(result, reason="archive_stage_completed")
    save(database, state)
    return result


def portfolio_lock(central, feature):
    lock_home = Path(os.environ.get("JAL_HARNESS_HOME") or Path.home() / ".jal-harness")
    lock_home.mkdir(exist_ok=True, parents=True)
    return host.attempt_lock(lock_home / "portfolio", json.dumps([central, feature]), wait=True)


def native_archive_state(intent):
    central, feature, key, stage = intent["turn_key"][1]
    base, member = Path(intent["base"]), intent["member"]
    root = Path(intent["shell_checkout"]["root"])
    paths = {name: Path(path) for name, path in intent["project_paths"].items()}
    database = Path(intent["owner_database"])
    if database.resolve() != database:
        raise GoalError("storage_path_redirected")
    with store.transaction(database, False) as db:
        row = db.execute("SELECT body FROM lead_portfolio WHERE central=? AND feature=?", (central, feature)).fetchone()
    state = json.loads(row[0]) if row else {}
    owner = paths.get(state.get("storage_project_id", state.get("owner_project_id")))
    if (not lease_active(state) or state["archive_lease"]["token"] != intent["claim"]
            or state.get("native_archive_pending") != str(native_host.native_directory(root, intent["turn_key"]))
            or paths.get(key) != base or key != member["project_id"] or stage != intent["live"]["stage"]
            or member not in state["members"] or "merge" not in member["permissions"]
            or member["change"]["actor"] != member["lead"] or state["verification"]["status"] != "passed"
            or owner is None or (owner == base and store.database_path(root) != database)):
        raise GoalError("archive_stage_claim_changed")
    return state


def native_archive_context(intent, *, apply=False):
    native_archive_state(intent)
    central = intent["turn_key"][1][0]
    base, member, expected = Path(intent["base"]), intent["member"], intent["live"]
    root = Path(intent["shell_checkout"]["root"])
    live = delivery.handoff(member, base, publish=True, observation_root=root)
    if any(live.get(k) != expected.get(k) for k in ("stage", "session", "head_sha", "base_sha", "merge_sha", "pr_id")):
        raise GoalError("archive_assignment_changed")
    row = discovery.local_lead(root, central, member)
    if ((row.get("session_id"), row["host"], Path(row["checkout"])) !=
            (intent["lead_session"], intent["family"], base)):
        raise GoalError("project_archive_lead_unconfirmed")
    if row["permission_profile"] != intent.get("permission_profile"):
        raise GoalError("archive_permission_profile_changed")
    if apply and row["permission_profile"] is not None:
        from .native_permissions import check_scope

        check_scope(row["permission_profile"], checkout=base, worktree=row["worktree"],
                    task=member["goal_id"], host=row["host"])
    root = archive.role_root(base, intent["operation"], row["worktree"])
    if intent["shell_checkout"]["root"] != str(root):
        raise archive.ArchiveSessionRequired("working_root")
    if intent["operation"] == "task-assign":
        if intent["session"] != intent["lead_session"] or live.get("session"):
            raise GoalError("assigned_archive_session_required")
        live["pr_observation"] = delivery.observe_assignment_pr(root, member, live)
    elif (intent["operation"] != "archive" or live.get("session") != intent["session"]
            or intent["worker"] != intent["session"] or intent["worker"] == intent["lead_session"]
            or archive.verify_command(base, member, live) != intent["verifier"]):
        raise GoalError("assigned_archive_session_required")
    return member, live


def archive_basis(state, intent):
    lease = state["archive_lease"]
    order = [member["project_id"] for member in state["members"]]
    progress = {key: {field: state["merges"].get(key, {}).get(field)
                      for field in ("status", "stage", "session", "merge_sha")} for key in order}
    project, stage = intent["turn_key"][1][2:]
    member = next_archive_member(state)
    if (not member or member["project_id"] != project
            or progress[project]["stage"] != stage or lease["token"] != intent["claim"]):
        raise GoalError("archive_stage_claim_changed")
    # 등록 순서와 원 검증 벡터를 현재 단계·세션·lease에 함께 묶는다.
    return archive.json_digest(dict(intent=intent, lease={key: lease[key] for key in ("token", "pid", "start")},
                                    members=state["members"], dependencies=state["dependencies"], progress=progress,
                                    verification=state["verification"]["observations"],
                                    dependency_inputs=state.get("dependency_inputs", []),
                                    dependency_integration=state.get("dependency_integration", {})))


def archive_observation_error(intent, reason, project=None):
    _, _, key, stage = intent["turn_key"][1]
    return archive.ArchiveBlocked("archive_cross_observation_unconfirmed",
                                  dict(mode="blocked_cross_project_observation", stage=stage, project_id=project or key,
                                       reason=reason))


def confirm_archive_refs(state, paths, intent, preview, vector):
    project = intent["member"]["project_id"]
    for member in state["members"]:
        key = member["project_id"]
        row, path = vector[key], paths[key]
        target, source = member["change"]["target_ref"], member["head_ref"]
        expected_remote = row["base_sha"]
        if key == project:
            if intent["operation"] == "archive":
                expected_remote = preview["plan"]["details"]["product_pr"]["observed_target"]
            elif preview["pr"]["state"] == "merged":
                expected_remote = preview["pr"]["merge_sha"]
        try:
            lines = changes.git(path, "ls-remote", "--refs", "origin", target, source).decode().splitlines()
            remote = {ref: sha for sha, ref in (line.split("\t") for line in lines)}
            remote_head = remote.get(source)
            if (remote.get(target) != expected_remote or remote_head not in (None, row["head_sha"])
                    or (not row["merge_sha"] and remote_head is None)
                    or (state["merges"].get(key, {}).get("status") == "cleanup_pending" and remote_head is not None)
                    or changes.tip(path, target) != row["base_sha"]
                    or (not row["merge_sha"] and changes.tip(path, source) != row["head_sha"])):
                raise GoalError("verification_inputs_changed")
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            raise archive_observation_error(intent, str(exc), key) from exc
        row.update(remote_base_sha=remote[target], remote_head_sha=remote_head)


def observe_native_apply(state, paths, database, directory, intent, request):
    lease = state["archive_lease"]
    if (lease.get("pid") != os.getpid() or not lease_active(state) or lease.get("observation")
            or state.get("native_archive_pending") != str(directory) or Path(intent["owner_database"]) != database
            or any(paths.get(key) != Path(path) for key, path in intent["project_paths"].items())
            or database != store.database_path(paths[state["owner_project_id"]])):
        raise GoalError("archive_stage_claim_changed")
    gate = dict(request_sha256=archive.json_digest(request))
    started = monotonic()
    try:
        caller = request["caller"]
        if (not caller["start"] or archive.process_identity(caller["pid"]) != caller["start"]
                or request["basis"] != archive_basis(state, intent)):
            raise GoalError("archive_stage_claim_changed")
        archive.require_preview_receipt(directory, intent, request["preview"])
        proof = freshness(state, paths, capture=True)
        if proof["status"] != "passed":
            raise archive_observation_error(intent, proof.get("reason") or "verification_required", proof.get("project_id"))
        preview = request["preview"]
        details = preview["plan"]["details"]
        target, source = ((preview["pr"]["local_target_sha"], preview["pr"]["head_sha"])
                          if intent["operation"] == "task-assign" else (details["base_head"], details["source"]))
        project = intent["member"]["project_id"]
        if dependency_gate(state, paths, proof["archive_observations"], project):
            raise GoalError("dependency_reverification_required")
        active = proof["archive_observations"][project]
        if (target, source) != (active["base_sha"], active["head_sha"]):
            raise GoalError("archive_preview_changed")
        live = delivery.handoff(intent["member"], Path(intent["base"]), publish=True)
        if any(live.get(key) != intent["live"].get(key)
               for key in ("stage", "session", "head_sha", "base_sha", "merge_sha", "pr_id")):
            raise GoalError("archive_assignment_changed")
        confirm_archive_refs(state, paths, intent, preview, proof["archive_observations"])
        if archive.process_identity(caller["pid"]) != caller["start"]:
            raise GoalError("archive_stage_claim_changed")
        observed = monotonic()
        if observed - started > archive.CROSS_OBSERVATION_MAX_SPAN:
            raise GoalError("archive_cross_observation_expired")
        gate.update(vector=proof["archive_observations"], started=started, observed=observed)
    except archive.ArchiveBlocked as exc:
        gate["blocked"] = exc.recovery
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        gate["blocked"] = archive_observation_error(intent, str(exc)).recovery
    lease["observation"] = gate
    save(database, state)


def await_native_observation(intent, request):
    deadline = monotonic() + archive.CROSS_OBSERVATION_WAIT
    while monotonic() < deadline:
        state = native_archive_state(intent)
        gate = state["archive_lease"].get("observation")
        if gate:
            return confirm_native_observation(intent, request, state, gate)
        sleep(0.25)
    raise archive_observation_error(intent, "archive_cross_observation_timeout")


def confirm_native_observation(intent, request, state=None, gate=None):
    if state is None:
        state = native_archive_state(intent)
        gate = state["archive_lease"].get("observation")
    if (not gate or gate["request_sha256"] != archive.json_digest(request)
            or request["basis"] != archive_basis(state, intent)):
        raise archive_observation_error(intent, "archive_stage_claim_changed")
    if "blocked" in gate:
        raise archive.ArchiveBlocked("archive_cross_observation_unconfirmed", gate["blocked"])
    checked = monotonic()
    if (not gate["started"] <= gate["observed"] <= checked
            or checked - gate["started"] > archive.CROSS_OBSERVATION_MAX_SPAN
            or checked - gate["observed"] > archive.CROSS_OBSERVATION_MAX_AGE):
        raise archive_observation_error(intent, "archive_cross_observation_expired")
    approved = state["verification"]["observations"]
    vector = gate["vector"]
    if (vector.keys() != approved.keys() or any(
            row["head_sha"] != approved[key]["head_sha"]
            or row["base_sha"] != (row["merge_sha"] or approved[key]["base_sha"]) for key, row in vector.items())):
        raise archive_observation_error(intent, "verification_inputs_changed")
    return dict(vector=vector, basis=request["basis"], request_sha256=gate["request_sha256"])


def lease_active(state):
    claim = state.get("archive_lease") or {}
    return claim.get("start") and archive.process_identity(claim["pid"]) == claim["start"]


def merge_progress(state, database, key, result):
    state["merges"][key] = result
    done = sum(row["status"] == "merged" or row.get("merge_sha") is not None for row in state["merges"].values())
    finished = all(state["merges"].get(m["project_id"], {}).get("status") == "merged" for m in state["members"])
    state["merge_status"] = "merged" if finished else ("partial" if done else "blocked")
    save(database, state)


def record_archive_action(state, key, operation, result):
    ledger = "archive_assignments" if operation == "task-assign" else "archive_stages"
    state.setdefault(ledger, {}).setdefault(key, {})[result["stage"]] = result


def recover_archive_action(state, paths):
    pending = state.get("native_archive_pending")
    if not pending:
        return
    directory = Path(pending)
    intent = archive.read(directory / "action.json")
    member, expected = intent["member"], intent["live"]
    key = member["project_id"]
    if (member not in state["members"] or paths.get(key) != Path(intent["base"])
            or directory != native_host.native_directory(paths[key], intent["turn_key"])):
        raise GoalError("archive_stage_claim_changed")
    if (directory / "process.json").exists() and not (directory / "exit.json").exists():
        runtime = archive.read(directory / "process.json")
        if runtime["start"] and archive.process_identity(runtime["pid"]) == runtime["start"]:
            raise GoalError("native_archive_turn_running")
    if (directory / "applied.json").exists():
        result = archive.action_receipt(directory)
        record_archive_action(state, key, intent["operation"], result)
    elif (directory / "applying.json").exists():
        applying = archive.read(directory / "applying.json")
        for process in (applying.get("caller", {}), applying.get("workflow", {})):
            if process.get("start") and archive.process_identity(process["pid"]) == process["start"]:
                raise GoalError("native_archive_turn_running")
        live = delivery.handoff(member, paths[key], publish=True)
        if (live.get("stage"), live.get("session")) != (expected["stage"], expected.get("session")):
            raise GoalError("native_archive_action_receipt_missing")
        if expected["stage"] == "publish" and (directory / "failed.json").exists() and key in state["merges"]:
            state["merges"][key].setdefault("receipt_dir", str(directory))
    state.pop("native_archive_pending")


def defer_cleanup(state, database, key, live):
    cleanup = live["cleanup_pending"]
    session = cleanup["session"]
    previous = state["merges"].get(key, {})
    resume = dict(feature_id=state["feature_id"], project_id=key, actor=session, stage="publish",
                  verify_command=cleanup["verify_command"])
    result = dict(previous, **live)
    result.update(status="cleanup_pending", stage="publish", session=session, resume_request=resume)
    if result != previous:
        merge_progress(state, database, key, result)


def merge(central, feature, actor, rows, lock):
    def load():
        paths, features, _ = index(central, rows)
        database, state = features[feature]
        if actor != state["actor"]:
            raise GoalError("feature_owner_required")
        return paths, database, state

    stages = set()
    while True:
        with lock():
            paths, database, state = load()
            if lease_active(state):
                raise GoalError("archive_stage_running")
            state.pop("archive_lease", None)
            recover_archive_action(state, paths)
            proof = freshness(state, paths, capture=bool(state.get("dependency_inputs")))
            if proof["status"] != "passed":
                raise GoalError("verification_required")
            for member in state["members"]:
                key = member["project_id"]
                previous = state["merges"].get(key, {})
                try:
                    result = delivery.handoff(member, paths[key])
                    if result.get("detail") in ("delivery_not_found", "goal_not_found"):
                        result = goal_merge_receipt(member, paths[key]) or result
                    if result.get("cleanup_pending"):
                        if previous.get("status") != "cleanup_pending":
                            delivery.confirm_cleanup_receipt(paths[key], member, result)
                        defer_cleanup(state, database, key, result)
                        continue
                    if previous.get("status") == "cleanup_pending":
                        if result.get("archive_status") != "archived":
                            raise GoalError("archive_cleanup_receipt_changed")
                    elif result["status"] == "merged" and (archive.session_id(result.get("verified_by"))
                                                          or result.get("archive_status") == "cleanup_pending"):
                        result = delivery.handoff(member, paths[key], publish=True)
                except (ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
                    if previous.get("stage") == "publish":
                        return dict(state, error=str(exc))
                    result = dict(status="blocked", reason=str(exc))
                if result["status"] != "merged":
                    break
                if result != previous:
                    merge_progress(state, database, key, result)
            else:
                save(database, state)
                pending_dependencies = dependency_gate(state, paths, proof.get("archive_observations", {}))
                if pending_dependencies:
                    return dict(state, error="dependency_reverification_required",
                                pending_dependency_verification=pending_dependencies)
                cleanup = next((row for row in state["merges"].values() if row["status"] == "cleanup_pending"), None)
                return dict(state, error=cleanup["reason"]) if cleanup else state

            pending_dependencies = dependency_gate(state, paths, proof.get("archive_observations", {}), key, probe=True)
            if pending_dependencies:
                result.update(status="blocked", reason="dependency_reverification_required",
                              dependency_inputs=pending_dependencies)
                merge_progress(state, database, key, result)
                return dict(state, error=result["reason"])
            stage, session = result.get("stage"), result.get("session")
            if session and result["status"] == "waiting_session":
                result["resume_request"] = dict(feature_id=feature, project_id=key, actor=session, stage=stage)
                if result.get("verify_command"):
                    result["resume_request"]["verify_command"] = result["verify_command"]
            automatic = bool(result.get("goal_id") and (archive.session_id(session) or not session))
            if not automatic:
                if result["status"] == "waiting_session":
                    previous = state["merges"].get(key, {})
                    if all(previous.get(k) == v for k, v in result.items()) and previous.get("notification"):
                        result["notification"] = previous["notification"]
                    else:
                        result["notification"] = delivery.notify(result)
                merge_progress(state, database, key, result)
                return dict(state, error=result.get("reason", "merge_unconfirmed"))

            if (key, stage) in stages:
                result.update(status="blocked", reason="archive_stage_result_unconfirmed")
                merge_progress(state, database, key, result)
                return dict(state, error=result["reason"])
            token = uuid4().hex
            state["archive_lease"] = dict(token=token, pid=os.getpid(), start=archive.process_identity(os.getpid()))
            merge_progress(state, database, key, result)

        # 아카이빙 호스트와 하위 CLI의 작업 동안 상위 DB 잠금을 해제한다.
        def validate(expected):
            with lock():
                current_paths, _, current = load()
                if current.get("archive_lease", {}).get("token") != token or current_paths.get(key) != paths[key]:
                    raise GoalError("archive_stage_claim_changed")
                require_dependencies(current, current_paths, key)
                live = delivery.handoff(member, paths[key], publish=True)
                if any(live.get(k) != expected.get(k) for k in ("stage", "session", "head_sha", "base_sha", "merge_sha", "pr_id")):
                    raise GoalError("archive_assignment_changed")

        def pending(directory, assignment=None):
            with lock():
                _, database, current = load()
                if current.get("archive_lease", {}).get("token") != token:
                    raise GoalError("archive_stage_claim_changed")
                current["archive_lease"].pop("observation", None)
                if directory is not None:
                    if current.get("native_archive_pending"):
                        raise GoalError("archive_stage_claim_changed")
                    current["native_archive_pending"] = str(directory)
                else:
                    current.pop("native_archive_pending")
                    record_archive_action(current, key, "task-assign", assignment)
                save(database, current)

        def observe_apply(directory, intent, request):
            try:
                with lock():
                    current_paths, current_database, current = load()
                    observe_native_apply(current, current_paths, current_database, directory, intent, request)
            except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
                raise archive_observation_error(intent, str(exc)) from exc

        try:
            stages.add((key, stage))
            child_key = json.dumps(["portfolio-archive-stage", member["goal_id"], stage])
            with host.attempt_lock(store.database_path(paths[key]), child_key, wait=True):
                validate(result)
                projects = {state.get("storage_project_id", state["owner_project_id"]),
                            state["owner_project_id"], *(m["project_id"] for m in state["members"])}
                role_state = dict(owner_database=str(database), project_paths={name: str(paths[name]) for name in projects})
                completed = archive.execute(paths[key], central, member, result, [central, feature, key, stage], validate,
                                            token, pending, observe_apply, role_state)
            result.update(completed, reason="archive_stage_completed")
        except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            result.update(status="blocked", reason=str(exc), retry="rerun_same_upper_archive")
            if isinstance(exc, archive.ArchiveBlocked):
                result["recovery"] = exc.recovery
        with lock():
            _, database, state = load()
            if state.get("archive_lease", {}).get("token") != token:
                raise GoalError("archive_stage_claim_changed")
            state.pop("archive_lease")
            if result["status"] == "stage_completed":
                state.pop("native_archive_pending")
                record_archive_action(state, key, "archive", completed)
            merge_progress(state, database, key, result)
            if result["status"] == "blocked":
                if stage != "publish":
                    return dict(state, error=result["reason"])
                try:
                    live = delivery.handoff(member, paths[key])
                    if live.get("cleanup_pending"):
                        delivery.confirm_cleanup_receipt(paths[key], member, live)
                        continue
                except (ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired):
                    pass
                return dict(state, error=result["reason"])


def product_progress(state, paths):
    from . import portfolio_approval

    products = {}
    for member in state["members"]:
        key = member["project_id"]
        try:
            live = delivery.handoff(member, paths[key])
            if not live.get("merge_sha"):
                receipt = goal_merge_receipt(member, paths[key])
                if receipt:
                    live = dict(receipt, stage="verify", session=member["lead"])
            merged = live.get("merge_sha")
            verified = bool(live.get("verification"))
            archive = live.get("archive_status")
            next_stage = live.get("stage")
            if verified:
                next_stage = {"archived": "complete", "cleanup_pending": "cleanup",
                              "submission_pending": "submit_knowledge"}.get(archive, "publish")
            approval_request_id = None
            stage = portfolio_approval.archive_role(next_stage)
            if state.get("coordinated") and stage in ("integrate", "verify", "publish"):
                approval = portfolio_approval.approval_for(state, key)
                entry = portfolio_approval.approval_entry(approval, member, paths[key], stage)
                approved = portfolio_approval.confirmed_approval(state, approval, discovery.workflow_api().digest)
                if not entry or not approved:
                    next_stage = "final_approval"
                    reason = approval.get("status", "final_user_confirmation_required")
                    if reason == "approved":
                        reason = "approval_scope_changed" if not entry else "approval_receipt_invalid"
                    elif entry:
                        approval_request_id = approval.get("request_id")
                    live = dict(live, reason=reason, session=state["actor"])
            products[key] = dict(merge_sha=merged, verified=verified, archive_status=archive,
                                 verified_by=live.get("verified_by"), verification=live.get("verification"),
                                 next_stage=next_stage, reason=live.get("reason"), session=live.get("session"),
                                 evidence=live.get("evidence"))
            if next_stage == "final_approval":
                products[key]["approval_request_id"] = approval_request_id
        except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            products[key] = dict(merge_sha=None, verified=False, next_stage=None, reason=str(exc))
    return products


def observed_merge_status(state, products):
    merged = sum(bool(product["merge_sha"]) for product in products.values())
    if merged:
        return "merged" if merged == len(products) else "partial"
    return "unconfirmed" if state["merge_status"] in ("merged", "partial") else state["merge_status"]


def publish(state, paths, req):
    key = req["project_id"]
    release = state["releases"][key]
    merged = state["merges"].get(key, {})
    member = next(m for m in state["members"] if m["project_id"] == key)
    live = delivery.handoff(member, paths[key])
    if not live.get("verification") or live["merge_sha"] != merged.get("merge_sha"):
        raise GoalError("verified_product_required")
    ref = req["evidence_ref"]
    if (merged.get("status") != "merged" or merged.get("merge_sha") != req["sha"] or not req["sha"] or not ref.startswith("refs/tags/")
            or member.get("version") != req["version"] or release["status"] == "not_required"):
        raise GoalError("release_evidence_mismatch")
    path = paths[key]
    changes.git(path, "check-ref-format", ref)
    sha = changes.git(path, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
    if sha != req["sha"]:
        raise GoalError("release_evidence_mismatch")
    record = dict(status="published", version=req["version"], sha=sha, evidence_ref=ref)
    if release["status"] == "published" and release != record:
        raise GoalError("release_receipt_conflict")
    state["releases"][key] = record


def submit(state, paths, req, database):
    actor = req["actor"]
    notes = state["combination_notes"]
    if not notes:
        if state.get("coordinated") and not all(row["verified"] and row["merge_sha"]
                                                for row in product_progress(state, paths).values()):
            raise GoalError("verified_products_required_for_submission")
        proof = freshness(state, paths, capture=bool(state.get("dependency_inputs")))
        if proof["status"] != "passed" or proof["actor"] != actor:
            raise GoalError("verified_author_required")
        if state.get("dependency_inputs"):
            vector = proof["archive_observations"]
            if (not all(row["merge_sha"] for row in vector.values())
                    or dependency_gate(state, paths, vector)):
                raise GoalError("verified_products_required_for_submission")
        text(req["note"])
        note = dict(note_id=str(uuid4()), version=1, actor=actor, note=req["note"], created_at=now(),
                    verification=proof, submission_status="pending", conditions=state["contract"],
                    limitations="기록된 조합과 검사 시점에 한정", validation="fact")
        notes.append(note)
        save(database, state)
    note = notes[0]
    if note["actor"] != actor or req.get("note", note["note"]) != note["note"]:
        raise GoalError("combination_note_finalized")
    if note["submission_status"] == "submitted":
        return
    goal = state["owner_goal_id"]
    checkout = paths[state["owner_project_id"]]
    try:
        owner = delivery.status(checkout, goal)
        if owner.get("error") or owner.get("lead") != actor:
            note.update(submission_status="pending", reason="combination_delivery_owner_required")
            return
        completion = owner.get("completion_note") or {}
        if (completion.get("note_id") or owner.get("note_id")) and not note.get("delivery_note_id") and not note.get("delivery_started"):
            note.update(submission_status="pending", reason="existing_completion_note")
            return
        args = dict(goal_id=goal, actor=actor)
        if note.get("delivery_note_id"):
            result = delivery.delivery(checkout, "resume", args)
        else:
            observations = note["verification"]["observations"]
            for key, observation in observations.items():
                changes.git(paths[key], "cat-file", "-e", observation["head_sha"] + "^{commit}")
            evidence = ", ".join(f"{key} ({r['repository']}) {r['head_sha']}" for key, r in observations.items())
            # 명령 원문과 출력은 소유 프로젝트의 조합 기록에 보존합니다.
            evidence += f" · 검사 기록 {note['note_id']} · 종료 코드 {note['verification']['exit_code']}"
            args["knowledge"] = dict(observation=note["note"], conditions=state["contract"] + " · " + evidence,
                                     limitations="기록된 조합과 검사 시점에 한정", validation="fact",
                                     evidence_ref=owner["head_sha"])
            note["delivery_started"] = True
            save(database, state)
            result = delivery.delivery(checkout, "complete", args)
        note.update(submission_status=result.get("status") or "pending", reason=result.get("error"),
                    delivery_note_id=result.get("note_id") or note.get("delivery_note_id"),
                    delivery_version=result.get("version"), url=result.get("url"),
                    submission_commit=result.get("submission_commit"))
        if note["submission_status"] == "submitted" and result.get("submitted_at"):
            note["submitted_at"] = result["submitted_at"]
    except (ValueError, KeyError, sqlite3.Error, OSError, subprocess.TimeoutExpired) as exc:
        note.update(reason=str(exc), submission_status="pending")


COORDINATION_ACTIONS = ("plan", "approve", "coordination-status", "inspect", "finding", "acknowledge",
                        "ready", "handoff", "relation-candidate")


def coordination_record(central, feature, paths):
    saved = []
    for path in paths.values():
        database = store.database_path(path)
        if database.is_file():
            with store.transaction(database, False) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_coordination'").fetchone():
                    row = db.execute("SELECT body FROM lead_coordination WHERE central=? AND feature=?",
                                     (central, feature)).fetchone()
                    if row:
                        saved.append((database, json.loads(row[0])))
    if len(saved) > 1:
        raise GoalError("ambiguous_feature")
    return saved[0] if saved else (None, None)


def save_coordination(database, central, feature, state):
    with store.transaction(database, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS lead_coordination
                      (central TEXT, feature TEXT, body TEXT NOT NULL, PRIMARY KEY(central, feature))""")
        db.execute("INSERT OR REPLACE INTO lead_coordination VALUES (?,?,?)", (central, feature, json.dumps(state)))


def coordinate(central, action, req):
    feature, actor = req["feature_id"], req["actor"]
    with portfolio_lock(central, feature):
        data = discovery.catalog(central, local_only=action == "coordination-status")
        paths, features, _ = index(central, data["projects"])
        database, state = coordination_record(central, feature, paths)
        if action in ("plan", "approve"):
            owner = state["plan"]["owner_project_id"] if state else discovery.session_project(paths)
            if owner is None:
                raise GoalError("owner_project_unavailable")
            plan = discovery.plan(data, req, owner)
            plan.update(feature_id=feature, actor=actor, feature_branch="feature/" + feature,
                        assignments=req.get("assignments", {}))
            changes.git(paths[owner], "check-ref-format", "refs/heads/" + plan["feature_branch"])
            order = verification.ordered_members([{"project_id": row["id"]} for row in plan["change"]],
                                                 plan["dependencies"])
            plan["order"] = [row["project_id"] for row in order]
            for key, assignment in plan["assignments"].items():
                if key not in plan["order"] or assignment.get("host") not in ("codex", "claude"):
                    raise GoalError("invalid_coordination_assignment")
                if not isinstance(assignment.get("scope"), list) or not assignment["scope"]:
                    raise GoalError("invalid_coordination_scope")
                for scope in assignment["scope"]:
                    workers.path_parts(scope)
                text(assignment["lead"])
                text(assignment["criteria"])
                if type(assignment.get("publish_product", False)) is not bool:
                    raise GoalError("invalid_coordination_publication")
            plan_sha = archive.json_digest(plan)
            if action == "plan":
                return dict(plan, plan_sha256=plan_sha)
            if req.get("expect_plan") != plan_sha:
                raise GoalError("coordination_plan_changed")
            if set(plan["assignments"]) != set(plan["order"]):
                raise GoalError("coordination_assignments_required")
            if state:
                if state["plan_sha256"] == plan_sha:
                    return state
                prior = state["plan"]
                if actor != prior["actor"] or feature in features:
                    raise GoalError("coordination_approval_conflict")
                for key, assignment in prior["assignments"].items():
                    old_edges = {a for a, b in prior["dependencies"] if b == key}
                    new_edges = {a for a, b in plan["dependencies"] if b == key}
                    if assignment == plan["assignments"].get(key) and old_edges == new_edges:
                        continue
                    if key in state["ready"] or (key in paths and not delivery.status(paths[key], feature).get("error")):
                        raise GoalError("active_coordination_assignment_changed")
                state.setdefault("previous_approvals", []).append({
                    "plan_sha256": state["plan_sha256"], "approved_at": state["approved_at"]})
                state.update(plan=plan, plan_sha256=plan_sha, approved_at=now())
            else:
                database = store.database_path(paths[owner], create=True)
                state = dict(plan=plan, plan_sha256=plan_sha, approved_at=now(), ready={}, findings={}, research={})
        elif state is None:
            raise GoalError("coordination_not_found")
        else:
            plan = state["plan"]
            if action == "coordination-status":
                return state
            project = req["project_id"]
            assignment = plan["assignments"].get(project, {})
            coordinator = plan["actor"]
            if action in ("inspect", "handoff", "relation-candidate") and actor != coordinator:
                raise GoalError("coordination_owner_required")
            if action == "inspect":
                row = next((r for r in plan["research"] if r["id"] == project), None)
                if row is None or not isinstance(req["files"], list) or not req["files"]:
                    raise GoalError("research_scope_required")
                previous = state["research"].get(project, {})
                if previous.get("cleanup") == "pending" and Path(previous["path"]).parent.exists():
                    return dict(previous, error="research_cleanup_pending")

                def own_clone(root):
                    state["research"][project] = dict(path=str(root), project_id=project, coordinator=actor,
                                                      borrowed=False, cleanup="pending")
                    save_coordination(database, central, feature, state)

                result = discovery.inspect(plan, row, req["files"], actor, own_clone)
                state["research"][project] = {**result, "documents": {
                    name: item["sha256"] for name, item in result["documents"].items()}}
            elif action == "relation-candidate":
                candidate = next((row for row in plan["candidates"] if row["consumer"] == project
                                  and row["producer"] == req.get("producer") and "path" in row["evidence"]), None)
                if candidate is None:
                    raise GoalError("relationship_evidence_required")
                evidence = candidate["evidence"]
                location = evidence["path"] + (f":{evidence['line']}" if "line" in evidence else "")
                return dict(candidate, central_sha=plan["central_sha"],
                            relationship_entry={k: candidate[k] for k in ("producer", "consumer", "kind")},
                            note=f"{project} {evidence['sha']}의 {location}에 {candidate['producer']} 의존 관계 근거가 있습니다.",
                            publication="existing_knowledge_approval_required")
            elif action == "handoff":
                if not assignment:
                    raise GoalError("coordination_assignment_missing")
                predecessors = {a for a, b in plan["dependencies"] if b == project}
                notes = {key: row for key, row in state["findings"].items() if row["recipient"] == project}
                waiting = sorted((predecessors - state["ready"].keys()) |
                                 {a for a, b in plan["blocked_relationships"] if b == project})
                pending = [key for key, row in notes.items() if not row.get("acknowledged_at")]
                if waiting:
                    return dict(project_id=project, waiting_for=waiting, findings=notes, pending_findings=pending,
                                error="coordination_prerequisites_pending")
                for producer in predecessors:
                    observed_ready(paths[producer], plan, producer, state["ready"][producer]["source_sha"])
                argv = [sys.executable, "-B", str(discovery.WORKFLOW), "lead", "--central", central,
                        "--project", project, "--task", feature, "--host", assignment["host"],
                        "--lead-id", assignment["lead"], "--workflow", "single-repo",
                        "--request-file", req["request_file"]]
                for scope in assignment["scope"]:
                    argv.extend(["--scope", scope])
                if assignment.get("publish_product"):
                    argv.append("--publish-product")
                return dict(project_id=project, lead=assignment["lead"], argv=argv, findings=notes,
                            pending_findings=pending, criteria=assignment["criteria"],
                            inputs={key: state["ready"][key] for key in sorted(predecessors)})
            elif action in ("finding", "acknowledge", "ready"):
                if actor != assignment.get("lead"):
                    raise GoalError("coordination_lead_required")
                if action == "finding":
                    recipient = req["recipient"]
                    if recipient == project or recipient not in plan["assignments"]:
                        raise GoalError("coordination_recipient_invalid")
                    text(req["evidence_ref"])
                    text(req["body"])
                    finding = dict(sender=project, recipient=recipient, lead=actor,
                                   evidence_ref=req["evidence_ref"], body=req["body"])
                    key = archive.json_digest(finding)
                    result = state["findings"].setdefault(key, dict(finding, id=key, recorded_at=now()))
                elif action == "acknowledge":
                    result = state["findings"][req["finding_id"]]
                    if result["recipient"] != project:
                        raise GoalError("coordination_recipient_required")
                    result.setdefault("acknowledged_at", now())
                    result["acknowledged_by"] = actor
                else:
                    if any(row["recipient"] == project and not row.get("acknowledged_at")
                           for row in state["findings"].values()):
                        raise GoalError("coordination_findings_unacknowledged")
                    result = observed_ready(paths[project], plan, project, req["source_sha"])
                    state["ready"][project] = result
        save_coordination(database, central, feature, state)
        return state if action == "approve" else result


def observed_ready(path, plan, project, source):
    row = delivery.status(path, plan["feature_id"])
    assignment = plan["assignments"][project]
    if (row.get("error") or row["lead"] != assignment["lead"]
            or sorted(row["scope"]) != sorted(assignment["scope"])
            or row["publish_product"] != assignment.get("publish_product", False)
            or row["feature_branch"] != plan["feature_branch"] or row.get("head_sha") != source):
        raise GoalError("coordination_ready_source_unconfirmed")
    work = Path(row["worktree"])
    if (store.common_directory(work) != store.common_directory(path)
            or changes.git(work, "rev-parse", "HEAD").decode().strip() != source
            or changes.tip(work, "refs/heads/" + row["feature_branch"]) != source
            or changes.git(work, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")):
        raise GoalError("coordination_ready_source_changed")
    task = next((t for t in delivery.task_rows(path) if t["task_id"] == plan["feature_id"]), {})
    accepted = task.get("archive", {})
    evidence = accepted.get("accept_verification", {})
    if (accepted.get("state") != "accepted" or accepted.get("source") != source
            or not accepted.get("uat") or evidence.get("exit_code") != 0):
        raise GoalError("coordination_acceptance_required")
    return dict(source_sha=source, project_id=project, worktree=str(work), branch=row["feature_branch"],
                base_sha=row["base_sha"], lead=row["lead"], acceptance=evidence)


def execute(value, action, req):
    central = discovery.central_id(value)
    feature, actor = req["feature_id"], req["actor"]
    text(feature)
    text(actor)
    if action in COORDINATION_ACTIONS:
        return coordinate(central, action, req)
    rows = discovery.projects(central, local_only=action == "status")
    if action == "status":
        paths, features, errors = index(central, rows)
        if feature not in features:
            raise GoalError("feature_not_found")
        _, state = features[feature]
        products = product_progress(state, paths)
        proof = freshness(state, paths, capture=bool(state.get("dependency_inputs")), local_only=True)
        pending = (dependency_gate(state, paths, proof.get("archive_observations", {}))
                   if proof["status"] == "passed" else [])
        verified = proof["status"] == "passed" and not pending and all(p["verified"] for p in products.values())
        complete = verified and all(p["next_stage"] == "complete" and
                                    state["releases"][k]["status"] in ("not_required", "published")
                                    for k, p in products.items())
        return dict(state, verification=proof, products=products, merge_status=observed_merge_status(state, products),
                    verified=verified, complete=complete, pending_dependency_verification=pending, lookup_errors=errors)
    def lock():
        return portfolio_lock(central, feature)

    if action == "merge" and "stage" not in req:
        with lock():
            paths, features, _ = index(central, rows)
            database, state = features[feature]
            if state.get("coordinated"):
                from . import portfolio_approval
                if actor != state["actor"]:
                    raise GoalError("feature_owner_required")
                return portfolio_approval.advance(state, paths, database)
        return merge(central, feature, actor, rows, lock)
    with lock():
        paths, features, errors = index(central, rows)
        if action == "register":
            if errors:
                raise GoalError("project_lookup_incomplete")
            existing = features.get(feature, (None, None))[1]
            _, coordination = coordination_record(central, feature, paths)
            if coordination:
                plan = coordination["plan"]
                expected = {key: row["lead"] for key, row in plan["assignments"].items()}
                inputs = {(r["producer"], r["consumer"]) for r in req.get("dependency_inputs", [])}
                if (actor != plan["actor"] or plan["blocked_relationships"]
                        or set(expected) != set(plan["order"])
                        or {m["project_id"]: m["lead"] for m in req["members"]} != expected
                        or any(m["head_ref"] != "refs/heads/" + plan["feature_branch"] for m in req["members"])
                        or any(coordination["ready"].get(m["project_id"], {}).get("source_sha") != m["head_sha"]
                               for m in req["members"])
                        or any(not row.get("acknowledged_at") for row in coordination["findings"].values())
                        or {tuple(e) for e in req.get("dependencies", [])} != set(map(tuple, plan["dependencies"]))
                        or inputs != set(map(tuple, plan["dependencies"]))):
                    raise GoalError("portfolio_coordination_plan_mismatch")
                owner = plan["owner_project_id"]
                if req.get("owner_project_id", owner) != owner:
                    raise GoalError("portfolio_coordination_owner_mismatch")
                req = dict(req, owner_project_id=owner, members=[
                    dict(m, scope=plan["assignments"][m["project_id"]]["scope"],
                         local_product=not plan["assignments"][m["project_id"]].get("publish_product"))
                    for m in req["members"]])
            state = define(central, req, paths, existing)
            if coordination:
                state["coordinated"] = True
            database = store.database_path(paths[state["owner_project_id"]])
            if feature in features:
                database, existing = features[feature]
                if actor != existing["actor"]:
                    raise GoalError("feature_owner_required")
                changed = any(state[k] != existing.get(k, [] if k == "dependency_inputs" else None)
                              for k in ("members", "actor", "contract", "dependencies", "criteria",
                                        "owner_goal_id", "owner_project_id", "dependency_inputs"))
                if not changed:
                    if coordination and not existing.get("coordinated") and not existing.get("merges"):
                        from . import portfolio_approval
                        portfolio_approval.bind(state, paths)
                        existing["coordinated"] = True
                        save(database, existing)
                    return existing
                integrated = existing.get("coordinated") and any(
                    row["merge_sha"] for row in product_progress(existing, paths).values())
                if (existing["merges"] or integrated or existing["combination_notes"]
                        or state["owner_project_id"] != existing["owner_project_id"]):
                    raise GoalError("feature_registration_conflict")
                state["previous_verifications"] = [*existing.get("previous_verifications", []), existing["verification"]]
                for key in ("storage_project_id", "previous_storage_project_id", "revision"):
                    if key in existing:
                        state[key] = existing[key]
            if coordination:
                from . import portfolio_approval
                portfolio_approval.bind(state, paths)
        else:
            database, state = features[feature]
            if action == "merge" and "stage" in req:
                if state.get("coordinated"):
                    raise GoalError("execute_assigned_project_archive")
                return resume_assigned_stage(state, paths, database, req)
            if actor != state["actor"]:
                raise GoalError("feature_owner_required")
            if action == "final-approval":
                from . import portfolio_approval
                return portfolio_approval.prepare(state, paths, database, req)
            if action == "verify":
                if lease_active(state):
                    raise GoalError("archive_stage_running")
                if req.get("post_merge"):
                    error = verify_integrated(state, paths, req)
                    save(database, state)
                    return dict(state, error=error) if error else state
                if state.get("merges") and any(row.get("merge_sha") for row in state["merges"].values()):
                    if state.get("dependency_inputs"):
                        raise GoalError("use_post_merge_dependency_verification")
                state["verification"] = verification.verify(state["members"], paths, req["verify_command"], actor,
                                                            state.get("dependency_inputs", []))
            elif action == "publish":
                publish(state, paths, req)
            elif action == "submit":
                submit(state, paths, req, database)
        save(database, state)
        if action == "verify" and state["verification"]["status"] != "passed":
            return dict(state, error="verification_failed")
        return state
