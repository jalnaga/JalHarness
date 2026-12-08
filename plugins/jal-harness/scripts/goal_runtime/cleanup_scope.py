"""승인된 작업의 정리 목적지와 Git 이동 기록을 대조한다."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import ownership, store
from .plan import GoalError


def safe_path(value):
    if not isinstance(value, (str, Path)):
        raise GoalError('archive_cleanup_invalid_path')
    path = Path(value)
    if (not path.is_absolute() or str(value).startswith(('//', '\\\\'))
            or re.search(r'[\x00-\x1f\x7f]', str(value)) or '..' in path.parts):
        raise GoalError('archive_cleanup_invalid_path')
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise GoalError('archive_cleanup_redirected_path')
    if path.resolve() != path:
        raise GoalError('archive_cleanup_invalid_path')
    return path


def approved_profile(base, common, task):
    database = safe_path(store.authority(common))
    saved = task.get('archive', {}).get('cleanup_move')
    rows = []
    if database.exists() and database.stat().st_size:
        with store.transaction(database, False) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                  "AND name IN ('discovery_permissions', 'discovery_leads')")}
            if 'discovery_permissions' in tables:
                if 'discovery_leads' not in tables:
                    raise GoalError('archive_cleanup_profile_unconfirmed')
                rows = db.execute('''SELECT p.central, p.project, p.profile, l.lead_id, l.host
                    FROM discovery_permissions p LEFT JOIN discovery_leads l USING (central, project, task)
                    WHERE p.task=?''', (task['task_id'],)).fetchall()
    if not rows and saved is None:
        return None
    manifest = json.loads(safe_path(base / '.jal-harness/project.json').read_bytes())
    if (len(rows) != 1 or (rows[0]['central'], rows[0]['project'], rows[0]['lead_id']) !=
            (manifest.get('central_id'), manifest.get('id'), task['coordinator'])):
        raise GoalError('archive_cleanup_profile_unconfirmed')
    profile = json.loads(rows[0]['profile'])
    if not isinstance(profile, dict) or profile.get('host') != rows[0]['host']:
        raise GoalError('archive_cleanup_profile_unconfirmed')
    return profile


def legacy_paths(original, archive):
    moves = archive.get('cleanup_moves', [])
    if (not isinstance(moves, list)
            or any(not isinstance(name, str) or not re.fullmatch(r'\.jal-clean-[0-9a-f]{32}', name) for name in moves)
            or len(moves) != len(set(moves))):
        raise GoalError('archive_cleanup_invalid_legacy_move')
    return [safe_path(original.with_name(name)) for name in moves]


def checked_scope(profile, base, common, task, git):
    fields = ('checkout', 'worktree', 'local_remote', 'state_root')
    declaration_path = safe_path(profile.get('path'))
    raw = declaration_path.read_bytes()
    spec = json.loads(raw)
    if not isinstance(spec, dict) or set(spec) != {*fields, 'name', 'host', 'task', 'network'}:
        raise GoalError('archive_cleanup_profile_changed')
    roots = [safe_path(spec[key]) for key in fields]
    checkout, original, remote, root = roots
    git_root = safe_path(base / '.git')
    fixture = checkout.parent
    expected = spec | dict(zip(fields, map(str, roots))) | dict(path=str(declaration_path),
        sha256=sha256(raw).hexdigest(), write_roots=list(map(str, [*roots, git_root])))
    if (expected != profile or spec['host'] not in ('codex', 'claude') or spec['network'] is not False
            or not isinstance(spec['name'], str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', spec['name'])
            or spec['task'] != task['task_id'] or checkout != base or original != safe_path(task['worktree'])
            or common != git_root or fixture == fixture.parent or not checkout.is_dir() or not remote.is_dir()
            or any(path == fixture or not path.is_relative_to(fixture) or declaration_path.is_relative_to(path)
                   for path in roots)
            or any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i + 1:])):
        raise GoalError('archive_cleanup_profile_changed')
    configured = os.environ.get('JAL_HARNESS_HOME')
    if not configured or safe_path(configured) != root or not root.is_dir():
        raise GoalError('archive_cleanup_state_scope_mismatch')
    if os.environ.get('GIT_ALLOW_PROTOCOL') != 'file':
        raise GoalError('archive_cleanup_local_git_required')
    for args in (('--all', 'origin'), ('--push', '--all', 'origin')):
        urls = git(base, 'remote', 'get-url', *args).splitlines()
        if len(urls) != 1:
            raise GoalError('archive_cleanup_remote_scope_mismatch')
        url = urlsplit(urls[0])
        if (url.scheme != 'file' or url.netloc or url.query or url.fragment
                or safe_path(url2pathname(url.path)) != remote):
            raise GoalError('archive_cleanup_remote_scope_mismatch')
    if git(remote, 'rev-parse', '--is-bare-repository').strip() != 'true':
        raise GoalError('archive_cleanup_remote_scope_mismatch')
    source_volume = original if original.exists() else original.parent
    root_info = root.stat()
    if os.path.normcase(source_volume.drive) != os.path.normcase(root.drive) or source_volume.stat().st_dev != root_info.st_dev:
        raise GoalError('archive_cleanup_cross_volume')
    key = sha256(json.dumps([str(base), task['task_id']], ensure_ascii=False).encode()).hexdigest()
    destination = safe_path(root / ('.jal-clean-' + key))
    return dict(task=task['task_id'], coordinator=task['coordinator'], base=str(base), original=str(original),
                destination=str(destination), state_root=str(root), state_identity=f'{root_info.st_dev}:{root_info.st_ino}',
                sha256=profile['sha256'], branch=task['branch'])


def observe(scope, task, other_tasks, git, rows):
    archive = task.get('archive', {})
    saved = archive.get('cleanup_move')
    head = archive.get('source')
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', head):
        raise GoalError('archive_cleanup_source_unconfirmed')
    original, destination = map(safe_path, (scope['original'], scope['destination']))
    admin_root = safe_path(Path(scope['base']) / '.git' / 'worktrees')
    legacy = legacy_paths(original, archive)
    paths = (original, destination, *legacy)
    if any(path.exists() for path in legacy):
        raise GoalError('archive_cleanup_legacy_outside_scope')
    for other in other_tasks:
        if other['task_id'] == task['task_id']:
            continue
        claimed = Path(other['worktree']).resolve()
        if (os.path.normcase(other['branch']) == os.path.normcase(scope['branch']) or any(
                claimed.is_relative_to(path) or path.is_relative_to(claimed) for path in paths)):
            raise GoalError('archive_cleanup_ownership_mismatch')
    if saved is not None:
        if (not isinstance(saved, dict) or archive.get('state') != 'cleanup_pending'
                or saved != dict(scope, source=head, admin=saved.get('admin'), worktree_identity=saved.get('worktree_identity'))):
            raise GoalError('archive_cleanup_intent_changed')
        admin = safe_path(saved['admin'])
        if admin.parent != admin_root:
            raise GoalError('archive_cleanup_registration_changed')
    ref = 'refs/heads/' + scope['branch']
    relevant = [row for row in rows if row.get('branch') == ref or any(
        Path(row['worktree']).resolve().is_relative_to(path) for path in paths)]
    locations = [path for path in (original, destination) if path.exists()]
    if not locations and not relevant:
        if saved is not None and not admin.exists():
            return original, saved
        # 구형 Windows 이동 기록도 Git 정리가 이미 끝난 경우에만 ref 정리를 이어간다.
        if saved is None and legacy and archive.get('state') == 'cleanup_pending':
            return original, None
    if len(locations) != 1 or len(relevant) != 1 or (locations[0] == destination and saved is None):
        raise GoalError('archive_cleanup_registration_changed')
    work, row = locations[0], relevant[0]
    if (not work.is_dir() or safe_path(row['worktree']) != work or row.get('branch') != ref
            or row.get('HEAD') != head
            or {'locked', 'prunable', 'bare', 'detached'}.intersection(row)):
        raise GoalError('archive_cleanup_registration_changed')
    gitfile = safe_path(work / '.git')
    identity = git(work, 'rev-parse', '--path-format=absolute', '--show-toplevel', '--absolute-git-dir',
                   '--git-common-dir').splitlines()
    if len(identity) != 3:
        raise GoalError('archive_cleanup_registration_changed')
    top, actual_admin, common = map(safe_path, identity)
    if (top != work or actual_admin.parent != admin_root or common != admin_root.parent
            or not actual_admin.is_dir() or (saved is not None and actual_admin != admin)):
        raise GoalError('archive_cleanup_registration_changed')
    backlink = Path(os.fsdecode(safe_path(actual_admin / 'gitdir').read_bytes()).rstrip('\r\n'))
    expected_backlink = gitfile if backlink.is_absolute() else Path(os.path.relpath(gitfile, actual_admin))
    if backlink != expected_backlink:
        raise GoalError('archive_cleanup_registration_changed')
    info = work.stat()
    intent = dict(scope, source=head, admin=str(actual_admin), worktree_identity=f'{info.st_dev}:{info.st_ino}')
    if saved is not None and intent != saved:
        raise GoalError('archive_cleanup_registration_changed')
    return work, intent


def check_resumed_profile(profile, *, checkout, worktree, task, host):
    """원래 경로에서 이동한 publish의 프로필을 저장된 정리 의도로 확인한다."""
    from .changes import git as observe_git

    base, original = safe_path(checkout), safe_path(worktree)
    common = store.common_directory(base)
    marker = json.loads(safe_path(common / ownership.REGISTRY).read_bytes())
    data = ownership.compat_read(common, marker) if ownership.migrated(marker) else marker
    saved = [row for row in data['tasks'] if row['task_id'] == task]
    if (data.get('schema_version') != 1 or safe_path(data['base_checkout']) != base
            or len(saved) != 1 or safe_path(saved[0]['worktree']) != original
            or profile.get('host') != host or approved_profile(base, common, saved[0]) != profile):
        raise GoalError('archive_cleanup_profile_unconfirmed')
    archive = saved[0].get('archive', {})
    if (archive.get('state') != 'cleanup_pending' or
            not (archive.get('cleanup_move') or archive.get('cleanup_moves'))):
        raise GoalError('archive_cleanup_profile_unconfirmed')

    def git(path, *args):
        return os.fsdecode(observe_git(path, *args))

    scope = checked_scope(profile, base, common, saved[0], git)
    raw = git(base, 'worktree', 'list', '--porcelain', '-z')
    rows = [dict(line.partition(' ')[::2] for line in block.split('\0') if line)
            for block in raw.split('\0\0') if block]
    observe(scope, saved[0], data['tasks'], git, rows)
