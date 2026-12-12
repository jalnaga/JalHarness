"""배정, 인계, 메시지와 판단 큐의 도메인 전이."""
from datetime import datetime, timezone
import os
from pathlib import PureWindowsPath
from uuid import uuid4

from .plan import DELIVERY_PLAN_HOSTS, GoalError, fields, integer, scope, text, verification_argv


ASSIGNMENT = "task_id worker_id role scope base_sha prior_evidence completion".split()
TOKEN = ("attempt_id", "generation")
LEAD = "lead_generation"
TERMINAL_HOST = ("completed", "failed")
OPERATIONS = {
    "task.claim": [*ASSIGNMENT, LEAD, "expected_generation"],
    "task.handoff": [*ASSIGNMENT, LEAD, "expected_generation", "reason"],
    "worker.launch": [*TOKEN, LEAD, "launch_key"],
    "worker.reconcile": [*TOKEN, LEAD, "launch_key"],
    "worker.report": [*TOKEN, "task_id", "outcome", "evidence_ref"],
    "note.publish": [*TOKEN, "recipients", "body", "evidence_ref"],
    "note.read": [*TOKEN, "task_id", "note_id"],
    "note.respond": [*TOKEN, "task_id", "note_id", "body", "evidence_ref"],
    "notice.publish": [LEAD, "recipients", "body", "evidence_ref", "required"],
    "decision.request": [*TOKEN, "task_id", "body", "evidence_ref"],
    "decision.resolve": [LEAD, "decision_id", "body", "evidence_ref"],
    "lead.transfer": ["expected_generation", "new_lead"],
}


def now():
    return datetime.now(timezone.utc).isoformat()


def validate(operation, request):
    required = ["goal_id", "actor", "operation_id", *OPERATIONS[operation]]
    optional = {"task.claim": ("context",), "note.respond": ("disposition",)}
    fields(request, required, optional.get(operation, ()))
    if "disposition" in request and request["disposition"] not in ("applied", "retained"):
        raise GoalError("invalid_note_disposition")
    if "context" in request:
        context = request["context"]
        fields(context, ("request", "requested", "model_reason", "inputs", "notes", "name", "verification",
                         "deliverable", "pr_unit", "recipients", "sharing_rule", "resource_limits"),
               ("knowledge", "verification_argv", "workspace", "notice_task"))
        if "verification_argv" in context:
            verification_argv(context["verification_argv"])
        for key in ("request", "model_reason", "name", "verification", "deliverable", "sharing_rule"):
            text(context[key])
        if not isinstance(context["inputs"], dict) or not isinstance(context["notes"], list):
            raise GoalError("invalid_assignment_context")
        fields(context["requested"], (), ("model", "effort"))
        for value in context["requested"].values():
            text(value)
        scope(context["recipients"])
        if not isinstance(context["resource_limits"], list):
            raise GoalError("invalid_assignment_context")
    for key in required:
        value = request[key]
        if key in ("expected_generation", "generation", LEAD):
            integer(value, 0 if key == "expected_generation" else 1)
        elif key == "required":
            if type(value) is not bool:
                raise GoalError("invalid_request")
        elif key in ("scope", "prior_evidence", "recipients"):
            scope(value)
        else:
            text(value)


def path_parts(path):
    parts = PureWindowsPath(path)
    if parts.anchor or ".." in parts.parts or ":" in path or "\x00" in path:
        raise GoalError("invalid_scope")
    if os.name == "nt" and any(p.endswith((".", " ")) or os.path.isreserved(p)
                               for p in parts.parts):
        raise GoalError("invalid_scope")
    return tuple(os.path.normcase(p) for p in parts.parts)


def contains(parent, child):
    return child[:len(parent)] == parent


def overlaps(left, right):
    for a in map(path_parts, left):
        for b in map(path_parts, right):
            if contains(a, b) or contains(b, a):
                return True
    return False


def within(paths, roots):
    return all(any(contains(path_parts(root), path_parts(path)) for root in roots) for path in paths)


