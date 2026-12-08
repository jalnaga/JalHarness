"""새 합성 리드와 역할 세션에서 승인된 선언만 CLI 옵션으로 변환한다."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import url2pathname


DECLARATION_FIELDS = {"name", "host", "task", "checkout", "worktree", "local_remote", "state_root", "network"}


def scope_path(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("native_permission_invalid_path")
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\\\") or path.resolve() != path:
        raise ValueError("native_permission_invalid_path")
    return path


def local_remote(value):
    if not value:
        raise ValueError("native_permission_local_remote_required")
    url = urlsplit(value)
    if url.scheme != "file" or url.netloc or url.query or url.fragment:
        raise ValueError("native_permission_local_remote_required")
    return scope_path(url2pathname(url.path))


def read_profile(path, *, host, checkout, worktree, task):
    path = scope_path(os.fsdecode(path))
    if not path.is_file():
        raise ValueError("native_permission_profile_missing")
    raw = path.read_bytes()
    declaration = json.loads(raw)
    if (not isinstance(declaration, dict) or set(declaration) != DECLARATION_FIELDS
            or declaration["host"] != host or host not in ("codex", "claude")
            or declaration["task"] != task or declaration["network"] is not False
            or not isinstance(declaration["name"], str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", declaration["name"])):
        raise ValueError("native_permission_invalid_profile")
    keys = ("checkout", "worktree", "local_remote", "state_root")
    roots = [scope_path(declaration[key]) for key in keys]
    fixture = roots[0].parent
    if (roots[:2] != [Path(checkout), Path(worktree)] or fixture == fixture.parent
            or any(root == fixture or not root.is_relative_to(fixture) or not root.is_dir() for root in roots)
            or any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i + 1:])
            or any(path.is_relative_to(root) for root in roots)):
        raise ValueError("native_permission_scope_mismatch")
    git_root = scope_path(str(roots[0] / ".git"))
    return declaration | dict(zip(keys, map(str, roots))) | dict(
        path=str(path), sha256=sha256(raw).hexdigest(), write_roots=list(map(str, [*roots, git_root])))


def check_scope(profile, *, checkout, worktree, task, host):
    if profile is None:
        return
    try:
        Path(worktree).lstat()
    except FileNotFoundError:
        from .cleanup_scope import check_resumed_profile

        return check_resumed_profile(profile, checkout=checkout, worktree=worktree, task=task, host=host)
    observed = read_profile(profile["path"], checkout=checkout, worktree=worktree, task=task, host=host)
    if observed != profile:
        raise ValueError("native_permission_profile_changed")
    state = os.environ.get("JAL_HARNESS_HOME")
    if not state or scope_path(state) != Path(profile["state_root"]):
        raise ValueError("native_permission_state_scope_mismatch")
    if os.environ.get("GIT_ALLOW_PROTOCOL") != "file":
        raise ValueError("native_permission_local_git_required")
    from .changes import git
    from .store import common_directory

    if common_directory(checkout) != Path(checkout) / ".git" or common_directory(worktree) != Path(checkout) / ".git":
        raise ValueError("native_permission_worktree_scope_mismatch")
    remote = Path(profile["local_remote"])
    for args in (("--all", "origin"), ("--push", "--all", "origin")):
        urls = os.fsdecode(git(checkout, "remote", "get-url", *args)).splitlines()
        if len(urls) != 1 or local_remote(urls[0]) != remote:
            raise ValueError("native_permission_remote_scope_mismatch")
    if git(remote, "rev-parse", "--is-bare-repository").strip() != b"true":
        raise ValueError("native_permission_local_remote_required")


def require_claude_trust(checkout, worktree):
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    path = (Path(config) if config else Path.home()) / ".claude.json"
    try:
        projects = json.loads(path.read_bytes()).get("projects", {})
        trust = {Path(root): entry["hasTrustDialogAccepted"] for root, entry in projects.items()
                 if isinstance(entry, dict) and isinstance(entry.get("hasTrustDialogAccepted"), bool)}
    except (OSError, ValueError, AttributeError, TypeError):
        trust = {}
    if not trust.get(Path(worktree), trust.get(Path(checkout), False)):
        raise ValueError("native_permission_claude_trust_unconfirmed")


def preview_profile(path, *, checkout, worktree, task, host, central, remote):
    if path is None:
        return None
    profile = read_profile(path.absolute(), checkout=checkout, worktree=worktree, task=task, host=host)
    central = Path(central).resolve()
    if (local_remote(remote) != Path(profile["local_remote"]) or any(
            central.is_relative_to(Path(root)) or Path(root).is_relative_to(central) for root in profile["write_roots"])):
        raise ValueError("native_permission_scope_mismatch")
    check_scope(profile, checkout=checkout, worktree=worktree, task=task, host=host)
    return profile


def codex_options(profile, *, checkout, worktree, task):
    if profile is None:
        return []
    check_scope(profile, checkout=checkout, worktree=worktree, task=task, host="codex")
    name = profile["name"]
    filesystem = ", ".join(json.dumps(Path(root).as_posix(), ensure_ascii=False) + '="write"'
                           for root in profile["write_roots"])
    permission = '{extends=":read-only", network={enabled=false}, filesystem={' + filesystem + '}}'
    return ["--strict-config", "-c", f"permissions.{name}={permission}", "-c", f"default_permissions={json.dumps(name)}"]
