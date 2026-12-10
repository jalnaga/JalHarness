"""검토 단위의 기여를 합성하고 정확한 결과 커밋에서 검사를 재실행한다."""
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import subprocess

from . import changes, review_environment as environment
from .git_pr import git_input
from .plan import GoalError, verification_argv


TEXT_CHECKS = ("jal-check-text", "jal-check-utf8-exact")


def check_refs(checkout, state, item):
    if (changes.tip(checkout, state["target_ref"]) != item["base_sha"] or
            changes.git(checkout, "rev-parse", "--verify", item["local_ref"]).decode().strip() != item["head_sha"]):
        raise GoalError("stale_review_ref")


def pin(checkout, state, item):
    ref, head = item["local_ref"], item["head_sha"]
    # 중단 뒤 같은 결과만 재사용하며 이동된 ref를 되돌리지 않는다.
    old = changes.git(checkout, "for-each-ref", "--format=%(objectname)", ref).decode().strip()
    if old and old != head:
        raise GoalError("stale_review_ref")
    if not old:
        commands = f"verify {state['target_ref']} {item['base_sha']}\ncreate {ref} {head}\n"
        try:
            git_input(checkout, ["update-ref", "--no-deref", "--stdin"], commands.encode())
        except subprocess.CalledProcessError as exc:
            raise GoalError("stale_review_ref") from exc


def combine(checkout, left, right):
    tree = changes.git(checkout, "merge-tree", "--write-tree", left, right).decode().strip()
    identity = "JalHarness <review@localhost> " + changes.git(
        checkout, "show", "-s", "--format=%ct", right).decode().strip() + " +0000"
    obj = f"tree {tree}\nparent {left}\nparent {right}\nauthor {identity}\ncommitter {identity}\n\nReview unit\n"
    return git_input(checkout, ["hash-object", "-w", "-t", "commit", "--stdin"], obj.encode()).decode().strip()


def validate_text_argv(argv):
    from .workers import path_parts
    if len(argv) != 3 or not path_parts(argv[1]) or "\\" in argv[1]:
        raise GoalError("invalid_text_check")


def verify_text(checkout, head, argv):
    validate_text_argv(argv)
    entry = changes.git(checkout, "--literal-pathspecs", "ls-tree", "-z", head, "--", argv[1])
    metadata, _, name = entry.rstrip(b"\0").partition(b"\t")
    fields = metadata.split()
    if (len(fields) != 3 or fields[0] not in (b"100644", b"100755")
            or name != argv[1].encode("utf8")):
        raise GoalError("missing_text_check_file")
    content = changes.git(checkout, "cat-file", "blob", fields[2].decode())
    expected = argv[2].encode("utf8")
    actual = content
    if argv[0] == "jal-check-text":
        actual = actual.replace(b"\r\n", b"\n")
        expected = expected.replace(b"\r\n", b"\n")
    if actual != expected:
        raise GoalError("text_check_failed")
    return dict(command=argv, head_sha=head, exit_code=0, content_sha256=sha256(content).hexdigest())


def unavailable(state, checkout, scope, contributors, head, error):
    from . import store, workers

    approval = dict(scope=scope, head_sha=head, command=error.detail["command"], contributors=contributors)
    key = approval_id(approval)
    path = store.database_path(checkout)
    with store.transaction(path, True) as db:
        latest = store.current_state(db, state["goal_id"])
        workers.require_lead(latest, dict(actor=state["lead"], lead_generation=state["lead_generation"]))
        if not any(d["decision_id"] == key for d in latest["decisions"]):
            first = contributors[0]
            decision = dict(decision_id=key, status="pending", requested_at=workers.now(), actor=state["lead"],
                            task_id=first["task_id"], attempt_id=first["attempt_id"],
                            generation=next(a["generation"] for a in latest["attempts"]
                                            if a["attempt_id"] == first["attempt_id"]),
                            review_approval=approval, body=str(error), evidence_ref="commit:" + head)
            latest["decisions"].append(decision)
            store.append_event(db, "review.approval_requested",
                               dict(goal_id=state["goal_id"], actor=state["lead"], operation_id=key),
                               latest, {"decision_id": key, **approval})
    raise environment.ReviewError(error.reason, **error.detail, decision_id=key, head_sha=head,
                                  resume="샌드박스 복구 후 같은 목표를 재개하거나 리드가 goal.decide로 정확한 SHA와 argv 및 근거를 승인하세요.")


def approval_id(approval):
    return "review:" + sha256(json.dumps(approval, sort_keys=True).encode()).hexdigest()


def validate_approval(state, decision, body):
    from .workers import latest

    try:
        response = json.loads(body)
    except ValueError as exc:
        raise GoalError("invalid_review_approval") from exc
    target = decision["review_approval"]
    if (not isinstance(response, dict) or response.get("approve") is not True or
            response != dict(approve=True, head_sha=target["head_sha"], command=target["command"])):
        raise GoalError("review_approval_mismatch")
    current = latest(state)
    for row in target["contributors"]:
        attempt = current.get(row["task_id"], {})
        if (attempt.get("attempt_id") != row["attempt_id"] or
                attempt.get("host_receipt", {}).get("result_sha") != row["head_sha"]):
            raise GoalError("review_approval_stale")


