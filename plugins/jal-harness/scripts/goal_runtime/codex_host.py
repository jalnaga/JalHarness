"""Codex CLI의 조사·편집 워커 어댑터.

JAL_GOAL_HOST_ARGV = [python, codex_host.py, 영수증_절대경로, codex_실행파일_절대경로]
프로젝트별 요청 키에 대응하는 배정 원문, Codex JSONL 및 진단 출력을 보존한다.
"""
import ctypes
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from goal_runtime.workers import within


def process_identity(pid):
    if os.name == "nt":
        from ctypes import wintypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        code = wintypes.DWORD()
        try:
            ok = api.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))
            if not ok or code.value != 259:
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            if api.GetProcessTimes(wintypes.HANDLE(handle), *(ctypes.byref(t) for t in times)):
                return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
    # Linux stat의 시작 틱으로 PID가 재사용된 프로세스를 구분한다.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return stat[19] if stat[0] != "Z" else None
    except (OSError, IndexError):
        return None


def observe(directory, assignment):
    if not directory.exists():
        return {"status": "missing"}
    if not (directory / "assignment.json").exists():
        return {"status": "unknown", "reason": "incomplete_intent"}
    if json.loads((directory / "assignment.json").read_bytes()) != assignment:
        return {"status": "unknown", "reason": "assignment_mismatch"}
    failure = directory / "failure.txt"
    if failure.exists():
        return {"status": "failed", "reason": failure.read_text(encoding="utf-8")}
    session, terminal, answer = None, None, None
    events = directory / "events.jsonl"
    if events.exists():
        with events.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                event = json.loads(line)
                kind = event.get("type")
                if kind == "thread.started":
                    session = event.get("thread_id")
                elif kind == "turn.completed":
                    terminal = "completed"
                elif kind == "turn.failed":
                    terminal = "failed"
                elif kind == "item.completed" and event["item"].get("type") == "agent_message":
                    answer = event["item"].get("text")
    result = {"receipt_dir": str(directory)}
    if session:
        result["session_id"] = session
    if answer:
        result["response"] = answer
    exit_file = directory / "exit.json"
    if exit_file.exists():
        code = json.loads(exit_file.read_bytes())
        if code or terminal != "completed" or not session:
            return dict(result, status="failed", reason=f"codex_exit_{code}_{terminal}")
        if assignment["role"] == "implement":
            try:
                result["result_sha"] = finish_edit(directory, assignment)
            except (ValueError, OSError, subprocess.CalledProcessError) as error:
                return dict(result, status="failed", reason=str(error))
        return dict(result, status="completed")
    identity = directory / "process.json"
    process = json.loads(identity.read_bytes()) if identity.exists() else {}
    if process.get("start") and process_identity(process["pid"]) == process["start"]:
        return dict(result, status="running" if session else "pending")
    if terminal and assignment["role"] == "research" and process.get("pid") and "supervisor" not in process:
        # 구 조사 영수증에는 감독 프로세스의 종료 파일이 없다.
        return dict(result, status=terminal)
    return dict(result, status="unknown")


def git(repo, *argv):
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True).stdout


def publish(path, data):
    staging = path.with_suffix(".tmp")
    staging.write_bytes(data)
    staging.replace(path)


def finish_edit(directory, assignment, *, staged=False):
    workspace = directory / "workspace"
    base = assignment["base_sha"]
    target = Path((directory / "checkout.txt").read_text(encoding="utf8"))
    # 모델이 직접 만든 커밋도 최종 트리와 고정 부모로 다시 검증한다.
    if not staged:
        git(workspace, "add", "-A")
    changed = git(workspace, "diff", "--cached", "--no-renames", "--name-only", "-z", base)
    if not changed:
        raise ValueError("empty_edit")
    paths = [os.fsdecode(p) for p in changed.rstrip(b"\0").split(b"\0")]
    if any("\\" in path for path in paths) or not within(paths, assignment["scope"]):
        raise ValueError("out_of_scope")
    if any((target / parent).is_file() or (target / parent).is_symlink()
           for path in paths for parent in Path(path).parents if parent != Path(".")):
        raise ValueError("target_path_conflict")
    dirty = git(target, "--no-optional-locks", "--literal-pathspecs", "status", "--porcelain", "--untracked-files=all",
                "--ignored", "--", *paths)
    if dirty:
        raise ValueError("dirty_target_conflict")
    result_file = directory / "result.sha"
    if not result_file.exists():
        tree = git(workspace, "write-tree").decode().strip()
        sha = git(workspace, "commit-tree", tree, "-p", base, "-m", "Goal worker result").strip()
        publish(result_file, sha)
    sha = result_file.read_bytes().decode()
    # 검증된 객체만 로컬 전용 ref에 보존한다.
    git(target, "fetch", "--no-tags", "--no-write-fetch-head", str(workspace),
        sha + ":refs/jal/worker-results/" + directory.name)
    return sha


