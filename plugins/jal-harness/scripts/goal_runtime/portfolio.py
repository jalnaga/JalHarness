"""조합 소유 프로젝트의 기존 목표 DB에 조합 정의와 검증·게시 기록을 보관한다."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from time import monotonic, sleep
from uuid import uuid4

from . import changes, host, native_host, portfolio_discovery as discovery, store
from . import portfolio_verification as verification, portfolio_delivery as delivery
from . import portfolio_archive as archive
from .plan import GoalError, text
from .workers import now


def records(db, central):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_portfolio'").fetchone():
        return []
    return [json.loads(row[0]) for row in db.execute(
        "SELECT body FROM lead_portfolio WHERE central=? ORDER BY feature", (central,))]


def save(path, state):
    with store.transaction(path, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS lead_portfolio
                      (central TEXT, feature TEXT, body TEXT NOT NULL, PRIMARY KEY(central, feature))""")
        db.execute("INSERT OR REPLACE INTO lead_portfolio VALUES (?,?,?)",
                   (state["central_id"], state["feature_id"], json.dumps(state)))


def index(central, rows):
    paths, features, errors = {}, {}, {}
    for row in rows:
        key = row["id"]
        if not row.get("local_path"):
            continue
        try:
            path = discovery.checkout(central, row)
            database = store.database_path(path)
            paths[key] = path
            if not database.is_file():
                continue
            with store.transaction(database, False) as db:
                items = records(db, central)
        except (ValueError, OSError, sqlite3.Error) as exc:
            errors[key] = str(exc)
            continue
        for item in items:
            if item["feature_id"] in features:
                raise GoalError("ambiguous_feature")
            features[item["feature_id"]] = (database, item)
    return paths, features, errors


def define(central, req, paths):
    members = verification.ordered_members(req["members"], req.get("dependencies", []))
    text(req["contract"])
    if not isinstance(req["criteria"], list) or not req["criteria"]:
        raise GoalError("criteria_missing")
    releases = {}
    for member in members:
        key = member["project_id"]
        verification.observe(member, paths[key])
        releases[key] = {"status": "pending" if member.get("release_required") else "not_required"}
    owner_project = req.get("owner_project_id") or min(m["project_id"] for m in members)
    owner_goal = req.get("owner_goal_id", req["feature_id"])
    if any((m["project_id"], m["goal_id"]) == (owner_project, owner_goal) for m in members):
        raise GoalError("combination_goal_must_be_independent")
    if owner_project not in paths or not store.database_path(paths[owner_project]).is_file():
        raise GoalError("owner_project_unavailable")
    return dict(owner_project_id=owner_project, owner_goal_id=owner_goal, central_id=central, feature_id=req["feature_id"], actor=req["actor"], contract=req["contract"],
                criteria=req["criteria"], dependencies=req.get("dependencies", []), members=members,
                verification={"status": "pending"}, merges={}, merge_status="pending", releases=releases,
                combination_notes=[], created_at=now())


