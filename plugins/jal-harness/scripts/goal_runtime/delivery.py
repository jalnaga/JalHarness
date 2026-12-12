"""프로젝트 DB에서 리드 배정과 제품 전달 상태를 관리한다."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from . import changes, host, store, workers
from .plan import GoalError, fields, text

WORKFLOW = Path(__file__).resolve().parents[1] / "project-workflow.py"


def git(root, *args):
    return changes.git(root, *args).decode().strip()


def repository(url):
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)", url)
    if not match:
        raise GoalError("wrong_repository")
    return match[1].removesuffix(".git")


def read(db, task):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone():
        return None
    row = db.execute("SELECT document FROM deliveries WHERE task=?", (task,)).fetchone()
    return json.loads(row[0]) if row else None


def status(root, task):
    path = store.database_path(root)
    if path.exists() and path.stat().st_size:
        with store.transaction(path, False) as db:
            return read(db, task)


def projection(row):
    pr = None
    if row.get("number"):
        pr = dict(number=row["number"], url=row["url"], status="merged" if row.get("merge_sha") else row["status"],
                  merge_sha=row.get("merge_sha"), head_sha=row.get("head_sha"), base_sha=row.get("target_sha"))
    note = row.get("note", {})
    visible = {k: note.get(k) for k in ("note_id", "version", "central", "url", "submission_commit",
                                         "last_error", "candidate_id", "source_commit", "review_status",
                                         "confirmed_at", "updated_at", "validation_status", "pr_state",
                                         "pr_head_sha", "reconciliation", "resume")}
    visible["status"] = ("none" if row.get("note_decision") == "none" else note.get("status", "unconfirmed"))
    result = {k: v for k, v in row.items() if k != "note"}
    if row.get("ready_intent"):
        result["resume"] = {"operation": "archive", "stage": "accept", "sha": row["ready_intent"]["sha"]}
    return dict(result, product_pr=pr, pr_id=row.get("number"), completion_note=visible, note_id=note.get("note_id"))


def registration(row):
    from task_workflow import Tasks
    from .knowledge import workflow

    tasks = Tasks(SimpleNamespace(target=row["checkout"], command="task-status"), workflow())
    return next((item for item in tasks.read()["tasks"] if item["task_id"] == row["task"]), {})


def save(row, *, note_decision=None, path=None):
    with store.transaction(path or store.database_path(row["checkout"]), True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS deliveries(task TEXT PRIMARY KEY,document TEXT NOT NULL)")
        saved = read(db, row["task"])
        updated = dict(row)
        if saved:
            for key in ("note", "note_decision", "archive_notes"):
                if key in saved:
                    updated[key] = saved[key]
                else:
                    updated.pop(key, None)
        if note_decision is not None:
            updated["note_decision"] = note_decision
        db.execute("INSERT OR REPLACE INTO deliveries VALUES(?,?)", (row["task"], json.dumps(updated)))


def run_cli(base, *args):
    result = subprocess.run([sys.executable, WORKFLOW, *args], cwd=base, capture_output=True)
    if result.returncode:
        raise GoalError("task_registration_failed:" + result.stderr.decode(errors="replace"))
    return result.stdout


def remote_identity(checkout, publishing):
    address = git(checkout, "config", "--get-all", "remote.origin.url")
    if not publishing and (address.startswith("file://") or Path(address).is_absolute()):
        return address
    return repository(address)


def check_repository(checkout, publishing, provided):
    expected = "GitHub owner/repo" if publishing else "GitHub owner/repo 또는 로컬 origin 경로"
    try:
        identity = remote_identity(checkout, publishing)
    except GoalError as exc:
        if str(exc) != "wrong_repository":
            raise
        raise GoalError("wrong_repository", field="delivery.repository", expected=expected,
                        correction="지원되는 origin과 그 저장소 식별자를 확인하세요.") from exc
    if identity != provided:
        raise GoalError("wrong_repository", field="delivery.repository", expected=expected,
                        correction="origin의 저장소 식별자를 그대로 입력하세요.", example=identity)


def target_base(base, options):
    if "origin" not in git(base, "remote").splitlines():
        if options["publish_product"]:
            raise GoalError("publication_requires_origin")
        ref = git(base, "symbolic-ref", "HEAD")
        if not ref.startswith("refs/heads/") or ref.startswith("refs/heads/feature/"):
            raise GoalError("local_default_unknown")
        return ref.removeprefix("refs/heads/"), git(base, "rev-parse", ref)
    check_repository(base, options["publish_product"], options["repository"])
    refs = git(base, "ls-remote", "--symref", "origin", "HEAD")
    target = re.fullmatch(r"ref: refs/heads/([^\s]+)\s+HEAD\s+([a-f0-9]{40,64})\s+HEAD", refs)
    if not target:
        raise GoalError("remote_default_unknown")
    # FETCH_HEAD는 다른 작업의 fetch와 공유되므로 결과 비교에 사용하지 않는다.
    git(base, "fetch", "--no-tags", "--no-write-fetch-head", "origin", target[2])
    if git(base, "ls-remote", "--symref", "origin", "HEAD") != refs:
        raise GoalError("remote_default_changed")
    return target[1], target[2]


def register(row):
    from task_workflow import Tasks, locked
    from .knowledge import workflow

    base = row["checkout"]
    tasks = Tasks(SimpleNamespace(target=base, task=row["task"], command="task-status"), workflow())
    existing = tasks.read()["tasks"]
    previous = next((t for t in existing if t["task_id"] == row["task"]), None)
    if previous:
        if (previous.get("mode", "autonomous") != row.get("mode", "autonomous")
                or previous.get("checkpoints", []) != row.get("checkpoints", [])):
            raise GoalError("delivery_mode_conflict")
        if (previous["coordinator"] != row["lead"] or previous["branch"] != row["feature_branch"]
                or Path(previous["worktree"]).resolve() != Path(row["worktree"])
                or sorted(previous["scopes"]) != sorted(row["scope"])):
            raise GoalError("delivery_owner_conflict")
        if not previous.get("product_delivery"):
            with locked(tasks.lock):
                data = tasks.read()
                current = tasks.task(data)
                if current != previous or current.get("archive") or git(ensure_work(row), "rev-parse", "HEAD") != row["base_sha"]:
                    raise GoalError("delivery_assignment_changed")
                current["product_delivery"] = True
                if row.get("handoff_protocol"):
                    current["handoff_protocol"] = row["handoff_protocol"]
                tasks.save(data)
        return
    args = ["task-start", base, "--task", row["task"], "--coordinator", row["lead"], "--worktree", row["worktree"],
            "--mode", row["mode"]]
    for checkpoint in row["checkpoints"]:
        args.extend(["--checkpoint", checkpoint])
    for scope in row["scope"]:
        args.extend(["--scope", scope])
    preview = run_cli(base, *args)
    plan = re.search(rb"PLAN_SHA256=([a-f0-9]{64})", preview)
    if not plan:
        raise GoalError("task_preview_failed")
    run_cli(base, *args, "--apply", "--expect-plan", plan[1].decode())


def ensure_work(row):
    work = Path(row["worktree"])
    identity = git(work, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
                   "--symbolic-full-name", "HEAD").splitlines()
    if (len(identity) != 3 or identity[2] != "refs/heads/" + row["feature_branch"] or
            Path(identity[0]).resolve() != work or
            Path(identity[1]).resolve() != store.common_directory(row["checkout"])):
        raise GoalError("delivery_checkout_mismatch")
    return work


def run(checkout, request, on_goal_created=None, *, prepare_only=False):
    from . import flow
    fields(request, ("goal_id", "actor", "delivery", "request"), ("model", "effort", "plan_only"))
    if "plan_only" in request and type(request["plan_only"]) is not bool:
        raise GoalError("invalid_request")
    task, actor, options = request["goal_id"], request["actor"], request["delivery"]
    fields(options, ("repository", "scope", "publish_product"), ("branch", "workflow", "mode", "checkpoints"))
    mode = options.get("mode")
    checkpoints = options.get("checkpoints")
    if "mode" in options and mode not in ("autonomous", "interactive"):
        raise GoalError("invalid_delivery_mode")
    if "checkpoints" in options and (not isinstance(checkpoints, list)
            or not all(isinstance(key, str) and key.strip() for key in checkpoints)
            or len(set(checkpoints)) != len(checkpoints)):
        raise GoalError("invalid_delivery_checkpoints")
    if not isinstance(task, str) or not re.fullmatch(r"[\w][\w.-]*", task, re.ASCII):
        raise GoalError("invalid_task")
    text(actor)
    try:
        text(options["repository"])
    except GoalError as exc:
        raise GoalError("invalid_request", field="delivery.repository", expected="비어 있지 않은 저장소 식별자 문자열",
                        correction="origin에 맞는 GitHub owner/repo 또는 로컬 프로젝트 식별자를 입력하세요.") from exc
    if "workflow" in options and options["workflow"] != "single-repo":
        raise GoalError("invalid_delivery_workflow")
    branch = options.get("branch", "feature/" + task)
    if (not isinstance(branch, str) or not branch.startswith("feature/") or
            changes.git_result(checkout, "check-ref-format", "refs/heads/" + branch).returncode):
        raise GoalError("invalid_feature_branch")
    if not isinstance(options["scope"], list) or not options["scope"] or type(options["publish_product"]) != bool:
        raise GoalError("invalid_request")
    for scope in options["scope"]:
        text(scope)
        workers.path_parts(scope)
    invoked = Path(checkout).resolve()
    path = store.database_path(invoked, create=True)
    with host.attempt_lock(path, "delivery:" + task, wait=True):
        with store.transaction(path, True) as db:
            row = read(db, task)
        if row and ((mode is not None and mode != row.get("mode", "autonomous"))
                    or (checkpoints is not None and checkpoints != row.get("checkpoints", []))):
            raise GoalError("delivery_mode_conflict")
        if row is None:
            ownership = json.loads(run_cli(invoked, "task-status", invoked, "--json"))
            base = Path(ownership["base_checkout"]).resolve()
            existing = next((t for t in ownership["tasks"] if t["task_id"] == task), None)
            if invoked != base and (not existing or Path(existing["worktree"]).resolve() != invoked or
                                    existing["coordinator"] != actor):
                raise GoalError("delivery_owner_conflict")
            branch_exists = changes.git_result(base, "show-ref", "--verify", "--quiet", "refs/heads/" + branch)
            if branch_exists.returncode not in (0, 1):
                raise GoalError("git_observation_failed")
            if not existing and branch_exists.returncode == 0:
                raise GoalError("feature_branch_owned: choose a common branch in the plan")
            target_branch, base_sha = target_base(base, options)
            manifest = json.loads((base / ".jal-harness/project.json").read_bytes())
            with store.transaction(path, True) as db:
                if store.latest_cursor(db, task):
                    raise GoalError("goal_already_owned")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_leads'").fetchone():
                    assigned = db.execute("SELECT lead_id FROM discovery_leads WHERE central=? AND project=? AND task=?",
                                          (manifest.get("central_id"), manifest["id"], task)).fetchone()
                    if assigned and assigned[0] != actor:
                        raise GoalError("delivery_owner_conflict")
            suffix = uuid4().hex[:12]
            row = dict(task=task, project=manifest.get("project_id", manifest.get("id", base.name)),
                       central_id=manifest.get("central_id"), central_remote=manifest.get("central_remote"),
                       checkout=str(base), initial_checkout=str(invoked),
                       checkout_head=git(invoked, "rev-parse", "HEAD"),
                       worktree=str(base.parent / (base.name + "-" + suffix)), feature_branch=branch,
                       base_sha=base_sha, target_branch=target_branch, lead=actor, status="allocating", **options)
            row["single_repo"] = options.get("workflow") == "single-repo" or not options["publish_product"]
            row["handoff_protocol"] = 1
            row["mode"] = mode or (existing or {}).get("mode", "autonomous")
            row["checkpoints"] = checkpoints if checkpoints is not None else (existing or {}).get("checkpoints", [])
            if row["mode"] == "autonomous" and row["checkpoints"]:
                raise GoalError("invalid_delivery_checkpoints")
            if existing:
                row.update(worktree=existing["worktree"], feature_branch=existing["branch"])
                if (existing["coordinator"] != actor or sorted(existing["scopes"]) != sorted(options["scope"])
                        or existing.get("archive") or ("branch" in options and branch != existing["branch"])
                        or git(ensure_work(row), "rev-parse", "HEAD") != base_sha):
                    raise GoalError("delivery_assignment_changed")
            save(row, path=path)
        if (row["lead"] != actor or any(row.get(k) != options.get(k) for k in
                                       ("repository", "scope", "publish_product", "branch", "workflow"))
                or str(invoked) not in (row["checkout"], row["worktree"], row.get("initial_checkout"))):
            raise GoalError("delivery_owner_conflict")
        payload = {k: v for k, v in request.items() if k not in ("delivery", "actor", "plan_only")}
        row.setdefault("mode", "autonomous")
        row.setdefault("checkpoints", [])
        if row["status"] == "archived":
            with store.transaction(path, False) as db:
                state = store.current_state(db, task)
            if state.get("run_request") != payload:
                raise GoalError("goal_request_conflict")
            return dict(state.get("run_result", {}), **projection(row))
        if row["status"] == "active" and row.get("handoff_protocol"):
            assigned = registration(row)
            if assigned.get("editing_released"):
                return dict(projection(row), status="submission_pending", handoff=assigned["archive"]["handoff"])
        if row["status"] == "allocating":
            base = Path(row["checkout"])
            if not Path(row["worktree"]).exists():
                git(base, "-c", "core.hooksPath=" + os.devnull, "worktree", "add", "-b",
                    row["feature_branch"], row["worktree"], row["base_sha"])
            ensure_work(row)
            try:
                register(row)
            except GoalError as exc:
                row["last_error"] = str(exc)
                save(row, path=path)
                raise
            row.pop("last_error", None)
            row["status"] = "active"
            save(row, path=path)
        work = ensure_work(row)
        if prepare_only:
            return projection(row)
        try:
            result = flow.run(work, payload, on_goal_created, delivery=row, plan_only=request.get("plan_only", False),
                              path=path)
        except GoalError as exc:
            if not row.get("ready_intent"):
                row["last_error"] = str(exc)
                save(row, path=path)
            raise
        with store.transaction(path, False) as db:
            saved = read(db, task) or row
        if (saved.get("last_error") or "").startswith("local_review_required:"):
            saved.pop("last_error")
            save(saved, path=path)
        visible = dict(result, **projection(saved))
        if result.get("status") in ("waiting_user", "waiting_review"):
            visible.update(status=result["status"], delivery_status=saved["status"])
        return visible


def commit(row):
    from . import delivery_pr
    if row.get("ready_intent"):
        raise GoalError("원격 ready 상태 확인 필요. archive accept를 재개하세요.")
    work = ensure_work(row)
    sha = git(work, "rev-parse", "HEAD")
    changes.scope_check(work, row["base_sha"], sha, row["scope"])
    git(work, "merge-base", "--is-ancestor", row["base_sha"], sha)
    if sha == row["base_sha"]:
        raise GoalError("empty_product_change")
    if row["publish_product"] or "origin" in git(work, "remote").splitlines():
        check_repository(work, row["publish_product"], row["repository"])
    row["local_head_sha"] = sha
    if not row["publish_product"]:
        row.update(publication_approval_required=True, head_sha=sha)
    else:
        try:
            receipt = delivery_pr.publish(work, row["repository"], row["target_branch"], row["feature_branch"], sha, row.get("number"))
        except delivery_pr.InactivePR as exc:
            pr = exc.observation
            row.update(status=pr["state"], url=pr["url"], number=pr["number"], head_sha=pr["head_sha"],
                       observed_merge_sha=pr.get("merge_sha"))
            raise
        row["head_sha"] = sha
        if receipt["draft"]:
            stage = "draft"
        else:
            stage = "ready" if sha == row.get("accepted_sha") else "needs_revalidation"
        row.update(url=receipt["url"], number=receipt["number"], status=stage,
                   target_sha=git(work, "ls-remote", "--exit-code", "origin", "refs/heads/" + row["target_branch"]).split()[0])
    row.pop("last_error", None)
    save(row)
    return row


def execute(checkout, operation, req):
    if not isinstance(req, dict):
        raise GoalError("invalid_request")
    if operation == "delivery.prepare":
        return run(checkout, req, prepare_only=True)
    task = req.get("goal_id")
    text(task)
    root = Path(checkout).resolve()
    if operation == "delivery.status":
        row = status(root, task)
        if not row:
            raise GoalError("delivery_not_found")
        visible = projection(row)
        if row.get("handoff_protocol") and row["status"] != "archived":
            assigned = registration(row)
            archive = assigned.get("archive", {})
            if archive.get("handoff"):
                visible.update(handoff=archive["handoff"], editing_released=bool(assigned.get("editing_released")))
        return visible
    path = store.database_path(root)
    with host.attempt_lock(path, "delivery:" + task, wait=True):
        row = status(root, task)
        if not row:
            raise GoalError("delivery_not_found")
        if row["lead"] != req.get("actor") or str(root) not in (row["checkout"], row["worktree"]):
            raise GoalError("delivery_owner_conflict")
        if row["status"] == "archived" and operation in ("delivery.commit", "delivery.complete"):
            raise GoalError("delivery_archived")
        if row.get("handoff_protocol") and operation in ("delivery.commit", "delivery.complete"):
            archive = registration(row).get("archive", {})
            if archive.get("state") in ("push_pending", "submission_pending", "cleanup_pending"):
                raise GoalError("delivery_handoff_pending")
        try:
            if operation == "delivery.commit" and str(root) == row["worktree"]:
                return commit(row)
            if operation in ("delivery.complete", "delivery.resume", "delivery.review_refresh"):
                from . import delivery_notes
                return delivery_notes.execute(row, operation, req)
            raise GoalError("invalid_delivery_operation")
        except GoalError as exc:
            if not row.get("ready_intent"):
                row["last_error"] = str(exc)
                save(row)
            raise
