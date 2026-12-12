"""자연어 요청을 계획하고 영속 배정과 호스트 관측으로 실행한다."""
from contextlib import nullcontext
import json
import os
import time
from pathlib import Path
from hashlib import sha256
from uuid import uuid4

import worker_config
from . import changes, draft, host, store, workers, review_environment, review_units, knowledge, project_review
from .plan import DELIVERY_PLAN_HOSTS, GoalError, array, fields, integer, plan_graph, text, validate_delivery_plan


def choice(request, common, caps, complexity, task=None):
    personal = Path(os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config")
    available = worker_config.catalog(caps)

    def resolve(policy):
        wanted = policy.get("tiers", {}).get(complexity, policy).get("model")
        catalog = available
        if "agent_catalogs" in caps and wanted:
            from .orca_host import model_agent
            catalog = caps["agent_catalogs"].get(model_agent(wanted, caps["lead_agent"]), {})
        return worker_config.resolve(policy, catalog, complexity)["requested"]

    for source, reason in ((request, "사용자 지정"), (task or {}, "작업별 리드 지정")):
        if "model" in source:
            selected = worker_config.choice({k: source[k] for k in ("model", "effort") if k in source})
            return resolve({"mode": "fixed", **selected}), reason
    for reason, location in (("프로젝트", common / "jal-harness-worker-policy.json"),
                             ("개인", personal / "jal-harness/worker-policy.json")):
        policy = worker_config.read(location)
        if policy:
            result = resolve(policy)
            return result, f"{reason} {policy['mode']} 정책 · 난이도 {complexity}"
    models = available.get("models", [])
    efforts = available.get("efforts", {})
    for model in models:
        supported = efforts.get(model, []) if isinstance(efforts, dict) else efforts
        if complexity in supported:
            return {"model": model, "effort": complexity}, "작업 난이도 " + complexity
    return {}, "호스트 기본 정책"


def source_state(checkout, *, pinned_knowledge=False):
    refs = changes.git(checkout, "for-each-ref", "--format=%(refname) %(objectname)")
    status = ["--no-optional-locks", "status", "--porcelain=v1", "-z", "-uall"]
    state = {"refs_digest": sha256(refs).hexdigest()}
    relative = ".jal-harness/project.json"
    manifest = Path(checkout) / relative
    if pinned_knowledge and manifest.is_file():
        # 재개 시 지식 연결만 바뀔 수 있다. 나머지 설정과 스테이징 상태는 계속 검사한다.
        data = json.loads(manifest.read_bytes())
        state["knowledge_mode"] = data.get("knowledge_mode", "central")
        state["full_status"] = sha256(changes.git(checkout, *status)).hexdigest()
        for key in ("knowledge_mode", "central_id", "previous_central_id", "central_remote"):
            data.pop(key, None)
        state["project_settings"] = data
        state["manifest_index"] = changes.git(checkout, "ls-files", "-s", "--", relative).decode()
        status += ["--", ".", ":(exclude)" + relative, ":(exclude).jal-harness/snapshot.json",
                   ":(exclude).jal-harness/snapshot/central/**"]
    state["status_digest"] = sha256(changes.git(checkout, *status)).hexdigest()
    return state


def prepare_units(checkout, path, state, current, planned, approvals):
    groups = {}
    for task in planned:
        if task["pr_unit"]:
            groups.setdefault(task["pr_unit"], []).append(task)
    grants = {a["pr_unit"]: a for a in approvals}
    if not grants.keys() <= groups.keys():
        raise GoalError("unknown_pr_unit")
    for unit, tasks in groups.items():
        if any(current.get(t["task_id"], {}).get("status") != "completed" or
               workers.pending_notices(state, t["task_id"]) for t in tasks):
            continue
        item = state.get("review_units", {}).get(unit)
        approval = grants.get(unit)
        if item:
            review_units.check_refs(checkout, state, item)
            if [c["attempt_id"] for c in item["contributors"]] != [current[t["task_id"]]["attempt_id"] for t in tasks]:
                raise GoalError("review_contributors_changed")
            if not approval or item.get("publication") == approval:
                continue
        if not item:
            item = review_units.prepare(checkout, state, tasks, current)
        if approval and approval["base_ref"] != state["target_ref"]:
            raise GoalError("wrong_target_ref")
        if unit not in state.get("review_units", {}):
            review_units.pin(checkout, state, item)
        with (changes.pin_refs(checkout, {state["target_ref"]: item["base_sha"], item["local_ref"]: item["head_sha"]}),
              store.transaction(path, True) as db):
            latest = store.current_state(db, state["goal_id"])
            workers.require_lead(latest, dict(actor="lead", lead_generation=1))
            if latest["revision"] != state["revision"] or any(
                    workers.pending_notices(latest, t["task_id"]) for t in tasks):
                raise GoalError("review_state_changed")
            kind = "change.prepared"
            if approval:
                authorized = db.execute("SELECT grants FROM run_draft_authority WHERE goal_id=? AND request=?",
                                        (state["goal_id"], json.dumps(state["run_request"], sort_keys=True))).fetchone()
                if not authorized or approval not in json.loads(authorized[0]):
                    if unit in latest.get("review_units", {}):
                        continue
                    approval = None
            if approval:
                if item.get("publication"):
                    raise GoalError("draft_approval_mismatch")
                url = draft.publish(checkout, item, approval)
                item.update(url=url, publication=approval, publication_approval_required=False)
                kind = "change.draft"
            latest.setdefault("review_units", {})[unit] = item
            review_units.finish_approvals(latest, item["checks"])
            store.append_event(db, kind, dict(goal_id=state["goal_id"], actor="lead",
                               operation_id=str(uuid4())), latest, {"pr_unit": unit})
        state.setdefault("review_units", {})[unit] = item
        state["decisions"] = latest["decisions"]


def review_wait(state, review_ids):
    selected = set(review_ids)
    reviews = [dict(review_id=item["review_id"], head_sha=item["head_sha"], status=item["status"],
                    pending_notices=project_review.missing_notices(state, item))
               for item in state.get("review_units", {}).values() if item["review_id"] in selected]
    next_action = "review.checkout" if any(r["status"] != "approved" for r in reviews) else "review.apply"
    if any(r["pending_notices"] for r in reviews):
        next_action = "review.notice"
    return dict(goal_id=state["goal_id"], status="waiting_review", code="local_review_required", reviews=reviews,
                lead=state["lead"], lead_generation=state["lead_generation"], last_sequence=state["cursor"],
                checkout=state.get("delivery_worktree"), next_action=next_action,
                resume=dict(operation="goal.run", goal_id=state["goal_id"], reuse_request=True))


def run(checkout, request, on_goal_created=None, *, delivery=None, plan_only=False, path=None):
    if isinstance(request, dict) and "delivery" in request:
        from .delivery import run as deliver
        return deliver(checkout, request, on_goal_created)
    fields(request, ("goal_id", "request"), ("model", "effort", "draft_approvals"))
    approvals = request.get("draft_approvals", [])
    if not isinstance(approvals, list):
        raise GoalError("invalid_request")
    for approval in approvals:
        draft.validate(approval)
    if len({a["pr_unit"] for a in approvals}) != len(approvals):
        raise GoalError("duplicate_draft_approval")
    for key, value in request.items():
        if key != "draft_approvals":
            text(value)
    if "effort" in request and "model" not in request:
        raise GoalError("model_required")
    path = path or store.database_path(checkout, create=True)
    goal = request["goal_id"]
    if "draft_approvals" in request:
        # 대기 중인 호출도 승인을 철회할 수 있다. 게시와 같은 DB 쓰기 잠금에서 대조한다.
        original = {k: v for k, v in request.items() if k != "draft_approvals"}
        with store.transaction(path, True) as db:
            if store.latest_cursor(db, goal) and store.current_state(db, goal).get("run_request") != original:
                raise GoalError("goal_request_conflict")
            db.execute("CREATE TABLE IF NOT EXISTS run_draft_authority "
                       "(goal_id TEXT, request TEXT, grants TEXT NOT NULL, PRIMARY KEY(goal_id,request))")
            db.execute("INSERT OR REPLACE INTO run_draft_authority VALUES (?,?,?)",
                       (goal, json.dumps(original, sort_keys=True), json.dumps(approvals, sort_keys=True)))
    with host.attempt_lock(path, "run:" + goal, wait=True):
        return drive(checkout, path, goal, request, on_goal_created, delivery, plan_only)


def drive(checkout, path, goal, request, on_goal_created, delivery=None, plan_only=False):
    lead = delivery["lead"] if delivery else "lead"
    single_repo = bool(delivery and delivery.get("single_repo"))
    def command(op, key, actor=None, **payload):
        return store.execute(checkout, op, dict(goal_id=goal, actor=actor or lead, operation_id=key, **payload),
                             path=path)

    def snapshot():
        with store.transaction(path, False) as db:
            return store.current_state(db, goal)

    with store.transaction(path, True) as db:
        exists = store.latest_cursor(db, goal)
    original = {k: v for k, v in request.items() if k != "draft_approvals"}
    if exists:
        state = snapshot()
        if state.get("run_request") != original or bool(delivery) != bool(state.get("delivery_worktree")):
            raise GoalError("goal_request_conflict")
    git_common = store.common_directory(checkout)
    if not exists:
        # 분리된 HEAD의 최초 읽기 요청도 커밋과 함께 보존한다.
        ref = changes.git(checkout, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
        base = changes.git(checkout, "rev-parse", "--verify", "HEAD").decode().strip()
        guidance = knowledge.goal_context(checkout, request["request"])
        with store.transaction(path, True) as db:
            guidance["observations"] = knowledge.project_observations(db)
            store.mutate(db, "goal.open", dict(goal_id=goal, actor=lead, criteria=[],
                         operation_id="open", title=request["request"], scope=[], target_ref=ref))
            state = store.current_state(db, goal)
            if delivery:
                state["delivery_worktree"] = delivery["worktree"]
                state["status"] = "active"
                state.update(mode=delivery.get("mode", "autonomous"), checkpoints=delivery.get("checkpoints", []))
                if single_repo:
                    state["single_repo"] = True
            state.update(lead=lead, run_host=host.selected(), run_request=original, base_sha=base, planning_pending=True,
                         knowledge_context=guidance)
            if on_goal_created is None:
                state["dashboard_open_pending"] = True
            store.append_event(db, "goal.run_requested", dict(goal_id=goal, actor=lead, operation_id="request"),
                               state, {})
        if on_goal_created is not None:
            on_goal_created()
    elif on_goal_created is not None and state.get("dashboard_open_pending"):
        # 브라우저 호출 전에 시도를 기록해 동시 실행과 재개에서 중복을 막는다.
        with store.transaction(path, True) as db:
            state = store.current_state(db, goal)
            del state["dashboard_open_pending"]
            store.append_event(db, "goal.dashboard_claimed", dict(goal_id=goal, actor=lead,
                               operation_id=str(uuid4())), state, {})
        on_goal_created()
    if "run_result" in state and not request.get("draft_approvals"):
        for item in state["run_result"].get("pr_materials", []):
            if single_repo:
                if (project_review.git(checkout, "rev-parse", item["local_ref"]) != item["head_sha"] or
                        not project_review.ancestor(checkout, item["applied_sha"],
                                                    changes.tip(checkout, state["target_ref"]))):
                    raise GoalError("stale_review_ref")
            else:
                review_units.check_refs(checkout, state, item)
        return state["run_result"]
    family = state.get("run_host") or ("external" if "JAL_GOAL_HOST_ARGV" in os.environ else "orca")
    resumable = set()
    if delivery and family in ("claude", "codex"):
        from . import native_host
        from .delivery import ensure_work, git, run_cli

        for attempt in workers.latest(state).values():
            report = attempt.get("host_receipt", {})
            if (attempt["status"] not in ("assigned", "blocked") or attempt["launch_status"] != "completed"
                    or not (report.get("outcome") == "blocked" or
                            (attempt["status"] == "blocked" and report.get("conflicts")))):
                continue
            work = ensure_work(delivery)
            registrations = json.loads(run_cli(delivery["checkout"], "task-status", delivery["checkout"], "--json"))["tasks"]
            registered = next((task for task in registrations if task["task_id"] == goal), {})
            task = next((item for item in state["tasks"] if item["task_id"] == attempt["task_id"]), {})
            if (registered.get("coordinator") != lead or registered.get("branch") != delivery["feature_branch"]
                    or registered.get("worktree") != str(work) or sorted(registered.get("scopes", [])) != sorted(delivery["scope"])
                    or registered.get("archive") or task.get("role") != attempt["role"] or task.get("scope") != attempt["scope"]
                    or task.get("status") != "planned" or git(work, "rev-parse", "HEAD") != attempt["base_sha"]
                    or (git(work, "status", "--porcelain") and not (family == "codex" and native_host.preserved_checkout(
                        work, attempt["base_sha"], attempt["scope"], report)))):
                raise GoalError("blocked_delivery_assignment_changed")
            if not native_host.completed_blocker(checkout, family, delivery, attempt):
                raise GoalError("blocked_delivery_worker_unconfirmed")
            aid = attempt["attempt_id"]
            if attempt["status"] == "assigned":
                command("decision.request", aid + ":blocker", attempt["worker_id"], attempt_id=aid,
                        generation=attempt["generation"], task_id=attempt["task_id"],
                        body=json.dumps(report.get("conflicts") or report.get("output"), ensure_ascii=False),
                        evidence_ref=report["evidence_ref"])
                command("worker.report", "report:blocked:" + aid, attempt["worker_id"], attempt_id=aid,
                        generation=attempt["generation"], task_id=attempt["task_id"], outcome="blocked",
                        evidence_ref=report["evidence_ref"])
            resumable.add(aid)
        state = snapshot()
    for attempt in workers.latest(state).values():
        decisions = [d for d in state["decisions"] if d["attempt_id"] == attempt["attempt_id"]]
        if attempt["status"] == "blocked" and decisions:
            if decisions[-1]["status"] == "pending":
                raise GoalError("worker_blocked:" + attempt["task_id"] + ":" + decisions[-1]["decision_id"])
            resumable.add(attempt["attempt_id"])
    caps = host.call(checkout, {"action": "capabilities"}, family=family)
    if caps.get("status") in ("unknown", "failed"):
        failure = "host_capabilities_unavailable:" + str(caps.get("reason"))
        if state.get("planning_pending") and state.get("planning_error") != failure:
            with store.transaction(path, True) as db:
                pending = store.current_state(db, goal)
                pending["planning_error"] = failure
                store.append_event(db, "goal.planning_blocked", dict(goal_id=goal, actor=lead,
                                   operation_id=str(uuid4()), reason=failure), pending, {})
        raise GoalError(failure)
    if state.get("planning_pending"):
        from .ownership import advise_migration
        advise_migration(git_common)
        selected, reason = choice(request, git_common, caps, "high")
        planning_request = request["request"]
        if delivery:
            planning_request += ("\n허용 편집 범위 " + json.dumps(delivery["scope"], ensure_ascii=False)
                                 + "\n제품 구현과 기능 검증은 한 implement 작업에 배정할 수 있습니다. 독립 판단이 필요한 작업만 추가하세요. "
                                 "테스터의 보호 테스트는 구현자 범위에서 제외하고 실제 선후 관계를 지정하세요.")
        packet = dict(action="plan", request=planning_request, goal_id=goal, requested=selected,
                      model_reason=reason, knowledge=state.get("knowledge_context", {}), verification_plan_version=1)
        product_plan = delivery and family in DELIVERY_PLAN_HOSTS
        if product_plan:
            packet.update(delivery_plan=True, plan_attempt=1)
        if single_repo:
            packet.update(single_repo=True, verification_plan_version=2, plan_attempt=1,
                          plan_generation=state.get("plan_generation", 0))
        for attempt in (1, 2):
            plan = host.call(checkout, packet, family=family)
            if plan.get("status") in ("unknown", "failed"):
                raise GoalError("host_plan_unavailable:" + str(plan.get("reason")))
            tasks, edges = plan.get("tasks"), plan.get("dependencies")
            try:
                plan_graph(tasks, edges)
                for task in tasks:
                    if not task["scope"]:
                        task.setdefault("pr_unit", None)
                if plan.get("verification_plan_version") == 1 and any(
                        task["scope"] and task["status"] != "cancelled" and "verification_argv" not in task for task in tasks):
                    raise GoalError("missing_planned_verification_argv")
                if single_repo and plan.get("verification_plan_version") == 2:
                    for task in tasks:
                        if "verification_argv" in task:
                            raise GoalError("legacy_verification_argv_in_project_plan:" + task["task_id"])
                        if task["scope"] and task["status"] != "cancelled" and not task.get("project_checks"):
                            raise GoalError("missing_project_checks:" + task["task_id"])
                if product_plan:
                    validate_delivery_plan(tasks, edges)
                if any("notice_task" in task for task in tasks):
                    raise GoalError("invalid_notice_recheck")
            except GoalError as exc:
                if attempt == 2 and single_repo:
                    with store.transaction(path, True) as db:
                        pending = store.current_state(db, goal)
                        pending.update(planning_error=str(exc), planning_receipt=plan.get("receipt_dir"),
                                       plan_generation=packet["plan_generation"] + 1)
                        store.append_event(db, "goal.planning_blocked", dict(goal_id=goal, actor=lead,
                                           operation_id=str(uuid4()), reason=str(exc)), pending, {})
                if attempt == 2 or not (single_repo or product_plan or plan.get("verification_plan_version") == 1):
                    raise
                if single_repo:
                    from .orca_host import PROJECT_CHECK_PLAN
                    instruction = PROJECT_CHECK_PLAN
                else:
                    instruction = "편집 작업마다 verification_argv를 지정하세요."
                    if product_plan:
                        instruction += " 보호 기준 작업의 role은 tester로 지정하세요."
                packet = dict(packet, plan_attempt=2, request=planning_request +
                              "\n앞선 계획의 구조 오류 " + str(exc) + "\n" + instruction)
            else:
                break
        routes = array(plan.get("finding_routes", []))
        ids = {t["task_id"] for t in tasks}
        for route in routes:
            fields(route, ("sender", "recipient"))
            text(route["sender"])
            text(route["recipient"])
            if route["sender"] == route["recipient"] or not set(route.values()) <= ids:
                raise GoalError("invalid_finding_route")
        for index, task in enumerate(tasks):
            if task.get("pr_unit") and any(other.get("pr_unit") == task["pr_unit"] and
                    workers.overlaps(other["scope"], task["scope"]) for other in tasks[:index]):
                raise GoalError("overlapping_review_scope")
        if not tasks:
            raise GoalError("empty_plan")
        for task in tasks:
            for key in ("name", "role", "complexity", "deliverable", "verification"):
                text(task.get(key))
            if task.get("complexity") not in worker_config.TIERS or "pr_unit" not in task:
                raise GoalError("invalid_plan_detail")
            if "model" in task:
                choice(request, git_common, caps, task["complexity"], task)
            if bool(task["scope"]) != bool(task["pr_unit"]):
                raise GoalError("invalid_review_scope")
            if delivery and not workers.within(task["scope"], delivery["scope"]):
                raise GoalError("outside_delivery_scope")
            for root in task["scope"]:
                workers.path_parts(root)
        initial = source_state(checkout, pinned_knowledge=True)
        with store.transaction(path, True) as db:
            common = dict(goal_id=goal, actor=lead, criteria=[])
            roots = sorted({root for task in tasks for root in task["scope"]})
            store.mutate(db, "plan.revise", dict(common, operation_id="plan", expected_revision=1,
                                                 tasks=tasks, dependencies=edges, reason="요청에 대한 실행 계획"))
            state = store.current_state(db, goal)
            state.pop("planning_error", None)
            state.pop("planning_receipt", None)
            if family in ("claude", "codex"):
                state["planner_session_id"] = plan.get("session_id")
            state.update(scope=roots, planning_pending=False, initial_source=initial, capabilities=caps,
                         finding_routes=routes)
            store.append_event(db, "goal.run_started", dict(goal_id=goal, actor=lead, operation_id="run"),
                               state, {})
    if plan_only:
        return dict(goal_id=goal, tasks=state["tasks"], dependencies=state["dependencies"],
                    knowledge=state["knowledge_context"], revision=state["revision"])
    checked_at = time.monotonic()
    preflighted = set()
    while True:
        state = snapshot()
        current = workers.latest(state)
        planned = [t for t in state["tasks"] if t["status"] != "cancelled"]
        rechecks = {k for k, a in current.items() if workers.needs_recheck(state, a, current)}
        review_predecessors = set()
        if not delivery:
            waiting = {t["task_id"] for t in planned
                       if current.get(t["task_id"], {}).get("status") != "completed" or t["task_id"] in rechecks}
            review_predecessors = {edge["predecessor"] for edge in state["dependencies"]
                                   if edge["successor"] in waiting and "required_ref" not in edge}
            # 구버전에서 먼저 완료된 작업의 결과도 후속 배정 전 확인한다.
            for task in planned:
                a = current.get(task["task_id"], {})
                if task["pr_unit"] and task["task_id"] in review_predecessors and a.get("status") == "completed":
                    review_units.ensure_result_check(checkout, path, state, task, a)
            prepare_units(checkout, path, state, current, planned, request.get("draft_approvals", []))
        if not rechecks and all(current.get(t["task_id"], {}).get("status") == "completed" for t in planned):
            if single_repo:
                unhandled = [t for t in planned if workers.pending_notices(state, t["task_id"])]
                reviews = state.get("review_units", {})
                if any(project_review.queue_notice_review(path, goal, t["task_id"], current[t["task_id"]]["attempt_id"])
                       for t in unhandled if current[t["task_id"]]["attempt_id"] not in reviews):
                    continue
                if unhandled:
                    pending = [reviews[current[t["task_id"]]["attempt_id"]]["review_id"] for t in unhandled
                               if current[t["task_id"]]["attempt_id"] in reviews]
                    if pending:
                        return review_wait(state, pending)
                    raise GoalError("required_notice_pending")
                final_review = project_review.combined_review(path, checkout, goal)
                if final_review and final_review["status"] != "applied":
                    return review_wait(snapshot(), [final_review["review_id"]])
                state = snapshot()
            break
        with store.transaction(path, False) as db:
            busy = sum(workers.holds_resources(a) for a in store.project_attempts(db))
        if len(current) < len(planned) and time.monotonic() - checked_at >= 2:
            fresh = host.call(checkout, {"action": "capabilities"}, family=family)
            if fresh.get("status") in ("unknown", "failed"):
                raise GoalError("host_capabilities_unavailable")
            if caps.get("occupancy_source") and "available_slots" not in fresh:
                raise GoalError("host_occupancy_unconfirmed")
            if fresh != caps:
                with store.transaction(path, True) as db:
                    updated = store.current_state(db, goal)
                    updated["capabilities"] = fresh
                    store.append_event(db, "host.capabilities", dict(goal_id=goal, actor=lead,
                                       operation_id=str(uuid4())), updated, {})
            caps = fresh
            checked_at = time.monotonic()
        limits = [caps[k] for k in ("slots", "resource_slots") if k in caps]
        for limit in limits:
            integer(limit)
        free = max(0, min(limits, default=len(planned)) - busy)
        if "available_slots" in caps:
            integer(caps["available_slots"])
            free = min(free, caps["available_slots"])
        advanced = False
        waiting_reviews = []
        for task in ([] if single_repo else planned):
            argv = task.get("verification_argv")
            attempt = current.get(task["task_id"], {})
            if (not task["scope"] or argv is None or
                    ("launch_key" in attempt and task["task_id"] not in rechecks
                     and attempt["attempt_id"] not in resumable)):
                continue
            head = changes.git(checkout, "rev-parse", "HEAD").decode().strip() if delivery else state["base_sha"]
            key = (state["revision"], head, tuple(argv))
            if key in preflighted:
                continue
            try:
                verified = review_environment.preflight(checkout, head, argv)
            except GoalError as exc:
                with store.transaction(path, True) as db:
                    latest = store.current_state(db, goal)
                    store.append_event(db, "review.preflight_blocked", dict(goal_id=goal, actor=lead,
                                       operation_id=str(uuid4())), latest,
                                       dict(task_id=task["task_id"], head_sha=head, command=argv, error=str(exc)))
                raise
            with store.transaction(path, True) as db:
                latest = store.current_state(db, goal)
                store.append_event(db, "review.preflight_passed", dict(goal_id=goal, actor=lead,
                                   operation_id=str(uuid4())), latest, dict(task_id=task["task_id"], check=verified))
            preflighted.add(key)
        recipients = {r["recipient"] for r in state.get("finding_routes", [])}
        for task in sorted(planned, key=lambda t: (t["task_id"] not in recipients, -t["priority"])):
            key = task["task_id"]
            attempt = current.get(key)
            retry_blocker = attempt and attempt["attempt_id"] in resumable
            if not attempt or key in rechecks or retry_blocker:
                if delivery and not single_repo and any(a["status"] == "assigned" for a in workers.latest(snapshot()).values()):
                    continue
                if single_repo and any(workers.overlaps(task["scope"], l["scope"])
                                       for l in state.get("additional_leads", {}).values()):
                    continue
                if not free or workers.plan_block(state, task, current):
                    continue
                tier = "high" if task["role"] == "accept" else task["complexity"]
                selected, reason = choice(request, git_common, caps, tier, task)
                predecessors = [e["predecessor"] for e in state["dependencies"] if e["successor"] == key]
                inputs = {k: current[k]["host_receipt"]["output"] for k in predecessors}
                notes = workers.pending_notes(state, task.get("notice_task", key))
                generation = 0
                if attempt:
                    generation = attempt["generation"]
                    inputs["previous_blocker" if retry_blocker else "previous_result"] = attempt["host_receipt"]["output"]
                    inputs["previous_evidence"] = attempt["host_receipt"]["evidence_ref"]
                    if retry_blocker:
                        inputs["lead_decisions"] = [d["response"] for d in state["decisions"]
                                                     if d["attempt_id"] == attempt["attempt_id"] and d["status"] == "resolved"]
                        if "proposal_ref" in attempt["host_receipt"]:
                            inputs["proposal_ref"] = attempt["host_receipt"]["proposal_ref"]
                            inputs["proposal_sha256"] = attempt["host_receipt"].get("proposal_sha256")
                            inputs["proposal_attempt"] = attempt["attempt_id"]
                            inputs["proposal_index"] = attempt["host_receipt"].get("proposal_index")
                disputes = [d for d in state["decisions"] if key == "review-" + d.get("attempt_id", "")]
                if disputes:
                    inputs["disputes"] = [{k: d[k] for k in ("decision_id", "body", "evidence_ref")}
                                          for d in disputes]
                context = dict(knowledge=state.get("knowledge_context", {}), request=request["request"], requested=selected, model_reason=reason,
                               inputs=inputs, notes=notes, name=task["name"], resource_limits=limits, verification=task["verification"],
                               deliverable=task["deliverable"], pr_unit=task["pr_unit"],
                               recipients=sorted({e["successor"] for e in state["dependencies"] if e["predecessor"] == key}
                                                 | {r["recipient"] for r in state.get("finding_routes", []) if r["sender"] == key}),
                               sharing_rule="수신자의 판정에 영향을 주는 발견만 파일·행 근거와 공유하세요.")
                if "verification_argv" in task:
                    context["verification_argv"] = task["verification_argv"]
                for field in ("workspace", "notice_task"):
                    if field in task:
                        context[field] = task[field]
                try:
                    command("task.claim", f"claim:{key}:{generation}", task_id=key, role=task["role"],
                            scope=task["scope"], worker_id=goal + "/" + key,
                            base_sha=(changes.git(checkout, "rev-parse", "HEAD").decode().strip() if delivery else state["base_sha"]),
                            expected_generation=generation, lead_generation=1, completion=task["verification"],
                            prior_evidence=predecessors, context=context)
                except GoalError as exc:
                    if str(exc) in ("ownership_conflict", "resource_limit", "additional_lead_scope"):
                        continue
                    raise
                attempt = workers.latest(snapshot())[key]
                free -= 1
            if attempt["status"] == "assigned" and "launch_key" not in attempt:
                aid = attempt["attempt_id"]
                started = command("worker.launch", "launch:" + aid, attempt_id=aid, generation=attempt["generation"],
                                  launch_key=aid, lead_generation=1)
                advanced |= started["launch_status"] != "waiting_capacity"
        for attempt in workers.latest(snapshot()).values():
            if attempt["status"] != "assigned" or "launch_key" not in attempt:
                continue
            aid = attempt["attempt_id"]
            token = dict(attempt_id=aid, generation=attempt["generation"])
            observed = attempt if attempt["launch_status"] == "completed" else command(
                "worker.reconcile", str(uuid4()), **token, lead_generation=1, launch_key=aid)
            if observed["launch_status"] == "failed":
                raise GoalError("worker_failed:" + attempt["task_id"] + ":" + str(observed["host_receipt"].get("reason", "failed")))
            if observed["launch_status"] != "completed":
                continue
            report = observed["host_receipt"]
            observed_attempt = workers.latest(snapshot())[attempt["task_id"]]
            if observed_attempt.get("message_warning") or observed_attempt.get("message_error"):
                # 손상된 메시지는 원본 영수증에 남기고 작업 산출물을 계속 판정한다.
                report = dict(report, applied_notes=[], ignored_notes=[], findings=[])
            needs_decision = report.get("conflicts") and (attempt["scope"] or any(
                attempt["task_id"] == "review-" + d["attempt_id"] for d in state["decisions"]))
            if report.get("outcome") == "blocked" or needs_decision:
                decision = command("decision.request", aid + ":blocker", attempt["worker_id"], **token,
                                   task_id=attempt["task_id"], body=json.dumps(report.get("conflicts") or report.get("output"), ensure_ascii=False),
                                   evidence_ref=report["evidence_ref"])
                command("worker.report", "report:blocked:" + aid, attempt["worker_id"], **token,
                        task_id=attempt["task_id"], outcome="blocked", evidence_ref=report["evidence_ref"])
                reason = "worker_decision_required:" if needs_decision else "worker_blocked:"
                raise GoalError(reason + attempt["task_id"] + ":" + decision["decision_id"])
            if report.get("conflicts"):
                disputed = attempt["task_id"]
                command("decision.request", aid + ":conflict", attempt["worker_id"], **token,
                        task_id=disputed, body=json.dumps(report["conflicts"], ensure_ascii=False),
                        evidence_ref=report["evidence_ref"])
                pending = snapshot()
                reviewer = "review-" + aid
                if not any(t["task_id"] == reviewer for t in pending["tasks"]):
                    review = dict(task_id=reviewer, name="상충 근거 재판정", scope=[], priority=1,
                                  status="planned", role="accept", complexity="high", pr_unit=None,
                                  deliverable="상충 사례의 수정 판정을 반영한 산출물",
                                  verification="입력 중 상충 사례만 원본과 대조하고 판정 근거를 명시하세요. "
                                               "확정된 부분은 보존하여 output에 전체 결과를 반환하세요.")
                    edges = [{**e, "predecessor": reviewer} if e["predecessor"] == disputed else e
                             for e in pending["dependencies"]]
                    edges.append(dict(predecessor=disputed, successor=reviewer))
                    command("plan.revise", aid + ":review", expected_revision=pending["revision"],
                            criteria=pending["criteria"], tasks=[*pending["tasks"], review], dependencies=edges,
                            reason="워커가 보고한 상충 근거만 독립 재판정")
            elif report.get("outcome") != "completed":
                raise GoalError("missing_worker_result")
            if "output" not in report:
                raise GoalError("missing_worker_result")
            previous = attempt["context"]["inputs"].get("previous_result")
            if (attempt["generation"] > 1 and attempt["context"]["notes"] and
                    isinstance(previous, dict) and len(previous) > 1):
                output = report["output"]
                if not isinstance(output, dict):
                    raise GoalError("unscoped_recheck")
                missing = object()
                changed = {k for k in previous.keys() | output.keys() if previous.get(k, missing) != output.get(k, missing)}
                affected = {k for note in report.get("applied_notes", []) for k in array(note.get("affected_keys", []))}
                if not changed <= affected:
                    raise GoalError("unscoped_recheck")
            if delivery and (report.get("session_id") == delivery["lead"] or any(
                    a.get("session_id") == report.get("session_id") for a in current.values()
                    if a["task_id"] != attempt["task_id"])):
                raise GoalError("independent_delivery_roles_required")
            if delivery and not single_repo and family in DELIVERY_PLAN_HOSTS and not attempt["scope"]:
                from .delivery import ensure_work, git
                work = ensure_work(delivery)
                if git(work, "rev-parse", "HEAD") != attempt["base_sha"] or git(work, "status", "--porcelain"):
                    raise GoalError("read_only_delivery_changed")
            if single_repo and attempt["scope"]:
                item = project_review.prepare(path, delivery, observed_attempt)
                latest = snapshot()
                if not project_review.review_ready(latest, observed_attempt):
                    waiting_reviews.append(item["review_id"])
                    continue
            elif delivery and attempt["scope"]:
                from .delivery import commit, ensure_work, git
                work = ensure_work(delivery)
                sha = report.get("result_sha")
                location = report if report.get("worktree") else report.get("output")
                if (not isinstance(location, dict) or Path(location.get("worktree", "")).resolve() != work
                        or location.get("branch") != delivery["feature_branch"] or not sha):
                    raise GoalError("worker_delivery_unverified")
                changes.scope_check(work, attempt["base_sha"], sha, attempt["scope"])
                if git(work, "rev-parse", "HEAD") != sha:
                    raise GoalError("worker_head_changed")
                task = workers.find(state["tasks"], "task_id", attempt["task_id"])
                argv = review_units.reported_argv(state, task, observed_attempt)
                prior = snapshot().get("delivery_review_checks", {}).get(aid)
                if not prior and ("verification_argv" in task or report["verification"].get("pending") is True):
                    contributors = [dict(task_id=task["task_id"], attempt_id=aid, head_sha=sha)]
                    with changes.pin_refs(work, {"refs/heads/" + delivery["feature_branch"]: sha}):
                        (check,) = review_units.run_review(work, snapshot(), aid, contributors, sha, [argv], owner=goal)
                    with store.transaction(path, True) as db:
                        latest = store.current_state(db, goal)
                        latest.setdefault("delivery_review_checks", {})[aid] = check
                        review_units.finish_approvals(latest, [check])
                        store.append_event(db, "review.delivery_checked", dict(goal_id=goal, actor=lead,
                                           operation_id=str(uuid4())), latest, dict(attempt_id=aid, check=check))
                if attempt["role"] == "implement" or delivery.get("number"):
                    commit(delivery)
            if not delivery and attempt["scope"] and attempt["task_id"] in review_predecessors:
                latest = snapshot()
                task = workers.find(latest["tasks"], "task_id", attempt["task_id"])
                review_units.ensure_result_check(checkout, path, latest, task, observed_attempt)
            actor = attempt["worker_id"]
            target = dict(task_id=attempt["task_id"], **token)
            for decision in state["decisions"]:
                if attempt["task_id"] == "review-" + decision["attempt_id"] and decision["status"] == "pending":
                    command("decision.resolve", aid + ":resolve", lead_generation=1,
                            decision_id=decision["decision_id"], body=json.dumps(report["output"], ensure_ascii=False),
                            evidence_ref=report["evidence_ref"])
            command("worker.report", "report:" + aid, actor, **target, outcome="completed",
                    evidence_ref=report["evidence_ref"])
            advanced = True
        if not advanced:
            latest = snapshot()
            if single_repo and not any(workers.holds_resources(a) for a in workers.latest(latest).values()):
                if waiting_reviews:
                    return review_wait(latest, waiting_reviews)
                if latest.get("additional_leads") and any(not current.get(t["task_id"]) and any(
                        workers.overlaps(t["scope"], l["scope"]) for l in latest["additional_leads"].values()) for t in planned):
                    raise GoalError("additional_lead_review_required")
            if free and not any(a["status"] == "assigned" for a in current.values()) and any(
                    workers.pending_notices(state, k) for k in current):
                raise GoalError("unresolved_notes")
            time.sleep(1)
    if state.get("initial_source") and not state["scope"]:
        initial = state["initial_source"]
        current_source = source_state(checkout, pinned_knowledge="project_settings" in initial)
        if current_source.get("knowledge_mode") != initial.get("knowledge_mode") and "project_settings" in current_source:
            # 모드 전환으로 설치한 지침 사본과 연결 설정 이외의 변경은 여전히 거부한다.
            initial = {k: v for k, v in initial.items() if k not in ("knowledge_mode", "full_status")}
            current_source = {k: v for k, v in current_source.items() if k not in ("knowledge_mode", "full_status")}
        if delivery:
            from .delivery import ensure_work, git
            if git(ensure_work(delivery), "rev-parse", "HEAD") != state["base_sha"]:
                raise GoalError("source_state_changed")
            initial = {k: v for k, v in initial.items() if k != "refs_digest"}
            current_source.pop("refs_digest", None)
        if current_source != initial:
            raise GoalError("source_state_changed")
    if any(d["status"] == "pending" for d in state["decisions"]):
        raise GoalError("unresolved_decisions")
    if any(workers.pending_notices(state, t["task_id"]) for t in planned):
        raise GoalError("unresolved_notes")
    if delivery and delivery.get("checkpoints"):
        from . import validation
        manual = validation.delivery_checkpoints(checkout, path, goal, lead, delivery["checkpoints"])
        if manual:
            return dict(goal_id=goal, status="waiting_user", checks=manual)
    predecessors = {e["predecessor"] for e in state["dependencies"]}
    outputs = {k: a["host_receipt"]["output"] for k, a in current.items() if k not in predecessors}
    materials = [m for m in state.get("review_units", {}).values() if not single_repo or m["status"] == "applied"]
    pins = {m["local_ref"]: m["head_sha"] for m in materials}
    if single_repo and materials:
        pinned = changes.tip(checkout, state["target_ref"])
        if any(not project_review.ancestor(checkout, m.get("applied_sha", m["head_sha"]), pinned)
               for m in materials if m["status"] == "applied"):
            raise GoalError("stale_review_ref")
        pins[state["target_ref"]] = pinned
        from .delivery import commit
        commit(delivery)
    elif pins:
        pins[state["target_ref"]] = state["base_sha"]
    result = dict(goal_id=goal, output=next(iter(outputs.values())) if len(outputs) == 1 else outputs,
                  evidence={k: a["host_receipt"]["evidence_ref"] for k, a in current.items()},
                  pr_materials=materials)
    warnings = [{"task_id": a["task_id"], "reason": a.get("message_warning") or a.get("message_error"),
                 "evidence_ref": a["host_receipt"].get("evidence_ref")}
                for a in state["attempts"] if a.get("message_warning") or a.get("message_error")]
    if warnings:
        result["message_warnings"] = warnings
    with (changes.pin_refs(checkout, pins) if pins else nullcontext()), store.transaction(path, True) as db:
        latest = store.current_state(db, goal)
        workers.require_lead(latest, dict(actor=lead, lead_generation=1))
        if any(latest.get(k) != state.get(k) for k in ("revision", "notes", "attempts", "decisions", "review_units")):
            raise GoalError("run_state_changed")
        detail = state.get("knowledge_context", {}).get("refresh_detail")
        if detail:
            result["knowledge_refresh_detail"] = detail
        if latest.get("run_result") != result:
            latest.update(run_result=result, status="closed")
            store.append_event(db, "goal.run_completed", dict(goal_id=goal, actor=lead,
                               operation_id=str(uuid4())), latest, {"status": "closed"})
    return result