def find(rows, key, value):
    for row in rows:
        if row[key] == value:
            return row
    raise GoalError("unknown_" + key)


def initialize(state, owner):
    state.setdefault("owner", owner)
    state.setdefault("lead", "lead")
    state.setdefault(LEAD, 1)
    for key in ("attempts", "notes", "decisions"):
        state.setdefault(key, [])


def require_lead(state, req):
    if req["actor"] != state["lead"] or req.get(LEAD, 1) != state[LEAD]:
        raise GoalError("lead_conflict")


def attempt_for(state, req, *, worker=False, active=True):
    attempt = find(state["attempts"], "attempt_id", req["attempt_id"])
    if attempt["generation"] != req["generation"] or req.get("task_id", attempt["task_id"]) != attempt["task_id"]:
        raise GoalError("generation_conflict")
    if worker and attempt["worker_id"] != req["actor"]:
        raise GoalError("worker_conflict")
    if active and attempt["status"] != "assigned":
        raise GoalError("inactive_attempt")
    return attempt


def latest(state):
    current = dict(state.get("lead_results", {}))
    current.update({a["task_id"]: a for a in state["attempts"]})
    return current


def pending_notes(state, task_id):
    return [n for n in state["notes"] if any(
        r["status"] != "resolved" and not r.get("closed_at") and r["task_id"] == task_id
        for r in n["recipients"])]


def pending_notices(state, task_id):
    from .project_review import missing_notices

    required = [n for n in pending_notes(state, task_id) if n.get("required") is True]
    if not required:
        return []
    attempt = latest(state).get(task_id, {})
    review = state.get("review_units", {}).get(attempt.get("attempt_id"), {})
    missing = {row["note_id"] for row in missing_notices(state, review, tasks=[task_id])}
    return [n for n in required if n["note_id"] in missing]


def close_information_notes(state):
    notes = state.get("notes", [])
    if not notes:
        return
    current = latest(state)
    attempts = {a["attempt_id"]: a for a in state["attempts"]}
    for note in notes:
        if note.get("required") is True:
            continue
        for recipient in note["recipients"]:
            if recipient["status"] == "resolved" or recipient.get("closed_at"):
                continue
            delivered = recipient.get("deliveries", {})
            last_delivery = max(delivered, key=lambda key: delivered[key]["at"], default=None)
            attempt = attempts.get(last_delivery) or current.get(recipient["task_id"], {})
            if attempt.get("status") not in ("completed", "failed", "blocked", "cancelled", "superseded"):
                continue
            timestamps = (attempt.get("ended_at"), note.get("published_at"), attempt.get("assigned_at"))
            recipient.update(closed_at=max((t for t in timestamps if t), default=None),
                             closed_attempt_id=attempt["attempt_id"])


def needs_recheck(state, attempt, current):
    if attempt.get("status") != "completed" or attempt["scope"] or "context" not in attempt:
        return False
    initial = {n["note_id"] for n in attempt["context"]["notes"]}
    if any(n["note_id"] not in initial for n in pending_notices(state, attempt["task_id"])):
        return True
    inputs = attempt["context"]["inputs"]
    return any(e["successor"] == attempt["task_id"] and
               current.get(e["predecessor"], {}).get("host_receipt", {}).get("output") != inputs.get(e["predecessor"])
               for e in state["dependencies"])


def external_pending(attempt):
    return "launch_key" in attempt and attempt["launch_status"] not in TERMINAL_HOST


def holds_resources(attempt):
    return external_pending(attempt) or (attempt["status"] == "assigned"
                                         and attempt["launch_status"] == "not_started")


def retire_cancelled(state):
    planned = {task["task_id"] for task in state["tasks"] if task["status"] != "cancelled"}
    for attempt in state.get("attempts", []):
        if attempt["task_id"] not in planned and attempt["status"] == "assigned":
            attempt.update(status="cancelled", ended_at=now())


