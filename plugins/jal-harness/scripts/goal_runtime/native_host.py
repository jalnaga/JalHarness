"""독립 CLI 호출의 계획·워커 결과를 Git 공통 디렉터리에 보존한다."""
from contextlib import contextmanager, nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from goal_runtime import changes, codex_host, orca_host, review_units, store, workers
from goal_runtime.plan import verification_argv
from goal_runtime.host import attempt_lock


def save(path, data):
    codex_host.publish(path, json.dumps(data, ensure_ascii=False).encode("utf8"))


def native_directory(checkout, key):
    directory = store.database_path(checkout).parent / "jal-goal-native" / sha256(json.dumps(key).encode()).hexdigest()
    if directory.resolve() != directory:
        raise ValueError("storage_path_redirected")
    return directory


def supervisor_stopped(pid):
    if type(pid) is not int or not 0 < pid < 2**31:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        handle = api.OpenProcess(0x00100000, False, pid)
        if handle is None:
            # 없는 PID만 종료로 인정하고 접근 거부는 보류한다.
            return ctypes.get_last_error() == 87
        try:
            return api.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def completed_blocker(checkout, family, delivery, attempt):
    directory = native_directory(checkout, [family, "worker", attempt["launch_key"]])
    intent, result = (directory / name for name in ("intent.json", "result.json"))
    if any(path.resolve() != path or not path.is_file() for path in (intent, result)):
        return False
    # 결과는 모델 프로세스가 종료한 뒤 실행 잠금 안에서만 저장된다.
    with attempt_lock(intent, "execute", wait=True):
        recorded = orca_host.read(intent)
        assignment = recorded.get("assignment", {})
        expected = {key: attempt[key] for key in ("task_id", "attempt_id", "generation", "worker_id", "role", "scope", "base_sha")}
        expected.update(goal_id=delivery["task"], delivery_worktree=delivery["worktree"],
                        delivery_branch=delivery["feature_branch"], lead_id=delivery["lead"])
        return (recorded.get("family") == family and recorded.get("planning") is False
                and all(assignment.get(key) == value for key, value in expected.items())
                and orca_host.read(result) == attempt["host_receipt"])


@contextmanager
def delivery_guide(checkout, assignment, directory):
    relative = ".jal-harness-task.md"
    guide = checkout / relative
    database = store.database_path(checkout)
    with attempt_lock(database, "native-delivery-guide", wait=True):
        if (guide.is_symlink() or guide.exists() or
                changes.git(checkout, "ls-files", "--", relative)):
            raise ValueError("delivery_task_guide_conflict")
        if changes.git(checkout, "rev-parse", "HEAD").decode().strip() != assignment["base_sha"]:
            raise ValueError("delivery_head_changed")

        def ignored():
            result = changes.git_result(checkout, "check-ignore", "-q", "--no-index", "--", relative)
            if result.returncode not in (0, 1):
                raise ValueError("delivery_task_guide_exclusion_unconfirmed")
            return result.returncode == 0

        if not ignored():
            exclude = store.common_directory(checkout) / "info/exclude"
            if exclude.resolve() != exclude:
                raise ValueError("delivery_task_guide_exclusion_unconfirmed")
            exclude.parent.mkdir(exist_ok=True)
            with exclude.open("ab") as output:
                output.write(b"\n/.jal-harness-task.md\n")
            if not ignored():
                raise ValueError("delivery_task_guide_exclusion_unconfirmed")

        guidance = assignment.get("knowledge", {}).get("guidance", {})
        from .orca_host import guide_mode
        version, mode = guide_mode(assignment)
        details = ["# JalHarness 작업 지시서", f"형식 버전 {version}",
                   f"작업 ID {assignment['task_id']} | 목표 ID {assignment['goal_id']} | 역할 {assignment['role']} | {mode}",
                   f"워크트리 {checkout}", f"브랜치 {assignment['delivery_branch']} | HEAD {assignment['base_sha']}",
                   f"배정자 {assignment['lead_id']} | 작업자 {assignment['worker_id']}",
                   f"시도 {assignment['attempt_id']} | 세대 {assignment['generation']}",
                   "편집 범위 " + json.dumps(assignment["scope"], ensure_ascii=False),
                   f"질문 및 결과 경로 {directory / 'result.json'}",
                   "결과는 표준 출력의 JSON으로 전달합니다. 보류 시 outcome을 blocked로 하고 output에 질문을 남기세요. 호스트가 결과 파일을 기록합니다.",
                   "이 지시서와 작업 checkout의 AGENTS.md가 있으면 읽고 배정 JSON과 대조하세요.",
                   "다음 지침의 본문은 배정 JSON의 knowledge.guidance에 있습니다. " + ", ".join(guidance)]
        if version == 2:
            details.append("사용자 확인 지점 " + json.dumps(assignment.get("checkpoints", []), ensure_ascii=False))
        content = ("\n".join(details) + "\n").encode("utf-8")
        with guide.open("xb") as output:
            output.write(content)
        try:
            if guide.read_bytes() != content or not ignored():
                raise ValueError("delivery_task_guide_unconfirmed")
            yield
        finally:
            if guide.is_symlink() or not guide.is_file() or guide.read_bytes() != content:
                raise ValueError("delivery_task_guide_changed")
            if changes.git(checkout, "ls-files", "--", relative):
                raise ValueError("delivery_task_guide_staged")
            guide.unlink()


