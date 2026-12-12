"""관리 자산 업데이트의 로컬 Git 상태, 전용 커밋과 ref 진단."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess


VERSION_FILE = ".jal-harness-version"
COMMIT_PREFIX = "JalHarness managed update "
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
TRAILERS = r"JalHarness-Plan-SHA256: [0-9a-f]{64}\nJalHarness-Paths-SHA256: ([0-9a-f]{64})\n?"
PROJECT_MANAGED_FILES = (
    ".gitignore", "AGENTS.md", "CLAUDE.md", ".ai_planning/templates/prd.md",
    ".ai_planning/templates/tasklist.md", ".jal-harness/resolve.py",
)
CENTRAL_MANAGED_FILES = (
    "AGENTS.md", "CLAUDE.md", ".agents/references/design-principles.md",
    ".agents/references/knowledge-system.md", ".agents/references/workflow.md",
    ".ai_planning/templates/prd.md", ".ai_planning/templates/tasklist.md",
    ".agents/references/project-guidance.md", ".agents/references/agent-collaboration.md",
    ".agents/references/worker-task-contract.md", ".agents/references/host-adapters/orca.md",
    ".agents/references/host-adapters/vscode.md", ".agents/references/host-adapters/claude-code.md",
    ".agents/references/host-adapters/codex.md",
)


class UpdateError(Exception):
    pass


def git(workspace, *args, data=None, index=None, check=True):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_LITERAL_PATHSPECS="1", GIT_NO_REPLACE_OBJECTS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(
        ["git", "-C", str(workspace), *args], input=data, capture_output=True, env=env, check=False,
    )
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise UpdateError(f"Git {args[0]} 실패 ({workspace}): {detail}")
    return result


def paths_of(raw):
    return {os.fsdecode(path) for path in raw.split(b"\0") if path}


def git_value(workspace, *args):
    result = git(workspace, *args, check=False)
    return os.fsdecode(result.stdout.removesuffix(b"\n")) if result.returncode == 0 else None


def managed_paths(workspace):
    project = (workspace / ".jal-harness/project.json").is_file()
    regular = PROJECT_MANAGED_FILES if project else CENTRAL_MANAGED_FILES
    return {*regular, VERSION_FILE, ".gitattributes"}


@dataclass(frozen=True)
class GitState:
    ref: str | None
    head: str | None
    index: Path
    directory: Path

    @classmethod
    def read(cls, workspace):
        root = git_value(workspace, "rev-parse", "--show-toplevel")
        if root is None:
            if os.path.lexists(workspace / ".git"):
                raise UpdateError(f"Git 작업 트리를 읽을 수 없습니다: {workspace}")
            return None
        if Path(root).resolve() != workspace.resolve():
            if os.path.lexists(workspace / ".git"):
                raise UpdateError(f"Git 저장소 루트를 확인할 수 없습니다: {workspace} (루트: {root})")
            return None
        index = git_value(workspace, "rev-parse", "--path-format=absolute", "--git-path", "index")
        directory = git_value(workspace, "rev-parse", "--absolute-git-dir")
        if index is None or directory is None:
            raise UpdateError(f"Git 메타데이터 경로를 읽을 수 없습니다: {workspace}")
        return cls(
            git_value(workspace, "symbolic-ref", "-q", "HEAD"),
            git_value(workspace, "rev-parse", "--verify", "HEAD"),
            Path(index),
            Path(directory),
        )


def dirty_paths(workspace, paths):
    if not paths:
        return set()
    status = git(workspace, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z")
    changed = {name[3:] for name in paths_of(status.stdout)}
    tracked = git(workspace, "ls-files", "-v", "-z")
    entries = [os.fsdecode(entry) for entry in tracked.stdout.split(b"\0") if entry]
    present = {entry[2:] for entry in entries}
    hidden = {entry[2:] for entry in entries if entry[0].islower() or entry.startswith("S ")}
    untracked = {path for path in paths - present if os.path.lexists(workspace / path)}
    return ((changed | hidden) & paths) | untracked


def staged_paths(workspace):
    return paths_of(git(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout)


def commit_paths(workspace, revision):
    return paths_of(git(workspace, "diff-tree", "--no-commit-id", "--name-only", "-r",
                        "--no-renames", "-z", *revision).stdout)


def pathspec(paths):
    return b"".join(os.fsencode(path) + b"\0" for path in sorted(paths))


def managed_commit(workspace, sha, paths, known):
    if not paths:
        return False
    title = git_value(workspace, "show", "-s", "--format=%s", sha) or ""
    version_change = re.fullmatch(re.escape(COMMIT_PREFIX) + rf"({VERSION}) -> ({VERSION})", title)
    if version_change:
        body = git_value(workspace, "show", "-s", "--format=%b", sha) or ""
        match = re.fullmatch(TRAILERS, body)
        if not match or match[1] != hashlib.sha256(pathspec(paths)).hexdigest():
            return False
    elif VERSION_FILE not in paths or not paths <= known:
        return False
    old = git_value(workspace, "show", f"{sha}^:{VERSION_FILE}")
    new = git_value(workspace, "show", f"{sha}:{VERSION_FILE}")
    old, new = (item.strip() if item else "" for item in (old, new))
    if version_change:
        return (old, new) == version_change.groups()
    return bool(old != new and re.fullmatch(VERSION, old) and re.fullmatch(VERSION, new))


def ref_diagnosis(workspace, ref, head, comparison, remote_head):
    """주어진 SHA만 비교한다. 원격 조회와 ref 변경은 호출자의 책임이다."""
    if not head or not remote_head or head == remote_head:
        return None
    result = git(workspace, "rev-list", "--left-right", "--count", f"{remote_head}...{head}", check=False)
    if result.returncode:
        return dict(status="comparison_unavailable", ref=ref, local_sha=head,
                    comparison_ref=comparison, comparison_sha=remote_head)
    behind, ahead = map(int, result.stdout.split())
    diagnosis = dict(ref=ref, local_sha=head, comparison_ref=comparison, comparison_sha=remote_head,
                     behind=behind, ahead=ahead)
    if behind:
        return dict(diagnosis, status="diverged" if ahead else "behind")
    rows = git(workspace, "rev-list", "--parents", f"{remote_head}..{head}").stdout.decode("ascii").splitlines()
    known = managed_paths(workspace)
    managed, other, changed = [], [], set()
    for row in rows:
        sha, *parents = row.split()
        paths = set().union(*(commit_paths(workspace, (parent, sha)) for parent in parents))
        selected = managed if len(parents) == 1 and managed_commit(workspace, sha, paths, known) else other
        selected.append(sha)
        if selected is other:
            changed.update(paths - known)
    return dict(diagnosis, status="managed_ahead" if managed and not other else "other_ahead",
                managed_commits=managed, other_commits=other, other_paths=sorted(changed))


def tracking_diagnosis(workspace, state):
    tracking = git_value(workspace, "rev-parse", "--symbolic-full-name", "@{upstream}")
    if not tracking and state.ref and state.ref.startswith("refs/heads/"):
        name = state.ref.removeprefix("refs/heads/")
        tracking = f"refs/remotes/origin/{name}"
    if not tracking:
        return None
    remote_head = git_value(workspace, "rev-parse", "--verify", tracking)
    return ref_diagnosis(workspace, state.ref, state.head, tracking, remote_head)


def diagnosis_text(diagnosis):
    refs = (f"{diagnosis['ref']} {diagnosis['local_sha']} / "
            f"{diagnosis['comparison_ref']} {diagnosis['comparison_sha']}")
    kind = diagnosis["status"]
    if kind == "managed_ahead":
        return f"관리 업데이트 전용 미푸시 커밋: {refs}. 관리 범위와 대상 ref는 별도 승인 후 반영하세요."
    if kind == "other_ahead":
        paths = ", ".join(diagnosis["other_paths"])
        other = ", ".join(diagnosis["other_commits"])
        return f"관리 전용으로 확인되지 않은 로컬 커밋: {refs}. 비관리 또는 혼재 커밋: {other}. 경로: {paths or '-'}"
    if kind == "diverged":
        return f"로컬과 비교 ref가 서로 다른 이력으로 분기했습니다: {refs}. 양쪽 커밋을 확인하세요."
    if kind == "behind":
        return f"로컬이 비교 ref보다 뒤에 있습니다: {refs}. 대상 ref를 확인하세요."
    return f"로컬과 비교 ref의 계보를 확인할 수 없습니다: {refs}."


@dataclass
class Lock:
    path: Path
    owned: bool = True

    def replace(self, destination, data):
        self.path.write_bytes(data)
        self.path.chmod(stat.S_IMODE(destination.stat().st_mode))
        os.replace(self.path, destination)
        self.owned = False


@contextmanager
def exclusive_lock(path):
    try:
        handle = path.open("xb")
    except FileExistsError as error:
        raise UpdateError(f"다른 업데이트 또는 Git 작업이 진행 중입니다: {path}") from error
    handle.close()
    lock = Lock(path)
    try:
        yield lock
    finally:
        if lock.owned:
            path.unlink(missing_ok=True)


class LocalUpdate:
    """별도 인덱스에서 커밋을 만들고 기존 인덱스에서 해당 경로와 stat만 맞춘다."""

    def __init__(self, workspace, state, lock, temporary):
        self.workspace = workspace
        self.state = state
        self.lock = lock
        self.original_index = state.index.read_bytes()
        self.commit_index = temporary / "commit-index"
        self.next_index = temporary / "next-index"
        self.commit = None
        self.advanced = False
        self.installed = False

    def prepare(self, paths, current, target, digest, recheckout):
        self.check_head()
        if paths:
            self.prepare_commit(paths, current, target, digest)
        if recheckout:
            if not self.next_index.exists():
                self.next_index.write_bytes(self.original_index)
            before = git(self.workspace, "ls-files", "-v", "--stage", "-z", index=self.next_index).stdout
            git(self.workspace, "update-index", "-z", "--stdin", data=pathspec(recheckout), index=self.next_index)
            after = git(self.workspace, "ls-files", "-v", "--stage", "-z", index=self.next_index).stdout
            if before != after:
                raise UpdateError(f"줄바꿈 상태 갱신이 staging 내용을 바꿉니다: {self.workspace}")

    def prepare_commit(self, paths, current, target, digest):
        git(self.workspace, "read-tree", self.state.head, index=self.commit_index)
        git(self.workspace, "add", "-A", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            data=pathspec(paths), index=self.commit_index)
        tree = git(self.workspace, "write-tree", index=self.commit_index).stdout.decode("ascii").strip()
        changed = commit_paths(self.workspace, (self.state.head, tree))
        if not changed <= paths:
            raise UpdateError(f"전용 커밋에 미리보기 밖 경로가 포함됩니다: {', '.join(sorted(changed - paths))}")
        if not changed:
            return
        paths_digest = hashlib.sha256(pathspec(changed)).hexdigest()
        message = (f"{COMMIT_PREFIX}{current} -> {target}\n\nJalHarness-Plan-SHA256: {digest}\n"
                   f"JalHarness-Paths-SHA256: {paths_digest}\n")
        sign = git_value(self.workspace, "config", "--bool", "--get", "commit.gpgSign") == "true"
        result = git(self.workspace, "commit-tree", tree, "-p", self.state.head, *(("-S",) if sign else ()),
                     data=message.encode("ascii"))
        self.commit = result.stdout.decode("ascii").strip()
        entries = git(self.workspace, "ls-files", "--stage", "-z", index=self.commit_index).stdout
        entries = b"".join(
            row + b"\0" for row in entries.split(b"\0")
            if row and os.fsdecode(row.split(b"\t", 1)[1]) in changed
        )
        zero = b"0" * len(self.state.head)
        removals = b"".join(b"0 " + zero + b"\t" + os.fsencode(path) + b"\0" for path in sorted(changed))
        self.next_index.write_bytes(self.original_index)
        git(self.workspace, "update-index", "-z", "--index-info", data=removals + entries, index=self.next_index)

    def check_head(self):
        if GitState.read(self.workspace) != self.state:
            raise UpdateError(f"미리보기 이후 대상 브랜치 또는 HEAD가 바뀌었습니다: {self.workspace}")

    def advance(self):
        self.check_head()
        if self.state.index.read_bytes() != self.original_index:
            raise UpdateError(f"적용 중 Git 인덱스가 바뀌었습니다: {self.workspace}")
        if not self.commit:
            return
        git(self.workspace, "update-ref", "--no-deref", "-m", "JalHarness managed update",
            self.state.ref, self.commit, self.state.head)
        self.advanced = True

    def install_index(self):
        if not self.next_index.exists():
            return
        self.lock.replace(self.state.index, self.next_index.read_bytes())
        self.installed = True

    def rollback(self):
        if not self.installed:
            if self.advanced:
                self.restore_ref()
            return
        with exclusive_lock(self.lock.path) as lock:
            if self.state.index.read_bytes() != self.next_index.read_bytes():
                raise UpdateError(f"동시에 변경된 인덱스를 보존했습니다: {self.state.index}")
            if self.advanced:
                self.restore_ref()
            lock.replace(self.state.index, self.original_index)

    def restore_ref(self):
        git(self.workspace, "update-ref", "--no-deref", "-m", "JalHarness managed update rollback",
            self.state.ref, self.state.head, self.commit)
