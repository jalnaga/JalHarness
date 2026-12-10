"""승인한 개발 원문과 편집 범위를 배정된 feature 리드에 인계한다."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from goal_runtime import codex_host, native_permissions, store, workers
from project_discovery import (MANIFEST, LeadRefused, connection_lock, database, decode_lead_bootstrap,
                               git, home_db, identity, lead_bootstrap_command, lead_permission_options,
                               lead_resume_command, note_policy, reserve_lead)

WORKFLOW = Path(__file__).with_name("goal-workflow.py")


def check_remote(remote, central, project):
    with tempfile.TemporaryDirectory() as scratch:
        refs = git(scratch, "ls-remote", "--symref", "--", remote, "HEAD") or ""
        head = re.fullmatch(r"ref: refs/heads/(\S+)\s+HEAD\s+([a-f0-9]{40,64})\s+HEAD", refs)
        if not head:
            raise ValueError("프로젝트 원격의 기본 브랜치를 확인할 수 없습니다.")
        branch, sha = head.groups()
        if (git(scratch, "init", "--bare", "-q") is None or
                git(scratch, "fetch", "--depth=1", "--no-tags", "--", remote, "refs/heads/" + branch) is None or
                git(scratch, "rev-parse", "FETCH_HEAD") != sha):
            raise ValueError("프로젝트 원격의 기본 이력을 다시 확인하세요.")
        manifest = json.loads(git(scratch, "show", sha + ":" + MANIFEST) or "{}")
        if (manifest.get("central_id"), manifest.get("id")) != (central, project):
            raise ValueError("원격 프로젝트와 중앙 등록이 다릅니다.")
        return branch, sha


def check_checkout(root, key, remote, branch, sha):
    top = git(root, "rev-parse", "--show-toplevel")
    if (not top or Path(top).resolve() != root or store.common_directory(root) != root / ".git"
            or identity(root)[:2] != key[:2] or git(root, "config", "--get-all", "remote.origin.url") != remote
            or git(root, "branch", "--show-current") != branch or git(root, "rev-parse", "HEAD") != sha
            or git(root, "status", "--porcelain") != ""):
        raise ValueError("checkout의 경로·식별자·원격·기본 브랜치·작업 상태를 확인하세요.")


def claim(root, key, host, request, options, source, coordinator, profile=None, *, lead_id=None):
    path = store.database_path(root, create=True)
    with store.transaction(path, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS discovery_requests(central,project,task,payload,
                   PRIMARY KEY(central,project,task))""")
        actor, assigned_host, session = reserve_lead(db, key, lead_id or coordinator, host, profile)
        payload = dict(goal_id=key[2], actor=actor, request=request, delivery=options, source=source)
        saved = db.execute("SELECT payload FROM discovery_requests WHERE central=? AND project=? AND task=?", key).fetchone()
        if assigned_host != host or (lead_id and actor != lead_id) or (session and not saved):
            raise ValueError("기존 리드의 요청 또는 배정과 충돌합니다.")
        if saved:
            previous = json.loads(saved[0])
            legacy = "source" not in previous
            if legacy and not options["publish_product"]:
                from goal_runtime import delivery
                assignment = delivery.read(db, key[2])
                if assignment and ((assignment["target_branch"], assignment["base_sha"])
                                   != (source["branch"], source["sha"])):
                    raise ValueError("기존 리드의 분기 기준과 충돌합니다.")
                previous["source"] = source
            if previous != payload:
                raise ValueError("기존 리드의 원문·범위·게시 권한 또는 분기 기준과 충돌합니다.")
            if legacy:
                db.execute("UPDATE discovery_requests SET payload=? WHERE central=? AND project=? AND task=?",
                           (json.dumps(payload), *key))
        else:
            db.execute("INSERT INTO discovery_requests VALUES(?,?,?,?)", (*key, json.dumps(payload)))
    return path, payload


def delivery_request(payload):
    return {key: payload[key] for key in ("goal_id", "actor", "request", "delivery")}


