"""운영자가 선택한 호스트 프로세스와 JSON 요청·관측치를 교환한다."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


@contextmanager
def attempt_lock(database, attempt_id, *, wait=False):
    directory = database.parent / "jal-goal-host-locks"
    directory.mkdir(exist_ok=True)
    key = hashlib.sha256(attempt_id.encode()).hexdigest()
    with (directory / key).open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError as exc:
                    if not wait or exc.errno not in (errno.EACCES, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def selected():
    if "JAL_GOAL_HOST_ARGV" in os.environ:
        return "external"
    explicit = os.environ.get("JAL_GOAL_HOST")
    if explicit:
        if explicit not in ("orca", "codex", "claude"):
            raise ValueError("invalid_goal_host")
        return explicit
    if os.environ.get("ORCA_TERMINAL_HANDLE") or os.environ.get("ORCA_AGENT_SESSION_ID"):
        return "orca"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    return "orca"


def call(checkout, packet, variable="JAL_GOAL_HOST_ARGV", *, family=None):
    try:
        if (variable == "JAL_GOAL_HOST_ARGV" and family != "external"
                and (packet.get("action") in ("plan", "capabilities") or "requested" in packet.get("assignment", {}))):
            family = family or selected()
            if family in ("codex", "claude"):
                from . import native_host
                return native_host.call(checkout, packet, family)
        if variable == "JAL_GOAL_HOST_ARGV" and family == "orca":
            from . import orca_host
            return orca_host.call(checkout, packet)
        argv = json.loads(os.environ.get(variable, "null"))
        if not isinstance(argv, list) or not argv or not all(isinstance(s, str) and s for s in argv):
            return {"status": "unknown", "reason": "invalid_host_argv"}
        if os.name == "nt":
            executable = shutil.which(argv[0])
            if not executable or Path(executable).suffix.lower() != ".exe":
                return {"status": "unknown", "reason": "native_executable_required"}
            argv[0] = executable
        process = subprocess.run(argv, cwd=checkout, input=json.dumps(packet).encode(),
                                 capture_output=True, timeout=45, shell=False)
        if process.returncode:
            return {"status": "unknown", "exit_code": process.returncode}
        observed = json.loads(process.stdout.decode("utf-8"))
        if isinstance(observed, dict):
            return observed
        return {"status": "unknown", "reason": "invalid_host_receipt"}
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "failed" if family in ("claude", "codex") else "unknown", "reason": str(exc)}


def interpret(observed, attempt):
    if observed.get("launch_key", attempt["launch_key"]) != attempt["launch_key"]:
        return "unconfirmed", None
    session = observed.get("session_id")
    if session is not None and (not isinstance(session, str) or not session.strip()
                                or attempt.get("session_id", session) != session):
        return "unconfirmed", None
    status = observed.get("status")
    if status in ("running", "confirmed", "completed") and session:
        return ("completed" if status == "completed" else "running"), session
    if status in ("failed", "pending"):
        return status, session
    if status == "missing":
        return ("lost" if attempt.get("session_id") else "missing"), None
    return "unconfirmed", None
