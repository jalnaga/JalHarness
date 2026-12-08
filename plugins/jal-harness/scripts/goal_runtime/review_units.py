"""검토 단위의 기여를 합성하고 정확한 결과 커밋에서 검사를 재실행한다."""
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from . import changes, host
from .git_pr import git_input
from .plan import GoalError


TEXT_CHECKS = ("jal-check-text", "jal-check-utf8-exact")


def check_refs(checkout, state, item):
    if (changes.tip(checkout, state["target_ref"]) != item["base_sha"] or
            changes.git(checkout, "rev-parse", "--verify", item["local_ref"]).decode().strip() != item["head_sha"]):
        raise GoalError("stale_review_ref")


def pin(checkout, state, item):
    ref, head = item["local_ref"], item["head_sha"]
    # 중단 뒤 같은 결과만 재사용하며 이동된 ref를 되돌리지 않는다.
    old = changes.git(checkout, "for-each-ref", "--format=%(objectname)", ref).decode().strip()
    if old and old != head:
        raise GoalError("stale_review_ref")
    if not old:
        commands = f"verify {state['target_ref']} {item['base_sha']}\ncreate {ref} {head}\n"
        try:
            git_input(checkout, ["update-ref", "--no-deref", "--stdin"], commands.encode())
        except subprocess.CalledProcessError as exc:
            raise GoalError("stale_review_ref") from exc


def combine(checkout, left, right):
    tree = changes.git(checkout, "merge-tree", "--write-tree", left, right).decode().strip()
    identity = "JalHarness <review@localhost> " + changes.git(
        checkout, "show", "-s", "--format=%ct", right).decode().strip() + " +0000"
    obj = f"tree {tree}\nparent {left}\nparent {right}\nauthor {identity}\ncommitter {identity}\n\nReview unit\n"
    return git_input(checkout, ["hash-object", "-w", "-t", "commit", "--stdin"], obj.encode()).decode().strip()


def verify_text(checkout, head, argv):
    from .workers import path_parts
    if len(argv) != 3 or not path_parts(argv[1]) or "\\" in argv[1]:
        raise GoalError("invalid_text_check")
    entry = changes.git(checkout, "--literal-pathspecs", "ls-tree", "-z", head, "--", argv[1])
    metadata, _, name = entry.rstrip(b"\0").partition(b"\t")
    fields = metadata.split()
    if (len(fields) != 3 or fields[0] not in (b"100644", b"100755")
            or name != argv[1].encode("utf8")):
        raise GoalError("missing_text_check_file")
    content = changes.git(checkout, "cat-file", "blob", fields[2].decode())
    expected = argv[2].encode("utf8")
    actual = content
    if argv[0] == "jal-check-text":
        actual = actual.replace(b"\r\n", b"\n")
        expected = expected.replace(b"\r\n", b"\n")
    if actual != expected:
        raise GoalError("text_check_failed")
    return dict(command=argv, head_sha=head, exit_code=0, content_sha256=sha256(content).hexdigest())