def message_array(**properties):
    return {"type": "array", "items": {"type": "object", "properties": properties,
                                        "required": list(properties)}}


STRING = {"type": "string", "minLength": 1}
STRINGS = {"type": "array", "items": STRING}
NOTE_RESPONSES = message_array(note_id=STRING, body=STRING, evidence_ref=STRING)
NOTE_RESPONSES["items"]["properties"]["affected_keys"] = STRINGS

EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "outcome": {"enum": ["completed", "blocked"]},
        "output": {},
        "evidence_ref": {"type": "string"},
        "files": {"type": "object", "description": "Full updated UTF-8 text by scoped path, null for deletion",
                  "additionalProperties": {"oneOf": [{"type": ["string", "null"]},
                      {"type": "object", "properties": {"replacements": message_array(old=STRING, new={"type": "string"})},
                       "required": ["replacements"], "additionalProperties": False}]}},
        "verification": {"type": "object", "properties": {
            "command": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
            "required": ["command"]},
        "reuse_proposed_files": STRINGS,
        "conflicts": {"type": "array"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "findings": message_array(body=STRING, evidence_ref=STRING, recipients=STRINGS),
        "applied_notes": NOTE_RESPONSES,
        "ignored_notes": NOTE_RESPONSES,
    },
    "required": ["outcome", "output", "evidence_ref"],
}


def exact_object(required, **optional):
    return dict(type="object", properties={**required, **optional}, required=list(required), additionalProperties=False)


CHECK_SCHEMA = exact_object(
    dict(criterion_id=STRING, method=STRING),
    argv=dict(type="array", minItems=1, items=dict(type="string")),
    github=exact_object(dict(name=STRING, app_id=dict(type="integer", minimum=1))),
)
CHECK_SCHEMA["anyOf"] = [{"required": ["argv"]}, {"required": ["github"]}]
PLAN_SCHEMA = exact_object(
    dict(tasks=dict(type="array", minItems=1, items=exact_object(
        dict(task_id=STRING, name=STRING, scope=STRINGS, priority=dict(type="integer"),
             status=dict(enum=["planned", "cancelled"]), role=dict(enum=["research", "tester", "implement", "accept"]),
             complexity=dict(enum=["low", "medium", "high"]), deliverable=STRING, verification=STRING,
             pr_unit=dict(type=["string", "null"])),
        workspace=dict(enum=["shared", "separate"]), model=STRING, effort=STRING,
        project_checks=dict(type="array", minItems=1, items=CHECK_SCHEMA),
    )), dependencies=dict(type="array", items=exact_object(dict(predecessor=STRING, successor=STRING), required_ref=STRING))),
    finding_routes=dict(type="array", items=exact_object(dict(sender=STRING, recipient=STRING))),
)