def require_available(state, req, project_attempts, replacing=None):
    for attempt in state["attempts"]:
        if attempt["task_id"] == req["task_id"] and external_pending(attempt):
            raise GoalError("task_unconfirmed")
    for attempt in project_attempts:
        if attempt["attempt_id"] != replacing and holds_resources(attempt):
            if attempt["worker_id"] == req["worker_id"] or overlaps(attempt["scope"], req["scope"]):
                raise GoalError("ownership_conflict")


def reached(state, dep):
    # 작업 범위를 검증한 최초 병합의 영수증과 해당 결과 SHA의 도달만 인정한다.
    # 목표 브랜치 전체를 승격한 PR의 요청자는 개별 작업의 기여 근거가 아니다.
    return any(c["target_ref"] == state["target_ref"] and c["task_id"] == dep["predecessor"]
               and c.get("merge_sha") and c.get("host_receipt", {}).get("merge_sha") == c["merge_sha"]
               and dep["required_ref"] in c.get("reached", [])
               for c in state.get("changes", []))


def plan_block(state, task, current):
    if task["status"] == "cancelled":
        return "cancelled"
    for dep in state["dependencies"]:
        if dep["successor"] == task["task_id"]:
            predecessor = dep["predecessor"]
            before = find(state["tasks"], "task_id", predecessor)
            complete = current.get(predecessor, {}).get("status") == "completed"
            if "required_ref" in dep:
                complete = reached(state, dep)
            elif complete and before.get("pr_unit") and "run_request" in state and not state.get("delivery_worktree"):
                from .review_units import result_check
                complete = result_check(state, before, current[predecessor]) is not None
            if before["status"] == "cancelled" or not complete or (
                    "run_request" in state and pending_notices(state, predecessor)):
                return "dependency:" + predecessor
    return None


def assign(state, op, req, project_attempts):
    require_lead(state, req)
    task = find(state["tasks"], "task_id", req["task_id"])
    if "run_request" in state and task.get("verification_argv") != req.get("context", {}).get("verification_argv"):
        raise GoalError("verification_command_mismatch")
    if state.get("single_repo"):
        context = req.get("context", {})
        if (task.get("workspace", "shared") != context.get("workspace", "shared") or
                task.get("notice_task") != context.get("notice_task") or req["scope"] != task["scope"]):
            raise GoalError("delivery_assignment_plan_mismatch")
        if any(overlaps(lead["scope"], req["scope"]) for lead in state.get("additional_leads", {}).values()):
            raise GoalError("additional_lead_scope")
    if state.get("delivery_worktree") and state.get("run_host") in DELIVERY_PLAN_HOSTS:
        if req["role"] != task.get("role") or req["scope"] != task["scope"]:
            raise GoalError("delivery_assignment_plan_mismatch")
    current = latest(state)
    old = current.get(req["task_id"], {})
    if req["expected_generation"] != old.get("generation", 0):
        raise GoalError("generation_conflict")
    if op == "task.handoff":
        if old.get("status") != "assigned":
            raise GoalError("inactive_attempt")
    elif old.get("status") in ("assigned", "completed") and not (
            "run_request" in state and needs_recheck(state, old, current)):
        raise GoalError("task_unavailable")
    if plan_block(state, task, current):
        raise GoalError("task_blocked")
    if not within(req["scope"], task["scope"]) or not within(req["scope"], state["scope"]):
        raise GoalError("scope_conflict")
    if not req["scope"] and task["scope"] and req["role"] != "research":
        raise GoalError("scope_conflict")
    limits = req.get("context", {}).get("resource_limits", [])
    if limits:
        for limit in limits:
            integer(limit)
        project_attempts = list(project_attempts)
        if sum(holds_resources(a) for a in project_attempts) >= min(limits):
            raise GoalError("resource_limit")
    require_available(state, req, project_attempts, old.get("attempt_id"))
    if old.get("status") == "assigned":
        old.update(status="superseded", ended_at=now())
    attempt = {key: req[key] for key in ASSIGNMENT}
    attempt.update(attempt_id=str(uuid4()), generation=req["expected_generation"] + 1,
                   status="assigned", launch_status="not_started", assigned_at=now())
    if "context" in req:
        context = req["context"]
        attempt.update(context=context, requested=context["requested"], confirmed=None,
                       model_reason=context["model_reason"])
    state["attempts"].append(attempt)
    return {key: attempt[key] for key in ("attempt_id", "generation")}


