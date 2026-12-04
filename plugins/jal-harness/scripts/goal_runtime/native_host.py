"""독립 CLI 호출의 계획·워커 결과를 Git 공통 디렉터리에 보존한다."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from goal_runtime import changes, codex_host, orca_host, review_units, store, workers
from goal_runtime.host import attempt_lock


def save(path, data):
    codex_host.publish(path, json.dumps(data, ensure_ascii=False).encode("utf8"))


EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"enum": ["completed", "blocked"]},
        "output": {},
        "evidence_ref": {"type": "string"},
        "files": {"type": "object", "description": "Full updated UTF-8 text by scoped path, null for deletion",
                  "additionalProperties": {"type": ["string", "null"]}},
        "verification": {"type": "object", "properties": {
            "command": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
            "required": ["command"]},
        "conflicts": {"type": "array"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "findings": {"type": "array"},
        "applied_notes": {"type": "array"},
        "ignored_notes": {"type": "array"},
    },
    "required": ["outcome", "output", "evidence_ref"],
}


def command(family, executable, editing, selected):
    if family == "codex":
        argv = [executable, "exec", "--json", "--sandbox", "workspace-write" if editing else "read-only"]
        if selected.get("effort"):
            argv += ["-c", "model_reasoning_effort=" + json.dumps(selected["effort"])]
    else:
        argv = [executable, "-p", "--output-format", "json", "--permission-mode", "dontAsk",
                "--tools", "Read,Glob,Grep", "--strict-mcp-config", "--disable-slash-commands"]
        if editing:
            argv += ["--json-schema", json.dumps(EDIT_SCHEMA)]
        if selected.get("effort"):
            argv += ["--effort", selected["effort"]]
    if selected.get("model"):
        argv += ["--model", selected["model"]]
    return argv + (["-"] if family == "codex" else [])


def decode(family, data):
    if family == "claude":
        result = json.loads(data)
        if result.get("is_error"):
            raise ValueError("claude_" + str(result.get("subtype")))
        session = result["session_id"]
        if "structured_output" in result:
            body = result["structured_output"]
            if not isinstance(session, str) or not session or not isinstance(body, dict):
                raise ValueError("invalid_cli_result")
            return session, body
        answer = result["result"]
    else:
        session = answer = None
        for line in data.splitlines():
            event = json.loads(line)
            if event.get("type") == "thread.started":
                session = event.get("thread_id")
            item = event.get("item", {})
            if item.get("type") == "agent_message":
                answer = item.get("text")
            if event.get("type") in ("turn.failed", "error"):
                raise ValueError("codex_" + event["type"])
    if not isinstance(session, str) or not session or not isinstance(answer, str):
        raise ValueError("missing_cli_result")
    body = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip()))
    if not isinstance(body, dict):
        raise ValueError("invalid_cli_result")
    return session, body


def stage_files(workspace, files, scope):
    # Git 인덱스만 갱신하여 링크를 경유한 파일 쓰기를 차단한다.
    if not isinstance(files, dict) or not files:
        raise ValueError("missing_files")
    for path, content in files.items():
        parts = workers.path_parts(path)
        if (not parts or "\\" in path or any(p.lower() == ".git" for p in parts)
                or not workers.within([path], scope)):
            raise ValueError("out_of_scope")
        indexed = changes.git(workspace, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", path)
        mode = indexed.split(b" ", 1)[0].decode() if indexed else "100644"
        if mode not in ("100644", "100755"):
            raise ValueError("unsupported_file_mode")
        if content is None:
            changes.git(workspace, "update-index", "--force-remove", "--", path)
        else:
            blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=content.encode("utf8"),
                                  cwd=workspace, capture_output=True, check=True).stdout.decode().strip()
            changes.git(workspace, "update-index", "--add", "--cacheinfo", mode, blob, path)


def execute(directory, executable):
    info = orca_host.read(directory / "intent.json")
    family, assignment, planning = info["family"], info["assignment"], info["planning"]
    checkout = Path.cwd()
    editing = bool(assignment.get("scope")) and not planning
    workspace = checkout
    if editing:
        if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", assignment["base_sha"]):
            raise ValueError("invalid_base_sha")
        workspace = directory / "workspace"
        changes.git(checkout, "clone", "--no-local", "--no-checkout", str(checkout), str(workspace))
        changes.git(workspace, "checkout", "--detach", assignment["base_sha"])
        for field in ("user.name", "user.email"):
            identity = subprocess.run(["git", "config", "--get", field], cwd=checkout, capture_output=True)
            if not identity.returncode:
                changes.git(workspace, "config", field, identity.stdout.decode().strip())
        (directory / "checkout.txt").write_text(str(checkout), encoding="utf8")
    instruction = orca_host.PLAN if planning else "\n".join(line for line in orca_host.WORK.splitlines()
                    if "Orca" not in line and "result_sha" not in line)
    instruction += (
        "\nThe host verifies edits independently against the committed Git blobs. Plan exact UTF-8 "
        "file requirements as a text comparison with the expected full contents. CRLF and LF are equivalent; preserve "
        "all other characters including the requested final newline. Never promise shell output as evidence "
        "unless the user requests it. Preserve every explicitly requested test or command. An arbitrary "
        "command requires the Codex read-only verification sandbox. When unavailable report the limitation.")
    if not shutil.which("codex"):
        instruction += "\nThis host has built-in text verification only. A requested shell check will be blocked."
    if family == "claude":
        instruction += (
            "\nClaude has only Read, Glob and Grep. For edits it proposes full text replacements or deletion. "
            "The host stages those files and performs verification. Plan within those capabilities.")
    if not planning:
        instruction += "\nUse delivered notes and inputs.previous_result. Report changed row keys in applied_notes[].affected_keys."
    if editing:
        instruction += (
            '\nReturn verification {"command":[...]} for the host to execute. Omit exit_code. '
            'For an exact UTF-8 file content check use ["jal-check-text", "path", "expected full contents"]. '
            'jal-check-text treats CRLF and LF as equivalent and preserves final newlines. For explicit byte-exact UTF-8 use jal-check-utf8-exact with the same arguments. For an explicitly requested command return its real argv. Describe the changes and check '
            'in output. Delegated verification is part of normal completion. Report genuine unresolved '
            'conflicts. Do not claim the check has run. Do not commit.')
        if family == "claude":
            instruction += '\nReturn files as an object mapping scoped paths to full UTF-8 contents or null for deletion.'
    prompt = instruction + "\nReturn only a JSON object.\n" + json.dumps(assignment, ensure_ascii=False)
    stdout = directory / "stdout.log"
    with stdout.open("wb") as out, (directory / "stderr.log").open("wb") as err:
        run = subprocess.run(command(family, executable, editing, assignment.get("requested", {})),
                             input=prompt.encode(), cwd=workspace, stdout=out, stderr=err,
                             timeout=600 if planning else 3600)
    if run.returncode:
        raise ValueError(f"{family}_exit_{run.returncode} (diagnostics: {stdout}, {directory / 'stderr.log'})")
    session, body = decode(family, stdout.read_bytes())
    save(directory / "session.json", session)
    if planning:
        plan = {k: body[k] for k in ("tasks", "dependencies", "finding_routes") if k in body}
        return dict(plan, session_id=session)
    fields = ("outcome", "output", "evidence_ref", "findings", "applied_notes", "ignored_notes",
              "conflicts", "verification", "risks")
    result = {k: body[k] for k in fields if k in body}
    if (body.get("outcome") not in ("completed", "blocked") or "output" not in body
            or not isinstance(body.get("evidence_ref"), str) or not body["evidence_ref"].strip()):
        raise ValueError("invalid_worker_report")
    if editing and body["outcome"] == "completed" and not body.get("conflicts"):
        verification = body.get("verification")
        argv = verification.get("command") if isinstance(verification, dict) else None
        if not isinstance(argv, list) or not argv or not argv[0] or not all(isinstance(v, str) for v in argv):
            raise ValueError("missing_verification_command")
        if family == "claude":
            stage_files(workspace, body.get("files"), assignment["scope"])
        result["result_sha"] = codex_host.finish_edit(directory, assignment, staged=family == "claude")
        result["verification"] = review_units.verify(checkout, result["result_sha"], [argv])[0]
    return dict(result, status="completed", session_id=session)


def supervise(directory, executable):
    with attempt_lock(directory / "intent.json", "execute", wait=True):
        if (directory / "result.json").exists():
            return
        try:
            result = execute(directory, executable)
        except Exception as exc:
            result = dict(status="failed", reason=f"{exc} (receipt: {directory})", receipt_dir=str(directory))
        save(directory / "result.json", result)


def call(checkout, packet, family):
    executable = shutil.which(family)
    if not executable or (os.name == "nt" and Path(executable).suffix.lower() != ".exe"):
        return dict(status="failed", reason=family + "_executable_unavailable")
    if Path(executable).resolve().is_relative_to(Path(checkout).resolve()):
        return dict(status="failed", reason="untrusted_cli_location")
    action = packet["action"]
    if action == "capabilities":
        return dict(lead_agent=family, capacity_source="standalone", slots=int(os.environ.get("JAL_GOAL_HOST_SLOTS", 1)),
                    resource_slots=int(os.environ.get("JAL_GOAL_PROJECT_SLOTS", 1)))
    planning = action == "plan"
    assignment = packet if planning else packet["assignment"]
    key = [family, "plan", packet["goal_id"]] if planning else [family, "worker", packet["launch_key"]]
    directory = store.database_path(checkout).parent / "jal-goal-native" / sha256(json.dumps(key).encode()).hexdigest()
    if directory.resolve() != directory:
        raise ValueError("storage_path_redirected")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    intent = directory / "intent.json"
    receipt = directory / "result.json"
    process_file = directory / "process.json"
    if any(path.resolve() != path for path in (intent, receipt, process_file)):
        raise ValueError("storage_path_redirected")
    if not intent.exists():
        save(intent, dict(family=family, planning=planning, assignment=assignment))
    if not receipt.exists() and not process_file.exists():
        child = subprocess.Popen([sys.executable, "-B", __file__, str(directory), executable],
                                 cwd=checkout, env={k: v for k, v in changes.git_env().items() if not k.startswith("ORCA_")},
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        save(process_file, dict(pid=child.pid, start=codex_host.process_identity(child.pid)))
    deadline = time.monotonic() + 605
    while not receipt.exists():
        process = orca_host.read(process_file)
        if process["start"] and codex_host.process_identity(process["pid"]) != process["start"] and not receipt.exists():
            return dict(status="failed", reason="native_supervisor_exited")
        if not planning:
            session_file = directory / "session.json"
            if session_file.exists():
                return dict(status="running", session_id=orca_host.read(session_file),
                            progress=dict(stage="CLI 응답 검증 중"))
            if time.time() - process_file.stat().st_mtime > 4000:
                return dict(status="failed", reason="native_worker_timeout")
            return dict(status="pending", progress=dict(stage="CLI 실행 중"))
        if time.monotonic() > deadline:
            return dict(status="failed", reason="native_planner_timeout")
        time.sleep(.25)
    return orca_host.read(receipt)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]), sys.argv[2])