def command(family, executable, editing, selected, *, reporting=False, plan_schema=False):
    if family == "codex":
        argv = [executable, "exec", "--json", "--sandbox", "workspace-write" if editing else "read-only"]
        if selected.get("effort"):
            argv += ["-c", "model_reasoning_effort=" + json.dumps(selected["effort"])]
    else:
        argv = [executable, "-p", "--output-format", "json", "--permission-mode", "dontAsk",
                "--tools", "Read,Glob,Grep", "--strict-mcp-config", "--disable-slash-commands"]
        if plan_schema:
            argv += ["--json-schema", json.dumps(PLAN_SCHEMA)]
        elif reporting or editing:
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
    source = re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip())
    try:
        body = json.loads(source)
    except json.JSONDecodeError:
        # 안내 문장 뒤의 완전한 단일 객체만 수용한다.
        begin = source.find("{")
        if begin < 0 or "[" in source[:begin]:
            raise ValueError("invalid_cli_result")
        body, end = json.JSONDecoder().raw_decode(source, begin)
        if any(char in source[end:] for char in "{}[]"):
            raise ValueError("ambiguous_cli_result")
    if not isinstance(body, dict):
        raise ValueError("invalid_cli_result")
    return session, body


def stage_files(workspace, files, scope, git=None):
    # Git 인덱스만 갱신하여 링크를 경유한 파일 쓰기를 차단한다.
    if git is None:
        def git(*args, data=None):
            if data is None:
                return changes.git(workspace, *args)
            return subprocess.run(["git", *args], input=data, cwd=workspace,
                                  capture_output=True, check=True).stdout
    if not isinstance(files, dict) or not files:
        raise ValueError("missing_files")
    for path, content in files.items():
        parts = workers.path_parts(path)
        if (not parts or "\\" in path or any(p.lower() == ".git" for p in parts)
                or not workers.within([path], scope)):
            raise ValueError("out_of_scope")
        indexed = git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", path)
        mode = indexed.split(b" ", 1)[0].decode() if indexed else "100644"
        if mode not in ("100644", "100755"):
            raise ValueError("unsupported_file_mode")
        if isinstance(content, dict):
            edits = content.get("replacements")
            if set(content) != {"replacements"} or not isinstance(edits, list) or not edits or not indexed:
                raise ValueError("invalid_replacements")
            original = indexed.split(None, 2)[1].decode()
            content = git("cat-file", "blob", original).decode("utf8")
            for edit in edits:
                if (not isinstance(edit, dict) or set(edit) != {"old", "new"} or not isinstance(edit["old"], str)
                        or not edit["old"] or not isinstance(edit["new"], str) or content.count(edit["old"]) != 1):
                    raise ValueError("ambiguous_replacement")
                content = content.replace(edit["old"], edit["new"], 1)
        if content is None:
            git("update-index", "--force-remove", "--", path)
        else:
            blob = git("hash-object", "-w", "--stdin", data=content.encode("utf8")).decode().strip()
            git("update-index", "--add", "--cacheinfo", mode, blob, path)


def apply_scoped_files(workspace, files, assignment):
    head = changes.git(workspace, "rev-parse", "HEAD").decode().strip()
    if not files or not workers.within(files, assignment["scope"]):
        raise ValueError("out_of_scope")
    if changes.git(workspace, "--literal-pathspecs", "status", "--porcelain=v1", "-z", "--", *files):
        raise ValueError("scoped_checkout_changed")
    # Claude의 텍스트 제안을 별도 인덱스에서 구성해 옆 워커의 스테이징을 보존한다.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(changes.git_env(workspace), GIT_INDEX_FILE=str(Path(tmp) / "index"))

        def index(*args, data=None):
            return subprocess.run(["git", "--no-replace-objects", *args], cwd=workspace, env=env,
                                  input=data, check=True, capture_output=True).stdout

        index("read-tree", head)
        stage_files(workspace, files, assignment["scope"], git=index)
        tree = index("write-tree").decode().strip()
        # 복원에는 트리만 필요하다. 작업 브랜치와 실제 인덱스는 이동하지 않는다.
        changed = changes.git(workspace, "diff", "--no-renames", "--name-only", "-z", head, tree)
        paths = [p.decode("utf-8") for p in changed.split(b"\0") if p]
        if not paths:
            raise ValueError("missing_files")
        for path in paths:
            if not (workspace / path).parent.resolve().is_relative_to(workspace):
                raise ValueError("out_of_scope")
        changes.git(workspace, "--literal-pathspecs", "restore", "--source=" + tree, "--worktree", "--", *paths)


