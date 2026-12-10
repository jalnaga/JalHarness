"""운영자가 선택한 호스트 프로세스와 JSON 요청·관측치를 교환한다."""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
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


@contextmanager
def admission_state():
    home = Path(os.environ.get("JAL_HARNESS_HOME") or Path.home() / ".jal-harness").expanduser()
    home.mkdir(parents=True, exist_ok=True)
    with attempt_lock(home / "admission", "shared-host-slots", wait=True):
        db = sqlite3.connect(home / "goal-host-admission.sqlite3")
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS reservation
                              (host TEXT, launch_key TEXT, dispatch TEXT, PRIMARY KEY(host, launch_key))""")
                yield db
        finally:
            db.close()


def shared_pool(family, capabilities):
    if family in ("codex", "claude") and capabilities.get("capacity_source") == "standalone":
        return "standalone"
    if family == "orca" and (capabilities.get("capacity_source") == "Orca worker-start admission"
                             or capabilities.get("occupancy_source")):
        return "orca" if capabilities.get("slots") is not None else None
    if family == "external" and (capabilities.get("total_slots") is not None
                                 or capabilities.get("available_slots") is not None):
        raw = os.environ.get("JAL_GOAL_HOST_ARGV", "")
        argv = json.loads(raw) if raw else []
        return "external:" + hashlib.sha256(json.dumps(argv).encode()).hexdigest()
    return None


def reserve(checkout, family, key, capabilities):
    pool = shared_pool(family, capabilities)
    if not pool:
        return True
    with admission_state() as db:
        rows = db.execute("SELECT launch_key, dispatch FROM reservation WHERE host=?", (pool,)).fetchall()
        if any(key == reserved for reserved, _ in rows):
            return True
        dynamic = family == "orca" or "available_slots" in capabilities or "occupancy_source" in capabilities
        fresh = call(checkout, {"action": "capabilities"}, family=family) if dynamic else capabilities
        if fresh.get("status") in ("unknown", "failed"):
            raise ValueError("host_capabilities_unavailable")
        total = fresh.get("total_slots")
        if total is None:
            total = fresh.get("slots")
        free = fresh.get("available_slots")
        if family == "orca" and total is not None and free is None:
            raise ValueError("host_occupancy_unconfirmed")
        active = set(fresh.get("active_dispatch_ids", []))
        outstanding = sum(dispatch not in active for _, dispatch in rows)
        if free is None and total is None:
            return True
        if (free if free is not None else total) <= outstanding:
            return False
        db.execute("INSERT INTO reservation VALUES (?,?,NULL)", (pool, key))
    return True


def reservation_receipt(pool, key, status, observed):
    dispatch = observed.get("dispatch_id")
    if status not in ("completed", "failed") and not dispatch:
        return
    with admission_state() as db:
        if status in ("completed", "failed"):
            db.execute("DELETE FROM reservation WHERE host=? AND launch_key=?", (pool, key))
        else:
            db.execute("UPDATE reservation SET dispatch=? WHERE host=? AND launch_key=?", (dispatch, pool, key))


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