def verify(checkout, head, commands, *, owner=None):
    if any(argv[0] in TEXT_CHECKS for argv in commands):
        return [verify_text(checkout, head, argv) if argv[0] in TEXT_CHECKS
                else verify(checkout, head, [argv], owner=owner)[0] for argv in commands]
    sandbox = shutil.which("codex")
    if not sandbox:
        raise GoalError("review_sandbox_unavailable")
    if Path(sandbox).is_file() and Path(sandbox).resolve().is_relative_to(Path(checkout).resolve()):
        raise GoalError("untrusted_review_sandbox")
    checks = []
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary) / "review"
        changes.git(checkout, "clone", "--no-local", "--no-checkout", str(checkout), str(work))
        changes.git(work, "fetch", "--no-tags", str(checkout), head)
        changes.git(work, "checkout", "--detach", head)
        for argv in commands:
            # Windows 런처가 서로 다른 작업 디렉터리의 접근을 동시에 설정하지 않도록 한다.
            # 기존 프로세스 잠금의 기준 디렉터리를 프로젝트 대신 사용자 로컬 영역에 둔다.
            gate = nullcontext()
            if os.name == "nt":
                anchor = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "review-sandbox"
                gate = host.attempt_lock(anchor, "codex-windows-review", wait=True)
            with gate:
                try:
                    run = subprocess.run([sandbox, "sandbox", "-P", ":read-only", "--", *argv], cwd=work,
                                         capture_output=True, timeout=300)
                except subprocess.TimeoutExpired as exc:
                    detail = dict(command=argv, stderr=(exc.stderr or b"").decode("utf-8", "replace"))
                    raise GoalError("review_check_timeout:" + json.dumps(detail, ensure_ascii=False)) from exc
                except OSError as exc:
                    detail = dict(command=argv, message=str(exc))
                    raise GoalError("review_sandbox_unavailable:" + json.dumps(detail, ensure_ascii=False)) from exc
            if run.returncode:
                stderr = run.stderr.decode("utf-8", "replace")
                reason = "review_check_failed"
                if (os.name == "nt" and run.returncode == 1 and not run.stdout and
                        re.fullmatch(r"windows sandbox failed: CreateProcessWithLogonW failed: \d+", stderr.strip())):
                    reason = "review_sandbox_launch_error_reported"
                detail = dict(command=argv, exit_code=run.returncode, stderr=stderr)
                raise GoalError(reason + ":" + json.dumps(detail, ensure_ascii=False))
            checks.append(dict(command=argv, exit_code=run.returncode, head_sha=head,
                               stdout_sha256=sha256(run.stdout).hexdigest(), stderr_sha256=sha256(run.stderr).hexdigest()))
    if owner:
        for result in checks:
            result["resource"] = dict(owner=owner, worktree=str(work), head_sha=head, cleanup="removed")
    return checks


def prepare(checkout, state, tasks, current):
    base = state["base_sha"]
    unit = tasks[0]["pr_unit"]
    head = None
    commands, risks, points, contributors = [], [], [], []
    for task in tasks:
        a = current[task["task_id"]]
        report = a["host_receipt"]
        sha = report.get("result_sha")
        if a["base_sha"] != base or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
            raise GoalError("invalid_result_sha")
        changes.git(checkout, "merge-base", "--is-ancestor", base, sha)
        changes.scope_check(checkout, base, sha, a["scope"])
        check = report.get("verification", {})
        argv = check.get("command") if isinstance(check, dict) else None
        if (not isinstance(argv, list) or not argv or not all(isinstance(s, str) for s in argv) or not argv[0]
                or type(check.get("exit_code")) is not int or check["exit_code"] != 0
                or not changes.git(checkout, "diff", "--name-only", base, sha)):
            raise GoalError("missing_change_evidence")
        if argv not in commands:
            commands.append(argv)
        head = combine(checkout, head, sha) if head else sha
        points.extend([task["verification"], task["deliverable"]])
        risks.extend(report.get("risks") or [])
        contributors.append(dict(task_id=task["task_id"], attempt_id=a["attempt_id"], head_sha=sha))
    changes.scope_check(checkout, base, head, [root for task in tasks for root in task["scope"]])
    for task, contribution in zip(tasks, contributors):
        changes.git(checkout, "--literal-pathspecs", "diff", "--quiet", "--no-ext-diff",
                    contribution["head_sha"], head, "--", *task["scope"])
    # 설치된 네이티브 호스트가 실제 커밋에서 실행한 영수증만 재사용한다.
    verified = {}
    if state.get("run_host") in ("codex", "claude"):
        for task in tasks:
            report = current[task["task_id"]]["host_receipt"]
            receipt = report["verification"]
            if receipt.get("head_sha") == head == report["result_sha"]:
                verified[tuple(receipt["command"])] = receipt
    pending = [argv for argv in commands if tuple(argv) not in verified]
    if pending:
        verified.update((tuple(check["command"]), check) for check in verify(checkout, head, pending))
    checks = [verified[tuple(argv)] for argv in commands]
    risks = risks or ["전체 프로젝트와의 통합 검증 대기"]
    diff = changes.git(checkout, "diff", "--no-ext-diff", "--no-textconv", base, head, "--").decode("utf8", "replace")
    key = sha256(json.dumps([state["goal_id"], unit]).encode()).hexdigest()
    body = "\n".join([unit, f"{base}..{head}", json.dumps(contributors, ensure_ascii=False),
                      json.dumps(checks, ensure_ascii=False), *points, *risks, diff])
    return dict(pr_unit=unit, base_sha=base, head_sha=head, local_ref="refs/jal/review-units/" + key,
                contributors=contributors, checks=checks, body=body, risks=risks, review_points=points,
                publication_approval_required=True)
