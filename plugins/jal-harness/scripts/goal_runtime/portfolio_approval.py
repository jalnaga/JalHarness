"""조합 최종 확인을 소유 DB에 기록하고 등록된 하위 단계에 연결한다."""
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from . import final_approval, portfolio, portfolio_discovery as discovery
from .plan import GoalError


def project_task(path, member, **options):
    from task_workflow import Tasks

    args = dict(target=path, command="final-approval", task=member["goal_id"], actor=member["lead"],
                knowledge_decision=None, persist_candidate_path=[], persist_evidence_path=[],
                candidate=[], retain_resources=False)
    args.update(options)
    return Tasks(SimpleNamespace(**args), discovery.workflow_api())


def binding_for(state, member):
    return dict(central=state["central_id"], feature=state["feature_id"], project=member["project_id"])


def bind(state, paths):
    from task_workflow import locked

    for member in state["members"]:
        tasks = project_task(paths[member["project_id"]], member)
        with locked(tasks.lock):
            data = tasks.read()
            task = tasks.task(data)
            binding = binding_for(state, member)
            if (task.get("portfolio") not in (None, binding) or task.get("final_approval")
                    or task["coordinator"] != member["lead"] or "refs/heads/" + task["branch"] != member["head_ref"]):
                raise GoalError("portfolio_task_binding_changed")
            if task.get("portfolio") is None:
                task["portfolio"] = binding
                tasks.save(data)


def integrate_progress(state, paths):
    products = portfolio.product_progress(state, paths)
    for member in state["members"]:
        key = member["project_id"]
        product = products[key]
        if not product["verified"] or product["next_stage"] == "publish":
            return products, key
    return products, None


def prepare(state, paths, database, req):
    if not state.get("coordinated"):
        raise GoalError("coordinated_portfolio_required")
    proof = portfolio.freshness(state, paths, capture=True)
    if proof["status"] != "passed":
        return dict(status="verification_required", verification=proof)
    products = portfolio.product_progress(state, paths)
    current = state.get("final_approval", {})
    options = req.get("project_options", {})
    if not isinstance(options, dict) or options.keys() - products.keys():
        raise GoalError("invalid_approval_project_options")
    grants, pending = {}, {}
    for member in state["members"]:
        key = member["project_id"]
        previous = current.get("scope", {}).get("projects", {}).get(key)
        product = products[key]
        if product["merge_sha"]:
            if product["next_stage"] != "submit_knowledge" or key not in options:
                continue
            role = "publish"
        else:
            role = "integrate"
        project_options = options.get(key, {})
        if (not isinstance(project_options, dict) or project_options.keys() - {
                "candidate", "retain_resources", "knowledge_decision", "persist_candidate_path", "persist_evidence_path",
                "persist_note_candidates", "bundle_coordinator"}):
            raise GoalError("invalid_approval_project_options")
        for field in ("candidate", "persist_candidate_path", "persist_evidence_path"):
            value = project_options.get(field, [])
            if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
                raise GoalError("invalid_approval_project_paths")
        if (type(project_options.get("retain_resources", False)) is not bool
                or type(project_options.get("persist_note_candidates", False)) is not bool
                or project_options.get("knowledge_decision") not in (None, "once", "persist", "defer")):
            raise GoalError("invalid_approval_project_options")
        if "bundle_coordinator" in project_options:
            coordinator = project_options["bundle_coordinator"]
            if not isinstance(coordinator, str) or not coordinator.strip():
                raise GoalError("invalid_approval_project_options")
        if previous:
            prior_scope = previous["scope"]
            project_options = dict(candidate=prior_scope["knowledge"]["explicit"],
                                   retain_resources=prior_scope["cleanup"]["retain"]) | project_options
        tasks = project_task(paths[key], member, **project_options)
        data = tasks.read()
        task = tasks.task(data)
        archive = task.get("archive", {})
        if task.get("portfolio") != binding_for(state, member):
            raise GoalError("portfolio_task_binding_changed")
        if (archive.get("state") != ("accepted" if role == "integrate" else "submission_pending")
                or archive.get("source") != member["head_sha"] or not archive.get("uat")):
            pending[key] = dict(status="acceptance_pending", lead=member["lead"], phase=archive.get("state"))
            continue
        if not tasks.stage_actor(task, role, tasks.archive_policy()):
            pending[key] = dict(status="assignment_pending", role=role, lead=member["lead"])
            continue
        if role == "integrate":
            error = tasks.acceptance_error(task, Path(task["worktree"]), member["head_sha"], archive.get("verify_command"))
            if error:
                pending[key] = dict(status="acceptance_evidence_required", **error)
                continue
        tasks.args.stage = role
        tasks.args.verify_command = json.dumps(archive["verify_command"])
        details = tasks.archive(inspect_stage=True, inspect_final=True)
        proposal = final_approval.proposal(tasks, details, role, (previous or {}).get("selection"))
        if "status" in proposal:
            pending[key] = proposal
        else:
            observed = proposal["scope"]
            change = member["change"]
            if (observed["target_ref"] != change["target_ref"] or observed["head_sha"] != change["head_sha"]
                    or (role == "integrate" and observed["base_sha"] != change["base_sha"])):
                raise GoalError("portfolio_approval_refs_changed")
            grants[key] = proposal
    if pending:
        return dict(status="preparation_pending", projects=pending)
    if not grants:
        return current or dict(status="no_pending_approval")
    # 완료된 프로젝트의 기존 영수증은 보존하고 새 확인에는 잔여 범위만 표시한다.
    if (current.get("status") == "approved" and not req.get("reopen") and not options
            and all(current.get("scope", {}).get("projects", {}).get(key) == value for key, value in grants.items())):
        return current
    owner = project_task(paths[state["owner_project_id"]], state["members"][0])
    scope = dict(central=state["central_id"], feature=state["feature_id"],
                 project_order=list(grants), projects=grants)
    selection = {key: value["selection"] for key, value in grants.items()}
    shown = dict(scope=scope, selection=selection, decision=None)
    digest = owner.api.digest(shown)
    if current.get("scope_sha256") != digest or (req.get("reopen") and current.get("status") in ("deferred", "rejected")):
        if current.get("status") == "approved":
            for key in current["scope"]["projects"]:
                if key not in grants and products[key]["merge_sha"]:
                    state.setdefault("previous_project_approvals", {})[key] = current
        current = dict(status="awaiting_user", request_id=str(uuid4()), scope_sha256=digest, **shown)
        state["final_approval"] = current
        portfolio.save(database, state)
    event = final_approval.observe_response(owner, current, state["actor"], state.get("final_approval_events", {}))
    if event:
        state.setdefault("final_approval_events", {})[event] = current["request_id"]
        portfolio.save(database, state)
    return current


