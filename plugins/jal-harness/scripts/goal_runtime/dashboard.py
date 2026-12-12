"""선택한 목표의 사건과 스냅숏을 대시보드 조회 형식으로 투영한다."""
from datetime import datetime, timezone
from functools import lru_cache
from threading import Lock
import json
from pathlib import Path
import re

from . import changes, store, workers, knowledge_review
from .knowledge import strings
from .plan import GoalError

ASSETS = Path(__file__).with_name("dashboard_assets")
DEMO = json.loads((ASSETS / "demo.json").read_text(encoding="utf8"))

OPERATIONS = {
    "change.prepared": ("PR", "검증된 검토 단위 준비"),
    "change.draft": ("PR", "검토 초안 게시"),
    "goal.run_completed": ("계획", "실행 결과 확정"), "goal.run_started": ("계획", "실행 시작"),
    "goal.open": ("계획", "목표 등록"), "goal.close": ("계획", "목표 종료"),
    "plan.revise": ("계획", "계획 변경"), "task.claim": ("배정", "작업 배정"),
    "task.handoff": ("배정", "담당 인계"), "lead.transfer": ("판단", "리드 인계"),
    "worker.host_intent": ("실행", "호스트 확인 요청"), "worker.launch": ("실행", "시작 결과"),
    "worker.reconcile": ("실행", "실행 상태 대조"), "worker.host_observed": ("실행", "호스트 관측"),
    "worker.report": ("실행", "워커 결과 보고"), "note.publish": ("노트", "노트 발행"),
    "note.read": ("노트", "노트 읽음"), "note.respond": ("노트", "노트 응답"),
    "notice.publish": ("노트", "공지 발행"), "review.notice": ("검토", "필수 공지 판정"),
    "decision.request": ("판단", "리드 판단 요청"), "decision.resolve": ("판단", "판단 완료"),
    "change.intent": ("PR", "병합 요청 접수"), "change.dispatch": ("PR", "병합 실행 요청"),
    "change.merge": ("PR", "병합 결과"), "change.reconcile": ("PR", "병합 대조"),
    "change.observed": ("PR", "병합 상태 확인"), "criterion.report": ("외부 검증", "기준 판정"),
    "check.request": ("외부 검증", "검사 요청"), "check.report": ("외부 검증", "검사 판정"),
    "check.start": ("외부 검증", "검사 시작"), "check.reserve": ("외부 검증", "장비 예약"),
    "check.reconciled": ("외부 검증", "장비 상태 대조"),
    "knowledge.observe": ("지식", "관찰 기록"), "knowledge.candidate": ("지식", "후보 검토"),
}


def waits():
    return dict(lead=0, oldest_lead_seconds=0, environment=0, unknown=0, user=0)


def place(team, worker_id, cursor, time, group, **details):
    worker = team.setdefault(worker_id, dict(worker_id=worker_id, history=[]))
    if worker.get("group") != group or worker.get("attempt_id") != details.get("attempt_id"):
        worker["history"].append(dict(cursor=cursor, time=time, group=group,
                                      attempt_id=details.get("attempt_id")))
    worker.update(group=group, **details)