def run_model(directory, executable):
    assignment = json.loads((directory / "assignment.json").read_bytes())
    editing = assignment["role"] == "implement"
    workspace = directory / "workspace" if editing else Path.cwd()
    with ((directory / "prompt.txt").open("rb") as source,
          (directory / "events.jsonl").open("wb") as out, (directory / "stderr.log").open("wb") as err):
        try:
            code = subprocess.run([executable, "exec", "--json", "--sandbox",
                                   "workspace-write" if editing else "read-only", "-"],
                                  cwd=workspace, stdin=source, stdout=out, stderr=err).returncode
        except OSError as error:
            err.write(str(error).encode())
            code = 1
    publish(directory / "exit.json", json.dumps(code).encode())


def start(directory, assignment, executable):
    try:
        directory.mkdir()
    except FileExistsError:
        return
    payload = json.dumps(assignment, ensure_ascii=False, indent=2).encode("utf-8")
    publish(directory / "assignment.json", payload)
    editing = assignment["role"] == "implement" and assignment["scope"]
    research = assignment["role"] == "research" and not assignment["scope"]
    try:
        if not research and not editing:
            raise ValueError("unsupported_assignment")
        if editing:
            workspace = directory / "workspace"
            publish(directory / "checkout.txt", str(Path.cwd()).encode())
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", assignment["base_sha"]):
                raise ValueError("invalid_base_sha")
            base = assignment["base_sha"]
            algorithm = "sha256" if len(base) == 64 else "sha1"
            git(directory, "init", "--quiet", "--object-format=" + algorithm, str(workspace))
            git(workspace, "fetch", "--no-tags", str(Path.cwd()), base)
            git(workspace, "checkout", "--detach", base)
            for field in ("user.name", "user.email"):
                value = subprocess.run(["git", "config", "--get", field], capture_output=True)
                if value.returncode == 0:
                    git(workspace, "config", "--local", field, value.stdout.decode().rstrip("\r\n"))
        instruction = ("배정 범위의 파일만 편집하세요. 결과를 디스크에 저장하세요."
                       if editing else "읽기 전용 조사 배정입니다. 다음 완료 조건에 답하세요.")
        (directory / "prompt.txt").write_bytes(instruction.encode() + b"\n" + payload)
        process = subprocess.Popen([sys.executable, "-B", __file__, "--run", str(directory), str(executable)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        publish(directory / "failure.txt", str(error).encode())
        return
    identity = dict(supervisor=True, pid=process.pid, start=process_identity(process.pid))
    publish(directory / "process.json", json.dumps(identity).encode())
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def main():
    # 호출자의 Git 위치 지정이 격리 저장소나 원본 인덱스를 덮어쓰지 않도록 한다.
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        os.environ.pop(name, None)
    if sys.argv[1] == "--run":
        run_model(Path(sys.argv[2]), Path(sys.argv[3]))
        return
    root, executable = map(Path, sys.argv[1:])
    if not root.is_absolute() or not executable.is_absolute() or not executable.is_file():
        raise ValueError("absolute_adapter_paths_required")
    if os.name == "nt" and executable.suffix.lower() != ".exe":
        raise ValueError("native_executable_required")
    request = json.load(sys.stdin)
    assignment = request["assignment"]
    key = request["launch_key"]
    digest = hashlib.sha256(json.dumps([assignment["project_id"], key]).encode()).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    directory = root / digest
    if request["action"] == "start":
        start(directory, assignment, executable)
    elif request["action"] != "lookup":
        raise ValueError("unknown_action")
    print(json.dumps(dict(observe(directory, assignment), launch_key=key)))


if __name__ == "__main__":
    main()