def scoped_patch(workspace, base, scope):
    # 임시 인덱스에서 새 파일까지 포함한 제안을 만든다. 실제 인덱스는 보존한다.
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(changes.git_env(workspace), GIT_INDEX_FILE=str(Path(tmp) / "index"))

        def git(*args):
            return subprocess.run(["git", "--no-replace-objects", *args], cwd=workspace, env=env,
                                  capture_output=True, check=True, timeout=60).stdout

        git("read-tree", base)
        git("add", "-A")
        names = git("diff", "--cached", "--name-only", "--no-renames", "-z", base)
        if not workers.within([os.fsdecode(p) for p in names.split(b"\0") if p], scope):
            raise ValueError("out_of_scope")
        return git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--binary", "--cached", base)


def preserved_checkout(work, base, scope, report):
    expected = report.get("proposal_sha256")
    return (expected and report.get("proposal_index") == changes.git(work, "write-tree").decode().strip()
            and sha256(scoped_patch(work, base, scope)).hexdigest() == expected)


def prior_files(checkout, family, assignment):
    inputs = assignment.get("inputs", {})
    if family != "claude" or not inputs.get("proposal_sha256"):
        return {}
    directory = native_directory(checkout, [family, "worker", inputs["proposal_attempt"]])
    path = directory / "proposed-files.json"
    if Path(inputs["proposal_ref"]) != path or path != path.resolve():
        raise ValueError("invalid_proposal_path")
    data = path.read_bytes()
    if sha256(data).hexdigest() != inputs["proposal_sha256"]:
        raise ValueError("proposal_changed")
    return json.loads(data)


def selected_files(body, prior):
    used = body.get("reuse_proposed_files", [])
    supplied = body.get("files", {})
    if (not isinstance(used, list) or not all(isinstance(key, str) and key in prior for key in used)
            or not isinstance(supplied, dict) or set(used).intersection(supplied)):
        raise ValueError("invalid_proposed_files")
    return {**{key: prior[key] for key in used}, **supplied}