def approvals_for(state, scope, contributors, head):
    return {tuple(d["review_approval"]["command"]): d for d in state["decisions"]
            if "review_approval" in d and d["review_approval"]["head_sha"] == head
            and d["review_approval"]["scope"] == scope and d["review_approval"]["contributors"] == contributors}


def verify(checkout, head, commands, *, owner=None, isolated=False, approvals=None):
    if any(argv[0] in TEXT_CHECKS for argv in commands):
        return [verify_text(checkout, head, argv) if argv[0] in TEXT_CHECKS else
                verify(checkout, head, [argv], owner=owner, isolated=isolated, approvals=approvals)[0]
                for argv in commands]
    checks = []
    with environment.workspace(checkout, head) as (work, scratch, env):
        for argv in commands:
            decision = (approvals or {}).get(tuple(argv), {})
            alternative = False
            try:
                sandbox = sandbox_executable(checkout, argv)
                run = environment.run_check(sandbox, argv, work, scratch, env, isolated=isolated)
            except environment.ReviewError as exc:
                if exc.reason != "review_sandbox_unavailable" or decision.get("status") != "resolved":
                    raise
                alternative = True
                run = environment.run_check(None, argv, work, scratch, env, isolated=isolated, alternative=True)
            if run.returncode:
                environment.check_failure(run, argv, work, scratch=scratch, alternative=alternative)
            if alternative and (changes.git(work, "rev-parse", "HEAD").decode().strip() != head or
                                changes.git(work, "status", "--porcelain", "--untracked-files=no")):
                raise GoalError("alternative_review_checkout_changed")
            result = dict(command=argv, exit_code=run.returncode, head_sha=head,
                          stdout_sha256=sha256(run.stdout).hexdigest(), stderr_sha256=sha256(run.stderr).hexdigest())
            if alternative:
                result["alternative_verification"] = dict(decision_id=decision["decision_id"],
                                                          actor=decision["resolved_by"],
                                                          lead_generation=decision["resolved_lead_generation"],
                                                          evidence_ref=decision["response_evidence_ref"],
                                                          reason=decision["body"], mode="isolated-host")
            elif decision.get("status") == "pending":
                result["recovered_approval"] = decision["decision_id"]
            checks.append(result)
    if owner:
        for result in checks:
            result["resource"] = dict(owner=owner, worktree=str(work), head_sha=head, cleanup="removed")
    return checks


def sandbox_executable(checkout, argv):
    sandbox = shutil.which("codex")
    if not sandbox:
        raise environment.ReviewError("review_sandbox_unavailable", command=argv,
                                      message="Codex sandbox executable unavailable")
    if Path(sandbox).is_file() and Path(sandbox).resolve().is_relative_to(Path(checkout).resolve()):
        raise GoalError("untrusted_review_sandbox")
    return sandbox


def run_review(checkout, state, scope, contributors, head, commands, *, owner=None):
    approvals = approvals_for(state, scope, contributors, head)
    authorized = {argv: d for argv, d in approvals.items() if d["status"] == "pending" or
                  (d["status"] == "resolved" and d["resolved_by"] == state["lead"]
                   and d["resolved_lead_generation"] == state["lead_generation"])}
    try:
        return verify(checkout, head, commands, owner=owner, isolated=True, approvals=authorized)
    except environment.ReviewError as exc:
        if exc.reason == "review_sandbox_unavailable":
            unavailable(state, checkout, scope, contributors, head, exc)
        if exc.reason == "review_sandbox_launch_error_reported":
            raise environment.ReviewError(exc.reason, **exc.detail, head_sha=head,
                                          resume="샌드박스 실행 환경을 확인한 뒤 같은 목표를 재개하여 리뷰를 다시 실행하세요.") from exc
        raise


def finish_approvals(state, checks):
    recovered = {check["recovered_approval"] for check in checks if "recovered_approval" in check}
    for decision in state["decisions"]:
        if decision["decision_id"] in recovered and decision["status"] == "pending":
            decision["status"] = "superseded"
            decision["resolution"] = "sandbox_recovered"


def reported_argv(state, task, attempt):
    report = attempt["host_receipt"]
    check = report.get("verification")
    if not isinstance(check, dict):
        raise GoalError("missing_change_evidence")
    argv = verification_argv(check.get("command"))
    planned = attempt.get("context", {}).get("verification_argv", task.get("verification_argv"))
    if planned is not None and argv != planned:
        raise GoalError("verification_command_mismatch")
    native_pending = state.get("run_host") in ("codex", "claude") and check.get("pending") is True
    if not native_pending and (type(check.get("exit_code")) is not int or check["exit_code"] != 0):
        raise GoalError("missing_change_evidence")
    return argv