def demo_view(goal, cursor):
    if goal != "FBX-01":
        raise GoalError("goal_not_found")
    end = len(DEMO) if cursor is None else cursor
    if not 1 <= end <= len(DEMO):
        raise GoalError("cursor_not_found")
    team, activity, chart = {}, [], []
    prs = 0
    notes = []
    queue = waits()
    roles, checks = {}, {}
    for seq, event in enumerate(DEMO[:end], 1):
        t = event["time"]
        for role, ids in event.get("roles", {}).items():
            roles.update(dict.fromkeys(ids, role))
        for group, ids in event["moves"].items():
            for wid in ids:
                task = {"license_wait": "verification", "idle": "미배정"}.get(group, group)
                place(team, wid, seq, t, group, role=roles[wid], task_id=task, attempt_id=None,
                      last_checked_at=t)
        records = event["records"]
        prs += len(records.get("goal_pr_merged", [])) + len(records.get("default_merged", []))
        notes.extend(dict(note_id=n, body=event["detail"]) for n in records.get("note", []))
        activity.append(dict(cursor=seq, time=t, kind=event["kind"], title=event["title"],
                             detail=" · ".join([event["detail"], *sum(records.values(), [])])))
        chart.append(dict(cursor=seq, pr=prs, note=len(notes)))
        for title, status in event.get("checks", {}).items():
            checks[title] = dict(title=title, status=status, evidence=activity[-1]["detail"])
        queue["lead"] = event.get("lead_wait", queue["lead"])
    queue["environment"] = sum(w["group"] == "license_wait" for w in team.values())
    return dict(goal_id=goal, title="FBX 왕복 검증", target_ref="goal/fbx", final_ref="main",
                lead="리드", cursor=end, latest=len(DEMO), workers=list(team.values()), activity=activity,
                criteria=list(checks.values()), criteria_passed=sum(c["status"] == "통과" for c in checks.values()),
                criteria_total=len(checks), merged_pr_count=prs,
                notes=notes, note_count=len(notes), chart=chart, waits=queue)


def station(a):
    host = a["launch_status"]
    if host == "lost":
        return "unknown"
    if host in ("missing", "pending", "unconfirmed"):
        return "unconfirmed"
    if host in ("completed", "failed"):
        return "host_" + host
    if a["status"] != "assigned":
        return a["status"]
    return "task:" + a["task_id"] if host == "running" else "assigned"


def event_detail(meta, req, state):
    # 원문·호스트 응답·외부 경로는 직렬화하지 않고 공개 식별자만 투영한다.
    result = meta.get("result", {})
    fields = {**req, **result}
    names = {"actor": "기록자", "task_id": "작업", "attempt_id": "시도", "worker_id": "워커",
             "note_id": "노트", "decision_id": "판단", "criterion_id": "기준", "target_sha": "대상 커밋",
             "outcome": "판정", "launch_status": "호스트", "status": "상태"}
    parts = [f"{label} {fields[key]}" for key, label in names.items() if fields.get(key)]
    if meta["kind"] == "plan.revise":
        parts.append(f"계획 {state['revision']}판 · 필수 기준 {sum(c['required'] for c in state['criteria'])}개")
        parts.append(req["reason"])
    if req.get("evidence_ref"):
        parts.append("근거 참조 등록 · 파일 열람 제한")
    if meta["kind"].startswith("note."):
        note = next((n for n in state.get("notes", []) if n["note_id"] == fields.get("note_id")), {})
        for r in note.get("recipients", []):
            status = {"delivered": "전달", "read": "읽음", "resolved": "응답"}.get(r["status"], r["status"])
            parts.append(f"{r['task_id']} ({status})")
    if meta["kind"].startswith("change."):
        change = next((c for c in state.get("changes", []) if c["merge_key"] == req.get("merge_key")), {})
        pins = {"target_ref": "대상", "base_sha": "기준 커밋", "head_sha": "검토 커밋", "merge_sha": "병합 커밋"}
        parts.extend(f"{label} {change[key]}" for key, label in pins.items() if change.get(key))
        parts.append("PR #" + str(req.get("pr_id", "")))
        parts.extend("도달 " + ref for ref in change.get("reached", []))
        receipt = change.get("host_receipt", {})
        for key in ("review_version", "merged_by"):
            if receipt.get(key):
                parts.append(str(receipt[key]))
        for check in receipt.get("checks", []):
            if isinstance(check, dict):
                parts.extend(str(check[k]) for k in ("name", "status", "conclusion") if check.get(k))
    return " · ".join(parts)