def mutate(state, op, req, project_attempts):
    if op in ("task.claim", "task.handoff"):
        return assign(state, op, req, project_attempts)
    if op == "lead.transfer":
        if req["actor"] != state["owner"] or req["expected_generation"] != state[LEAD]:
            raise GoalError("lead_conflict")
        state.update(lead=req["new_lead"], lead_generation=state[LEAD] + 1)
        return {LEAD: state[LEAD]}
    if op == "decision.resolve":
        require_lead(state, req)
        decision = find(state["decisions"], "decision_id", req["decision_id"])
        if decision["status"] != "pending":
            raise GoalError("decision_resolved")
        if "review_approval" in decision:
            from .review_units import validate_approval
            validate_approval(state, decision, req["body"])
        decision.update(status="resolved", response=req["body"], resolved_by=req["actor"],
                        response_evidence_ref=req["evidence_ref"], resolved_at=now())
        if "review_approval" in decision:
            decision["resolved_lead_generation"] = req[LEAD]
        return {}
    if op == "notice.publish":
        require_lead(state, req)
        ids = req["recipients"]
        if state.get("status") == "closed" or not ids or len(ids) != len(set(ids)):
            raise GoalError("invalid_recipients")
        for key in ids:
            find(state["tasks"], "task_id", key)
        identifier = str(uuid4())
        state["notes"].append(dict(note_id=identifier, notice=True, actor=req["actor"],
                                   lead_generation=req[LEAD], required=req["required"],
                                   published_at=now(), body=req["body"], evidence_ref=req["evidence_ref"],
                                   recipients=[dict(task_id=key, status="published") for key in ids]))
        return {"note_id": identifier}
    attempt = attempt_for(state, req, worker=True, active=op != "worker.report")
    if op == "worker.report":
        if "report" in attempt or req["outcome"] not in ("completed", "failed", "blocked"):
            raise GoalError("invalid_report")
        if state.get("single_repo") and attempt["scope"] and req["outcome"] == "completed":
            from .project_review import review_ready
            if not review_ready(state, attempt):
                raise GoalError("required_review_evidence_missing")
        attempt["report"] = {k: req[k] for k in ("outcome", "evidence_ref", "actor")}
        if attempt["status"] == "assigned":
            attempt.update(status=req["outcome"], ended_at=now())
        if state.get("delivery_worktree"):
            state.setdefault("status", "active")
        return {}
    common = {k: req[k] for k in ("actor", "attempt_id", "generation")}
    if op == "decision.request":
        identifier = str(uuid4())
        state["decisions"].append(dict(common, decision_id=identifier, status="pending",
                                       requested_at=now(), task_id=attempt["task_id"],
                                       body=req["body"], evidence_ref=req["evidence_ref"]))
        return {"decision_id": identifier}
    if op == "note.publish":
        ids = req["recipients"]
        if not ids or len(ids) != len(set(ids)):
            raise GoalError("invalid_recipients")
        for recipient in ids:
            find(state["tasks"], "task_id", recipient)
        identifier = str(uuid4())
        note = dict(common, note_id=identifier, task_id=attempt["task_id"], published_at=now(),
                    body=req["body"], evidence_ref=req["evidence_ref"],
                    recipients=[dict(task_id=i, status="delivered") for i in ids])
        state["notes"].append(note)
        return {"note_id": identifier}
    note = find(state["notes"], "note_id", req["note_id"])
    target = attempt.get("context", {}).get("notice_task", req["task_id"]) if note.get("notice") else req["task_id"]
    recipient = find(note["recipients"], "task_id", target)
    if recipient.get("closed_at"):
        raise GoalError("invalid_note_transition")
    if note.get("notice") and attempt["attempt_id"] not in recipient.get("deliveries", {}):
        raise GoalError("notice_delivery_unconfirmed")
    if op == "note.read" and recipient["status"] == "delivered":
        recipient.update(common, status="read", read_at=now())
    elif op == "note.respond" and recipient["status"] == "read":
        if note.get("notice") and "disposition" not in req:
            raise GoalError("notice_disposition_required")
        recipient.update(common, status="resolved", body=req["body"], evidence_ref=req["evidence_ref"])
        if "disposition" in req:
            recipient.update(disposition=req["disposition"], resolved_at=now())
    else:
        raise GoalError("invalid_note_transition")
    return {}