def freshness(state, paths, *, capture=False):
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
                delivery.confirm_cleanup_receipt(path, member, live)
            elif base != expected["base_sha"]:
                receipt = delivery.handoff(member, path)
                if receipt.get("stage") == "integrate" and archive.session_id(receipt.get("session")):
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
                observed[key] = dict(head_sha=req["head_sha"], base_sha=base, merge_sha=receipt["merge_sha"])
            else:
                live = verification.observe(member, path)
                if live != expected:
                    raise GoalError("verification_inputs_changed")
                observed[key] = dict(head_sha=live["head_sha"], base_sha=live["base_sha"], merge_sha=None)
        except (ValueError, KeyError, sqlite3.Error, OSError, subprocess.TimeoutExpired) as exc:
            return dict(result, status="stale", project_id=key, reason=str(exc))
    return dict(result, archive_observations=observed) if capture else result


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
        if freshness(state, paths)["status"] != "passed":
            raise GoalError("verification_required")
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
    owner = paths.get(state.get("owner_project_id"))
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
                                    verification=state["verification"]["observations"]))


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
            if freshness(state, paths)["status"] != "passed":
                raise GoalError("verification_required")
            for member in state["members"]:
                key = member["project_id"]
                previous = state["merges"].get(key, {})
                try:
                    result = delivery.handoff(member, paths[key])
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
                cleanup = next((row for row in state["merges"].values() if row["status"] == "cleanup_pending"), None)
                return dict(state, error=cleanup["reason"]) if cleanup else state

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
                if (current.get("archive_lease", {}).get("token") != token or current_paths.get(key) != paths[key]
                        or freshness(current, current_paths)["status"] != "passed"):
                    raise GoalError("archive_stage_claim_changed")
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
                projects = {state["owner_project_id"], *(m["project_id"] for m in state["members"])}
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
    products = {}
    for member in state["members"]:
        key = member["project_id"]
        try:
            live = delivery.handoff(member, paths[key])
            merged = live.get("merge_sha")
            verified = bool(live.get("verification"))
            archive = live.get("archive_status")
            next_stage = live.get("stage")
            if verified:
                next_stage = {"archived": "complete", "cleanup_pending": "cleanup"}.get(archive, "publish")
            products[key] = dict(merge_sha=merged, verified=verified, archive_status=archive,
                                 verified_by=live.get("verified_by"), verification=live.get("verification"),
                                 next_stage=next_stage, reason=live.get("reason"))
        except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            products[key] = dict(merge_sha=None, verified=False, next_stage=None, reason=str(exc))
    return products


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
        proof = freshness(state, paths)
        if proof["status"] != "passed" or proof["actor"] != actor:
            raise GoalError("verified_author_required")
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


def execute(value, action, req):
    central = discovery.central_id(value)
    feature, actor = req["feature_id"], req["actor"]
    text(feature)
    text(actor)
    rows = discovery.projects(central)
    if action == "status":
        paths, features, errors = index(central, rows)
        if feature not in features:
            raise GoalError("feature_not_found")
        _, state = features[feature]
        products = product_progress(state, paths)
        proof = freshness(state, paths)
        verified = proof["status"] == "passed" and all(p["verified"] for p in products.values())
        complete = verified and all(p["next_stage"] == "complete" and
                                    state["releases"][k]["status"] in ("not_required", "published")
                                    for k, p in products.items())
        return dict(state, verification=proof, products=products, verified=verified, complete=complete,
                    lookup_errors=errors)
    def lock():
        return portfolio_lock(central, feature)

    if action == "merge" and "stage" not in req:
        return merge(central, feature, actor, rows, lock)
    with lock():
        paths, features, errors = index(central, rows)
        if action == "register":
            if errors:
                raise GoalError("project_lookup_incomplete")
            state = define(central, req, paths)
            if feature in features:
                _, existing = features[feature]
                if actor != existing["actor"]:
                    raise GoalError("feature_owner_required")
                changed = any(state[k] != existing[k] for k in ("members", "actor", "contract", "dependencies", "criteria",
                                                          "owner_goal_id", "owner_project_id"))
                if not changed:
                    return existing
                if existing["merges"] or existing["combination_notes"] or state["owner_project_id"] != existing["owner_project_id"]:
                    raise GoalError("feature_registration_conflict")
                state["previous_verifications"] = [*existing.get("previous_verifications", []), existing["verification"]]
            database = store.database_path(paths[state["owner_project_id"]])
        else:
            database, state = features[feature]
            if action == "merge" and "stage" in req:
                return resume_assigned_stage(state, paths, database, req)
            if actor != state["actor"]:
                raise GoalError("feature_owner_required")
            if action == "verify":
                if lease_active(state):
                    raise GoalError("archive_stage_running")
                state["verification"] = verification.verify(state["members"], paths, req["verify_command"], actor)
            elif action == "publish":
                publish(state, paths, req)
            elif action == "submit":
                submit(state, paths, req, database)
        save(database, state)
        if action == "verify" and state["verification"]["status"] != "passed":
            return dict(state, error="verification_failed")
        return state