def criteria(state):
    recorded = state.get("criterion_reports", [])
    runs = state.get("check_runs", [])
    # 서로 다른 트리에서 얻은 보고를 한 목표의 통과 합계로 더하지 않는다.
    tree = state.get("final_sha") or next(
        (c["merge_sha"] for c in reversed(state.get("changes", [])) if c.get("merge_sha")),
        runs[-1]["target_sha"] if runs else recorded[-1]["target_sha"] if recorded else None,
    )
    reports = {r["criterion_id"]: r for r in recorded if r["target_sha"] == tree}
    checks = []
    for criterion in state["criteria"]:
        if not criterion["required"]:
            continue
        report = reports.get(criterion["criterion_id"], {})
        definition = state.get("check_definitions", {}).get(criterion["criterion_id"])
        if definition:
            from .validation import latest
            report = latest(state, definition, tree)
        evidence = [criterion.get("method"), tree,
                    "판정 근거 등록 · 파일 열람 제한" if report else "이 시점의 판정 근거 대기"]
        checks.append(dict(title=criterion["criterion_id"],
                           status={"passed": "통과", "failed": "실패"}.get(report.get("outcome"), "대기"),
                           evidence=" · ".join(filter(None, evidence))))
    return checks


@lru_cache(maxsize=16)
def projection_cache(database, project, goal):
    return Lock(), {}, [], []


def extend_history(db, goal, end, team, activity, chart):
    rows = db.execute("""SELECT metadata, request, snapshot FROM events
                         WHERE goal_id=? AND sequence>? AND sequence<=? ORDER BY sequence""", (goal, len(activity), end))
    prs = chart[-1]["pr"] if chart else 0
    for row in rows:
        meta, req, state = (json.loads(item) for item in row)
        seq, t = meta["sequence"], meta["occurred_at"]
        # 이전 시도에 늦은 보고가 와도 현재 워커는 마지막 배정으로 표시한다.
        attempts = {a["worker_id"]: a for a in state.get("attempts", [])}
        for wid, a in attempts.items():
            place(team, wid, seq, t, station(a), role=a["role"], task_id=a["task_id"],
                  attempt_id=a["attempt_id"], last_checked_at=a.get("last_checked_at"),
                  assigned_at=a.get("assigned_at"))
        kind, title = OPERATIONS.get(meta["kind"], ("기타", meta["kind"]))
        previous_prs, prs = prs, state.get("merged_pr_count", 0)
        activity.append(dict(cursor=seq, time=t, kind=kind, title=title, event_id=meta["event_id"],
                             closed=meta["kind"] in ("goal.close", "goal.run_completed"),
                             confirmed_merge=prs > previous_prs,
                             detail=event_detail(meta, req, state)))
        notes = len({n["note_id"] for n in state.get("notes", [])})
        chart.append(dict(cursor=seq, pr=prs, note=notes))