def grant_for(tasks, task, action, *, check_dependencies=True):
    binding = task["portfolio"]
    rows = discovery.projects(binding["central"], local_only=True, checkout=tasks.base)
    paths, features, _ = portfolio.index(binding["central"], rows)
    _, state = features.get(binding["feature"], (None, {}))
    key = binding["project"]
    member = next((row for row in state.get("members", []) if row["project_id"] == key), None)
    if (not state.get("coordinated") or not member or key not in paths or Path(paths[key]).resolve() != tasks.base
            or member["goal_id"] != task["task_id"] or member["lead"] != task["coordinator"]):
        tasks.fail("포트폴리오와 작업의 등록 범위를 확인할 수 없습니다.")
    current = state.get("final_approval", {})
    if key not in current.get("scope", {}).get("projects", {}):
        current = state.get("previous_project_approvals", {}).get(key, {})
    entry = current.get("scope", {}).get("projects", {}).get(key)
    if (not entry or current.get("status") != "approved" or current.get("receipt", {}).get("decision") != "approve"
            or current.get("receipt", {}).get("session") != state["actor"]
            or tasks.api.digest({k: current[k] for k in ("scope", "selection", "decision")}) != current["scope_sha256"]):
        tasks.fail("포트폴리오 최종 사용자 확인을 기다립니다.")
    products, next_key = integrate_progress(state, paths)
    if action in ("integrate", "verify") and next_key != key and not products[key]["verified"]:
        tasks.fail("앞선 프로젝트의 반영과 검증을 확인한 뒤 재개하세요.")
    if action == "integrate" and check_dependencies:
        portfolio.require_dependencies(state, paths, key)
    return dict(entry, status="approved", request_id=current["request_id"], receipt=current["receipt"],
                scope_sha256=tasks.api.digest(entry))


def advance(state, paths, database):
    products, next_key = integrate_progress(state, paths)
    recorded = dict(state["merges"])
    for key, product in products.items():
        if product["merge_sha"] and product["verified"]:
            recorded[key] = dict(status="merged", merge_sha=product["merge_sha"],
                                 verified_by=product["verified_by"], verification=product["verification"],
                                 archive_status=product["archive_status"])
    if recorded != state["merges"]:
        state.update(merges=recorded, merge_status=portfolio.observed_merge_status(state, products))
        portfolio.save(database, state)
    if next_key is None:
        next_key = next((key for key, row in products.items() if row["next_stage"] != "complete"), None)
    if next_key is None:
        proof = portfolio.freshness(state, paths, capture=True)
        if proof["status"] != "passed":
            return dict(state, products=products, status="verification_required", verification=proof)
        pending = portfolio.dependency_gate(state, paths, proof["archive_observations"])
        if pending:
            return dict(state, products=products, status="dependency_reverification_required", inputs=pending)
        complete = all(row["status"] in ("not_required", "published") for row in state["releases"].values())
        return dict(state, products=products, complete=complete, status="completed" if complete else "release_pending")
    member = next(row for row in state["members"] if row["project_id"] == next_key)
    tasks = project_task(paths[next_key], member)
    task = tasks.task(tasks.read())
    product = products[next_key]
    phase = product["next_stage"]
    if phase == "final_approval":
        return dict(state, products=products, status="final_approval_required", project=next_key, actor=state["actor"])
    stage = "publish" if phase in ("publish", "cleanup", "submit_knowledge") else phase
    lead = tasks.stage_actor(task, stage, tasks.archive_policy()) if stage else None
    if not lead:
        return dict(state, products=products, status="assignment_pending", project=next_key, stage=stage)
    command = task.get("archive", {}).get("verify_command")
    if stage == "accept" or not command:
        return dict(state, products=products, status="acceptance_pending", project=next_key, actor=lead)
    grant = grant_for(tasks, task, stage, check_dependencies=False)
    if stage == "integrate":
        proof = portfolio.freshness(state, paths, capture=True)
        if proof["status"] != "passed":
            return dict(state, products=products, status="verification_required", verification=proof)
        pending = portfolio.dependency_gate(state, paths, proof["archive_observations"], next_key, probe=True)
        portfolio.save(database, state)
        if pending:
            return dict(state, products=products, status="dependency_reverification_required", inputs=pending)
    resume = dict(project=next_key, checkout=str(tasks.base), task=task["task_id"], actor=lead,
                  stage=stage, verify_command=command, request_id=grant["request_id"],
                  retain_resources=grant["scope"]["cleanup"]["retain"],
                  candidates=grant["scope"]["knowledge"]["explicit"])
    return dict(state, products=products, status="waiting_session", next_action=resume)