def progress(state, updated_at):
    closed = state.get("status") == "closed"
    current = latest(state)
    tasks = [t for t in state["tasks"] if t["status"] != "cancelled"]
    counts = dict(total=len(tasks), completed=0, running=0, waiting=0, held=0)
    active, waiting, held = [], [], []
    reviews = []
    if state.get("single_repo"):
        for item in state.get("review_units", {}).values():
            if item["status"] not in ("applied", "superseded"):
                reviews.append(item)
    by_task = {key: item for item in reviews for key in item.get("covered_tasks", [item["task_id"]])}
    for task in tasks:
        key = task["task_id"]
        attempt = current.get(key, {})
        lifecycle = attempt.get("status")
        launch = attempt.get("launch_status")
        review = by_task.get(key, {})
        if lifecycle == "completed":
            category, label = "completed", "완료"
        elif lifecycle in ("failed", "blocked") or launch == "failed" or review.get("status") in ("held", "changes_requested"):
            category, label = "held", "보류"
        elif lifecycle == "assigned" and launch == "running":
            category, label = "running", "실행 중"
        else:
            category = "waiting"
            label = "검토 대기" if review else "호스트 확인 대기" if external_pending(attempt) else "배정 대기"
        counts[category] += 1
        row = dict(task_id=key, name=task.get("name", key), status=category, status_label=label)
        if category == "running":
            active.append(row)
        elif category == "held":
            held.append(row)
        elif category == "waiting":
            waiting.append(row)

    latest_checks = {run["criterion_id"]: run for run in state.get("check_runs", [])
                     if state.get("check_definitions", {}).get(run["criterion_id"], {}).get("definition_id") == run["definition_id"]}
    manual = next((r for r in latest_checks.values() if r["status"] == "waiting_user"), None)
    decisions = [d for d in state.get("decisions", []) if d["status"] == "pending"]
    lead = state.get("lead")
    reason, actor = None, None
    selected = active or held or waiting
    if closed:
        status, label, selected = "completed", "완료", []
    elif active:
        status, label = "running", "실행 중"
        actor = current[active[0]["task_id"]].get("worker_id")
    elif manual:
        status, label = "waiting_user", "사용자 확인 대기"
        reason, actor = "사용자 인수 판정을 기다리고 있습니다.", manual.get("reviewer") or "사용자"
    elif any(item["status"] in ("submitted", "approved") for item in reviews):
        status, label = "waiting_review", "검토 대기"
        reason, actor = "리드의 로컬 결과 검토 또는 반영을 기다리고 있습니다.", lead
    elif decisions:
        status, label = "waiting_lead", "리드 판단 대기"
        reason, actor = "계속 진행하려면 보류 사항에 대한 리드 판단이 필요합니다.", lead
    elif held or any(item["status"] in ("held", "changes_requested") for item in reviews):
        status, label = "held", "보류"
        reason, actor = "작업 또는 검토 결과의 보류 사유를 확인해야 합니다.", lead
    elif any(r["status"] == "waiting_environment" for r in latest_checks.values()):
        status, label = "waiting_environment", "검사 환경 대기"
        reason, actor = "검사에 필요한 실행 환경이나 장비를 기다리고 있습니다.", lead
    elif any(external_pending(a) for a in current.values()):
        status, label = "waiting_host", "호스트 확인 대기"
        reason, actor = "호스트에서 이전 배정의 상태를 확인해야 합니다.", lead
    elif tasks and counts["completed"] == counts["total"]:
        status, label = "waiting_completion", "목표 완료 처리 대기"
        reason, actor = "리드의 목표 완료 처리를 기다리고 있습니다.", lead
    else:
        status, label = "waiting", "실행 대기"
        reason, actor = "계획 확정 또는 작업 배정을 기다리고 있습니다.", lead
    return dict(revision=state["revision"], status=status, status_label=label, counts=counts,
                current_tasks=selected, waiting_reason=reason, next_actor=actor, updated_at=updated_at)