def sql_view(db, goal, cursor, after=0, anchor=None):
    latest = store.latest_cursor(db, goal)
    if latest is None:
        raise GoalError("goal_not_found")
    end = latest if cursor is None else cursor
    if not 1 <= end <= latest:
        raise GoalError("cursor_not_found")
    project = db.execute("SELECT project_id FROM project").fetchone()[0]
    database = db.execute("PRAGMA database_list").fetchone()[2]
    lock, history, activities, charts = projection_cache(database, project, goal)
    state = store.current_state(db, goal) if end == latest else store.snapshot(db, goal, end)
    with lock:
        # 복원된 DB나 이전 읽기 트랜잭션은 해당 시점의 사건 ID로 확인한다.
        boundary = min(end, len(activities))
        if boundary:
            row = db.execute("SELECT metadata FROM events WHERE goal_id=? AND sequence=?", (goal, boundary)).fetchone()
            if json.loads(row[0])["event_id"] != activities[boundary-1]["event_id"]:
                history.clear()
                activities.clear()
                charts.clear()
        extend_history(db, goal, end, history, activities, charts)
        if not 0 < after <= end or activities[after-1]["event_id"] != anchor:
            after = 0
        activity, chart = activities[after:end], charts[after:end]
        t = activities[end-1]["time"]
        prs, notes = charts[end-1]["pr"], charts[end-1]["note"]
        team = {}
        for a in state.get("attempts", []):
            wid = a["worker_id"]
            team[wid] = dict(worker_id=wid, role=a["role"], task_id=a["task_id"],
                             group=station(a), attempt_id=a["attempt_id"], assigned_at=a.get("assigned_at"),
                             last_checked_at=a.get("last_checked_at"),
                             history=[h for h in history[wid]["history"] if h["cursor"] <= end])
    prepared = state.get("review_units", {}).values() or state.get("run_result", {}).get("pr_materials", [])
    reviews = [{k: m[k] for k in ("pr_unit", "base_sha", "head_sha", "url", "publication_approval_required",
                                 "review_id", "task_id", "status", "target_ref", "candidate_sha")
                if k in m} for m in prepared]
    planned = {t["task_id"]: t for t in state.get("tasks", [])}
    current = {a["task_id"]: a for a in state.get("attempts", [])}
    for worker in team.values():
        task = planned.get(worker["task_id"], {})
        attempt = current.get(worker["task_id"], {})
        observation = attempt.get("host_receipt", {})
        worker.update(name=task.get("name", worker["task_id"]), host_status=attempt.get("launch_status"),
                      session_id=attempt.get("session_id"), host_state=observation.get("host_state"),
                      progress=observation.get("progress"))
    waiting = []
    limits = [state["capabilities"][k] for k in ("slots", "resource_slots") if k in state.get("capabilities", {})]
    occupied = sum(workers.holds_resources(a) for a in state.get("attempts", []))
    for key, task in planned.items():
        if key in current or task["status"] == "cancelled":
            continue
        missing = [d["predecessor"] for d in state["dependencies"] if d["successor"] == key
                   and current.get(d["predecessor"], {}).get("status") != "completed"]
        reason = "배정 대기"
        action = "자원과 소유 범위 확인 후 배정"
        if missing:
            reason, action = "선행 " + ", ".join(missing), "선행 결과 확인 후 배정"
        elif limits and occupied >= min(limits):
            reason, action = "실행 슬롯 대기", "점유 중인 배정의 종료를 확인한 뒤 시작"
        waiting.append(dict(task_id=key, name=task.get("name", key), reason=reason, next_action=action))
    queue = waits()
    runs = state.get("check_runs", [])
    queue.update(user=sum(r["status"] == "waiting_user" for r in runs),
                 environment=sum(r["status"] == "waiting_environment" for r in runs))
    pending = [datetime.fromisoformat(d["requested_at"]) for d in state.get("decisions", [])
               if d["status"] == "pending"]
    queue.update(lead=len(pending), unknown=sum(w["group"] == "unknown" for w in team.values()))
    event_time = datetime.fromisoformat(t)
    observed_at = datetime.now(timezone.utc) if cursor is None else event_time
    if pending:
        oldest = min(pending)
        queue["event_lead_seconds"] = max(0, (event_time - oldest).total_seconds())
        queue["oldest_lead_seconds"] = max(0, (observed_at - oldest).total_seconds())
    restricted = knowledge_review.restricted_references(state)
    review = {}
    if state.get("status") == "closed":
        rows = state.get("knowledge_candidates")
        review["knowledge_candidates"] = (knowledge_review.summarize(state) if rows is None
                                          else knowledge_review.protect_sources(rows, restricted))
    checks = criteria(state)
    return dict(goal_id=goal, title=state["title"], lead=state.get("lead"), target_ref=state["target_ref"],
                final_ref=state.get("final_ref", state["target_ref"]), cursor=end, latest=latest,
                progress=workers.progress(state, t),
                observed_at=observed_at.isoformat(timespec="microseconds") if cursor is None else None,
                pr_materials=reviews, waiting_tasks=waiting, workers=list(team.values()), activity=activity, criteria=checks, chart=chart, waits=queue, history_after=after,
                criteria_passed=sum(c["status"] == "통과" for c in checks), criteria_total=len(checks),
                merged_pr_count=prs, note_count=notes, **review,
                notes=[dict(note_id=n["note_id"], body=knowledge_review.public_text(n["body"], restricted))
                       for n in state.get("notes", [])])


