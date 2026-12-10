"""하위 프로젝트의 배정과 결과를 조합에 연결한다."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

from . import changes, store
from .plan import GoalError
from .portfolio_discovery import WORKFLOW, workflow_api


def command(argv, payload=None, *, timeout=90, environment=None, result_type=dict):
    p = subprocess.run(argv, input=json.dumps(payload).encode() if payload is not None else None,
                       capture_output=True, timeout=timeout,
                       env={**(os.environ if environment is None else environment), "PYTHONIOENCODING": "utf8"})
    try:
        result = json.loads(p.stdout)
    except ValueError:
        raise GoalError("workflow_unavailable") from None
    if not isinstance(result, result_type):
        raise GoalError("invalid_workflow_result")
    if p.returncode and (not isinstance(result, dict) or not result.get("error")):
        raise GoalError("workflow_failed")
    return result


def delivery(checkout, operation, request):
    return command([sys.executable, "-B", str(WORKFLOW.with_name("goal-workflow.py")), str(checkout),
                    "delivery." + operation], request)


def status(checkout, goal):
    from . import delivery as product
    row = product.status(checkout, goal)
    return product.projection(row) if row else {"error": "delivery_not_found"}


def task_state(checkout, common=None):
    from task_workflow import Tasks
    if common is not None and not store.present(common / "jal-harness-task-ownership.json"):
        return dict(tasks=[], base_checkout=str(checkout))
    api = workflow_api()
    try:
        return Tasks(SimpleNamespace(target=checkout, command="task-status"), api).read()
    except api.WorkflowError as exc:
        raise GoalError("task_ownership_unavailable") from exc


def task_rows(checkout):
    return task_state(checkout)["tasks"]


def dashboard_status(checkout):
    return command([sys.executable, "-B", str(WORKFLOW.with_name("goal-dashboard.py")),
                    "--project", f"current={checkout}", "--status"], result_type=list)


def worktree(member, base, row=None):
    # 리드가 만든 제품 worktree는 프로젝트 정본과 같은 Git 공통 디렉터리를 사용한다.
    if row is None:
        row = status(base, member["goal_id"])
    if row.get("error") in ("unknown_operation", "invalid_request", "goal_not_found", "delivery_not_found"):
        return base
    if row.get("error"):
        raise GoalError(row["error"])
    checkout = Path(row["worktree"])
    if store.common_directory(checkout) != store.common_directory(base):
        raise GoalError("delivery_repository_mismatch")
    if row["lead"] != member["lead"] or "refs/heads/" + row["feature_branch"] != member["head_ref"]:
        raise GoalError("delivery_owner_mismatch")
    return checkout


def local_cleanup_pending(task, row, member, merged, evidence):
    archive = task["archive"]
    remote = archive.get("remote_task") or {}
    roles = task.get("workers", {})
    accept = row.get("accept_evidence") or {}
    source = member["head_sha"]
    command = archive.get("verify_command")
    if (not archive.get("last_error") or archive.get("batch") or archive.get("product_status") != "pushed"
            or not archive.get("origin") or "preserved_material" not in archive
            or archive.get("knowledge", {}).get("status") not in
                ("no_candidates", "preserved_locally", "preserved_offline", "submitted")
            or row.get("retry_stage") != "publish" or row["product_pr"].get("merge_sha") != merged
            or (row.get("accepted_sha"), row.get("accepted_by")) != (source, roles.get("accept"))
            or not roles.get("accept") or not roles.get("publish")
            or roles.get("verify") in (member["lead"], roles["accept"], roles.get("integrate"), roles["publish"])
            or (accept.get("owner"), accept.get("sha"), accept.get("exit_code"), accept.get("command")) !=
                (member["goal_id"], source, 0, command)
            or Path(accept.get("worktree", "")).resolve() != Path(task["worktree"]).resolve()
            or command != evidence["command"]
            or (remote.get("ref"), remote.get("expected"), remote.get("removed")) != (member["head_ref"], source, True)):
        return None
    cleanup = {key: archive[key] for key in ("origin", "cleanup_move", "cleanup_moves") if key in archive}
    return dict(cleanup, worktree=task["worktree"], session=roles["publish"], verify_command=command)


def handoff(member, base, *, publish=False, observation_root=None):
    root = observation_root or base
    row = status(root, member["goal_id"])
    if row.get("error"):
        return dict(status="blocked", reason="project_merge_approval_missing", session=member["lead"],
                    stage="accept", detail=row["error"])
    change = member["change"]
    permissions = member.get("permissions")
    if not isinstance(permissions, list) or "merge" not in permissions or change["actor"] != member["lead"]:
        return dict(status="blocked", reason="project_merge_approval_missing")
    pr = row.get("product_pr") or {}
    if not isinstance(pr, dict):
        raise GoalError("invalid_product_pr")
    local_product = member.get("local_product") is True
    publish_product = not local_product
    if (row.get("publish_product") is not publish_product or row.get("lead") != member["lead"]
            or row.get("repository") != change["repository"]
            or pr.get("number", row.get("number")) != change["pr_id"]
            or row.get("head_sha") != change["head_sha"] or row.get("base_sha") != change["base_sha"]
            or "refs/heads/" + row["target_branch"] != change["target_ref"]
            or ("scope" in member and sorted(member["scope"]) != sorted(row["scope"]))
            or "refs/heads/" + row["feature_branch"] != member["head_ref"]):
        raise GoalError("delivery_approval_mismatch")
    data = task_state(root)
    task = next((t for t in data["tasks"] if t["task_id"] == member["goal_id"]), None)
    if task and (task["coordinator"] != row["lead"] or task["branch"] != row["feature_branch"]
                 or not task.get("product_delivery")):
        raise GoalError("delivery_assignment_mismatch")
    archive = task.get("archive", {}) if task else {}
    if local_product:
        if not task:
            archive = data.get("archive_receipts", {}).get(member["goal_id"], {})
        merged = archive.get("integrated")
        if merged and (archive.get("source") != member["head_sha"] or
                       changes.tip(root, change["target_ref"]) != merged):
            raise GoalError("delivery_merge_receipt_mismatch")
        evidence = archive.get("verification", {})
        verified = bool(merged and archive.get("verified_head") == merged and evidence.get("exit_code") == 0)
        archive_status = archive.get("state", "archived" if not task and verified else None)
        if verified and (not publish or not task):
            verifier = archive.get("verified_by") or row.get("verified_by")
            return dict(status="merged", merge_sha=merged, verified_by=verifier,
                        verification=evidence, archive_status=archive_status, reason=archive.get("last_error"))
        stage = ("publish" if verified else "verify" if merged else
                 "integrate" if archive_status == "accepted" else "accept")
        session = (task or {}).get("workers", {}).get(stage)
        return dict(status="waiting_session" if session else "blocked", stage=stage, session=session,
                    merge_sha=merged, verify_command=archive.get("verify_command"), project_id=member["project_id"],
                    goal_id=member["goal_id"], head_sha=change["head_sha"], base_sha=change["base_sha"],
                    pr_id=None, reason=archive.get("last_error") or "archive_stage_required")
    merged = row.get("merge_sha") or pr.get("merge_sha")
    archived = archive.get("source") == change["head_sha"] and archive.get("integrated") == merged
    released = not task and row.get("accepted_sha") == change["head_sha"]
    if merged and (archived or released) and str(pr.get("status") or row.get("status")).lower() == "merged":
        if task and Path(task["worktree"]).exists() and changes.tip(root, member["head_ref"]) != change["head_sha"]:
            raise GoalError("accepted_source_changed")
        changes.git(root, "merge-base", "--is-ancestor", merged, change["target_ref"])
        changes.git(root, "merge-base", "--is-ancestor", change["head_sha"], merged)
        evidence = row.get("verification_evidence") or {}
        verifier = (task.get("workers", {}).get("verify") if task else row.get("verified_by"))
        if (verifier and verifier == row.get("verified_by") and row.get("verified_sha") == merged
                and evidence.get("owner") == member["goal_id"] and evidence.get("sha") == merged
                and evidence.get("exit_code") == 0 and evidence.get("command")
                and Path(evidence.get("worktree", "")).resolve() == Path(base).resolve()
                and (not task or archive.get("verified_head") == merged)):
            if not publish or not task:
                result = dict(status="merged", merge_sha=merged, verified_by=verifier, verification=evidence,
                              archive_status=archive.get("state", row.get("status")))
                if result["archive_status"] == "cleanup_pending":
                    result["reason"] = archive.get("last_error")
                    cleanup = local_cleanup_pending(task, row, member, merged, evidence)
                    if cleanup:
                        result["cleanup_pending"] = cleanup
                return result
            stage = "publish"
        else:
            stage = "verify"
    else:
        recovering = (archive.get("state") == "accepted" and archive.get("source") == change["head_sha"]
                      and row.get("accepted_sha") == change["head_sha"] and pr.get("status") == "merged")
        if merged and not recovering:
            raise GoalError("delivery_merge_receipt_mismatch")
        stage = "integrate" if archive.get("state") == "accepted" else "accept"
    if not task:
        raise GoalError("delivery_assignment_missing")
    if stage == "integrate" and (archive.get("source") != change["head_sha"]
                                 or row.get("accepted_sha") not in (None, change["head_sha"])):
        raise GoalError("accepted_source_changed")
    session = task.get("workers", {}).get(stage)
    return dict(status="waiting_session" if session else "blocked", merge_sha=merged, stage=stage, session=session,
                verify_command=archive.get("verify_command"), project_id=member["project_id"],
                goal_id=member["goal_id"], head_sha=change["head_sha"], base_sha=change["base_sha"],
                pr_id=change["pr_id"], reason=archive.get("last_error") or
                ("archive_stage_required" if session else "archive_assignment_missing"))


def confirm_cleanup_receipt(base, member, live):
    merged = live["merge_sha"]
    target, source = member["change"]["target_ref"], member["head_ref"]
    cleanup = live.get("cleanup_pending")
    if cleanup:
        if changes.git(base, "config", "--get-all", "remote.origin.url").decode().splitlines() != [cleanup["origin"]]:
            raise GoalError("archive_remote_merge_unconfirmed")
        refs = changes.git(base, "for-each-ref", "--format=%(refname) %(objectname)", source).decode().splitlines()
        local_source = next((line.split()[1] for line in refs if line.startswith(source + " ")), None)
        if local_source is None:
            worktree = Path(cleanup["worktree"])
            locations = [worktree, *(worktree.with_name(name) for name in cleanup.get("cleanup_moves", []))]
            if cleanup.get("cleanup_move"):
                locations.append(Path(cleanup["cleanup_move"]["destination"]))
            if any(path.exists() for path in locations):
                raise GoalError("accepted_source_changed")
        elif local_source != member["head_sha"]:
            raise GoalError("accepted_source_changed")
    if changes.tip(base, target) != merged:
        raise GoalError("merged_product_changed")
    remote = observe_pr(base, member)
    if (remote.get("state"), remote.get("merge_sha")) != ("merged", merged):
        raise GoalError("archive_remote_merge_unconfirmed")
    refs = changes.git(base, "ls-remote", "--refs", "origin", target, source).decode().splitlines()
    if refs != [merged + "\t" + target]:
        raise GoalError("archive_remote_merge_unconfirmed")


def notify(result):
    target = result.get("session") or ""
    cli = os.environ.get("ORCA_CLI_COMMAND")
    if not cli or not re.fullmatch(r"orca_session_id:[a-fA-F0-9-]{36}|dispatch:ctx_[a-zA-Z0-9]+", target):
        return "assigned_session_required"
    payload = json.dumps({k: result[k] for k in ("stage", "project_id", "goal_id", "head_sha", "base_sha", "pr_id")})
    sent = subprocess.run([cli, "orchestration", "send", "--environment", "local", "--type", "handoff",
                           "--to", target, "--subject", "배정된 프로젝트 archive 단계 재개",
                           "--body", "기존 배정과 승인 범위에서 정확한 버전을 확인하고 해당 단계를 재개하세요. " + payload],
                          capture_output=True, timeout=30)
    return "sent" if not sent.returncode else "session_delivery_unconfirmed"


def current_session_matches(session):
    identities = (os.environ.get("CODEX_THREAD_ID"), os.environ.get("CODEX_SESSION_ID"),
                  os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("ORCA_AGENT_SESSION_ID"))
    return bool(session and any(value and session in (value, "orca_session_id:" + value)
                                for value in identities))


def local_adapter_session(base, session):
    # 별도 PR 어댑터를 사용하는 기존 로컬 저장소의 수동 재개를 지원한다.
    if "JAL_GOAL_PR_HOST_ARGV" not in os.environ or not current_session_matches(session):
        return False
    urls = [changes.git(base, "remote", "get-url", *args, "origin").decode().splitlines()
            for args in (("--all",), ("--all", "--push"))]
    return len(urls[0]) == 1 and urls[0] == urls[1] and urls[0][0].startswith("file://")


def workflow(argv, base, *, launched=None, read_only=False):
    environment = {**os.environ, "PYTHONIOENCODING": "utf8"}
    if read_only:
        environment["GIT_OPTIONAL_LOCKS"] = "0"
    with subprocess.Popen(argv, cwd=base, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=environment) as child:
        try:
            if launched:
                launched(child.pid)
            stdout, stderr = child.communicate(timeout=900)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            child.kill()
            child.communicate()
            raise
    if child.returncode:
        raise GoalError(stderr.decode("utf8", "replace").strip() or "archive_stage_failed")
    return stdout.decode("utf8")


def preview(argv, base):
    output = workflow(argv, base, read_only=True)
    if output.startswith("PLAN_SHA256="):
        header, _, rest = output.partition("\n")
        summary, _, plan_text = rest.partition("\n")
        digest = header.removeprefix("PLAN_SHA256=").strip()
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or not summary.startswith("stage="):
            raise GoalError("invalid_archive_preview")
        return json.loads(plan_text), digest
    plan_text, separator, digest = output.rpartition("PLAN_SHA256=")
    if not separator or not re.fullmatch(r"[a-f0-9]{64}", digest.strip()):
        raise GoalError("invalid_archive_preview")
    return json.loads(plan_text), digest.strip()


def assignment_argv(base, member, stage, worker):
    return [sys.executable, "-B", str(WORKFLOW), "task-assign", str(base), "--task", member["goal_id"],
            "--actor", member["lead"], "--role", stage, "--worker", worker]


def assignment_preview(base, member, stage, lead_session, worker):
    argv = assignment_argv(base, member, stage, worker)
    plan, digest = preview(argv, base)
    details = plan["details"]
    task = details["task"]
    if (plan["operation"] != "task-assign" or details["worker"] != worker or details["role"] != stage
            or task["coordinator"] != member["lead"] or task["task_id"] != member["goal_id"]
            or not task.get("product_delivery") or "refs/heads/" + task["branch"] != member["head_ref"]
            or worker == lead_session or worker in task.get("workers", {}).values()):
        raise GoalError("archive_assignment_preview_mismatch")
    return argv, plan, digest


def archive_argv(base, handoff, verifier):
    stage, session = handoff["stage"], handoff["session"]
    if stage not in ("accept", "integrate", "verify", "publish") or not session:
        raise GoalError("assigned_archive_session_required")
    if not isinstance(verifier, list) or not verifier or not all(isinstance(v, str) and v for v in verifier):
        raise GoalError("archive_verification_command_required")
    return [sys.executable, "-B", str(WORKFLOW), "archive", str(base), "--task", handoff["goal_id"],
            "--stage", stage, "--actor", session, "--verify-command", json.dumps(verifier)]


def archive_preview(base, member, handoff, verifier, *, check_pr):
    stage, session = handoff["stage"], handoff["session"]
    argv = archive_argv(base, handoff, verifier)
    plan, digest = preview(argv, base)
    details = plan["details"]
    task = details["task"]
    change = member["change"]
    expected_base = handoff["merge_sha"] if stage in ("verify", "publish") else change["base_sha"]
    # 병합 호스트의 응답이 유실되면 integrate의 작업 기록으로 같은 PR을 복구한다.
    pr = details.get("product_pr") or {}
    expected_remote = {expected_base}
    allowed_base = {expected_base}
    cleanup_resumed = (stage == "publish" and task.get("archive", {}).get("state") == "cleanup_pending"
                       and details.get("remote_task_tip") is None)
    if check_pr and not cleanup_resumed:
        observed = observe_pr(base, member)
        if stage == "accept":
            if (observed.get("state") != "open" or observed.get("permission") is False
                    or observed.get("base_sha") not in (None, expected_base)):
                raise GoalError("product_pr_not_eligible")
        elif stage == "integrate":
            if observed.get("state") == "merged":
                expected_remote.add(observed["merge_sha"])
                allowed_base.add(observed["merge_sha"])
            else:
                require_pr_checks(base, change, observed)
        elif (observed.get("state"), observed.get("merge_sha")) != ("merged", expected_base):
            raise GoalError("archive_remote_merge_unconfirmed")
    if (plan["operation"] != "archive" or details["actor"] != session or details["action"] != stage
            or task["task_id"] != handoff["goal_id"] or task["workers"].get(stage) != session
            or task["coordinator"] != member["lead"] or "refs/heads/" + task["branch"] != member["head_ref"]
            or details["source"] != member["head_sha"] or details["base_head"] not in allowed_base
            or "refs/heads/" + details["default"] != change["target_ref"]
            or (pr.get("repository"), pr.get("number"), pr.get("head_sha"), pr.get("base_sha")) !=
                (change["repository"], change["pr_id"], change["head_sha"], change["base_sha"])
            or pr.get("observed_target") not in expected_remote):
        raise GoalError("archive_preview_mismatch")
    return argv, plan, digest


def archive_stage(base, member, handoff, verifier, before_apply):
    stage, session = handoff["stage"], handoff["session"]
    if not local_adapter_session(base, session):
        raise GoalError("assigned_archive_session_required")
    argv, _, digest = archive_preview(base, member, handoff, verifier, check_pr=False)
    before_apply()
    workflow([*argv, "--apply", "--expect-plan", digest], base)
    return dict(status="stage_completed", stage=stage, session=session, preview_sha256=digest)


def archive_evidence(base, member, stage, session, verifier):
    row = status(base, member["goal_id"])
    live = handoff(member, base, publish=True)
    source = member["head_sha"]
    if stage == "accept":
        proof = row.get("accept_evidence") or {}
        if ((row.get("accepted_by"), row.get("accepted_sha"), live.get("stage")) != (session, source, "integrate")
                or (proof.get("owner"), proof.get("sha"), proof.get("command"), proof.get("exit_code")) !=
                   (member["goal_id"], source, verifier, 0)
                or Path(proof.get("worktree", "")).resolve() != Path(row["worktree"]).resolve()):
            raise GoalError("archive_acceptance_unconfirmed")
        return dict(head_sha=source, verification=proof)
    merged = live.get("merge_sha")
    if (not merged or changes.tip(base, member["change"]["target_ref"]) != merged):
        raise GoalError("archive_integration_unconfirmed")
    target = member["change"]["target_ref"]
    remote_tip = changes.git(base, "ls-remote", "--refs", "origin", target).decode().splitlines()
    if remote_tip != [merged + "\t" + target]:
        raise GoalError("archive_remote_merge_unconfirmed")
    if stage != "publish":
        remote = observe_pr(base, member)
        if (remote.get("state"), remote.get("merge_sha")) != ("merged", merged):
            raise GoalError("archive_remote_merge_unconfirmed")
    if stage == "integrate":
        if live.get("stage") != "verify":
            raise GoalError("archive_integration_unconfirmed")
        return dict(head_sha=source, merge_sha=merged)
    proof = row.get("verification_evidence") or {}
    if (row.get("verified_sha") != merged or proof.get("command") != verifier or proof.get("exit_code") != 0
            or (stage == "verify" and (row.get("verified_by") != session or live.get("stage") != "publish"))
            or (stage == "publish" and (live.get("status") != "merged" or row.get("status") != "archived"))):
        raise GoalError("archive_verification_unconfirmed" if stage == "verify" else "archive_cleanup_unconfirmed")
    result = dict(head_sha=source, merge_sha=merged, verification=proof, archive_status=row.get("status"))
    if stage == "publish":
        if (row.get("cleanup") != "released" or Path(row["worktree"]).exists()
                or changes.git(base, "ls-remote", "--refs", "origin", member["head_ref"])):
            raise GoalError("archive_cleanup_unconfirmed")
        result["cleanup"] = row["cleanup"]
    return result


def observe_pr(base, member):
    from . import delivery_pr
    change = member["change"]
    identity = (change["repository"], change["target_ref"].removeprefix("refs/heads/"),
                member["head_ref"].removeprefix("refs/heads/"))
    return delivery_pr.check(delivery_pr.call(base, "view", *identity, number=change["pr_id"]),
                             *identity, change["pr_id"], change["head_sha"])


def observe_assignment_pr(root, member, live):
    observed = observe_pr(root, member)
    stage = live["stage"]
    if stage in ("verify", "publish") or stage == "integrate" and observed.get("state") == "merged":
        if observed.get("state") != "merged" or not observed.get("merge_sha"):
            raise GoalError("archive_remote_merge_unconfirmed")
        if stage != "integrate" and observed["merge_sha"] != live["merge_sha"]:
            raise GoalError("archive_remote_merge_unconfirmed")
    elif stage == "integrate":
        require_pr_checks(root, member["change"], observed)
    elif (observed.get("state") != "open" or observed.get("permission") is False
          or observed.get("base_sha") not in (None, member["change"]["base_sha"])):
        raise GoalError("product_pr_not_eligible")
    return {key: observed.get(key) for key in ("state", "draft", "head_sha", "base_sha", "merge_sha")}


def require_pr_checks(base, change, observed):
    from . import delivery_pr
    if (observed.get("state") != "open" or observed.get("draft") or observed.get("permission") is False
            or observed.get("mergeable") is False or observed.get("base_sha") not in (None, change["base_sha"])):
        raise GoalError("product_pr_not_eligible")
    required = set(change.get("required_checks", [])) | set(observed.get("required_checks", []))
    if not required:
        return
    if "JAL_GOAL_PR_HOST_ARGV" in os.environ:
        passed = {c.get("name") for c in observed.get("checks", []) if c.get("status") == "passed"
                  and c.get("head_sha") == change["head_sha"] and c.get("base_sha") == change["base_sha"]}
    else:
        # gh는 지정된 PR의 현재 head에 붙은 검사만 읽는다.
        checks = delivery_pr.gh(base, "pr", "checks", str(change["pr_id"]), "--repo",
                                "github.com/" + change["repository"], "--json", "name,state")
        by_name = {}
        for check in json.loads(checks):
            by_name.setdefault(check["name"], []).append(check["state"])
        passed = {name for name, values in by_name.items() if values == ["SUCCESS"]}
    if not required <= passed:
        raise GoalError("product_pr_checks_unconfirmed")
