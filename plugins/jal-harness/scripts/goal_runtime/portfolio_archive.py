"""하위 프로젝트의 등록된 CLI 세션에 상위 아카이빙 단계를 위임한다."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from time import monotonic
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from goal_runtime import changes, codex_host, host, native_host, portfolio_delivery as delivery, store, workers
from goal_runtime.plan import GoalError
from goal_runtime.workers import now


SESSION = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
SESSION_CHECKS = {
    "nonce", "working_root", "git_identity", "git_observation", "process_start", "process_ancestry",
    "host_process", "session_record", "environment_scope", "project_git_observation", "state_directory",
}
CROSS_OBSERVATION_WAIT = 180
CROSS_OBSERVATION_MAX_SPAN = 60
CROSS_OBSERVATION_MAX_AGE = 15


class ArchiveBlocked(GoalError):
    def __init__(self, reason, recovery):
        super().__init__(reason)
        self.recovery = recovery


class ArchiveSessionRequired(GoalError):
    def __init__(self, check):
        super().__init__("assigned_archive_session_required")
        self.check = check


def session_id(value):
    return isinstance(value, str) and SESSION.fullmatch(value) is not None


def process_identity(pid):
    identity = codex_host.process_identity(pid)
    if identity is not None or sys.platform != "darwin":
        return identity
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, timeout=5)
    return result.stdout.decode().strip() or None


def session_from_output(family, raw):
    for line in raw.splitlines() if family == "codex" else (raw,):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            value = event.get("session_id") if family == "claude" else None
            if family == "codex" and event.get("type") == "thread.started":
                value = event.get("thread_id")
            if session_id(value):
                return value


def clean_environment():
    return {key: value for key, value in changes.git_env().items() if not key.startswith("ORCA_")
            and key not in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                            "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}


def environment_scope():
    keys = ("JAL_HARNESS_HOME", "JAL_GOAL_PR_HOST_ARGV", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
            "GIT_ALLOW_PROTOCOL", "GH_HOST", "GH_TOKEN", "GITHUB_TOKEN")
    return sha256(json.dumps([os.environ.get(key) for key in keys]).encode()).hexdigest()


def codex_startup_diagnostic(event):
    item = event.get("item", {})
    message = item.get("message")
    return (event.get("type") == "item.completed" and item.get("type") == "error" and isinstance(message, str)
            and (message.startswith("`[features].multi_agent` is deprecated.")
                 or (message.startswith("Codex could not update marketplace `")
                     and message.endswith("git ls-remote marketplace source failed with status exit code: 128: "
                                          "fatal: transport 'https' not allowed"))))


def confirm_codex_bootstrap(events):
    starts = [index for index, event in enumerate(events) if event.get("type") == "turn.started"]
    ends = [index for index, event in enumerate(events) if event.get("type") == "turn.completed"]
    start = starts[0] if starts else -1
    if len(starts) > 1 or len(ends) != 1 or start >= ends[0]:
        raise GoalError("native_archive_turn_unconfirmed")
    for index, event in enumerate(events):
        kind = event.get("type", "")
        if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed", "error"):
            # 턴 실패와 최상위 오류는 아래의 호스트 결과 판독에서 거부한다.
            continue
        if index < start and codex_startup_diagnostic(event):
            continue
        if (start < index < ends[0] and kind.startswith("item.")
                and event.get("item", {}).get("type") in ("reasoning", "agent_message")):
            continue
        raise GoalError("native_archive_turn_unconfirmed")


def receipt(family, raw, flags, expected):
    events = [json.loads(line) for line in raw.splitlines()] if family == "codex" else [json.loads(raw)]
    if family == "codex":
        confirm_codex_bootstrap(events)
    if family == "claude" and (events[0].get("subtype") != "success" or events[0].get("permission_denials")):
        raise GoalError("native_archive_turn_unconfirmed")
    session, result = native_host.decode(family, raw)
    observed = event_session(family, events) if family == "codex" else session_from_output(family, raw)
    if not session_id(session) or (expected and session != expected) or session != observed:
        raise GoalError("native_archive_session_mismatch")
    if result != {"received": True, "nonce": flags["nonce"]}:
        raise GoalError("native_archive_receipt_unconfirmed")
    return session


def cli_options(base, family):
    import worker_config

    executable = shutil.which(family)
    if not executable or (os.name == "nt" and Path(executable).suffix.lower() != ".exe"):
        raise GoalError(f"{family}_archive_executable_unavailable")
    if Path(executable).resolve().is_relative_to(Path(base).resolve()):
        raise GoalError("untrusted_archive_cli_location")
    personal = Path(os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config")
    policy = (worker_config.read(store.common_directory(base) / "jal-harness-worker-policy.json") or
              worker_config.read(personal / "jal-harness/worker-policy.json") or worker_config.DEFAULT)
    return executable, worker_config.resolve(policy, {}, "medium")["requested"]


def claude_config():
    directory = os.environ.get("CLAUDE_CONFIG_DIR")
    if directory:
        path = Path(directory).resolve()
        return path, path / ".claude.json"
    return Path.home() / ".claude", Path.home() / ".claude.json"


def require_claude_trust(base):
    # Claude의 비대화형 실행은 신뢰 질문을 생략하므로 기존 사용자 결정을 읽는다.
    _, configuration = claude_config()
    try:
        common = store.common_directory(base)
        projects = json.loads(configuration.read_bytes()).get("projects", {})
        decisions = {Path(path): info["hasTrustDialogAccepted"] for path, info in projects.items()
                     if isinstance(info, dict) and isinstance(info.get("hasTrustDialogAccepted"), bool)}
        # 연결 worktree는 기준 checkout의 신뢰를 공유하지만 별도 저장소는 공유하지 않는다.
        root = common.parent if common.name == ".git" else base
        trusted = decisions.get(base, decisions.get(root, False))
    except (OSError, ValueError, AttributeError, TypeError):
        trusted = False
    if not trusted:
        raise ArchiveBlocked("claude_archive_workspace_trust_unconfirmed", dict(
            mode="interactive_workspace_trust", cwd=str(base), resume_argv=["claude"],
            instruction="Claude Code의 일반 대화형 CLI에서 이 경로의 신뢰 질문을 검토한 후 상위 요청을 재실행하세요."))


def claude_saved_mode(session):
    configuration, _ = claude_config()
    try:
        transcripts = list((configuration / "projects").glob(f"*/{session}.jsonl"))
        if len(transcripts) == 1:
            with transcripts[0].open("rb") as transcript:
                mode = None
                for entry in events(transcript):
                    observed = entry.get("permissionMode")
                    if entry.get("sessionId") == session and isinstance(observed, str):
                        mode = observed
                return mode
    except OSError:
        return None


def codex_saved_read_only(session):
    directory = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    transcripts = list(directory.rglob(f"rollout-*-{session}.jsonl"))
    if len(transcripts) != 1:
        return None
    saved = None
    with transcripts[0].open("rb") as transcript:
        for event in events(transcript):
            if event.get("type") != "turn_context":
                continue
            policy = event.get("payload", {})
            permissions = (policy.get("permission_profile") or {}).get("file_system", {})
            if permissions.get("type") == "restricted":
                saved = all(entry.get("access") != "write" for entry in permissions.get("entries", []))
            else:
                sandbox = (policy.get("sandbox_policy") or {}).get("type")
                saved = sandbox == "read-only" if sandbox else None
            if saved is True:
                return True
    return saved


def claude_command(executable, selected, *, session=None, action=False):
    argv = [executable, "-p", "--output-format", "stream-json" if action else "json",
            "--permission-prompts", "none", "--tools", "Bash" if action else "",
            "--strict-mcp-config", "--disable-slash-commands"]
    for option in ("effort", "model"):
        if selected.get(option):
            argv.extend(["--" + option, selected[option]])
    if action:
        argv.append("--verbose")
    if session:
        argv.extend(["--resume", session])
    return argv


def codex_command(executable, selected, *, permission_profile=None, checkout=None, worktree=None, task=None):
    argv = native_host.command("codex", executable, False, selected)
    index = argv.index("--sandbox")
    del argv[index:index + 2]
    if permission_profile is not None:
        from goal_runtime.native_permissions import codex_options

        argv[-1:-1] = codex_options(permission_profile, checkout=checkout, worktree=worktree, task=task)
    return argv


def check_claude_scope(profile, checkout, worktree, task):
    if profile is not None:
        from goal_runtime.native_permissions import check_scope

        check_scope(profile, checkout=checkout, worktree=worktree, task=task, host="claude")


def bootstrap_directory(base, family, session, key, scope):
    return native_host.native_directory(base, ["portfolio-archive", key, family, session, scope])


def turn(base, family, session, key, scope, *, permission_profile=None, worktree=None):
    if family == "claude":
        require_claude_trust(base)
        check_claude_scope(permission_profile, base, worktree, scope.get("task"))
    executable, selected = cli_options(base, family)
    database = store.database_path(base)
    directory = bootstrap_directory(base, family, session, key, scope)
    directory.mkdir(parents=True, exist_ok=True)
    intent, output, process, finished = (directory / name for name in
                                         ("turn.json", "stdout.jsonl", "process.json", "exit.json"))
    with host.attempt_lock(database, "portfolio-turn:" + directory.name, wait=True):
        if any(p.resolve() != p for p in (intent, output, process, finished)):
            raise GoalError("storage_path_redirected")
        if intent.exists():
            flags = json.loads(intent.read_bytes())
            if flags.get("permission_profile") != permission_profile:
                raise GoalError("archive_permission_profile_changed")
            started = json.loads(process.read_bytes()) if process.exists() else {}
            if started.get("start") and process_identity(started["pid"]) == started["start"]:
                raise GoalError("native_archive_turn_running")
            raw = output.read_bytes() if output.exists() else b""
            try:
                if finished.exists() and json.loads(finished.read_bytes()) != 0:
                    raise GoalError("native_archive_turn_not_completed")
                return receipt(family, raw, flags, session)
            except ValueError as exc:
                known_session = session_from_output(family, raw)
                if known_session and session and known_session != session:
                    raise GoalError("native_archive_session_mismatch") from exc
                if not known_session and output.exists() and not finished.exists():
                    raise GoalError("native_archive_launch_unconfirmed") from exc
                session = session or known_session
        flags = dict(nonce=uuid4().hex, requested=selected, **scope)
        if permission_profile is not None:
            flags["permission_profile"] = permission_profile
        native_host.save(intent, flags)
        if family == "claude":
            argv = claude_command(executable, selected, session=session)
        else:
            argv = codex_command(executable, selected, permission_profile=permission_profile,
                                 checkout=base, worktree=worktree, task=scope.get("task"))
            if session:
                argv[-1:] = ["resume", session, "-"]
        answer = json.dumps(dict(received=True, nonce=flags["nonce"]))
        prompt = ("JalHarness 아카이빙의 새 역할 세션을 준비합니다. 배정 이후 이 세션에서 작업을 요청합니다. "
                  "이 턴에서 도구 호출이나 파일·Git·권한 변경 없이 다음 JSON 객체를 그대로 반환하세요.\n"
                  + answer + "\n인계 데이터\n" + json.dumps(scope, ensure_ascii=False))
        finished.unlink(missing_ok=True)
        process.unlink(missing_ok=True)
        with output.open("wb") as stream, (directory / "stderr.log").open("wb") as diagnostics:
            try:
                child = subprocess.Popen(argv, cwd=base, env=clean_environment(), stdin=subprocess.PIPE,
                                         stdout=stream, stderr=diagnostics)
            except OSError:
                native_host.save(finished, -1)
                raise
            with child:
                native_host.save(process, dict(pid=child.pid, start=process_identity(child.pid)))
                try:
                    child.communicate(prompt.encode(), timeout=180)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    native_host.save(finished, child.returncode)
                    raise GoalError(f"{family}_archive_turn_timed_out") from None
        native_host.save(finished, child.returncode)
        if child.returncode:
            raise GoalError(f"{family}_archive_exit_{child.returncode}")
        return receipt(family, output.read_bytes(), flags, session)


def assigned_profile(base, family, session, key, scope, approved):
    if approved is None:
        return None
    directory = bootstrap_directory(base, family, None, key, scope)
    if not (directory / "turn.json").is_file():
        raise GoalError("archive_permission_profile_unconfirmed")
    flags = read(directory / "turn.json")
    if (flags.get("permission_profile") != approved or read(directory / "exit.json") != 0
            or receipt(family, (directory / "stdout.jsonl").read_bytes(), flags, session) != session):
        raise GoalError("archive_permission_profile_changed")
    return approved


def ancestors():
    # CLI가 시작한 실제 자식 프로세스인지 운영체제에서 확인한다.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Process(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                        ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                        ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                        ("exe", wintypes.WCHAR * 260)]

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        handle = api.CreateToolhelp32Snapshot(2, 0)
        if handle == ctypes.c_void_p(-1).value:
            return
        entry = Process(size=ctypes.sizeof(Process))
        parents = {}
        try:
            valid = api.Process32FirstW(wintypes.HANDLE(handle), ctypes.byref(entry))
            while valid:
                parents[entry.pid] = entry.parent
                valid = api.Process32NextW(wintypes.HANDLE(handle), ctypes.byref(entry))
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
    else:
        data = subprocess.run(["ps", "-e", "-o", "pid=,ppid="], capture_output=True, check=True, timeout=5)
        parents = {int(pid): int(parent) for pid, parent in map(bytes.split, data.stdout.splitlines())}
    pid, seen = os.getpid(), set()
    while (pid := parents.get(pid)) and pid not in seen:
        seen.add(pid)
        yield pid


def events(raw):
    for line in raw.splitlines() if isinstance(raw, (bytes, str)) else raw:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def event_session(family, records):
    if family == "codex":
        sessions = {e.get("thread_id") for e in records if e.get("type") == "thread.started"}
    else:
        sessions = {e.get("session_id") for e in records if e.get("type") in ("system", "result")
                    and (e.get("subtype") == "init" or e.get("type") == "result")}
    if len(sessions) == 1:
        return sessions.pop()


def claude_tool_calls(records):
    return (block for event in records if event.get("type") == "assistant"
            for block in event.get("message", {}).get("content", [])
            if block.get("type") == "tool_use" and block.get("name") in ("Bash", "PowerShell"))


def claude_mode_compatible(saved, effective):
    manual = {"default", "manual", "dontAsk"}
    supported = manual | {"plan", "acceptEdits", "auto", "bypassPermissions"}
    if saved not in supported or effective not in supported:
        return False
    if saved == "plan" or effective == "plan":
        return False
    if saved in manual:
        return effective in manual
    if saved == "acceptEdits":
        return effective in manual | {"acceptEdits"}
    return effective != "bypassPermissions" or saved == effective


def read(path):
    if path.resolve() != path:
        raise GoalError("storage_path_redirected")
    return json.loads(path.read_bytes())


def json_digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def shell_command(family, argv):
    if family == "codex" and os.name == "nt":
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    return shlex.join([arg.replace("\\", "/") if os.name == "nt" else arg for arg in argv])


def operation_argv(directory, nonce, phase, digest=None):
    argv = [sys.executable, "-B", str(Path(__file__).resolve()), str(directory), nonce, phase]
    return [*argv, "--expect-plan", digest] if digest else argv


def matches_cli_process(runtime, family, session):
    pid, argv = runtime["pid"], runtime["argv"]
    resume = ["resume", session, "-"] if family == "codex" else ["--resume", session]
    if argv[-len(resume):] != resume:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        image = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(image))
        try:
            ok = api.QueryFullProcessImageNameW(wintypes.HANDLE(handle), 0, image, ctypes.byref(size))
            return bool(ok and Path(image.value).resolve() == Path(argv[0]).resolve())
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
    if sys.platform.startswith("linux"):
        actual = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        return [os.fsencode(arg) for arg in argv[1:]] == actual[-len(argv) + 1:]
    command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "args="], capture_output=True, timeout=5)
    return command.returncode == 0 and command.stdout.rstrip().endswith(os.fsencode(" ".join(resume)))


def codex_shell_matches(recorded, expected):
    if recorded == expected or recorded.endswith(' -Command "' + expected + '"'):
        return True
    try:
        command = shlex.split(recorded)
    except ValueError:
        return False
    return len(command) == 3 and command[1] in ("-c", "-lc", "-Command") and command[2] == expected


def tool_receipt(directory, intent, completed):
    records = list(events((directory / "stdout.jsonl").read_bytes()))
    family = intent["family"]
    if event_session(family, records) != intent["session"]:
        raise GoalError("native_archive_session_mismatch")
    digest = completed["preview_sha256"]
    expected = {phase: shell_command(family, operation_argv(directory, intent["nonce"], phase,
                       digest if phase == "apply" else None)) for phase in ("preview", "apply")}
    markers = {"preview": digest, "apply": completed["execution_id"]}
    if family == "codex":
        calls = [e["item"] for e in records if e.get("type") == "item.completed"
                 and e.get("item", {}).get("type") == "command_execution"]
        confirmed = all(any(codex_shell_matches(c.get("command", ""), command) and c.get("exit_code") == 0
                            and markers[phase] in c.get("aggregated_output", "") for c in calls)
                        for phase, command in expected.items())
    else:
        calls = [call for call in claude_tool_calls(records) if not call.get("input", {}).get("dangerouslyDisableSandbox")]
        results = {c.get("tool_use_id"): c for e in records if e.get("type") == "user"
                   for c in e.get("message", {}).get("content", []) if c.get("type") == "tool_result"
                   and not c.get("is_error")}
        confirmed = all(any(c.get("input", {}).get("command") == command and c["id"] in results
                            and markers[phase] in json.dumps(results[c["id"]].get("content")) for c in calls)
                        for phase, command in expected.items())
    if not confirmed:
        raise GoalError("native_archive_tool_result_unconfirmed")


def require_preview_receipt(directory, intent, observed):
    records = list(events((directory / "stdout.jsonl").read_bytes()))
    family = intent["family"]
    if event_session(family, records) != intent["session"]:
        raise GoalError("native_archive_session_mismatch")
    command = shell_command(family, operation_argv(directory, intent["nonce"], "preview"))
    if family == "codex":
        outputs = [call.get("aggregated_output") or "" for event in records
                   if event.get("type") == "item.completed"
                   and (call := event.get("item", {})).get("type") == "command_execution"
                   and call.get("exit_code") == 0 and codex_shell_matches(call.get("command", ""), command)]
    else:
        call_ids = {call["id"] for call in claude_tool_calls(records)
                    if call.get("input", {}).get("command") == command
                    and not call["input"].get("dangerouslyDisableSandbox")}
        outputs = [chunk for event in records if event.get("type") == "user"
                   for result in event.get("message", {}).get("content", [])
                   if result.get("type") == "tool_result" and result.get("tool_use_id") in call_ids
                   and not result.get("is_error")
                   for chunk in tool_result_text(result)]
    if not any(observed == output for raw in outputs for output in events(raw)):
        raise GoalError("native_archive_tool_result_unconfirmed")


def tool_result_text(result):
    content = result.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [item.get("text") or "" for item in content if item.get("type") == "text"]
    return []


def role_root(base, operation, lead_worktree):
    # 등록된 리드는 개발 세션을 재개하고 독립 역할은 기준 checkout에서 준비한다.
    return Path(lead_worktree).resolve() if operation == "task-assign" else base


def git_identity(root, base, *, project_common=None):
    try:
        top, head = os.fsdecode(changes.git(root, "rev-parse", "--show-toplevel", "HEAD")).splitlines()
        ref = changes.git(root, "symbolic-ref", "HEAD").decode().strip()
        common = store.common_directory(root)
        if project_common is None:
            project_common = store.common_directory(base)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise ArchiveSessionRequired("git_observation") from exc
    if Path(top).resolve() != root or common != project_common:
        raise ArchiveSessionRequired("git_identity")
    return dict(root=str(root), common=str(common), ref=ref, head=head)


def pin_role_root(root, base, member):
    pinned = git_identity(root, base)
    if root == base:
        valid = pinned["ref"] == member["change"]["target_ref"]
    else:
        valid = (pinned["ref"], pinned["head"]) == (member["head_ref"], member["head_sha"])
    if not valid:
        raise ArchiveSessionRequired("git_identity")
    return pinned


def authenticate(directory, nonce, intent, base):
    pinned = intent.get("shell_checkout", {"root": str(base)})
    root = Path.cwd().resolve()
    if intent["nonce"] != nonce:
        raise ArchiveSessionRequired("nonce")
    if root != Path(pinned["root"]):
        raise ArchiveSessionRequired("working_root")
    runtime = read(directory / "process.json")
    if not runtime.get("start") or process_identity(runtime["pid"]) != runtime["start"]:
        raise ArchiveSessionRequired("process_start")
    try:
        descended = runtime["pid"] in ancestors()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ArchiveSessionRequired("process_ancestry") from exc
    if not descended:
        raise ArchiveSessionRequired("process_ancestry")
    if intent["environment_scope"] != environment_scope():
        raise ArchiveSessionRequired("environment_scope")
    try:
        authority_root = root if intent.get("operation") == "task-assign" else base
        expected_directory = native_host.native_directory(authority_root, intent["turn_key"])
    except GoalError as exc:
        if str(exc) != "repository_not_found":
            raise
        raise ArchiveSessionRequired("project_git_observation") from exc
    if directory != expected_directory:
        raise ArchiveSessionRequired("state_directory")
    try:
        host_matches = matches_cli_process(runtime, intent["family"], intent["session"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise ArchiveSessionRequired("host_process") from exc
    if not host_matches:
        raise ArchiveSessionRequired("host_process")
    records = list(events((directory / "stdout.jsonl").read_bytes()))
    if event_session(intent["family"], records) != intent["session"]:
        raise ArchiveSessionRequired("session_record")
    if git_identity(root, base, project_common=Path(pinned["common"])) != pinned:
        raise ArchiveSessionRequired("git_identity")
    if intent["family"] == "claude":
        require_claude_trust(root)
        modes = {event.get("permissionMode") for event in records
                 if event.get("type") == "system" and event.get("subtype") == "init"}
        if len(modes) != 1 or not claude_mode_compatible(intent.get("saved_permission_mode"), modes.pop()):
            raise GoalError("claude_archive_session_permission_mismatch")
        if any(call.get("input", {}).get("dangerouslyDisableSandbox") for call in claude_tool_calls(records)):
            raise GoalError("archive_permission_denied")


def role_stage_expected(intent):
    member, live = intent["member"], intent["live"]
    change = member["change"]
    stage = live["stage"]
    assigning = intent["operation"] == "task-assign"
    post_merge = stage in ("verify", "publish")
    sealed = live.get("merge_sha") if post_merge else None
    if post_merge and not sealed:
        raise GoalError("archive_remote_merge_unconfirmed")
    return dict(operation=intent["operation"], stage=stage, task_id=member["goal_id"],
                repository=change["repository"], pr_id=change["pr_id"],
                actor=member["lead"] if assigning else intent["session"],
                project_lead=member["lead"], role_session=intent["session"], assigned_worker=intent["worker"],
                feature_ref=member["head_ref"], accepted_feature_sha=member["head_sha"],
                fork_base_sha=change["base_sha"], target_ref=change["target_ref"],
                sealed_merge_sha=sealed, expected_target_sha=sealed if post_merge else change["base_sha"],
                expected_stage_sha=sealed if post_merge else member["head_sha"])


def assignment_target(root, expected, pr, plan):
    target_ref = expected["target_ref"]
    local = changes.tip(root, target_ref)
    lines = changes.git(root, "ls-remote", "--refs", "origin", target_ref).decode().splitlines()
    recovery = pr["merge_sha"] if expected["stage"] == "integrate" and pr["state"] == "merged" else None
    target = expected["expected_target_sha"]
    sealed = expected["sealed_merge_sha"]
    if (lines != [f"{recovery or target}\t{target_ref}"] or local not in (target, recovery)
            or (sealed and plan["details"]["task"].get("archive", {}).get("integrated") != sealed)):
        raise GoalError("archive_assignment_preview_mismatch")
    return dict(local_target_sha=local, remote_target_sha=recovery or target, integrate_recovery_sha=recovery)


def run_action(directory, nonce, phase, expected):
    from goal_runtime import portfolio

    intent = read(directory / "action.json")
    base = Path(intent["base"])
    authenticate(directory, nonce, intent, base)

    def observe(*, apply=False):
        member, live = portfolio.native_archive_context(intent, apply=apply)
        stage, worker = live["stage"], intent["worker"]
        if assigning:
            root = Path(intent.get("shell_checkout", {}).get("root", base))
            _, plan, digest = delivery.assignment_preview(root, member, stage, intent["session"], worker)
            argv = delivery.assignment_argv(base, member, stage, worker)
        else:
            argv, plan, digest = delivery.archive_preview(base, member, live, intent["verifier"], check_pr=True)
        observed = dict(preview_sha256=digest, plan=plan)
        if assigning and "pr_observation" in live:
            context = role_stage_expected(intent)
            pr = {key: member["change"][key] for key in ("repository", "pr_id", "target_ref")}
            pr.update(live["pr_observation"])
            targets = assignment_target(root, context, pr, plan)
            pr["local_target_sha"] = targets["local_target_sha"]
            observed.update(pr=pr, stage_expected=context, stage_observed=targets)
        elif not assigning:
            context = role_stage_expected(intent)
            details = plan["details"]
            remote = details["product_pr"]["observed_target"]
            recovery = remote if stage == "integrate" and remote != context["expected_target_sha"] else None
            observed.update(stage_expected=context, stage_observed=dict(local_target_sha=details["base_head"],
                            remote_target_sha=remote, integrate_recovery_sha=recovery))
        return member, stage, worker, argv, observed

    assigning = intent["operation"] == "task-assign"
    if phase == "preview":
        return observe()[-1]
    if intent.get("saved_read_only"):
        raise GoalError("archive_permission_denied")
    with host.attempt_lock(store.database_path(base), "native-archive-action:" + nonce, wait=True):
        member, stage, worker, argv, observed = observe(apply=True)
        digest, plan = observed["preview_sha256"], observed["plan"]
        request_path = directory / "apply-request.json"
        if expected != digest or any(path.exists() for path in (request_path, directory / "applying.json",
                                                                directory / "applied.json")):
            raise GoalError("archive_preview_changed")
        require_preview_receipt(directory, intent, observed)
        request = dict(preview=observed, caller=process_record(os.getpid()),
                       basis=portfolio.archive_basis(portfolio.native_archive_state(intent), intent))
        native_host.save(request_path, request)
        portfolio.await_native_observation(intent, request)
        if observe(apply=True)[-1] != observed:
            raise GoalError("archive_preview_changed")
        authenticate(directory, nonce, intent, base)
        cross_observation = portfolio.confirm_native_observation(intent, request)
        applying = dict(digest=digest, argv=argv, at=now(), caller=request["caller"],
                        cross_observation=cross_observation)
        native_host.save(directory / "applying.json", applying)

        def launched(pid):
            native_host.save(directory / "applying.json", dict(applying, workflow=process_record(pid)))

        try:
            output = delivery.workflow([*argv, "--apply", "--expect-plan", digest], base, launched=launched)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            native_host.save(directory / "failed.json", dict(error=str(exc), preview_sha256=digest))
            raise
        if assigning:
            current = delivery.handoff(member, base, publish=True)
            if (current.get("stage"), current.get("session")) != (stage, worker):
                raise GoalError("archive_assignment_changed")
            evidence = dict(worker=worker)
        else:
            evidence = delivery.archive_evidence(base, member, stage, worker, intent["verifier"])
        result = dict(status="stage_completed", stage=stage, session=intent["session"],
                      preview_sha256=digest, execution_id=uuid4().hex, completed_at=now(), evidence=evidence,
                      cross_observation=cross_observation,
                      policy_sha256=plan["details"].get("policy_sha256"),
                      command=[*argv, "--apply", "--expect-plan", digest], stdout_sha256=sha256(output.encode()).hexdigest())
        native_host.save(directory / "applied.json", result)
        return result


def action_receipt(directory):
    intent = read(directory / "action.json")
    completed = read(directory / "applied.json")
    tool_receipt(directory, intent, completed)
    return dict(completed, host=intent["family"], receipt_dir=str(directory),
                lead_session=intent["lead_session"], head_sha=intent["member"]["head_sha"],
                merge_sha=completed["evidence"].get("merge_sha"))


def process_record(pid):
    return dict(pid=pid, start=process_identity(pid))


def interactive_approval(base, root, family, session, scope):
    stage = scope["live"]["stage"]
    if scope["operation"] == "task-assign":
        preview = delivery.assignment_argv(base, scope["member"], stage, scope["worker"])
    else:
        preview = delivery.archive_argv(base, scope["live"], scope["verifier"])
    return dict(mode="interactive_command_approval", cwd=str(root), session=session,
                resume_argv=["claude", "--resume", session] if family == "claude" else ["codex", "resume", session],
                preview_argv=preview, apply_suffix=["--apply", "--expect-plan", "<PLAN_SHA256>"],
                instruction="해당 세션의 기존 정책에서 명령 승인이 가능할 때만 미리보기와 적용을 각각 검토하세요. "
                            "미리보기의 역할·대상 PR·커밋·범위가 일치하면 그 해시로 적용하고 상위 요청을 재실행하세요.")


def action_errors(records):
    for event in records:
        if event.get("type") == "item.completed" and event.get("item", {}).get("type") == "command_execution":
            yield from events(event["item"].get("aggregated_output") or "")
        if event.get("type") == "user":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") != "tool_result":
                    continue
                for content in tool_result_text(block):
                    yield from events(content)


def communicate_action(child, prompt, directory, intent, observe_apply):
    deadline = monotonic() + 1200
    requested = False
    request_path = directory / "apply-request.json"
    while (remaining := deadline - monotonic()) > 0:
        try:
            child.communicate(prompt, timeout=min(0.5, remaining))
            return
        except subprocess.TimeoutExpired:
            prompt = None
            if not requested and request_path.is_file():
                observe_apply(directory, intent, read(request_path))
                requested = True
    raise subprocess.TimeoutExpired(child.args, 1200)


def role_action_prompt(intent, root, preview, apply):
    expected = role_stage_expected(intent)
    if expected["operation"] == "task-assign":
        plan_help = ("배정 계획의 details.role·worker와 details.task.coordinator를 "
                     "stage·assigned_worker·actor에 대조하고, pr에서 PR·ref·feature head를 확인하세요. ")
    else:
        plan_help = ("역할 계획의 details.action·actor, details.task.coordinator와 workers를 "
                     "stage·actor·project_lead·assigned_worker에 대조하고, details.product_pr과 default에서 "
                     "PR·feature head·대상 ref를 확인하세요. ")
    if expected["stage"] in ("verify", "publish"):
        stage_help = ("verify·publish와 그 역할 배정의 검증·정리 대상은 sealed_merge_sha입니다. "
                      "이 값을 target_ref의 stage_observed.local_target_sha와 remote_target_sha에 대조하세요. "
                      "accepted_feature_sha는 인수 출처이고 fork_base_sha는 최초 분기 기준입니다. "
                      "PR 제공자가 표시한 base_sha 대신 현재 대상 ref의 관측값으로 통합 대상을 확인하세요. ")
    else:
        stage_help = ("accept·integrate와 그 역할 배정에서는 accepted_feature_sha를 승인 PR head와 "
                      "대조하고, 최초 분기 기준 fork_base_sha를 병합 전 target_ref와 대조하세요. "
                      "integrate 복구에서만 제품이 이미 병합된 동일 PR을 확인하면 stage_observed의 "
                      "integrate_recovery_sha를 원격 대상에 대조합니다. ")
    return ("현재 배정된 JalHarness 프로젝트 역할 명령을 실행하세요. 두 명령만 셸 도구로 각각 실행하세요. "
            f"각 셸 도구의 작업 디렉터리는 세션의 승인된 루트인 {root}를 사용하세요. "
            "첫 명령의 stage_expected를 아래 승인과 대조하고 계획의 작업과 저장소를 확인하세요. "
            + plan_help + stage_help
            + "expected_stage_sha는 이 단계가 인수·통합할 feature 또는 검증·정리할 병합 커밋입니다. "
              "일치하면 두 번째 명령의 PLAN_HASH를 첫 명령이 반환한 preview_sha256으로 교체하여 실행하세요. "
              "같은 적용 호출에서 조합 재관측과 명령의 완료를 기다리세요. "
              "권한 거절, 다른 대상, 명령 실패가 있으면 중단하고 사유를 보고하세요. "
              "권한 예외를 요청하거나 샌드박스 밖에서 재시도하지 마세요.\n"
            + f"미리보기\n{preview}\n적용\n{apply}\n승인 범위\n"
            + json.dumps(dict(stage_expected=expected), ensure_ascii=False))


def action_turn(base, root, family, session, key, pending, observe_apply, *,
                permission_profile=None, profile_worktree=None, **scope):
    executable, selected = cli_options(base, family)
    pinned = pin_role_root(root, base, scope["member"])
    saved_mode = None
    saved_read_only = None
    if family == "claude":
        require_claude_trust(root)
        check_claude_scope(permission_profile, base, profile_worktree, scope["member"]["goal_id"])
        saved_mode = claude_saved_mode(session)
        if not claude_mode_compatible(saved_mode, saved_mode):
            raise ArchiveBlocked("claude_archive_session_permission_unconfirmed", {
                **interactive_approval(base, root, family, session, scope), "saved_permission_mode": saved_mode})
    if family == "codex":
        saved_read_only = codex_saved_read_only(session)
        if permission_profile is not None and saved_read_only is not False:
            raise ArchiveBlocked("codex_archive_session_permission_unconfirmed",
                                 interactive_approval(base, root, family, session, scope))
        argv = codex_command(executable, selected, permission_profile=permission_profile,
                             checkout=base, worktree=profile_worktree, task=scope["member"]["goal_id"])
        if saved_read_only:
            argv[-1:-1] = ["--sandbox", "read-only"]
        argv[-1:] = ["resume", session, "-"]
    else:
        argv = claude_command(executable, selected, session=session, action=True)
    nonce = uuid4().hex
    turn_key = ["portfolio-archive-action", key, family, session, nonce]
    directory = native_host.native_directory(base, turn_key)
    directory.mkdir(parents=True)
    intent = dict(nonce=nonce, turn_key=turn_key, family=family, session=session, base=str(base),
                  shell_checkout=pinned, environment_scope=environment_scope(), saved_permission_mode=saved_mode,
                  saved_read_only=saved_read_only, **scope)
    if permission_profile is not None:
        intent["permission_profile"] = permission_profile
    native_host.save(directory / "action.json", intent)
    pending(directory)
    preview = shell_command(family, operation_argv(directory, nonce, "preview"))
    apply = shell_command(family, operation_argv(directory, nonce, "apply", "PLAN_HASH"))
    prompt = role_action_prompt(intent, root, preview, apply)
    with (directory / "stdout.jsonl").open("xb") as output, (directory / "stderr.log").open("xb") as diagnostics:
        with subprocess.Popen(argv, cwd=root, env=clean_environment(), stdin=subprocess.PIPE,
                              stdout=output, stderr=diagnostics) as child:
            native_host.save(directory / "process.json", dict(process_record(child.pid), argv=argv))
            try:
                communicate_action(child, prompt.encode(), directory, intent, observe_apply)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise GoalError(f"{family}_archive_turn_timed_out") from None
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                child.kill()
                child.communicate()
                raise
            finally:
                if child.returncode is not None:
                    native_host.save(directory / "exit.json", child.returncode)
    if (directory / "applied.json").exists():
        return action_receipt(directory)
    records = list(events((directory / "stdout.jsonl").read_bytes()))
    errors = list(action_errors(records))
    if any(e.get("code") == "archive_state_access_denied" for e in errors):
        recovery = interactive_approval(base, root, family, session, scope)
        raise ArchiveBlocked(f"{family}_archive_state_access_denied", dict(
            recovery, mode="blocked_storage_authority", database=str(store.database_path(base))))
    if any(e.get("error") == "claude_archive_session_permission_mismatch" for e in errors):
        raise ArchiveBlocked("claude_archive_session_permission_mismatch",
                             interactive_approval(base, root, family, session, scope))
    denied = (any(e.get("permission_denials") or (e.get("type"), e.get("subtype")) == ("system", "permission_denied")
                  for e in records) or any("archive_permission_denied" in (e.get("code"), e.get("error")) for e in errors))
    if denied:
        raise ArchiveBlocked(f"{family}_archive_permission_denied", interactive_approval(base, root, family, session, scope))
    check = next((e["check"] for e in errors if e.get("error") == "assigned_archive_session_required"
                  and isinstance(e.get("check"), str) and e["check"] in SESSION_CHECKS), None)
    if check:
        raise ArchiveBlocked("assigned_archive_session_required", dict(
            interactive_approval(base, root, family, session, scope), mode="blocked_session_authentication", check=check))
    if (directory / "failed.json").exists():
        raise GoalError(read(directory / "failed.json")["error"])
    cross_error = next((e.get("recovery") for e in errors
                        if e.get("error") == "archive_cross_observation_unconfirmed"), None)
    if cross_error:
        raise ArchiveBlocked("archive_cross_observation_unconfirmed", cross_error)
    reason = next((e["error"] for e in errors
                   if e.get("error") in ("archive_stage_claim_changed", "archive_preview_changed",
                                         "archive_assignment_changed")), None)
    if reason:
        raise GoalError(reason)
    if child.returncode:
        raise GoalError(f"{family}_archive_exit_{child.returncode}")
    raise GoalError(f"{family}_archive_action_unconfirmed")


def registered_lead(base, central, member):
    argv = [sys.executable, "-B", str(delivery.WORKFLOW), "join", "--central", central,
            "--project", member["project_id"], "--task", member["goal_id"]]
    try:
        row = delivery.command([*argv, "--json"], environment=clean_environment())
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise GoalError("project_archive_lead_unconfirmed") from exc
    if ((row.get("central_id"), row.get("project_id"), row.get("task_id"), row.get("lead_id")) !=
            (central, member["project_id"], member["goal_id"], member["lead"])
            or row.get("host") not in ("codex", "claude") or Path(row["checkout"]).resolve() != base.resolve()):
        raise GoalError("project_archive_lead_unconfirmed")
    return row, argv


def verify_command(base, member, live):
    if live.get("verify_command"):
        return live["verify_command"]
    with store.transaction(store.database_path(base), False) as db:
        state = store.current_state(db, member["goal_id"])
    for attempt in workers.latest(state).values():
        report = attempt.get("host_receipt", {})
        proof = report.get("verification") or {}
        command = proof.get("command")
        if (attempt.get("status") == "completed" and report.get("result_sha") == member["head_sha"]
                and proof.get("head_sha") == member["head_sha"] and proof.get("exit_code") == 0 and command):
            if command[0] in ("jal-check-text", "jal-check-utf8-exact"):
                check = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                         "from goal_runtime.review_units import verify_text; verify_text(Path.cwd(), 'HEAD', sys.argv[2:])")
                return [sys.executable, "-B", "-c", check, str(delivery.WORKFLOW.parent), *command]
            if (proof.get("resource") or {}).get("owner") == member["goal_id"]:
                return command
    # 검사가 별도로 등록되지 않은 기존 PR의 인수 소스와 통합 끝점은 같은 트리여야 한다.
    return ["git", "diff", "--exit-code", member["head_sha"], "HEAD", "--"]


def execute(base, central, member, live, key, validate, claim, pending, observe_apply, role_state):
    stage = live["stage"]
    change = member["change"]
    permissions = member.get("permissions")
    if not isinstance(permissions, list) or "merge" not in permissions or change["actor"] != member["lead"]:
        raise GoalError("project_merge_approval_missing")
    row, join = registered_lead(base, central, member)
    family = row["host"]
    scope = dict(operation="product_archive", stage=stage, repository=change["repository"],
                 project=member["project_id"], task=member["goal_id"], pr=change["pr_id"],
                 base=change["base_sha"], head=change["head_sha"], integrated=live.get("merge_sha"))
    bootstrap = dict(scope, operation="prepare_independent_archive_worker")
    session = row.get("session_id")
    if not live.get("session"):
        if not session and not row.get("development"):
            if family == "claude":
                require_claude_trust(Path(row["worktree"]).resolve())
            session = delivery.command([*join, "--start"], timeout=240, environment=clean_environment()).get("session_id")
            row, _ = registered_lead(base, central, member)
            if row.get("session_id") != session:
                raise GoalError("project_archive_lead_unconfirmed")
        if not session_id(session):
            raise GoalError("project_archive_lead_session_required")
        root = role_root(base, "task-assign", row["worktree"])
        if root != delivery.worktree(member, base).resolve():
            raise GoalError("delivery_assignment_mismatch")
        worker = turn(base, family, None, key, bootstrap, permission_profile=row.get("permission_profile"),
                      worktree=root)
        validate(live)
        assigned = action_turn(base, root, family, session, key, pending, observe_apply,
                               member=member, live=live, worker=worker,
                               operation="task-assign", claim=claim, lead_session=session,
                               permission_profile=row.get("permission_profile"), profile_worktree=root, **role_state)
        live = delivery.handoff(member, base, publish=True)
        if live.get("stage") != stage or live.get("session") != worker:
            raise GoalError("archive_assignment_changed")
        pending(None, assigned)
    if not session_id(live["session"]) or live["session"] == row.get("session_id"):
        raise GoalError("assigned_archive_session_required")
    profile = assigned_profile(base, family, live["session"], key, bootstrap, row.get("permission_profile"))
    profile_worktree = Path(delivery.status(base, member["goal_id"])["worktree"]) if profile is not None else None
    verifier = verify_command(base, member, live)
    validate(live)
    return action_turn(base, base, family, live["session"], key, pending, observe_apply,
                       member=member, live=live, worker=live["session"],
                       operation="archive", claim=claim, lead_session=session, verifier=verifier,
                       permission_profile=profile, profile_worktree=profile_worktree, **role_state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("nonce")
    parser.add_argument("phase", choices=("preview", "apply"))
    parser.add_argument("--expect-plan")
    args = parser.parse_args()
    try:
        result = run_action(args.directory, args.nonce, args.phase, args.expect_plan)
    except ArchiveSessionRequired as exc:
        print(json.dumps({"error": str(exc), "check": exc.check}), flush=True)
        sys.exit(1)
    except ArchiveBlocked as exc:
        print(json.dumps({"error": str(exc), "recovery": exc.recovery}), flush=True)
        sys.exit(1)
    except PermissionError as exc:
        state_path = isinstance(exc.filename, (str, os.PathLike)) and Path(exc.filename).is_relative_to(args.directory)
        code = "archive_state_access_denied" if state_path else "archive_permission_denied"
        print(json.dumps({"error": code, "code": code}), flush=True)
        sys.exit(1)
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        sys.exit(1)
    print(json.dumps(result), flush=True)