def note_times(db, goal):
    rows = db.execute("SELECT metadata FROM events WHERE goal_id=? AND kind='note.publish'", (goal,))
    times = {}
    for row in rows:
        event = json.loads(row[0])
        identifier = event.get("result", {}).get("note_id")
        if identifier:
            times[identifier] = event.get("occurred_at")
    return times


def public_note_text(value, restricted=()):
    if not isinstance(value, str) or not value:
        return None
    return knowledge_review.public_response(value, restricted).replace("응답 등록 · 열람 제한", "내용 열람 제한")


def public_pr_url(value):
    if isinstance(value, str) and re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d*", value):
        return value


def public_note(note, restricted=()):
    content = note.get("knowledge") or {}
    restricted = set(restricted) | set(content.get("evidence_files", []))
    result = {k: note[k] for k in ("note_id", "version", "status", "candidate_id", "source_commit",
              "submission_commit", "confirmed_at", "submitted_at", "review_status", "lead") if k in note}
    result.update(url=public_pr_url(note.get("url")),
                  validation=content.get("validation") or note.get("validation_status"),
                  **{k: public_note_text(content.get(k), restricted) for k in ("observation", "conditions", "limitations")})
    return result


def goal_progress(db, state, attempts_in_project):
    resumed = workers.resume(state, {}, attempts_in_project, [])
    attempts = [{k: a.get(k) for k in ("attempt_id", "task_id", "worker_id", "generation",
                "launch_key", "session_id", "launch_status", "last_checked_at")}
                for a in workers.latest(state).values()]
    owner = state["lead"]
    actions = [dict(reason=w["reason"], action=w.get("next_action", "goal.resume"),
                    task_id=w["task_id"], owner=owner) for w in resumed["waiting_tasks"]]
    actions.extend(dict(reason=c["status"], action=c["next_action"], run_id=c["run_id"],
                        owner=c.get("reviewer") or owner) for c in resumed["pending_checks"])
    actions.extend(dict(reason="decision_pending", action="goal.decide", owner=owner,
                        decision_id=d["decision_id"]) for d in resumed["pending_decisions"])
    actions.extend(dict(action="goal.resume", task_id=key, owner=owner) for key in resumed["ready_tasks"])
    if not actions and state.get("status") != "closed":
        actions.append(dict(action="goal.resume", owner=owner))
    latest = db.execute("SELECT metadata FROM events WHERE goal_id=? AND sequence=?",
                        (state["goal_id"], state["cursor"])).fetchone()
    event = json.loads(latest[0])
    outcome = event.get("result") or {}
    return dict(progress=workers.progress(state, event["occurred_at"]),
                actions=actions, attempts=attempts, last_result={k: event[k] for k in
                ("event_id", "kind", "occurred_at", "actor") if k in event}
                | {k: outcome[k] for k in ("status", "target_sha", "merge_sha", "exit_code") if k in outcome},
                references=dict(goal_id=state["goal_id"], cursor=state["cursor"],
                                revision=state["revision"], lead_generation=state["lead_generation"]))


def bare_work(identifier, lead=None):
    return dict(goal_id=identifier, title=identifier, lead=lead, worker_notes=[], changes=[],
                actions=[], references={})


