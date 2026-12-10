"""목표별 PR 의도, 호스트 관측 및 실제 Git 도달을 기록한다."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from . import host, workers
from .plan import GoalError, fields, integer, scope, text


IDENTITY = ("host", "repository", "pr_id")
PINS = (*IDENTITY, "target_ref", "head_sha", "base_sha", "task_id", "merge_key", "required_checks")
OPERATIONS = {
    "change.merge": PINS, "change.reconcile": PINS,
    "criterion.report": ("criterion_id", "target_sha", "outcome", "evidence_ref"),
    "goal.close": ("target_ref", "final_sha"),
}
GIT_ENV_KEYS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_ALLOW_PROTOCOL")
GIT_SETUP_ENV = {"GIT_CONFIG", "GIT_CONFIG_SYSTEM", "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
                 "GIT_IMPLICIT_WORK_TREE", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"}
GIT_CONFIG_KEY = re.compile(r"[A-Za-z0-9-]+\.(?:[^\r\n\0]+\.)?[A-Za-z][A-Za-z0-9-]*")
GIT_SQ = r"'[^']*'(?:\\['!]'[^']*')*"
GIT_PARAMETER = re.compile(rf"({GIT_SQ})(?:(=)({GIT_SQ})?)?(?=[ \t\r\n\v\f]|$)")


def validate(op, req, *, local_product=False):
    fields(req, ("goal_id", "actor", "lead_generation", "operation_id", *OPERATIONS[op]))
    for key, value in req.items():
        if local_product and key == 'pr_id' and value is None:
            continue
        if key in ("lead_generation", "pr_id"):
            integer(value, 1)
        elif key == "required_checks":
            scope(value)
        else:
            text(value)
            if key.endswith("_sha") and not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value):
                raise GoalError("invalid_sha")


def command_config(source):
    count = source.get("GIT_CONFIG_COUNT", "0")
    if not re.fullmatch(r"[0-9]{1,10}", count) or int(count) > len(source) // 2:
        raise GoalError("git_observation_failed")
    for index in range(int(count)):
        key = source.get(f"GIT_CONFIG_KEY_{index}")
        value = source.get(f"GIT_CONFIG_VALUE_{index}")
        if key is None or value is None:
            raise GoalError("git_observation_failed")
        yield key, value

    # Git은 인덱스 설정 다음에 자체 인용 형식의 명령줄 설정을 적용한다.
    parameters = source.get("GIT_CONFIG_PARAMETERS", "")
    offset = 0
    while offset < len(parameters):
        match = GIT_PARAMETER.match(parameters, offset)
        if not match:
            raise GoalError("git_observation_failed")
        key = re.sub(r"'\\(['!])'", r"\1", match[1][1:-1])
        if match[2]:
            yield key, re.sub(r"'\\(['!])'", r"\1", match[3][1:-1]) if match[3] is not None else None
        else:
            name, separator, value = key.partition("=")
            yield name, value if separator else None
        offset = match.end()
        while offset < len(parameters) and parameters[offset] in " \t\r\n\v\f":
            offset += 1


def exact_local_path(value):
    if not value or not isinstance(value, str) or value.startswith(("//", "\\\\")):
        return None
    parts = re.split(r"[/\\]" if os.name == "nt" else "/", value)
    if any(part in (".", "..") for part in parts) or re.search(r"[\x00-\x1f\x7f*?]", value):
        return None
    path = Path(value)
    return path if path.is_absolute() else None


def git_env(checkout=None):
    source = dict(os.environ)
    env = {key: value for key, value in source.items() if not key.startswith("GIT_") or key in GIT_ENV_KEYS}
    if checkout is None:
        return env

    if GIT_SETUP_ENV.intersection(source):
        raise GoalError("git_observation_failed")
    global_config = source.get("GIT_CONFIG_GLOBAL")
    if global_config is not None and global_config != os.devnull and exact_local_path(global_config) is None:
        raise GoalError("git_observation_failed")
    if "GIT_TEST_ASSUME_DIFFERENT_OWNER" in source:
        env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = source["GIT_TEST_ASSUME_DIFFERENT_OWNER"]

    root = exact_local_path(os.fspath(checkout))
    reset, exact = False, None
    for key, value in command_config(source):
        if not GIT_CONFIG_KEY.fullmatch(key):
            raise GoalError("git_observation_failed")
        key = key.lower()
        if key == "safe.directory":
            if not value:
                reset, exact = True, None
            elif root is not None and exact_local_path(value) == root:
                exact = value
        elif key.startswith(("include.", "includeif.", "safe.", "extensions.")):
            raise GoalError("git_observation_failed")
        elif key.startswith("core.") and key != "core.hookspath":
            # 초기화에 영향을 주는 설정을 버리면 원래 Git이 거부한 접근이 허용될 수 있다.
            if key != "core.autocrlf" or (value is not None and value.lower() not in (
                    "true", "false", "input", "yes", "no", "on", "off", "0", "1")):
                raise GoalError("git_observation_failed")

    # 빈 값은 현재 경로에 해당하는 항목이 없어도 파일 설정의 이전 승인을 취소한다.
    values = [""] if reset else []
    if exact is not None:
        values.append(exact)
    if values:
        env["GIT_CONFIG_COUNT"] = str(len(values))
        for index, value in enumerate(values):
            env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
            env[f"GIT_CONFIG_VALUE_{index}"] = value

    if exact is not None:
        verify_worktree(root, env)
    return env


def verify_worktree(root, env):
    # Git 자체의 경로·소유권 검사를 현재 경로에 한정하며 실제 명령은 한 번만 실행한다.
    result = subprocess.run(["git", "--no-replace-objects", "-C", root, "rev-parse", "--path-format=absolute",
                             "--show-toplevel", "--is-inside-work-tree", "--is-bare-repository"],
                            env=env, capture_output=True, timeout=30)
    lines = result.stdout.splitlines()
    if (result.returncode or len(lines) != 3 or lines[1:] != [b"true", b"false"] or
            exact_local_path(os.fsdecode(lines[0])) != root or root.resolve() != root):
        raise GoalError("git_observation_failed")


def git_result(checkout, *args):
    return subprocess.run(["git", "--no-replace-objects", "-C", checkout, *args],
                          env=git_env(checkout), capture_output=True, timeout=30)


def git(checkout, *args):
    result = git_result(checkout, *args)
    if result.returncode:
        raise GoalError("git_observation_failed")
    return result.stdout


def tip(checkout, ref):
    if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
        raise GoalError("invalid_ref")
    git(checkout, "check-ref-format", ref)
    return git(checkout, "show-ref", "--verify", "--hash", ref).decode().strip()


@contextmanager
def pin_final_ref(checkout, ref, sha):
    if tip(checkout, ref) != sha:
        raise GoalError("stale_final_sha")
    with pin_refs(checkout, {ref: sha}):
        yield


@contextmanager
def pin_refs(checkout, refs):
    commands = []
    for ref, sha in refs.items():
        git(checkout, "check-ref-format", ref)
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
            raise GoalError("invalid_sha")
        commands.append(f"verify {ref} {sha}")
    # SQL 커밋 동안 ref가 움직이지 않도록 Git 검증 트랜잭션을 먼저 준비한다.
    with subprocess.Popen(["git", "-C", checkout, "update-ref", "--stdin"], env=git_env(checkout),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            proc.stdin.write("\n".join(["start", *commands, "prepare", ""]).encode())
            proc.stdin.flush()
            if proc.stdout.readline().strip() != b"start: ok" or proc.stdout.readline().strip() != b"prepare: ok":
                raise GoalError("stale_final_sha")
            yield
        finally:
            # EOF는 준비한 검증만 해제한다. ref 쓰기는 없다.
            proc.stdin.close()


def scope_check(checkout, base, head, roots):
    paths = git(checkout, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z",
                base, head, "--").split(b"\0")
    if not workers.within([p.decode("utf-8") for p in paths if p], roots):
        raise GoalError("outside_scope")


def lookup(checkout, req, action, before_merge=None):
    # 명시적으로 구성한 argv 호스트는 같은 PR·검사·SHA 쌍을 병합 시 원자 검증하는 운영 계약이다.
    packet = dict(req, action=action)
    external = "JAL_GOAL_PR_HOST_ARGV" in os.environ
    if req["host"] == "git" and not external:
        from . import git_pr
        # 같은 프로세스에서는 충돌 검사를 마친 뒤 ref 변경 직전에 파견을 기록한다.
        if before_merge:
            packet["before_merge"] = before_merge
        return git_pr.observe(checkout, packet)
    if before_merge:
        before_merge()
    if external:
        return host.call(checkout, packet, "JAL_GOAL_PR_HOST_ARGV")
    from . import github_pr
    return github_pr.observe(checkout, packet)


def eligible(checkout, state, req, row):
    from .validation import gate
    gate(checkout, state, req["target_ref"], req["head_sha"], req["task_id"])
    if row.get("atomic_pair") is False:
        raise GoalError("host_lacks_atomic_head_base")
    if row.get("status") != "open" or row.get("permission") is not True or row.get("mergeable") is not True:
        raise GoalError("pr_not_eligible")
    for key in ("head_sha", "base_sha"):
        if row.get(key) != req[key]:
            raise GoalError("stale_pr")
    target, source = req["target_ref"], row.get("head_ref")
    if tip(checkout, target) != req["base_sha"] or tip(checkout, source) != req["head_sha"]:
        raise GoalError("stale_ref")
    promotion = target != state["target_ref"]
    if promotion and source != state["target_ref"]:
        raise GoalError("invalid_promotion")
    checks, required = row.get("checks"), row.get("required_checks")
    if not isinstance(checks, list) or not isinstance(required, list) or not all(isinstance(s, str) for s in required):
        raise GoalError("unknown_check_policy")
    for name in set(req["required_checks"]) | set(required):
        matches = [c for c in checks if isinstance(c, dict) and c.get("name") == name]
        if len(matches) != 1 or not (matches[0].get("status") == "passed" and
                matches[0].get("head_sha") == req["head_sha"] and matches[0].get("base_sha") == req["base_sha"]
                and isinstance(matches[0].get("evidence_ref"), str) and matches[0]["evidence_ref"].strip()):
            raise GoalError("required_check_missing")
    ancestor = git(checkout, "merge-base", req["base_sha"], req["head_sha"]).decode().strip()
    scope_check(checkout, ancestor, req["head_sha"], state["scope"])
    task = workers.find(state["tasks"], "task_id", req["task_id"])
    if not promotion:
        scope_check(checkout, ancestor, req["head_sha"], task["scope"])


def reached_refs(checkout, state, shas):
    tips = {}
    for ref in {state["target_ref"], state["final_ref"]}:
        try:
            tips[ref] = tip(checkout, ref)
        except GoalError:
            continue
    result = {}
    for sha in shas:
        refs = []
        for ref, actual in tips.items():
            try:
                git(checkout, "merge-base", "--is-ancestor", sha, actual)
                refs.append(ref)
            except GoalError:
                continue
        result[sha] = sorted(refs)
    return result


def check_reachability(checkout, state):
    known = [c for c in state["changes"] if c.get("reached")]
    if known:
        observed = reached_refs(checkout, state, {c["merge_sha"] for c in known})
        for change in known:
            change["reached"] = [ref for ref in change["reached"] if ref in observed[change["merge_sha"]]]


def pending_changes(checkout, state):
    changes = state.get("changes", [])
    pending = [c for c in changes if c["status"] != "merged"]
    if state.get("status") == "closed":
        return [c for c in pending if c.get("dispatched")]
    source, target = state.get("target_ref"), state.get("final_ref")
    if not source or not target or source == target or not pending:
        return pending

    def promotion(change, observation):
        return (change.get("target_ref") == target and observation.get("head_ref") == source
                and all(change.get(k) and change[k] == observation.get(k)
                        for k in (*IDENTITY, "target_ref", "head_sha", "base_sha")))

    confirmed = []
    for change in changes:
        receipt = change.get("host_receipt") or {}
        if (change["status"] == "merged" and promotion(change, change.get("verification") or receipt)
                and all(receipt.get(k) == change[k] for k in (*IDENTITY, "target_ref"))
                and receipt.get("status") == "merged" and change.get("merge_sha")
                and receipt.get("merge_sha") == change["merge_sha"]
                and receipt.get("merged_head") == change["head_sha"]
                and receipt.get("merged_base") == change["base_sha"]
                and target in change.get("reached", [])):
            confirmed.append(change)
    if not confirmed:
        return pending

    try:
        current = tip(checkout, target)
    except (GoalError, OSError, subprocess.TimeoutExpired):
        return pending

    def superseded(change):
        observation = change.get("last_observation") or {}
        observed = (observation.get("status") == "open" or
                    (observation.get("status") == "rejected" and observation.get("mutation_started") is False))
        if (change["status"] != "blocked" or change.get("dispatched") or change.get("requests")
                or not observed or not promotion(change, observation)):
            return False
        for newer in confirmed:
            if (change["host"], change["repository"]) != (newer["host"], newer["repository"]):
                continue
            try:
                # 양쪽 고정 SHA가 각각 승격의 같은 쪽 이력에 속하고 결과가 현재 ref에 있어야 한다.
                for earlier, later in ((change["head_sha"], newer["head_sha"]),
                                       (change["base_sha"], newer["base_sha"]),
                                       (newer["merge_sha"], current)):
                    git(checkout, "merge-base", "--is-ancestor", earlier, later)
                return True
            except (GoalError, OSError, subprocess.TimeoutExpired):
                continue
        return False

    return [c for c in pending if not superseded(c)]


def confirm(checkout, state, req, change, row):
    sha = row.get("merge_sha")
    if (row.get("status") != "merged" or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
            or row.get("merged_head") != req["head_sha"] or row.get("merged_base") != req["base_sha"]):
        raise GoalError("unconfirmed_merge")
    if git(checkout, "show", "-s", "--format=%P", sha).decode().split() != [req["base_sha"], req["head_sha"]]:
        raise GoalError("unexpected_merge_parents")
    scope_check(checkout, req["base_sha"], sha, state["scope"])
    if req["target_ref"] == state["target_ref"]:
        task = workers.find(state["tasks"], "task_id", req["task_id"])
        scope_check(checkout, req["base_sha"], sha, task["scope"])
    shas = {c["merge_sha"] for c in state["changes"] if "merge_sha" in c} | {sha}
    reached = reached_refs(checkout, state, shas)
    if req["target_ref"] not in reached[sha] or change.get("merge_sha", sha) != sha:
        raise GoalError("merge_not_reached")
    return sha, reached


def change_request(path, checkout, op, req):
    from . import store
    goal = req["goal_id"]
    with store.transaction(path, True) as db:
        state = store.current_state(db, goal)
        workers.require_lead(state, req)
        prior = store.previous(db, op, req)
        if prior and prior["status"] != "unconfirmed":
            return prior
        task = workers.find(state["tasks"], "task_id", req["task_id"])
        if state.get("status") == "closed" and op == "change.merge":
            raise GoalError("goal_closed")
        if req["target_ref"] not in (state["target_ref"], state["final_ref"]):
            raise GoalError("target_not_allowed")
        store.check_pending(state, op, req)
        changes = state["changes"]
        change = next((c for c in changes if c["merge_key"] == req["merge_key"]), None)
        pins = {k: req[k] for k in PINS}
        if change and any(change[k] != v for k, v in pins.items()):
            if change["status"] != "blocked" or change.get("dispatched") or change.get("requests"):
                raise GoalError("merge_key_conflict")
            changes.remove(change)
            change = None
        if not change and op == "change.reconcile":
            raise GoalError("unknown_change")
        if not change:
            change = dict(pins, status="pending")
            changes.append(change)
        sent = change.get("dispatched", False)
        if not sent and (task["status"] == "cancelled" or workers.plan_block(state, task, workers.latest(state))):
            raise GoalError("task_blocked")
        request_key = req["operation_id"]
        old = change.setdefault("requests", {}).get(request_key)
        if old and old != [op, req]:
            raise GoalError("operation_conflict")
        change["requests"][request_key] = [op, req]
        if not old and not prior:
            store.append_event(db, "change.intent", dict(req, operation_id=str(uuid4())), state, {})

    def save(status, result, *, reachability=None, **updates):
        with store.transaction(path, True) as db:
            current = store.current_state(db, goal)
            workers.require_lead(current, req)
            entry = workers.find(current["changes"], "merge_key", req["merge_key"])
            if prior and prior["status"] == status and all(entry.get(k) == v for k, v in updates.items()):
                return prior
            # 후속 조회 오류를 요청별로 기록하되 이미 확정한 병합 영수증은 보존한다.
            if "merge_sha" not in entry or status == "merged":
                entry.update(updates, status=status)
            if reachability:
                for c in current["changes"]:
                    if c.get("merge_sha") in reachability:
                        c["reached"] = reachability[c["merge_sha"]]
            entry["requests"].pop(req["operation_id"], None)
            current["merged_pr_count"] = sum("merge_sha" in c for c in current["changes"])
            if prior:
                return store.append_event(db, "change.observed", dict(req, operation_id=str(uuid4()),
                                          requested_operation=req["operation_id"]), current, result)
            return store.append_event(db, op, req, current, result)

    row = change.get("last_observation", {})
    if (not sent and op == "change.reconcile" and row.get("reason") == "merge_conflict"
            and row.get("mutation_started") is False):
        return save("blocked", dict(status="blocked", reason="merge_conflict"))
    row = lookup(checkout, req, "lookup")
    try:
        if not all(row.get(k) == req[k] for k in (*IDENTITY, "target_ref")):
            raise GoalError(row.get("reason", "pr_identity_unconfirmed"))
        if not sent:
            if op != "change.merge":
                raise GoalError("merge_not_dispatched")
            check_reachability(checkout, state)
            if workers.plan_block(state, task, workers.latest(state)):
                raise GoalError("task_blocked")
            eligible(checkout, state, req, row)

            def dispatch():
                nonlocal sent
                with store.transaction(path, True) as db:
                    current = store.current_state(db, goal)
                    workers.require_lead(current, req)
                    for other in store.project_states(db):
                        for item in other.get("changes", []):
                            if item.get("dispatched") and all(item[k] == req[k] for k in IDENTITY):
                                raise GoalError("pr_already_claimed")
                    entry = workers.find(current["changes"], "merge_key", req["merge_key"])
                    entry.update(dispatched=True, status="pending", verification=row)
                    store.append_event(db, "change.dispatch", dict(req, operation_id=str(uuid4())), current, {})
                sent = True

            merge_request = dict(req, review_version=row.get("review_version"))
            row = lookup(checkout, merge_request, "merge", before_merge=dispatch)
            if not all(row.get(k) == req[k] for k in (*IDENTITY, "target_ref")):
                raise GoalError("unconfirmed_merge" if sent else row.get("reason", "merge_not_dispatched"))
            if row.get("status") == "rejected" and row.get("mutation_started") is False:
                return save("blocked", dict(status="blocked", reason=row.get("reason", "host_rejected")),
                            dispatched=False, last_observation=row)
            if not sent:
                raise GoalError("merge_not_dispatched")
        sha, reached = confirm(checkout, state, req, change, row)
    except (GoalError, UnicodeError, subprocess.TimeoutExpired) as exc:
        status = "unconfirmed" if sent else "blocked"
        return save(status, dict(status=status, reason=str(exc)), reached=[], last_observation=row)
    return save("merged", dict(status="merged", merge_sha=sha), merge_sha=sha, reachability=reached,
                host_receipt=row)
