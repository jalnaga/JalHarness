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


def approval_for(state, key):
    current = state.get("final_approval", {})
    # 현재 요청에 포함된 저장소는 승인이 끝날 때까지 이전 영수증을 사용하지 않는다.
    if key in current.get("scope", {}).get("projects", {}):
        return current
    return state.get("previous_project_approvals", {}).get(key, {})


def archive_role(phase):
    return "publish" if phase in ("cleanup", "submit_knowledge") else phase


def approval_entry(approval, member, checkout, stage):
    entry = approval.get("scope", {}).get("projects", {}).get(member["project_id"], {})
    scope = entry.get("scope", {})
    change = member["change"]
    stages = scope.get("stages", [])
    if (stage in stages and scope.get("task") == member["goal_id"]
            and scope.get("checkout") and Path(scope["checkout"]).resolve() == Path(checkout).resolve()
            and scope.get("target_ref") == change["target_ref"]
            and scope.get("head_sha") == member["head_sha"] == change["head_sha"]
            and ("integrate" not in stages or scope.get("base_sha") == change["base_sha"])):
        return entry


def confirmed_approval(state, approval, digest):
    receipt = approval.get("receipt", {})
    shown = {key: approval.get(key) for key in ("scope", "selection", "decision")}
    return (approval.get("status") == "approved" and bool(approval.get("request_id")) and receipt.get("decision") == "approve"
            and receipt.get("session") == state["actor"] and digest(shown) == approval.get("scope_sha256"))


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
    grants, pending, unchanged = {}, {}, {}
    for member in state["members"]:
        key = member["project_id"]
        prior = approval_for(state, key)
        previous = prior.get("scope", {}).get("projects", {}).get(key)
        product = products[key]
        if product["merge_sha"]:
            if not product["verified"] or product["archive_status"] != "submission_pending" or key not in options:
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
        if archive.get("state") != ("accepted" if role == "integrate" else "submission_pending"):
            pending[key] = tasks.stage_context(task, "accept" if role == "integrate" else "publish")
            continue
        if archive.get("source") != member["head_sha"] or not archive.get("uat"):
            pending[key] = dict(tasks.stage_context(task, "accept", "acceptance_evidence_required"),
                                expected=member["head_sha"], accepted=archive.get("source"), uat=archive.get("uat"))
            continue
        if not tasks.stage_actor(task, role, tasks.archive_policy()):
            pending[key] = tasks.stage_context(task, role)
            continue
        if role == "integrate":
            if not tasks.stage_actor(task, "accept", tasks.archive_policy()):
                pending[key] = tasks.stage_context(task, "accept")
                continue
            worktree = Path(task["worktree"])
            source = tasks.stage_head(worktree, task["branch"])
            if not source:
                pending[key] = tasks.stage_context(task, "accept", "worktree_changed")
                continue
            error = tasks.acceptance_error(task, worktree, source, archive.get("verify_command"))
            if error:
                pending[key] = dict(tasks.stage_context(task, "accept", "acceptance_evidence_required"), **error)
                continue
        tasks.args.stage = role
        tasks.args.verify_command = json.dumps(archive["verify_command"])
        details = tasks.archive(inspect_stage=True, inspect_final=True)
        proposal = None
        if previous and prior.get("status") == "approved" and role == "integrate":
            if final_approval.settings(tasks, previous["selection"]) == previous["selection"]:
                try:
                    final_approval.reconcile(tasks, details, role, dict(previous, status="approved",
                                             receipt=prior["receipt"], scope_sha256=tasks.api.digest(previous)))
                except tasks.api.WorkflowError:
                    pass
                else:
                    proposal = previous
        if proposal is None:
            proposal = final_approval.proposal(tasks, details, role, (previous or {}).get("selection"))
        if "status" in proposal:
            pending[key] = proposal
        else:
            observed = proposal["scope"]
            change = member["change"]
            if (observed["target_ref"] != change["target_ref"] or observed["head_sha"] != change["head_sha"]
                    or (role == "integrate" and observed["base_sha"] != change["base_sha"])):
                raise GoalError("portfolio_approval_refs_changed")
            if prior.get("status") == "approved" and proposal == previous:
                unchanged[key] = prior
            else:
                grants[key] = proposal
    if pending:
        return dict(status="preparation_pending", projects=pending)
    if not grants:
        return current or dict(status="no_pending_approval")
    owner = project_task(paths[state["owner_project_id"]], state["members"][0])
    scope = dict(central=state["central_id"], feature=state["feature_id"],
                 project_order=list(grants), projects=grants)
    selection = {key: value["selection"] for key, value in grants.items()}
    shown = dict(scope=scope, selection=selection, decision=None)
    digest = owner.api.digest(shown)
    if current.get("scope_sha256") != digest or (req.get("reopen") and current.get("status") in ("deferred", "rejected")):
        # 변경이 없는 저장소는 원래 묶음 영수증으로 계속 실행한다.
        if unchanged:
            state.setdefault("previous_project_approvals", {}).update(unchanged)
        if current.get("status") == "approved":
            for key in current["scope"]["projects"]:
                if key not in grants and products[key]["merge_sha"]:
                    state.setdefault("previous_project_approvals", {})[key] = current
        current = dict(status="awaiting_user", request_id=str(uuid4()), scope_sha256=digest, **shown)
        state["final_approval"] = current
        portfolio.save(database, state)
    if current["status"] in ("awaiting_user", "approval_host_unconfigured", "approval_host_failed"):
        before = current["status"]
        event = final_approval.observe_response(owner, current, state["actor"], state.get("final_approval_events", {}))
        if event:
            state.setdefault("final_approval_events", {})[event] = current["request_id"]
        if event or before != current["status"]:
            portfolio.save(database, state)
    return final_approval.waiting(current, state["actor"])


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
    current = approval_for(state, key)
    entry = approval_entry(current, member, tasks.base, action)
    if not entry or not confirmed_approval(state, current, tasks.api.digest):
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
        return dict(state, products=products, status="final_approval_required", project=next_key, actor=state["actor"],
                    next_action=dict(operation="final-approval", actor=state["actor"], project=next_key,
                                     feature_id=state["feature_id"], request_id=product.get("approval_request_id")))
    stage = archive_role(phase)
    lead = tasks.stage_actor(task, stage, tasks.archive_policy()) if stage else None
    if stage and not lead:
        return dict(state, products=products, project=next_key) | tasks.stage_context(task, stage)
    if not stage:
        return dict(state, products=products, status="archive_state_unavailable", project=next_key,
                    next_action=dict(operation="task-status", checkout=str(tasks.base), task=task["task_id"],
                                     actor=task["coordinator"]))
    command = task.get("archive", {}).get("verify_command")
    if stage == "accept" or not command:
        return dict(state, products=products, project=next_key) | tasks.stage_context(task, "accept")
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