def registered_work(checkout, listing, tasks):
    if not tasks:
        return
    work = {item["goal_id"]: item for item in listing["work"]}
    raw = changes.git(checkout, "worktree", "list", "--porcelain", "-z").decode("utf-8", "replace")
    worktrees = {}
    for block in raw.split("\0\0"):
        row = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        if "worktree" in row:
            worktrees[Path(row["worktree"]).resolve()] = row
    for task in tasks:
        key, branch, owner = (task[k] for k in ("task_id", "branch", "coordinator"))
        item = work.setdefault(key, bare_work(key, owner))
        ref = "refs/heads/" + branch
        registered = Path(task["worktree"]).resolve()
        observed = worktrees.get(registered, {})
        tip = changes.git_result(checkout, "show-ref", "--verify", "--hash", ref)
        item.update(task_id=key, branch=branch, archive_coordinator=owner, worktree=str(registered))
        item["references"]["task_id"] = key
        conflicts = []
        if "goal_id" in item["references"] and item["lead"] != owner:
            conflicts.append("goal_lead_mismatch")
        archive = task.get("archive") or {}
        removal_expected = archive.get("state") == "cleanup_pending" or archive.get("work_removed_after_preservation")
        absent = not observed and tip.returncode and not registered.exists()
        if (observed.get("branch") != ref or tip.returncode or not registered.is_dir()) and not (removal_expected and absent):
            conflicts.append("worktree_ref_unconfirmed")
        item["assignment"] = dict(status="review_required" if conflicts else "matched",
                                  recorded_ref=ref, observed_ref=observed.get("branch"),
                                  head_sha=None if tip.returncode else tip.stdout.decode().strip(),
                                  conflicts=conflicts, editing_released=bool(task.get("editing_released")))
        stage = archive_progress(task, item, checkout)
        item["archive"] = stage
        if stage:
            item["actions"].insert(0, stage["next"])
        if conflicts or not item["actions"]:
            item["actions"].insert(0, dict(action="task-status", owner=owner,
                                         reason=conflicts[0] if conflicts else "confirm_registered_session"))
    listing["work"] = list(work.values())
    listing["archives"] = [dict(task_id=key, archive=work[key]["archive"]) for key in work if work[key].get("archive")]


def archive_progress(task, item, checkout):
    record = task.get("archive") or {}
    if not record:
        return {}
    state = record["state"]
    phase = {"accepted": ("integrate", "integrate"), "push_pending": ("publish_product", "publish"),
             "submission_pending": ("submit_knowledge", "publish"), "cleanup_pending": ("cleanup", "publish"),
             "archived": ("complete", "publish")}.get(state, ("archive_status", "accept"))
    if state == "push_pending" and record.get("verified_head") != record.get("integrated"):
        phase = ("verify", "verify")
    integrated = record.get("integrated")
    base = record.get("default") or item.get("delivery", {}).get("target_branch")
    observation = None
    if integrated:
        if not base:
            base = changes.git_result(checkout, "symbolic-ref", "--short", "HEAD").stdout.decode().strip()
        if base:
            observed = changes.git_result(checkout, "merge-base", "--is-ancestor", integrated, "refs/heads/" + base)
            observation = "reachable" if not observed.returncode else "unconfirmed"
    knowledge = record.get("knowledge") or {}
    from .portfolio import reason_code
    reason = reason_code(record.get("last_error") or
                         (knowledge.get("status") if state == "submission_pending" else None))
    action, role = phase if observation != "unconfirmed" else ("confirm_product_ref", "verify")
    pending = [{key: item[key] for key in ("candidate_path", "candidate_sha256")}
               for item in knowledge.get("candidates", [])
               if item["candidate_path"] not in knowledge.get("submitted", {})]
    handoff = record.get("handoff")
    candidate_status = []
    if handoff:
        from .archive_handoff import candidates
        for candidate in candidates(handoff).values():
            entry = {key: candidate["item"][key] for key in ("candidate_path", "candidate_sha256", "note_id", "version")}
            entry.update({key: candidate[key] for key in ("status", "bundle_id", "pr") if key in candidate})
            candidate_status.append(entry)
            if candidate["status"] in ("preserved", "received", "deferred"):
                pending.append(entry)
        if any(candidate["status"] == "received" for candidate in candidate_status):
            action, role = "submission-bundle", None
        elif handoff["status"] == "submitted":
            action, role = "cleanup", "publish"
    return {k: record[k] for k in ("state", "source", "integrated", "verified_head", "product_status")
            if k in record} | dict(last_error=reason, git_observation=observation,
                knowledge_status=handoff["status"] if handoff else knowledge.get("status"),
                handoff={key: handoff[key] for key in ("bundle_id", "coordinator", "status", "pr") if key in handoff}
                if handoff else None,
                candidates=candidate_status,
                pending_candidates=pending if state == "submission_pending" else [],
                knowledge_decision=(knowledge.get("decision") or {}).get("choice"),
                next=dict(action=action, reason=reason, owner=task.get("workers", {}).get(role) or task["coordinator"]))