def execute(directory, executable):
    info = orca_host.read(directory / "intent.json")
    family, assignment, planning = info["family"], info["assignment"], info["planning"]
    checkout = Path.cwd()
    editing = bool(assignment.get("scope")) and not planning
    workspace = checkout
    direct = assignment.get("delivery_worktree")
    single_repo = bool(assignment.get("single_repo"))
    if direct and (workspace.resolve() != Path(direct).resolve() or
                   changes.git(checkout, "branch", "--show-current").decode().strip() != assignment["delivery_branch"]):
        raise ValueError("delivery_checkout_mismatch")
    if editing and direct and not single_repo and changes.git(checkout, "status", "--porcelain"):
        if family != "codex" or not preserved_checkout(checkout, assignment["base_sha"], assignment["scope"],
                                                        assignment.get("inputs", {})):
            raise ValueError("dirty_delivery_checkout")
    proposals = prior_files(checkout, family, assignment) if editing else {}
    verified_text = {}
    if direct and not planning and not editing and assignment["role"] == "accept":
        head = assignment["base_sha"]
        if changes.git(checkout, "rev-parse", "HEAD").decode().strip() != head:
            raise ValueError("delivery_head_changed")
        for predecessor, prior in assignment.get("delivery_text_checks", {}).items():
            argv = prior["command"]
            if not argv or argv[0] not in review_units.TEXT_CHECKS or prior["head_sha"] != head:
                raise ValueError("invalid_delivery_text_check")
            sealed = assignment.get("delivery_text_check_hashes", {}).get(predecessor)
            if sealed is None:
                receipt = review_units.verify_text(checkout, head, argv)
            else:
                if sealed != store.receipt_digest(prior) or prior.get("exit_code") != 0:
                    raise ValueError("delivery_text_check_changed")
                receipt = prior
            if receipt != prior:
                raise ValueError("delivery_text_check_changed")
            verified_text[predecessor] = receipt
    if editing and not direct:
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
        inputs = assignment.get("inputs", {})
        if family == "codex" and inputs.get("proposal_sha256"):
            previous = native_directory(checkout, [family, "worker", inputs["proposal_attempt"]]) / "proposal.patch"
            if previous.resolve() != previous or previous != Path(inputs["proposal_ref"]):
                raise ValueError("invalid_proposal_path")
            patch = previous.read_bytes()
            if sha256(patch).hexdigest() != inputs["proposal_sha256"]:
                raise ValueError("proposal_changed")
            if patch:
                subprocess.run(["git", "apply", "--index", "--binary", "-"], cwd=workspace,
                               env=changes.git_env(workspace), input=patch, check=True, capture_output=True)
    instruction = orca_host.plan_prompt(assignment) if planning else "\n".join(line for line in orca_host.WORK.splitlines()
                    if "Orca" not in line and "result_sha" not in line)
    if single_repo and direct and not planning:
        guide = orca_host.assignment_guide(workspace, directory, assignment, create=True)
        instruction = orca_host.assignment_instruction(guide) + instruction
    if not single_repo:
        instruction += (
        "\nThe host verifies edits independently against the committed Git blobs. Plan exact UTF-8 "
        "file requirements as a text comparison with the expected full contents. CRLF and LF are equivalent; preserve "
        "all other characters including the requested final newline. Never promise shell output as evidence "
        "unless the user requests it. Preserve every explicitly requested test or command. An arbitrary "
        "command requires the Codex read-only verification sandbox. When unavailable report the limitation.")
    if not single_repo and not shutil.which("codex"):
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
            instruction += '\nReturn files as an object mapping scoped paths to full UTF-8 contents or null for deletion. For partial edits use {"replacements":[{"old":"unique old text","new":"new text"}]} as the path value.'
    if proposals:
        assignment = dict(assignment, previous_proposed_files=proposals)
        instruction += ("\nReview previous_proposed_files against inputs.lead_decisions. Return the paths to retain "
                        "in reuse_proposed_files. Return new or modified proposals in files.")
    if direct:
        if single_repo:
            instruction += ("\n배정 JSON의 목표 ID·역할·경로·브랜치·범위를 작업 루트와 대조하세요. 기존 배정의 워커입니다. "
                            "공유 인덱스에 추가하거나 커밋하지 마세요. 담당 범위의 편집과 필요한 검사 요청만 제출하세요.")
        else:
            instruction += "\n작업 루트 .jal-harness-task.md를 먼저 열고 배정 JSON의 역할·경로·브랜치·범위를 대조하세요."
    if verified_text:
        assignment = dict(assignment, delivery_text_checks=verified_text)
        instruction += (
            "\nThe host confirmed delivery_text_checks for this exact base_sha. "
            "Use the exit codes and content digests as execution evidence. "
            "jal-check-text and jal-check-utf8-exact are host builtins. Do not invoke them as shell commands. "
            "Independently assess the receipt and the remaining acceptance criteria.")
    prompt = instruction + "\nReturn only a JSON object.\n" + json.dumps(assignment, ensure_ascii=False)
    stdout = directory / "stdout.log"
    with (delivery_guide(checkout, assignment, directory) if direct and not single_repo else nullcontext(),
          stdout.open("wb") as out, (directory / "stderr.log").open("wb") as err):
        run = subprocess.run(command(family, executable, editing, assignment.get("requested", {}),
                                     reporting=not planning, plan_schema=planning and single_repo),
                             input=prompt.encode(), cwd=workspace, stdout=out, stderr=err,
                             timeout=600 if planning else 3600)
    if run.returncode:
        raise ValueError(f"{family}_exit_{run.returncode} (diagnostics: {stdout}, {directory / 'stderr.log'})")
    session, body = decode(family, stdout.read_bytes())
    save(directory / "session.json", session)
    if planning:
        plan = {k: body[k] for k in ("tasks", "dependencies", "finding_routes") if k in body}
        return dict(plan, session_id=session, verification_plan_version=assignment.get("verification_plan_version"),
                    receipt_dir=str(directory))
    fields = ("outcome", "output", "evidence_ref", "findings", "applied_notes", "ignored_notes",
              "conflicts", "verification", "risks")
    result = {k: body[k] for k in fields if k in body}
    if editing and (body.get("conflicts") or body.get("outcome") == "blocked"):
        # 판단 전 원본 제안과 편집 내용을 보존하고 재개 시 같은 자료를 전달한다.
        if family == "claude" and (body.get("files") or body.get("reuse_proposed_files")):
            proposal = directory / "proposed-files.json"
            save(proposal, selected_files(body, proposals))
            result["proposal_ref"] = str(proposal)
            result["proposal_sha256"] = sha256(proposal.read_bytes()).hexdigest()
        else:
            result["proposal_ref"] = str(stdout)
        if family == "codex":
            patch = scoped_patch(workspace, assignment["base_sha"], assignment["scope"])
            proposal = directory / "proposal.patch"
            proposal.write_bytes(patch)
            result["proposal_ref"] = str(proposal)
            result["proposal_sha256"] = sha256(patch).hexdigest()
            result["proposal_index"] = changes.git(workspace, "write-tree").decode().strip()
    if verified_text:
        result["delivery_text_checks"] = verified_text
    if (body.get("outcome") not in ("completed", "blocked") or "output" not in body
            or not isinstance(body.get("evidence_ref"), str) or not body["evidence_ref"].strip()):
        raise ValueError("invalid_worker_report")
    if editing and body["outcome"] == "completed" and not body.get("conflicts"):
        verification = body.get("verification")
        argv = verification_argv(verification.get("command")) if isinstance(verification, dict) else None
        if argv is None and not single_repo:
            raise ValueError("missing_verification_command")
        if "verification_argv" in assignment and argv != assignment["verification_argv"]:
            raise ValueError("verification_command_mismatch")
        if family == "claude" and single_repo:
            apply_scoped_files(workspace, selected_files(body, proposals), assignment)
        elif family == "claude":
            stage_files(workspace, selected_files(body, proposals), assignment["scope"])
        if single_repo:
            result.update(worktree=str(workspace), branch=assignment["delivery_branch"], scoped_edit=True)
            if assignment.get("workspace") == "separate":
                from .project_review import commit_direct
                result["result_sha"] = commit_direct(workspace, dict(assignment, context=assignment))
        elif direct:
            if (changes.git(checkout, "branch", "--show-current").decode().strip() != assignment["delivery_branch"] or
                    changes.git(checkout, "rev-parse", "HEAD").decode().strip() != assignment["base_sha"]):
                raise ValueError("delivery_head_changed")
            if family != "claude":
                changes.git(checkout, "add", "-A")
            paths = changes.git(checkout, "diff", "--cached", "--no-renames", "--name-only", "-z").split(b"\0")
            changed = [p.decode() for p in paths if p]
            if not changed or not workers.within(changed, assignment["scope"]):
                raise ValueError("out_of_scope")
            changes.git(checkout, "commit", "-m", assignment["name"])
            if family == "claude":
                for relative in changed:
                    if changes.git(checkout, "--literal-pathspecs", "ls-files", "--", relative):
                        changes.git(checkout, "--literal-pathspecs", "restore", "--worktree", "--", relative)
                    else:
                        (workspace / relative).unlink(missing_ok=True)
            result["result_sha"] = changes.git(checkout, "rev-parse", "HEAD").decode().strip()
            result.update(worktree=str(workspace), branch=assignment["delivery_branch"])
        else:
            result["result_sha"] = codex_host.finish_edit(directory, assignment, staged=family == "claude")
        # 결과를 먼저 저장하고 리드가 동일 커밋에서 별도로 검토한다.
        if argv is not None:
            result["verification"] = dict(command=argv, pending=True)
    return dict(result, status="completed", session_id=session, receipt_dir=str(directory))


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
    if planning and packet.get("single_repo"):
        key.extend(("project-checks-v2", packet.get("plan_generation", 0), packet.get("plan_attempt", 1)))
    elif planning and packet.get("delivery_plan"):
        key.extend(("delivery-v2", packet["plan_attempt"]))
    elif planning and packet.get("plan_attempt") == 2:
        key.append("verification-plan-retry")
    directory = native_directory(checkout, key)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    intent = directory / "intent.json"
    receipt = directory / "result.json"
    process_file = directory / "process.json"
    if any(path.resolve() != path for path in (intent, receipt, process_file)):
        raise ValueError("storage_path_redirected")
    if not planning and assignment.get("single_repo") and assignment.get("delivery_worktree"):
        guide = directory / ".jal-harness-task.md"
        if not intent.exists() or guide.exists() or assignment.get("assignment_guide_version"):
            orca_host.assignment_guide(checkout, directory, assignment, create=not intent.exists())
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