def verify_assignment(assignment, checkout, key, payload):
    source, options = payload.get("source"), payload["delivery"]
    if (not assignment or (assignment.get("central_id"), assignment.get("project"), assignment.get("task")) != key
            or assignment.get("checkout") != str(checkout) or assignment.get("lead") != payload["actor"]
            or assignment.get("feature_branch") == assignment.get("target_branch")
            or any(assignment.get(k) != v for k, v in options.items())):
        raise ValueError("승인된 lead 요청과 제품 배정이 다릅니다.")
    if not source:
        if options["publish_product"]:
            raise ValueError("제품 PR 게시의 승인된 분기 기준이 없습니다.")
        return
    if ((assignment.get("target_branch"), assignment.get("base_sha")) != (source["branch"], source["sha"])
            or git(checkout, "config", "--get-all", "remote.origin.url") != source["remote"]):
        raise ValueError("배정의 원격 또는 분기 기준이 승인된 계획과 다릅니다.")


def start(args, api, cache, catalog, row):
    from task_workflow import Tasks
    resolver = api["RESOLVER"]
    central, pid = catalog["central_id"], row["id"]
    lead_id = getattr(args, "lead_id", None)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.task) or not args.scope:
        raise ValueError("작업 ID와 하나 이상의 편집 범위가 필요합니다.")
    for scope in args.scope:
        workers.path_parts(scope)
    request = args.request_file.read_bytes().decode("utf-8-sig")
    if not request.strip():
        raise ValueError("작업 요청 파일이 비어 있습니다.")
    group = hashlib.sha256(central.encode()).hexdigest()[:20]
    root = Path(args.checkout or row["local_path"] or resolver.harness_home() / "checkouts" / group / pid).absolute()
    api["no_symlink_path"](root)
    if root != root.resolve() or row["local_path"] and root != Path(row["local_path"]).resolve():
        raise ValueError("기존 프로젝트 연결과 요청 경로가 다릅니다.")
    address = row["remote"]
    if args.publish_product and (not address or not row["team_registered"] or catalog["stale"]):
        raise ValueError("제품 PR 게시에는 현재 중앙에 등록된 프로젝트 원격이 필요합니다.")
    if not address and row["local_path"]:
        address = git(root, "config", "--get-all", "remote.origin.url")
    if not address or catalog["stale"] and not row["local_path"]:
        raise ValueError("현재 중앙의 프로젝트 원격 등록을 확인하세요.")
    remote = resolver.checked_remote(address)
    profile = None
    if args.permission_profile:
        if not root.is_dir() or args.publish_product:
            raise ValueError("합성 권한 프로필에는 로컬 checkout과 사전 배정한 worktree가 필요합니다.")
        tasks = Tasks(SimpleNamespace(target=root, command="task-status"), SimpleNamespace(**api))
        assigned = next((t for t in tasks.read()["tasks"] if t["task_id"] == args.task), None)
        if not assigned:
            raise ValueError("합성 권한 프로필에는 사전 배정한 worktree가 필요합니다.")
        profile = native_permissions.preview_profile(args.permission_profile, checkout=root, worktree=assigned["worktree"],
                                                     task=args.task, host=args.host, central=cache, remote=remote)
    if resolver.remote_parts(remote)[0] == "file":
        if args.publish_product:
            raise ValueError("제품 PR 게시에는 등록된 GitHub 저장소가 필요합니다.")
        repository = remote
    else:
        from goal_runtime.delivery import repository as github_repository
        repository = github_repository(remote)
    branch, sha = check_remote(remote, central, pid)
    source = dict(remote=remote, branch=branch, sha=sha)
    options = dict(repository=repository, scope=sorted(set(args.scope)), publish_product=args.publish_product)
    if getattr(args, "workflow", None):
        options["workflow"] = args.workflow
    key = (central, pid, args.task)
    details = dict(central_id=central, project_id=pid, checkout=str(root), **source,
                   task=args.task, request=request, host=args.host, delivery=options,
                   note_policy=row["note_policy"], clone=not root.exists())
    if lead_id:
        from goal_runtime.plan import text
        text(lead_id)
        details["lead_id"] = lead_id
    if profile is not None:
        details["permission_profile"] = profile
    if root.exists():
        check_checkout(root, key, remote, branch, sha)
    if not api["require_apply"](args, api["preview"]("lead", details)):
        return 0
    with connection_lock(root):
        api["no_symlink_path"](root)
        if details["clone"]:
            root.mkdir(parents=True, exist_ok=False)
            if git(root, "clone", "--branch", branch, "--", remote, ".") is None:
                try:
                    root.rmdir()
                except OSError:
                    pass
                raise ValueError(f"checkout 준비에 실패했습니다. 경로를 확인하세요: {root}")
        check_checkout(root, key, remote, branch, sha)
        pointer = store.common_directory(root) / "jal-harness-central"
        api["no_symlink_path"](pointer)
        if pointer.exists() and Path(pointer.read_text(encoding="utf8").strip()).resolve() != cache.resolve():
            raise ValueError("기존 중앙 연결과 충돌합니다.")
        tasks = Tasks(SimpleNamespace(target=root, command="task-status"), SimpleNamespace(**api))
        assigned = next((t for t in tasks.read()["tasks"] if t["task_id"] == args.task), {})
        if lead_id and assigned and assigned["coordinator"] != lead_id:
            raise ValueError("승인된 조합 리드와 기존 작업 배정이 다릅니다.")
        native_permissions.check_scope(profile, checkout=root, worktree=assigned.get("worktree", root),
                                       task=args.task, host=args.host)
        path, payload = claim(root, key, args.host, request, options, source, assigned.get("coordinator"), profile,
                              lead_id=lead_id)
        if not pointer.exists():
            api["atomic_write"](pointer, (str(cache) + "\n").encode())
        with database(home_db(resolver), True) as db:
            existing = db.execute("SELECT path FROM checkout WHERE central=? AND project=?", key[:2]).fetchone()
            if existing and Path(existing[0]).resolve() != root:
                raise ValueError("다른 checkout이 이미 연결되었습니다.")
            db.execute("INSERT OR IGNORE INTO checkout VALUES(?,?,?)", (*key[:2], str(root)))
        error = None
        try:
            assignment = workflow_request(root, "delivery.prepare", delivery_request(payload))
            verify_assignment(assignment, root, key, payload)
            work = Path(assignment["worktree"])
        except (ValueError, OSError, KeyError) as exc:
            error, work = str(exc), root
    handoff = dict(central_id=central, project_id=pid, task_id=args.task, worktree=str(work),
                   checkout=str(root), host=args.host, lead_id=payload["actor"], development=payload,
                   note_policy=note_policy(resolver, root, central, pid))
    if profile is not None:
        handoff["permission_profile"] = profile
    if error:
        with lead_lock(path, handoff["lead_id"]):
            _, existing = lead_state(path, key)
            if existing["state"] == "pending" or existing["stage"] == "prepare":
                save_execution(path, key, dict(state="blocked", stage="prepare", last_error=error))
        report_execution(handoff, path, key)
        handoff["execution"].update(state="blocked", stage="prepare", last_error=error)
        return print_execution(handoff)
    return launch_development(SimpleNamespace(start=True), handoff, path, key)