def catalog(db):
    if db is None:
        return dict(goals=["FBX-01"], work=[], portfolios=[])
    goals = [r[0] for r in db.execute("SELECT goal_id FROM events GROUP BY goal_id ORDER BY MIN(rowid)")]
    work = []
    restrictions = {}
    attempts_in_project = list(store.project_attempts(db))
    for goal in goals:
        state = store.current_state(db, goal)
        restricted = knowledge_review.restricted_references(state)
        for observation in state.get("observations", []):
            restricted.update(filter(None, strings(observation.get("restricted_evidence", []))))
        restrictions[goal] = restricted
        times = note_times(db, goal) if state.get("notes") else {}
        notes = [dict(note_id=n["note_id"], actor=n.get("actor"), time=n.get("created_at") or times.get(n["note_id"]),
                      body=public_note_text(n["body"], restricted)) for n in state.get("notes", [])]
        work.append(dict(goal_id=goal, title=state["title"], lead=state.get("lead"), base=state["target_ref"],
                         worker_notes=notes, status=state.get("status"), changes=[
                             {k: change.get(k) for k in ("repository", "pr_id", "merge_sha", "status")}
                             for change in state.get("changes", [])], **goal_progress(db, state, attempts_in_project)))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone():
        from .delivery import projection
        deliveries = {row[0]: json.loads(row[1]) for row in db.execute("SELECT task,document FROM deliveries")}
        work.extend(bare_work(key, deliveries[key].get("lead")) for key in sorted(deliveries.keys() - set(goals)))
        for item in work:
            record = deliveries.get(item["goal_id"])
            if record:
                row = projection(record)
                item["delivery"] = {k: row[k] for k in ("feature_branch", "target_branch", "lead", "product_pr",
                    "head_sha", "base_sha", "merge_sha", "status", "note_id", "version", "submission_status",
                    "verified_sha", "verified_by", "retry_stage", "cleanup", "publish_product",
                    "repository", "note_decision", "accepted_sha", "target_sha") if k in row}
                note = record.get("note") or row.get("completion_note") or {}
                item["delivery"]["completion_note"] = public_note(note, restrictions.get(item["goal_id"], ()))
                proof = row.get("verification_evidence") or {}
                item["delivery"]["verification_evidence"] = {k: proof[k] for k in ("sha", "exit_code") if k in proof}
    leads = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_leads'").fetchone():
        leads = [dict(row) for row in db.execute(
            "SELECT central,project,task,lead_id,host,session FROM discovery_leads ORDER BY central,project,task")]
    owners = {item["goal_id"]: item for item in work}
    for lead in leads:
        key = lead["task"]
        if key not in owners:
            owners[key] = bare_work(key, lead["lead_id"])
            work.append(owners[key])
        owners[key]["references"]["lead_registration"] = dict(lead, host_observation="unconfirmed")
        if not owners[key]["actions"] or owners[key]["lead"] != lead["lead_id"]:
            owners[key]["actions"].insert(0, dict(action="join", owner=lead["lead_id"],
                                               reason="confirm_registered_session"))
    portfolio_tables = db.execute("""SELECT 1 FROM sqlite_master
                                     WHERE name IN ('lead_portfolio', 'lead_portfolio_moves') LIMIT 1""").fetchone()
    return dict(goals=goals, work=work, portfolios=[], restrictions=restrictions,
                portfolio_records_present=bool(portfolio_tables))