def checked_contribution(checkout, state, task, attempt):
    base = state["base_sha"]
    sha = attempt["host_receipt"].get("result_sha")
    if attempt["base_sha"] != base or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise GoalError("invalid_result_sha")
    changes.git(checkout, "merge-base", "--is-ancestor", base, sha)
    changes.scope_check(checkout, base, sha, attempt["scope"])
    argv = reported_argv(state, task, attempt)
    if not changes.git(checkout, "diff", "--name-only", base, sha):
        raise GoalError("missing_change_evidence")
    return dict(task_id=task["task_id"], attempt_id=attempt["attempt_id"], head_sha=sha), argv


def result_check(state, task, attempt):
    report = attempt.get("host_receipt", {})
    receipt = report.get("verification")
    head = report.get("result_sha")
    if not isinstance(receipt, dict) or not head:
        return None
    try:
        argv = reported_argv(state, task, attempt)
    except GoalError:
        return None
    aid = attempt["attempt_id"]
    checks = [state.get("result_review_checks", {}).get(aid, {})]
    # 구버전의 네이티브 호스트와 이미 준비된 단일 기여 검토도 같은 결과의 증거로 인정한다.
    if state.get("run_host") in ("codex", "claude") and receipt.get("pending") is not True:
        checks.append(receipt)
    item = state.get("review_units", {}).get(task["pr_unit"], {})
    if item.get("contributors") == [dict(task_id=task["task_id"], attempt_id=aid, head_sha=head)]:
        checks.extend(item["checks"])
    return next((check for check in checks if check.get("head_sha") == head and check.get("command") == argv
                 and type(check.get("exit_code")) is int and check["exit_code"] == 0), None)


def ensure_result_check(checkout, path, state, task, attempt):
    from . import store, workers

    if result_check(state, task, attempt):
        return
    lead = dict(actor="lead", lead_generation=1)
    workers.require_lead(state, lead)
    contributor, argv = checked_contribution(checkout, state, task, attempt)
    aid, head = contributor["attempt_id"], contributor["head_sha"]
    (check,) = run_review(checkout, state, task["pr_unit"], [contributor], head, [argv])
    with store.transaction(path, True) as db:
        latest = store.current_state(db, state["goal_id"])
        workers.require_lead(latest, lead)
        current = workers.latest(latest)[task["task_id"]]
        if (latest["revision"] != state["revision"] or current["attempt_id"] != aid
                or current["status"] != attempt["status"] or current["host_receipt"] != attempt["host_receipt"]):
            raise GoalError("review_state_changed")
        latest.setdefault("result_review_checks", {})[aid] = check
        finish_approvals(latest, [check])
        store.append_event(db, "review.result_checked", dict(goal_id=state["goal_id"], actor=state["lead"],
                           operation_id="review-result:" + aid), latest, dict(attempt_id=aid, check=check))
    state["result_review_checks"] = latest["result_review_checks"]
    state["decisions"] = latest["decisions"]


def prepare(checkout, state, tasks, current):
    base = state["base_sha"]
    unit = tasks[0]["pr_unit"]
    head = None
    commands, risks, points, contributors = [], [], [], []
    result_checks = {}
    for task in tasks:
        a = current[task["task_id"]]
        row, argv = checked_contribution(checkout, state, task, a)
        sha = row["head_sha"]
        if argv not in commands:
            commands.append(argv)
        head = combine(checkout, head, sha) if head else sha
        points.extend([task["verification"], task["deliverable"]])
        risks.extend(a["host_receipt"].get("risks") or [])
        contributors.append(row)
        check = result_check(state, task, a)
        if check:
            result_checks[(sha, tuple(argv))] = check
    changes.scope_check(checkout, base, head, [root for task in tasks for root in task["scope"]])
    for task, contribution in zip(tasks, contributors):
        changes.git(checkout, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff",
                    contribution["head_sha"], head, "--", *task["scope"])
    verified = {argv: check for (sha, argv), check in result_checks.items() if sha == head}
    pending = [argv for argv in commands if tuple(argv) not in verified]
    if pending:
        verified.update((tuple(check["command"]), check) for check in
                        run_review(checkout, state, unit, contributors, head, pending))
    checks = [verified[tuple(argv)] for argv in commands]
    risks = risks or ["전체 프로젝트와의 통합 검증 대기"]
    diff = changes.git(checkout, "diff", "--no-ext-diff", "--no-textconv", base, head, "--").decode("utf8", "replace")
    key = sha256(json.dumps([state["goal_id"], unit]).encode()).hexdigest()
    body = "\n".join([unit, f"{base}..{head}", json.dumps(contributors, ensure_ascii=False),
                      json.dumps(checks, ensure_ascii=False), *points, *risks, diff])
    return dict(pr_unit=unit, base_sha=base, head_sha=head, local_ref="refs/jal/review-units/" + key,
                contributors=contributors, checks=checks, body=body, risks=risks, review_points=points,
                publication_approval_required=True)