def resume(state, page, project_attempts, pending_changes):
    closed = state.get("status") == "closed"
    current = latest(state)
    ready, waiting = [], []
    active = [a for a in project_attempts if holds_resources(a)]
    current_time = datetime.now(timezone.utc)
    retained = set()
    unconfirmed = []
    for attempt in state["attempts"]:
        if external_pending(attempt):
            retained.add(attempt["task_id"])
            if attempt["launch_status"] != "running":
                unconfirmed.append(attempt["attempt_id"])
            since = attempt["assigned_at"]
            waiting.append(dict(task_id=attempt["task_id"], attempt_id=attempt["attempt_id"],
                                generation=attempt["generation"], launch_key=attempt["launch_key"],
                                reason="host_" + attempt["launch_status"], next_action="worker.reconcile",
                                waiting_since=since,
                                wait_seconds=(current_time - datetime.fromisoformat(since)).total_seconds()))
    planned_tasks = [] if closed else state["tasks"]
    for task in planned_tasks:
        key = task["task_id"]
        attempt = current.get(key, {})
        reason = plan_block(state, task, current)
        since = state.get("task_planned_at", {}).get(key)
        if key in retained or reason == "cancelled" or attempt.get("status") == "completed":
            continue
        if attempt.get("status") == "assigned":
            reason = attempt["status"]
            since = attempt["assigned_at"]
            if state.get("single_repo") and attempt["launch_status"] == "completed" and attempt["scope"]:
                item = state.get("review_units", {}).get(attempt["attempt_id"], {})
                reason = "local_review:" + item.get("status", "pending")
        if not reason and not within(task["scope"], state["scope"]):
            reason = "outside_goal_scope"
        if not reason:
            blockers = [a["assigned_at"] for a in active if overlaps(a["scope"], task["scope"])]
            if blockers:
                reason = "scope_conflict"
                since = max(since or "", min(blockers))
        if reason:
            seconds = (current_time - datetime.fromisoformat(since)).total_seconds() if since else None
            waiting.append(dict(task_id=key, reason=reason, waiting_since=since, wait_seconds=seconds))
        else:
            ready.append(key)
    pending = [dict(d, wait_seconds=(current_time - datetime.fromisoformat(d["requested_at"])).total_seconds())
               for d in state["decisions"] if d["status"] == "pending"]
    checks = []
    for run in state.get("check_runs", []):
        definition = state.get("check_definitions", {}).get(run["criterion_id"], {})
        if closed or definition.get("definition_id") != run["definition_id"]:
            continue
        if run["status"] in ("waiting_user", "waiting_environment"):
            row = {key: run[key] for key in ("run_id", "criterion_id", "task_id", "target_sha",
                                             "status", "wait_reason") if key in run}
            if run["status"] == "waiting_user":
                row.update(reviewer=run["reviewer"], next_action="check.report")
            else:
                row["next_action"] = "check.reserve"
            checks.append(row)
    local = {} if not state.get("single_repo") else dict(
        local_reviews=list(state.get("review_units", {}).values()),
        additional_leads=list(state.get("additional_leads", {}).values()))
    return dict(page, goal_id=state["goal_id"], cursor=state["cursor"], lead=state["lead"],
                lead_generation=state[LEAD], ready_tasks=ready, waiting_tasks=waiting,
                pending_decisions=pending, unconfirmed_attempts=unconfirmed, pending_checks=checks,
                pending_changes=pending_changes, **local)