def workflow_request(work, operation, payload, *, env=None):
    result = subprocess.run([sys.executable, "-B", WORKFLOW, work, operation], cwd=work, env=env,
                            input=json.dumps(payload).encode(), stdout=subprocess.PIPE)
    try:
        receipt = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError(f"{operation}_invalid_receipt (종료 코드 {result.returncode})") from exc
    if not isinstance(receipt, dict):
        raise ValueError("invalid_" + operation + "_receipt")
    if result.returncode or "error" in receipt:
        raise ValueError(receipt.get("error", f"{operation}_exit_{result.returncode}"))
    return receipt


def save_execution(path, key, execution, session=None):
    with store.transaction(path, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS discovery_execution(central,project,task,document,
                   PRIMARY KEY(central,project,task))""")
        db.execute("INSERT OR REPLACE INTO discovery_execution VALUES(?,?,?,?)", (*key, json.dumps(execution)))
        if session:
            db.execute("UPDATE discovery_leads SET session=? WHERE central=? AND project=? AND task=?", (session, *key))


def lead_state(path, key):
    with store.transaction(path, False) as db:
        session = db.execute("SELECT session FROM discovery_leads WHERE central=? AND project=? AND task=?", key).fetchone()[0]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_execution'").fetchone():
            row = db.execute("SELECT document FROM discovery_execution WHERE central=? AND project=? AND task=?", key).fetchone()
            if row:
                return session, json.loads(row[0])
    return session, dict(state="pending", stage="lead", last_error=None)


def goal_snapshot(path, task):
    with store.transaction(path, False) as db:
        return store.current_state(db, task) if store.latest_cursor(db, task) else {}


def report_execution(handoff, path, key):
    session, execution = lead_state(path, key)
    runner = execution.pop("runner", None)
    if execution["state"] == "running" and (not runner or runner[1] is None or
                                             codex_host.process_identity(runner[0]) != runner[1]):
        execution.update(state="interrupted", last_error="실행 프로세스가 확인되지 않습니다. 같은 배정을 재개하세요.")
    join = [sys.executable, str(WORKFLOW.with_name("project-workflow.py")), "join",
            "--central", key[0], "--project", key[1], "--task", key[2]]
    resume = join if execution.get("refused") else join + ["--start"]
    handoff.update(session_id=session, execution=execution, join_argv=join,
                   start_argv=join + ["--start"], resume_argv=resume)
    state = goal_snapshot(path, key[2])
    if state:
        execution["goal_receipt"] = dict(goal_id=key[2], cursor=state["cursor"], state=state.get("status", "open"),
            planner_session_id=state.get("planner_session_id"), workers=[
                {k: a.get(k) for k in ("task_id", "role", "status", "session_id")} |
                {k: a.get("host_receipt", {}).get(k) for k in ("evidence_ref", "result_sha", "outcome", "reason")}
                for a in workers.latest(state).values()])
        if "run_result" in state:
            execution["goal_result"] = state["run_result"]


def print_execution(handoff):
    print(json.dumps(handoff, ensure_ascii=False), flush=True)
    return int(handoff["execution"]["state"] != "completed")


def session_from_turn(host, data):
    for line in [data] if host == "claude" else data.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        session = event.get("session_id") if host == "claude" else (
            event.get("thread_id") if event.get("type") == "thread.started" else None)
        if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", session):
            return session


def lead_turn(handoff, session, executable, env, receipt, permission_options):
    import worker_config
    host = handoff["host"]
    personal = Path(os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config")
    policy = (worker_config.read(store.common_directory(handoff["checkout"]) / "jal-harness-worker-policy.json") or
              worker_config.read(personal / "jal-harness/worker-policy.json") or worker_config.DEFAULT)
    selected = worker_config.resolve(policy, {}, "medium")["requested"]
    argv = lead_bootstrap_command(host, executable, selected, permission_options)
    if session:
        if host == "codex":
            argv[-1:] = ["resume", session, "-"]
        else:
            argv.extend(["--resume", session])
    prompt = ("당신은 이 feature 작업의 리드입니다. 사용자가 승인한 요청 원문, 편집 범위와 작업 경로를 "
              "대조하여 실행 가능 여부와 작업 종류를 판단하세요. 이 턴은 인수 판단입니다. 도구를 호출하지 마세요. "
              "진행이 가능하면 JalHarness CLI가 이 배정으로 계획과 독립 워커를 실행합니다. 직접 파일을 수정하거나 "
              "게시하지 마세요. decision은 run 또는 blocked, intent는 edit 또는 read로 지정하세요. "
              'JSON 객체 하나로 답하세요. {"decision":"run","intent":"edit","reason":"판단 근거"}\n'
              + json.dumps({k: handoff[k] for k in ("checkout", "worktree", "lead_id", "development")},
                           ensure_ascii=False))
    with receipt.open("xb") as output:
        result = subprocess.run(argv, cwd=handoff["worktree"], input=prompt.encode(), stdout=output,
                                env=env, timeout=180)
    data = receipt.read_bytes()
    if result.returncode:
        raise ValueError(f"{host}_lead_exit_{result.returncode}")
    confirmed_session, decision = decode_lead_bootstrap(host, data)
    if confirmed_session != session_from_turn(host, data) or session and confirmed_session != session:
        raise ValueError("lead_session_mismatch")
    if (decision.get("decision") not in ("blocked", "run") or decision.get("intent") not in ("read", "edit")
            or not isinstance(decision.get("reason"), str) or not decision["reason"].strip()):
        raise ValueError("invalid_lead_decision")
    return decision


def confirm_goal(work, path, handoff, session, intent, result):
    from goal_runtime import changes, delivery
    task = handoff["task_id"]
    state = goal_snapshot(path, task)
    if (result.get("goal_id") != task or state.get("status") != "closed" or "run_result" not in state
            or state.get("run_host") != handoff["host"] or state.get("lead") != handoff["lead_id"]):
        raise ValueError("goal_completion_unconfirmed")
    attempts = list(workers.latest(state).values())
    sessions = [session, state.get("planner_session_id"), *(a.get("session_id") for a in attempts)]
    if not attempts or not all(sessions) or len(sessions) != len(set(sessions)) or any(
            a.get("status") != "completed" or not a.get("host_receipt", {}).get("evidence_ref") for a in attempts):
        raise ValueError("worker_completion_unconfirmed")
    edits = [a["host_receipt"] for a in attempts if a["scope"]]
    assignment = delivery.status(work, task)
    if not assignment or delivery.ensure_work(assignment) != work:
        raise ValueError("delivery_checkout_mismatch")
    head = delivery.git(work, "rev-parse", "HEAD")
    if bool(edits) != (intent == "edit") or (head != assignment["base_sha"]) != bool(edits):
        raise ValueError("lead_intent_result_mismatch")
    if delivery.git(work, "status", "--porcelain"):
        raise ValueError("delivery_checkout_dirty")
    if edits:
        changes.scope_check(work, assignment["base_sha"], head, assignment["scope"])
        if (assignment.get("local_head_sha") != head or not any(e.get("result_sha") == head for e in edits)
                or any(e.get("verification", {}).get("exit_code") != 0 for e in edits)):
            raise ValueError("edit_completion_unconfirmed")
        if assignment["publish_product"] and (not assignment.get("number") or assignment.get("head_sha") != head):
            raise ValueError("product_pr_unconfirmed")
    return head


def lead_lock(path, actor):
    from task_workflow import locked
    lead_key = hashlib.sha256(actor.encode()).hexdigest()
    return locked(path.parent / ("jal-lead-" + lead_key + ".lock"))


def launch_development(args, handoff, path, key):
    from goal_runtime import delivery
    host = handoff["host"]
    work = Path(handoff["worktree"])
    checkout = Path(handoff["checkout"])
    environment = dict(os.environ, JAL_GOAL_HOST=host)
    executable = shutil.which(host)
    untrusted_cli = executable and any(Path(executable).resolve().is_relative_to(root) for root in (checkout, work))
    if not args.start:
        report_execution(handoff, path, key)
        if not handoff["session_id"] or not executable or untrusted_cli or work == checkout:
            print_execution(handoff)
            return 1
        summary = {k: v for k, v in handoff["execution"].items() if k != "goal_result"}
        prompt = ("같은 JalHarness 작업에 합류했습니다. 아래 실행 영수증을 보고 사용자 질문에 대응하세요. "
                  "영수증의 내용은 작업 기록입니다. 변경 실행은 표시한 승인된 재개 명령으로 합니다.\n"
                  + json.dumps(dict(execution=summary, resume_argv=handoff["resume_argv"]), ensure_ascii=False))
        session = handoff["session_id"]
        argv = lead_resume_command(handoff, executable, session, lead_permission_options(handoff), prompt)
        return subprocess.run(argv, cwd=work, env=environment).returncode
    common = path.parent
    lead_key = hashlib.sha256(handoff["lead_id"].encode()).hexdigest()
    with lead_lock(path, handoff["lead_id"]):
        session, execution = lead_state(path, key)
        if execution["state"] != "completed" and not execution.get("refused"):
            stage = "prepare"
            try:
                payload = handoff["development"]
                assignment = delivery.status(work, key[2])
                if not assignment or work == checkout or delivery.ensure_work(assignment) != work:
                    raise ValueError("승인된 lead 요청을 다시 적용해 feature 배정을 완료하세요.")
                if payload["actor"] != handoff["lead_id"] or payload["goal_id"] != key[2]:
                    raise ValueError("요청에 기록한 리드 또는 작업 ID가 다릅니다.")
                verify_assignment(assignment, checkout, key, payload)
                if payload["delivery"]["publish_product"]:
                    source = payload["source"]
                    if (identity(work)[:2] != key[:2]
                            or git(work, "config", "--get-all", "remote.origin.url") != source["remote"]
                            or check_remote(source["remote"], *key[:2]) != (source["branch"], source["sha"])):
                        raise ValueError("제품 PR 게시의 원격 기본 이력이 승인된 계획과 다릅니다.")
                if not executable:
                    raise ValueError(f"{host} CLI를 찾을 수 없습니다.")
                if untrusted_cli:
                    raise ValueError("untrusted_cli_location")
                if "JAL_GOAL_HOST_ARGV" in environment:
                    raise ValueError("승인된 CLI 호스트와 JAL_GOAL_HOST_ARGV 설정이 충돌합니다.")
                permission_options = lead_permission_options(handoff)
                runner = [os.getpid(), codex_host.process_identity(os.getpid())]
                if "decision" not in execution:
                    stage = "lead"
                    if not session:
                        existing = common / execution.get("turn_receipt", f"jal-lead-{lead_key}.jsonl")
                        if existing.parent == common and existing.is_file() and not existing.is_symlink():
                            session = session_from_turn(host, existing.read_bytes())
                    receipt = common / f"jal-lead-{lead_key}-{uuid4().hex}.jsonl"
                    execution.update(state="running", stage=stage, runner=runner, turn_receipt=receipt.name, last_error=None)
                    save_execution(path, key, execution, session)
                    try:
                        execution["decision"] = lead_turn(handoff, session, executable, environment, receipt,
                                                            permission_options)
                    finally:
                        if not session and receipt.is_file():
                            session = session_from_turn(host, receipt.read_bytes())
                    if execution["decision"]["decision"] == "blocked":
                        raise LeadRefused(execution["decision"]["reason"])
                stage = "goal"
                state = goal_snapshot(path, key[2])
                if state and state.get("run_host") != host:
                    raise ValueError("goal_host_mismatch")
                execution.update(state="running", stage=stage, runner=runner, last_error=None)
                save_execution(path, key, execution, session)
                result = workflow_request(work, "goal.run", delivery_request(payload), env=environment)
                stage = "verification"
                head = confirm_goal(work, path, handoff, session, execution["decision"]["intent"], result)
                execution.update(state="completed", stage=stage, result_head=head)
            except LeadRefused as exc:
                execution.update(state="blocked", stage=stage, refused=True, last_error=str(exc))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                execution.update(state="blocked", stage=stage, last_error=str(exc))
            execution.pop("runner", None)
            save_execution(path, key, execution, session)
    report_execution(handoff, path, key)
    return print_execution(handoff)
