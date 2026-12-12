"""단일 저장소의 범위별 결과, 로컬 검토와 실행 근거를 기록한다."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from . import changes, delivery, host, review_units, store, validation, workers
from .plan import GoalError, fields, integer, text


CONTROL = ("goal_id", "actor", "lead_generation", "operation_id")
OPERATIONS = {
    "review.request": ("lead_id", "head_sha"),
    "review.refresh": ("review_id", "head_sha"),
    "review.checkout": ("review_id", "head_sha"),
    "review.preview": ("review_id", "head_sha", "criterion_id", "checkout", "access"),
    "review.execute": ("review_id", "head_sha", "criterion_id", "checkout", "access", "expect_plan"),
    "review.ci": ("review_id", "head_sha", "criterion_id", "job_id"),
    "review.verdict": ("review_id", "head_sha", "criterion_id", "outcome", "evidence_ref", "reason"),
    "review.notice": ("review_id", "head_sha", "note_id", "task_id", "attempt_id", "disposition",
                      "evidence_ref", "reason"),
    "review.decide": ("review_id", "head_sha", "outcome", "reason"),
    "review.apply": ("review_id", "head_sha"),
    "review.retire": ("review_id", "head_sha"),
    "review.lead.assign": ("lead_id", "scope"),
}


def git(work, *args):
    return delivery.git(work, *args)


def clean(work):
    return not changes.git(work, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")


def ancestor(work, before, after):
    return changes.git_result(work, "merge-base", "--is-ancestor", before, after).returncode == 0


def token_ref(goal, key, group):
    digest = sha256(json.dumps([goal, key]).encode()).hexdigest()
    return f"refs/jal/{group}/{digest}"


def commit_direct(work, attempt):
    aid = attempt["attempt_id"]
    markers = git(work, "log", "-1", "--format=%H", "--fixed-strings",
                  "--grep=Jal-Attempt: " + aid, attempt["base_sha"] + "..HEAD")
    if markers:
        return markers
    roots = attempt["scope"]
    raw = changes.git(work, "--literal-pathspecs", "diff", "HEAD", "--no-renames",
                      "--name-only", "-z", "--", *roots)
    raw += changes.git(work, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *roots)
    paths = sorted({p.decode("utf-8") for p in raw.split(b"\0") if p})
    if not paths or not workers.within(paths, roots):
        raise GoalError("missing_scoped_edit")
    changes.git(work, "--literal-pathspecs", "-c", "core.hooksPath=" + os.devnull,
                "add", "-A", "--", *paths)
    changes.git(work, "--literal-pathspecs", "-c", "core.hooksPath=" + os.devnull,
                "commit", "--only", "-m", attempt["context"]["name"],
                "-m", "Jal-Attempt: " + aid, "--", *paths)
    return git(work, "rev-parse", "HEAD")


def worker_checkout(row, attempt, *, create=False, main=None):
    work = main if main is not None else delivery.ensure_work(row)
    if attempt.get("context", {}).get("workspace") != "separate":
        return work, row["feature_branch"]
    suffix = attempt["attempt_id"]
    branch = row["feature_branch"] + "-worker-" + suffix
    root = work.with_name("jal-worker-" + suffix)
    if create and not root.exists():
        changes.git(work, "-c", "core.hooksPath=" + os.devnull,
                    "worktree", "add", "-b", branch, str(root), attempt["base_sha"])
    return delivery.ensure_work(dict(row, worktree=str(root), feature_branch=branch)), branch


def criteria_for(task):
    if "project_checks" in task:
        return task["project_checks"]
    return [dict(criterion_id="project", method=task["verification"], argv=task.get("verification_argv"))]


def unit(work, state, key, *, task, requester, base, head, source, direct):
    if (base == head or not ancestor(work, base, head) or
            not changes.git(work, "diff", "--no-ext-diff", "--name-only", "-z", base, head)):
        raise GoalError("invalid_review_head")
    ref = token_ref(state["goal_id"], key + ":" + head, "local-reviews")
    changes.git(work, "update-ref", ref, head)
    return dict(review_id=key, task_id=task["task_id"], requester=requester, reviewer=state["lead"],
                target_ref=state["target_ref"], source_ref=source, base_sha=base, head_sha=head,
                status="submitted", direct=direct, local_ref=ref, remote_publication=None,
                diff=["git", "diff", "--no-ext-diff", base, head], criteria=criteria_for(task),
                runs={}, verdicts={})


def prepare(path, row, attempt):
    aid, goal = attempt["attempt_id"], row["task"]
    with host.attempt_lock(path, "goal-change:" + goal, wait=True), store.transaction(path, True) as db:
        state = store.current_state(db, goal)
        items = state.setdefault("review_units", {})
        if aid in items:
            return items[aid]
        if workers.latest(state)[attempt["task_id"]]["attempt_id"] != aid:
            raise GoalError("generation_conflict")
        main = delivery.ensure_work(row)
        work, branch = worker_checkout(row, attempt, main=main)
        report = attempt["host_receipt"]
        location = report if report.get("worktree") else report.get("output")
        if (not isinstance(location, dict) or Path(location.get("worktree", "")).resolve() != work
                or location.get("branch") != branch):
            raise GoalError("worker_delivery_unverified")
        direct = work == main
        head = report.get("result_sha")
        if report.get("scoped_edit") is True and direct and state["run_host"] in ("claude", "codex", "orca"):
            head = commit_direct(work, attempt)
        validation.commit(work, head if isinstance(head, str) else "")
        if not ancestor(work, head, git(work, "rev-parse", "HEAD")) or (
                not direct and changes.tip(work, "refs/heads/" + branch) != head):
            raise GoalError("worker_head_changed")
        # 공유 브랜치의 선행 독립 커밋과 이 워커가 제출하는 diff를 분리한다.
        if direct:
            base = git(work, "rev-parse", head + "^")
        else:
            base = attempt["base_sha"]
        if direct and base != attempt["base_sha"]:
            if not ancestor(work, attempt["base_sha"], base):
                raise GoalError("worker_head_changed")
            intervening = set(git(work, "rev-list", "--first-parent", attempt["base_sha"] + ".." + base).splitlines())
            attributed = {i["head_sha"] for i in items.values() if i["direct"]}
            attributed.update(i["applied_sha"] for i in items.values() if i.get("applied_sha"))
            if not intervening <= attributed:
                raise GoalError("unattributed_parallel_commit")
        changes.scope_check(work, base, head, attempt["scope"])
        task = workers.find(state["tasks"], "task_id", attempt["task_id"])
        target = changes.tip(main, state["target_ref"])
        item = unit(main, state, aid, task=task, requester=attempt["worker_id"], base=base, head=head,
                    source="refs/heads/" + branch, direct=direct)
        item.update(attempt_id=aid, scope=attempt["scope"], target_sha=target,
                    verification_request=report.get("verification"))
        prepare_candidate(main, item)
        items[aid] = item
        event = dict(goal_id=goal, actor=state["lead"], operation_id="local-review:" + aid)
        store.append_event(db, "change.prepared", event, state, item)
        return item


def review_ready(state, attempt):
    review = state.get("review_units", {}).get(attempt["attempt_id"], {})
    return review.get("status") == "applied" and not workers.pending_notices(state, attempt["task_id"])


def checked_head(work, state, item):
    head = item["head_sha"]
    if git(work, "rev-parse", item["local_ref"]) != head:
        raise GoalError("stale_review_ref")
    target = changes.tip(work, state["target_ref"])
    if item.get("combined") and target != head:
        raise GoalError("stale_review_base")
    if item["direct"]:
        if not ancestor(work, head, target):
            raise GoalError("stale_review_ref")
        return head
    if changes.tip(work, item["source_ref"]) != head:
        raise GoalError("stale_review_head")
    if target not in (item["target_sha"], item.get("merge_intent")):
        raise GoalError("stale_review_base")
    return item.get("candidate_sha") or head


def inspect_checkout(base, checkout, head):
    work = Path(checkout)
    if not work.is_absolute() or work.resolve() != work or (
            Path(git(work, "rev-parse", "--show-toplevel")).resolve() != work or
            store.common_directory(work) != store.common_directory(base) or
            git(work, "rev-parse", "HEAD") != head or not clean(work)):
        raise GoalError("verification_checkout_mismatch")
    return work


def resolve_command(work, argv):
    if argv[0] in review_units.TEXT_CHECKS:
        return argv
    command = Path(argv[0])
    if command.is_absolute() or command.parent != Path(".") or argv[0].startswith(("./", ".\\")):
        path = work / command
        executable = str(path.resolve()) if path.is_file() else None
    else:
        executable = shutil.which(argv[0], path=os.pathsep.join(str(work / p) for p in os.get_exec_path()))
    if not executable or (os.name == "nt" and Path(executable).suffix.lower() not in (".exe", ".com")):
        return None
    return [str(Path(executable).resolve()), *argv[1:]]


def execution_plan(row, state, item, req, work):
    head = checked_head(work, state, item)
    criterion = workers.find(item["criteria"], "criterion_id", req["criterion_id"])
    argv = criterion.get("argv")
    if argv is None:
        raise GoalError("planned_verification_required")
    check_work = inspect_checkout(work, req["checkout"], head)
    if check_work == work and any(workers.holds_resources(a) and a["scope"] and
                                  a.get("context", {}).get("workspace") != "separate"
                                  for a in workers.latest(state).values()):
        raise GoalError("verification_checkout_busy")
    return dict(repository=row["repository"], checkout=req["checkout"], target_sha=head, command=argv,
                executable_argv=resolve_command(check_work, argv),
                access=req["access"], goal_id=state["goal_id"], lead=state["lead"],
                lead_generation=state["lead_generation"], revision=state["revision"],
                review_id=item["review_id"], attempt_id=item.get("attempt_id"),
                criterion_id=criterion["criterion_id"], requester=item["requester"])


def run_check(path, plan):
    work = Path(plan["checkout"])
    argv = plan["command"]
    head = plan["target_sha"]
    logdir = path.parent / "jal-goal-project-checks"
    logdir.mkdir(exist_ok=True)
    log = logdir / (uuid4().hex + ".log")
    status, code = "completed", None
    with log.open("xb") as out:
        try:
            if argv[0] in review_units.TEXT_CHECKS:
                review_units.verify_text(work, head, argv)
                code = 0
                out.write(b"Committed text comparison passed.\n")
            else:
                if plan["executable_argv"] is None:
                    raise GoalError("project_executable_unavailable")
                inspect_checkout(work, str(work), head)
                proc = subprocess.run(plan["executable_argv"], cwd=work, env=changes.git_env(work),
                                      stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                      timeout=1800, shell=False)
                code = proc.returncode
        except GoalError as exc:
            status = "waiting_environment"
            if str(exc) in ("text_check_failed", "missing_text_check_file"):
                status, code = "completed", 1
            out.write(str(exc).encode("utf-8"))
        except (OSError, subprocess.SubprocessError) as exc:
            status = "waiting_environment"
            out.write(str(exc).encode("utf-8"))
    try:
        inspect_checkout(work, str(work), head)
    except GoalError:
        status = "checkout_changed"
    with log.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    return dict(plan, source="harness_child" if argv[0] not in review_units.TEXT_CHECKS else "git_blob",
                executor=plan["lead"], exit_code=code, status=status, finished_at=workers.now(),
                log_ref=str(log), log_sha256=digest)


def verify_run(evidence, outcome):
    if not evidence or evidence["status"] != "completed":
        raise GoalError("unobserved_verification")
    if evidence["source"] == "github_ci":
        if outcome == "passed" and evidence["conclusion"] != "success":
            raise GoalError("verification_failed")
    else:
        if outcome == "passed" and evidence["exit_code"] != 0:
            raise GoalError("verification_failed")
        with Path(evidence["log_ref"]).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != evidence["log_sha256"]:
                raise GoalError("verification_log_changed")


def check_verdict(item, req):
    key = req["criterion_id"]
    workers.find(item["criteria"], "criterion_id", key)
    evidence = next((r for r in item["runs"].get(key, [])
                     if r.get("log_ref", r.get("evidence_ref")) == req["evidence_ref"]), None)
    if req["outcome"] not in ("passed", "failed", "held"):
        raise GoalError("invalid_verdict")
    if req["outcome"] != "held":
        verify_run(evidence, req["outcome"])
    return {k: req[k] for k in ("outcome", "evidence_ref", "reason", "actor", "lead_generation")}


def notice_evidence(item, evidence_ref):
    target = item.get("candidate_sha", item.get("head_sha"))
    for runs in item.get("runs", {}).values():
        for run in runs:
            if (run.get("log_ref", run.get("evidence_ref")) != evidence_ref or run.get("target_sha") != target
                    or run.get("attempt_id") != item.get("attempt_id")):
                continue
            try:
                verify_run(run, "passed")
            except (GoalError, OSError):
                continue
            return run
    return None


def missing_notices(state, item, *, tasks=None):
    if tasks is None:
        tasks = item.get("covered_tasks", [item.get("task_id")])
    current = workers.latest(state)
    target = item.get("candidate_sha", item.get("head_sha"))
    pending = []
    for key in tasks:
        attempt_id = current.get(key, {}).get("attempt_id")
        for note in workers.pending_notes(state, key):
            if note.get("required") is not True:
                continue
            entry = dict(note_id=note["note_id"], task_id=key, attempt_id=attempt_id,
                         head_sha=item.get("head_sha"), target_sha=target)
            if any(all(verdict.get(field) == value for field, value in entry.items()) and
                   verdict["lead_generation"] == state["lead_generation"] and verdict["actor"] == state["lead"] and
                   notice_evidence(item, verdict["evidence_ref"]) for verdict in item.get("notice_verdicts", [])):
                continue
            pending.append(dict(entry, reason="현재 검토 결과에 대한 필수 공지 판정과 검사 근거가 필요합니다."))
    return pending


def review_notice(state, item, req):
    key = req["task_id"]
    attempt = workers.latest(state).get(key, {})
    if (key not in item.get("covered_tasks", [item["task_id"]]) or attempt.get("attempt_id") != req["attempt_id"]
            or (item.get("attempt_id") and item["attempt_id"] != req["attempt_id"])):
        raise GoalError("notice_attempt_mismatch")
    if req["disposition"] not in ("applied", "retained"):
        raise GoalError("invalid_note_disposition")
    if not any(n["note_id"] == req["note_id"] and n.get("required") is True
               for n in workers.pending_notes(state, key)):
        raise GoalError("required_notice_not_pending")
    if not notice_evidence(item, req["evidence_ref"]):
        raise GoalError("unobserved_verification", field="evidence_ref", head_sha=item["head_sha"],
                        expected="현재 검토 SHA에서 성공했고 확인할 수 있는 검사 영수증")
    result = {k: req[k] for k in (*OPERATIONS["review.notice"], "actor", "lead_generation")}
    result.update(target_sha=item.get("candidate_sha", item["head_sha"]), recorded_at=workers.now())
    verdicts = item.setdefault("notice_verdicts", [])
    verdicts[:] = [v for v in verdicts if (v["note_id"], v["task_id"]) != (req["note_id"], key)]
    verdicts.append(result)
    return result


def decide(state, item, req):
    if req["outcome"] not in ("approved", "changes_requested", "held") or item["status"] == "applied":
        raise GoalError("invalid_review_decision")
    if req["outcome"] == "approved":
        pending = missing_notices(state, item)
        checks = [c["criterion_id"] for c in item["criteria"] if (
                item["verdicts"].get(c["criterion_id"], {}).get("outcome") != "passed" or
                item["verdicts"][c["criterion_id"]]["lead_generation"] != state["lead_generation"])]
        if pending or checks:
            raise GoalError("required_review_evidence_missing", review_id=item["review_id"], head_sha=item["head_sha"],
                            pending_notices=pending, pending_checks=checks)
        item["approved_generation"] = state["lead_generation"]
    item.update(status=req["outcome"], decision=dict(actor=req["actor"], reason=req["reason"], at=workers.now()))


def assign_lead(row, state, req, work):
    actor, roots = req["lead_id"], req["scope"]
    leads = state.setdefault("additional_leads", {})
    tasks = [t for t in state["tasks"] if t["scope"] and t["status"] != "cancelled" and workers.overlaps(roots, t["scope"])]
    reserved = workers.latest(state)
    if (actor in leads or actor == state["lead"] or not roots or not tasks or
            not workers.within(roots, row["scope"]) or any(
                workers.overlaps(roots, lead["scope"]) for lead in leads.values()) or any(
                t["task_id"] in reserved or not workers.within(t["scope"], roots) for t in tasks)):
        raise GoalError("lead_scope_conflict")
    key = token_ref(row["task"], actor, "lead").rsplit("/", 1)[-1][:24]
    branch = row["feature_branch"] + "-lead-" + key
    root = work.with_name("jal-lead-" + key)
    head = git(work, "rev-parse", "HEAD")
    # 제품 배정 전체는 기존 소유권 레코드가 보유하며 하위 범위는 같은 goal 잠금에서 배정한다.
    if root.exists() or changes.git_result(work, "show-ref", "--verify", "--quiet", "refs/heads/" + branch).returncode == 0:
        raise GoalError("lead_worktree_conflict")
    changes.git(work, "-c", "core.hooksPath=" + os.devnull,
                "worktree", "add", "-b", branch, str(root), head)
    lead = dict(lead_id=actor, scope=roots, worktree=str(root), branch=branch, base_sha=head)
    leads[actor] = lead
    return lead


def request_lead_review(work, state, req):
    lead = state.get("additional_leads", {}).get(req["lead_id"])
    if not lead or req["actor"] != lead["lead_id"]:
        raise GoalError("lead_conflict")
    root = delivery.ensure_work(dict(checkout=str(work), worktree=lead["worktree"], feature_branch=lead["branch"]))
    head = req["head_sha"]
    if git(root, "rev-parse", "HEAD") != head or not clean(root):
        raise GoalError("stale_review_head")
    changes.scope_check(root, lead["base_sha"], head, lead["scope"])
    key = token_ref(state["goal_id"], req["actor"] + ":" + head, "lead-review").rsplit("/", 1)[-1]
    items = state.setdefault("review_units", {})
    if key in items and items[key]["target_sha"] == git(work, "rev-parse", "HEAD"):
        return items[key]
    tasks = [t for t in state["tasks"] if t["scope"] and workers.within(t["scope"], lead["scope"])
             and t["status"] != "cancelled"]
    if not tasks:
        raise GoalError("missing_lead_verification_plan")
    checks = [dict(c, criterion_id=t["task_id"] + ":" + c["criterion_id"])
              for t in tasks for c in criteria_for(t)]
    target = changes.tip(work, state["target_ref"])
    item = unit(work, state, key, task=dict(task_id=key, project_checks=checks),
                requester=req["actor"], base=lead["base_sha"], head=head,
                source="refs/heads/" + lead["branch"], direct=False)
    item.update(target_sha=target, scope=lead["scope"], covered_tasks=[t["task_id"] for t in tasks])
    for other in items.values():
        if other["requester"] == req["actor"] and other["status"] != "applied":
            other["status"] = "superseded"
    items[key] = item
    return item


def integrate(path, work, req, state, item):
    if item["status"] == "applied":
        return item
    pending = missing_notices(state, item)
    if item["status"] != "approved" or item["approved_generation"] != state["lead_generation"] or pending:
        raise GoalError("local_review_approval_required", review_id=item["review_id"], head_sha=item["head_sha"],
                        pending_notices=pending)
    candidate, target = item["candidate_sha"], changes.tip(work, state["target_ref"])
    if not item["direct"] and target != candidate:
        if target != item["target_sha"] or not clean(work) or any(
                workers.holds_resources(a) for a in workers.latest(state).values()):
            raise GoalError("integration_checkout_busy_or_changed")
        if not item.get("merge_intent"):
            item["merge_intent"] = candidate
            with store.transaction(path, True) as db:
                store.append_event(db, "review.merge_intent", dict(req, operation_id=str(uuid4())), state, item)
        with changes.pin_refs(work, {item["source_ref"]: item["head_sha"], item["candidate_ref"]: candidate}):
            if changes.tip(work, state["target_ref"]) != target:
                raise GoalError("stale_review_base")
            changes.git(work, "-c", "core.hooksPath=" + os.devnull, "merge", "--ff-only", candidate)
        if git(work, "rev-parse", "HEAD") != candidate or not clean(work):
            raise GoalError("integration_checkout_changed")
    item.update(status="applied", applied_sha=candidate, applied_at=workers.now())
    if not item.get("combined"):
        for key in item.get("covered_tasks", []):
            task = workers.find(state["tasks"], "task_id", key)
            state.setdefault("lead_results", {})[key] = dict(task_id=key, scope=task["scope"], status="completed",
                attempt_id=item["review_id"], worker_id=item["requester"], generation=1, launch_status="completed",
                host_receipt=dict(output=dict(review_id=item["review_id"], result_sha=candidate),
                                  evidence_ref=item["local_ref"], source="lead_review"))
    return item


def prepare_candidate(work, item):
    target, head = item["target_sha"], item["head_sha"]
    candidate = head if item["direct"] or ancestor(work, target, head) else review_units.combine(work, target, head)
    if not item["direct"]:
        changes.scope_check(work, target, candidate, item["scope"])
    ref = item["local_ref"] + "-candidate-" + candidate
    changes.git(work, "update-ref", ref, candidate)
    item.update(candidate_sha=candidate, candidate_ref=ref)


def combined_review(path, work, goal):
    with host.attempt_lock(path, "goal-change:" + goal, wait=True), store.transaction(path, True) as db:
        state = store.current_state(db, goal)
        items = state.setdefault("review_units", {})
        included = [i for i in items.values() if i["status"] == "applied" and not i.get("combined")]
        head = changes.tip(work, state["target_ref"])
        if not included or all(i["applied_sha"] == head for i in included):
            return
        key = "combined-" + head
        if key not in items:
            checks = [dict(c, criterion_id=i["task_id"] + ":" + c["criterion_id"])
                      for i in included for c in i["criteria"]]
            item = unit(work, state, key, task=dict(task_id=key, project_checks=checks),
                        requester=state["lead"], base=state["base_sha"], head=head,
                        source=state["target_ref"], direct=True)
            item.update(combined=True, covered_tasks=[k for i in included for k in i.get("covered_tasks", [i["task_id"]])],
                        target_sha=head)
            prepare_candidate(work, item)
            items[key] = item
            store.append_event(db, "change.prepared", dict(goal_id=goal, actor=state["lead"],
                               operation_id=key), state, item)
        return items[key]


def queue_notice_review(path, goal, task_id, attempt_id):
    with host.attempt_lock(path, "goal-change:" + goal, wait=True), store.transaction(path, True) as db:
        state = store.current_state(db, goal)
        pending = workers.pending_notices(state, task_id)
        if not pending:
            return False
        key = "notice-review-" + sha256(json.dumps([attempt_id, sorted(n["note_id"] for n in pending)]).encode()).hexdigest()
        if any(t["task_id"] == key for t in state["tasks"]):
            return False
        original = workers.find(state["tasks"], "task_id", task_id)
        data = dict(original, task_id=key, name="필수 공지 적용 검토", scope=[], pr_unit=None, role="accept",
                    notice_task=task_id, workspace="shared", priority=2**31,
                    deliverable="보존된 편집 결과와 공지를 대조해 적용 또는 근거 있는 유지 판단을 남기세요.",
                    verification="실제 편집이 필요하면 결과를 보존하고 리드에게 변경 필요성을 보고하세요.")
        for field in ("verification_argv", "project_checks"):
            data.pop(field, None)
        state["tasks"].append(data)
        store.append_event(db, "notice.recheck_queued", dict(goal_id=goal, actor=state["lead"],
                           operation_id=key), state, dict(task_id=task_id, review_task_id=key))
        return True


def refresh_review(row, work, state, item, req):
    if "attempt_id" not in item or item["status"] in ("applied", "superseded"):
        raise GoalError("invalid_review_refresh")
    attempt = workers.find(state["attempts"], "attempt_id", item["attempt_id"])
    source, branch = worker_checkout(row, attempt)
    head = req["head_sha"]
    validation.commit(source, head)
    if git(source, "rev-parse", "HEAD") != head:
        raise GoalError("stale_review_head")
    base = item["base_sha"]
    if item["direct"] and head != item["head_sha"]:
        base = git(source, "rev-parse", head + "^")
        if not ancestor(source, item["head_sha"], base):
            raise GoalError("stale_review_head")
    changes.scope_check(source, base, head, item["scope"])
    task = workers.find(state["tasks"], "task_id", attempt["task_id"])
    result = unit(work, state, item["review_id"], task=task, requester=item["requester"], base=base,
                  head=head, source="refs/heads/" + branch, direct=item["direct"])
    result.update(attempt_id=attempt["attempt_id"], scope=item["scope"], target_sha=git(work, "rev-parse", "HEAD"),
                  replaces=dict(head_sha=item["head_sha"], candidate_sha=item["candidate_sha"], status=item["status"]))
    prepare_candidate(work, result)
    state["review_units"][item["review_id"]] = result
    return result


def retire_worker(row, work, state, item, invoked):
    if item["status"] != "applied" or item["direct"] or "attempt_id" not in item:
        raise GoalError("worker_cleanup_not_ready")
    attempt = workers.find(state["attempts"], "attempt_id", item["attempt_id"])
    if attempt["status"] != "completed" or attempt["launch_status"] != "completed":
        raise GoalError("worker_cleanup_not_ready")
    suffix = attempt["attempt_id"]
    root = work.with_name("jal-worker-" + suffix)
    family = state["run_host"]
    if item.get("worker_cleanup") == "complete":
        return item
    if family in ("claude", "codex"):
        from .native_host import native_directory, supervisor_stopped
        directory = native_directory(work, [family, "worker", attempt["launch_key"]])
        process = json.loads((directory / "process.json").read_bytes())
        if not process.get("start") or not supervisor_stopped(process["pid"]):
            raise GoalError("worker_session_still_active_or_unknown")
    else:
        # 종료와 경로 점유 해제를 관측하지 못한 호스트의 작업공간은 보존한다.
        raise GoalError("worker_session_still_active_or_unknown")
    if root.exists():
        source, _ = worker_checkout(row, attempt)
        if (Path(invoked).resolve().is_relative_to(source) or Path.cwd().is_relative_to(source) or
                git(source, "rev-parse", "HEAD") != item["head_sha"] or
                changes.git(source, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching")):
            raise GoalError("worker_checkout_in_use_or_dirty")
        changes.git(work, "worktree", "remove", str(source))
    inventory = changes.git(work, "worktree", "list", "--porcelain", "-z").split(b"\0")
    if root.exists() or b"branch " + item["source_ref"].encode() in inventory:
        raise GoalError("worker_cleanup_unconfirmed")
    item["worker_cleanup"] = "complete"
    return item


def execute(checkout, op, req):
    fields(req, (*CONTROL, *OPERATIONS[op]))
    for k, v in req.items():
        if k in ("lead_generation", "job_id"):
            integer(v, 1)
        elif k == "scope":
            for root in v if isinstance(v, list) else (None,):
                text(root)
                workers.path_parts(root)
        elif k == "access":
            try:
                text(v)
            except GoalError as exc:
                raise GoalError("invalid_request", field="access", expected="비어 있지 않은 문자열 (string)",
                                correction="접근 범위를 설명하는 문자열을 입력하세요.", example="read-only") from exc
        else:
            text(v)
    path = store.database_path(checkout)
    with host.attempt_lock(path, "goal-change:" + req["goal_id"], wait=True):
        with store.transaction(path, False) as db:
            state = store.current_state(db, req["goal_id"])
            row = delivery.read(db, req["goal_id"])
            if op != "review.request":
                workers.require_lead(state, req)
            elif req["lead_generation"] != state["lead_generation"]:
                raise GoalError("lead_conflict")
            prior = store.previous(db, op, req)
            if prior:
                return prior
            if state.get("status") == "closed" and op not in ("review.checkout", "review.preview", "review.retire"):
                raise GoalError("goal_closed")
        if not row or not row.get("single_repo"):
            raise GoalError("single_repo_workflow_required")
        work = delivery.ensure_work(row)
        if op == "review.lead.assign":
            result = assign_lead(row, state, req, work)
        elif op == "review.request":
            item = request_lead_review(work, state, req)
            if "candidate_sha" not in item:
                prepare_candidate(work, item)
            result = item
        else:
            item = state.get("review_units", {}).get(req["review_id"])
            if not item or item["status"] == "superseded" or (
                    op != "review.refresh" and item["head_sha"] != req["head_sha"]):
                raise GoalError("stale_review_head")
            if op == "review.refresh":
                result = refresh_review(row, work, state, item, req)
            elif op == "review.retire":
                result = retire_worker(row, work, state, item, checkout)
            elif op == "review.checkout":
                head = checked_head(work, state, item)
                root = work.with_name("jal-check-" + item["local_ref"].rsplit("/", 1)[-1][:24])
                if not root.exists():
                    changes.git(work, "-c", "core.hooksPath=" + os.devnull,
                                "worktree", "add", "--detach", str(root), head)
                result = dict(checkout=str(inspect_checkout(work, str(root), head)), target_sha=head)
            elif op in ("review.preview", "review.execute"):
                plan = execution_plan(row, state, item, req, work)
                digest = sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
                if op == "review.preview":
                    return dict(plan, plan_sha256=digest)
                if digest != req["expect_plan"]:
                    raise GoalError("verification_approval_changed")
                intent = dict(req, operation_id="review-execution:" + req["operation_id"])
                with store.transaction(path, True) as db:
                    if store.previous(db, "review.execution_intent", intent):
                        raise GoalError("project_check_unconfirmed")
                    latest = store.current_state(db, req["goal_id"])
                    store.append_event(db, "review.execution_intent", intent, latest, plan)
                result = run_check(path, plan)
                item["runs"].setdefault(req["criterion_id"], []).append(result)
            elif op == "review.ci":
                from .github_pr import verification_job
                head = checked_head(work, state, item)
                criterion = workers.find(item["criteria"], "criterion_id", req["criterion_id"])
                if "github" not in criterion:
                    raise GoalError("planned_ci_required")
                result = verification_job(work, row["repository"], head, req["job_id"], criterion["github"])
                result.update(repository=row["repository"], target_sha=head, requester=item["requester"],
                              attempt_id=item.get("attempt_id"), criterion_id=criterion["criterion_id"])
                item["runs"].setdefault(req["criterion_id"], []).append(result)
            elif op == "review.verdict":
                checked_head(work, state, item)
                if item["status"] == "applied":
                    raise GoalError("review_already_applied")
                item["verdicts"][req["criterion_id"]] = check_verdict(item, req)
                if item["status"] == "approved":
                    item["status"] = "submitted"
                result = item
            elif op == "review.notice":
                checked_head(work, state, item)
                result = review_notice(state, item, req)
            elif op == "review.decide":
                checked_head(work, state, item)
                decide(state, item, req)
                result = item
            else:
                checked_head(work, state, item)
                result = integrate(path, work, req, state, item)
        with store.transaction(path, True) as db:
            latest = store.current_state(db, req["goal_id"])
            if (latest["revision"] != state["revision"] or latest["lead_generation"] != state["lead_generation"]):
                raise GoalError("review_state_changed")
            if op in ("review.decide", "review.apply") and result.get("status") in ("approved", "applied"):
                pending = missing_notices(latest, result)
                if pending:
                    raise GoalError("required_notice_pending", pending_notices=pending)
            for section in ("review_units", "additional_leads", "lead_results"):
                if section in state:
                    latest[section] = state[section]
            return store.append_event(db, op, req, latest, result)
