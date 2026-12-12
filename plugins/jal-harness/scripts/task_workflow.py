"""작업별 소유권·고정 지침과 직렬 아카이빙의 실행 경로."""
from contextlib import contextmanager
from functools import cached_property
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from types import SimpleNamespace


ARCHIVE_ROLES = ('accept', 'integrate', 'verify', 'publish')


def archive_policy(common):
    path = common / 'jal-harness-archive-policy.json'
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 'judgment_only'
    if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('잘못된 아카이빙 정책 파일입니다.')
    document = json.loads(path.read_text(encoding='utf-8'))
    mode = document.get('independent_sessions') if isinstance(document, dict) else None
    if mode not in ('always', 'judgment_only', 'never'):
        raise ValueError('알 수 없는 아카이빙 세션 정책입니다.')
    return mode


def load_ownership():
    """같은 프로세스에 다른 설치본이 있어도 이 파일 옆의 패키지를 사용한다."""
    directory = Path(__file__).resolve().with_name('goal_runtime')
    name = '_jal_goal_runtime_' + hashlib.sha256(os.fsencode(directory)).hexdigest()
    if name not in sys.modules:
        spec = importlib.machinery.ModuleSpec(name, loader=None, is_package=True)
        spec.submodule_search_locations = [str(directory)]
        sys.modules.setdefault(name, importlib.util.module_from_spec(spec))
    return importlib.import_module('.ownership', name)


@contextmanager
def locked(path):
    """프로세스 종료 시 운영체제가 해제하는 저장소 단위 잠금."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            handle.write(b'\0')
            handle.flush()
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


class Tasks:
    def __init__(self, args, api):
        self.args, self.api = args, api
        root = Path(args.target).resolve()
        self.common = api.RESOLVER.git_common_dir(root)
        rows = self.git(root, 'worktree', 'list', '--porcelain').stdout.splitlines()
        locations = [Path(row[9:]).resolve() for row in rows if row.startswith('worktree ')]
        self.registry = self.common / 'jal-harness-task-ownership.json'
        self.api.no_symlink_path(self.registry)
        if self.registry.exists():
            recorded_base = self.api.read_json(self.registry).get('base_checkout')
            if not isinstance(recorded_base, str) or not Path(recorded_base).is_absolute():
                self.fail(f'작업 소유권 장부의 기준 checkout이 올바르지 않습니다. {self.registry} 원본을 보존하고 검증된 백업에서 기준 경로를 확인하세요.')
            self.base = Path(recorded_base).resolve()
        else:
            self.base = root if args.command == 'task-start' else locations[0]
        if self.base not in locations:
            self.fail('공유 소유권의 기준 checkout이 실제 Git worktree 목록에 없습니다.')
        self.lock = self.common / 'jal-harness-task-ownership.lock'
        self.merge_lock = self.common / 'jal-harness-archive.lock'

    def fail(self, message):
        raise self.api.WorkflowError(message)

    @cached_property
    def approval(self):
        return importlib.import_module('.final_approval', load_ownership().__package__)

    def git(self, root, *args, check=True, binary=False, env_overrides=None):
        result = subprocess.run(['git', '-C', str(root), *self.api.LONGPATHS, *map(str, args)],
                                capture_output=True, text=not binary, check=False,
                                **({} if binary else {'encoding': 'utf-8', 'errors': 'replace'}),
                                env=dict(os.environ, GIT_TERMINAL_PROMPT='0') | (env_overrides or {}), timeout=900)
        if check and result.returncode:
            self.fail(f"Git {args[0]} 실패: {result.stderr}")
        return result

    def read(self):
        if not self.registry.exists():
            return {'schema_version': 1, 'base_checkout': str(self.base), 'tasks': []}
        data = self.api.read_json(self.registry)
        ownership = load_ownership()
        if ownership.migrated(data):
            data = ownership.compat_read(self.common, data)
        if data.get('schema_version') != 1 or Path(data['base_checkout']).resolve() != self.base:
            self.fail('공유 작업 소유권 정본이 일치하지 않습니다.')
        return data

    def save(self, data):
        ownership = load_ownership()
        if self.registry.exists():
            marker = self.api.read_json(self.registry)
            if ownership.migrated(marker):
                return ownership.compat_save(self.common, data, marker)
        self.api.atomic_write(self.registry, self.api.encoded(data))

    def identifier(self, value):
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
            self.fail('안전한 작업 ID가 필요합니다.')
        return value

    def scope(self, value):
        if not value or '\\' in value or ':' in value or PureWindowsPath(value).drive or PurePosixPath(value).is_absolute() or any(p.casefold() in ('', '.', '..', '.git') or p.endswith((' ', '.')) for p in value.split('/')):
            self.fail(f'안전하지 않은 편집 범위입니다: {value}')
        self.api.no_symlink_path(self.base / value)
        return value.casefold() if os.name == 'nt' else value

    def task(self, data):
        identifier = self.identifier(self.args.task)
        selected = next((row for row in data['tasks'] if row['task_id'] == identifier), None)
        if selected is None:
            self.fail('배정된 작업을 찾을 수 없습니다.')
        return selected

    def guidance(self, root, manifest):
        """원격 기본 이력에서 읽고 실패 때만 검증된 snapshot을 사용한다."""
        if manifest.get("knowledge_mode") == "local":
            head = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
            data = (self.base / 'AGENTS.md').read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            return dict(central_commit=head, central_version=None, source='local', stale=False,
                        root=str(self.common / 'jal-harness-guidance' / digest),
                        files={'AGENTS.md': digest}, domain_bodies=False), {'AGENTS.md': data}
        error = None
        registration = None
        try:
            central = self.api.RESOLVER.clone_remote(manifest['central_remote'], root / 'central', manifest['central_id'])
            paths = self.api.RESOLVER.reference_files(central, manifest['domains'])
            paths = sorted(set(paths) | {relative for relative in self.api.RESOLVER.bundle_files(central) if any(relative.startswith('.agents/references/domains/' + domain + '/') for domain in manifest['domains'])})
            head = self.git(central, 'rev-parse', 'HEAD').stdout.strip()
            files = {relative: self.git(central, 'show', f'{head}:{relative}', binary=True).stdout for relative in paths}
            registry = self.api.read_json(central / '.jal-harness/projects.json')
            if not isinstance(registry.get('projects'), dict):
                self.fail('중앙 프로젝트 등록부 형식이 올바르지 않습니다.')
            registration = registry['projects'].get(manifest['id'])
            version = self.api.RESOLVER.central_version(central)
            source, stale = 'central', False
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, KeyError) as failure:
            error = str(failure).replace(str(root), '<temporary>').replace(str(root).replace('\\', '/'), '<temporary>')
            pinned = [task['guidance'] for task in reversed(self.read()['tasks']) if task.get('guidance')]
            verified = None
            for saved in pinned:
                if saved.get('project_settings', manifest) != manifest:
                    continue
                folder = Path(saved['root'])
                try:
                    saved_files = {path: self.api.RESOLVER.safe_file(folder, path).read_bytes()
                                   for path in saved['files']}
                except (self.api.RESOLVER.ResolveError, OSError):
                    continue
                if all(hashlib.sha256(raw).hexdigest() == saved['files'][path]
                       for path, raw in saved_files.items()):
                    verified = saved
                    break
            if verified:
                return dict(verified, stale=True, remote_error='원격 최신 지침 확보 실패; 검증된 고정 사본 사용: ' + error), saved_files
            snapshot = self.api.snapshot_current(self.base)
            files = {relative: (self.base / '.jal-harness/snapshot/central' / relative).read_bytes() for relative in snapshot['files']}
            head, version = snapshot['central_commit'], snapshot['central_version']
            source, stale = 'snapshot', True
        if not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', str(head)) or 'AGENTS.md' not in files:
            self.fail('확인 커밋의 유효한 중앙 지침이 없습니다.')
        hashes = {relative: hashlib.sha256(raw).hexdigest() for relative, raw in files.items()}
        content = self.api.digest(hashes)
        result = dict(central_commit=head, central_version=version, source=source, stale=stale,
                      root=str(self.common / 'jal-harness-guidance' / content), files=hashes, domain_bodies=not stale,
                      project_settings=manifest, registration=registration)
        # 원격 실패 문자열의 임시 경로는 승인 해시를 불안정하게 만들지 않는다.
        if error:
            result['remote_error'] = '원격 최신 지침 확보 실패; 검증된 snapshot 사용: ' + error
        return result, files

    def start(self):
        identifier = self.identifier(self.args.task)
        data = self.read()
        if any(Path(row['task_id']) == Path(identifier) for row in data['tasks']):
            self.fail('이미 배정된 작업 ID입니다. 자동 역할 승격·교체하지 않습니다.')
        work = Path(self.args.worktree).resolve()
        self.api.no_symlink_path(Path(self.args.worktree).absolute())
        if work == self.base or self.api.RESOLVER.git_common_dir(work) != self.common:
            self.fail('같은 저장소의 독립 작업 worktree가 필요합니다.')
        branch = self.git(work, 'symbolic-ref', '--short', 'HEAD').stdout.strip()
        if branch in ('main', 'master') or branch.startswith('jal-harness/'):
            self.fail('기본·제출·승격용 보호 브랜치는 작업 자원으로 배정하지 않습니다.')
        if any(Path(row['worktree']).resolve() == work or row['branch'] == branch for row in data['tasks']):
            self.fail('이미 다른 작업이 소유한 worktree·브랜치입니다.')
        scopes = sorted(set(self.scope(value) for value in self.args.scope))
        parent = next((row for row in data['tasks'] if row['task_id'] == self.args.parent_task), None)
        within = lambda child, root: child == root or child.startswith(root + '/')
        if self.args.parent_task and (parent is None or parent.get('editing_released')
                                      or not all(any(within(scope, area) for area in parent['scopes']) for scope in scopes)):
            self.fail('부모 작업의 소유 범위 안에서만 재배정할 수 있습니다.')
        ancestors = set()
        cursor = parent
        while cursor:
            if cursor['task_id'] in ancestors:
                self.fail('공유 작업 소유권의 부모 관계가 순환합니다. 장부의 부모 배정을 확인하세요.')
            ancestors.add(cursor['task_id'])
            cursor = next((row for row in data['tasks'] if row['task_id'] == cursor.get('parent_task')), None)
        for row in data['tasks']:
            if (not row.get('editing_released') and row['task_id'] not in ancestors
                    and any(within(a, b) or within(b, a) for a in scopes for b in row['scopes'])):
                self.fail(f"다른 작업과 편집 범위가 겹칩니다: {row['task_id']}. 범위를 조정한 뒤 task-start를 다시 미리보기 하세요.")
        _, manifest = self.api.project_state(self.base)
        with tempfile.TemporaryDirectory(prefix='jh-task-') as temporary:
            guidance, files = self.guidance(Path(temporary), manifest)
        claims = load_ownership().check_legacy_start(self.common, scopes)
        task = dict(task_id=identifier, coordinator=self.args.coordinator, worktree=str(work), branch=branch,
                    scopes=scopes, guidance=guidance, final_approval_required=True)
        mode, checkpoints = self.args.mode, self.args.checkpoint
        if (mode == 'autonomous' and checkpoints) or len(set(checkpoints)) != len(checkpoints):
            self.fail('개입형 작업의 확인 지점 ID를 중복 없이 지정하세요.')
        task.update(mode=mode, checkpoints=checkpoints)
        delivery = importlib.import_module('.delivery', load_ownership().__package__)
        record = delivery.status(self.base, identifier)
        if record and record["status"] == "allocating" and record["worktree"] == str(work) and record["lead"] == self.args.coordinator:
            task["product_delivery"] = True
            if record.get("handoff_protocol"):
                task["handoff_protocol"] = record["handoff_protocol"]
        if self.args.parent_task:
            task['parent_task'] = self.args.parent_task
        policy_paths = [self.common / 'jal-harness-worker-policy.json',
                        self.base / '.jal-harness/submission-policy.json']
        policies = {'archive_sessions': self.archive_policy()}
        for path in policy_paths:
            self.api.no_symlink_path(path)
            policies[path.name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        details = dict(before=data, task=task, head=self.git(work, 'rev-parse', 'HEAD').stdout.strip(),
                       project_settings=manifest, policies=policies, goal_claims=claims)
        ownership_fields = ('task_id', 'coordinator', 'worktree', 'branch', 'scopes', 'parent_task',
                            'editing_released', 'workers', 'resources')
        owners = [{key: row.get(key) for key in ownership_fields}
                  for row in sorted(data['tasks'], key=lambda row: row['task_id'])]
        provenance = {'central_commit', 'remote_error'}
        selection = {key: value for key, value in guidance.items() if key not in provenance}
        identity = dict(details, before=dict(base_checkout=data['base_checkout'], owners=owners),
                        task=dict(task, guidance=selection))
        plan = self.api.preview('task-start', details, inIdentity=identity)
        if not self.args.apply:
            return
        if self.args.expect_plan != plan:
            paths = ', '.join(sorted(guidance['files']))
            self.fail(f'작업 등록 계획이 바뀌었습니다. 적용 지침({paths}), 프로젝트 설정·정책, 작업 요청·소유권을 비교할 수 있도록 같은 task-start 명령을 --apply와 --expect-plan 없이 다시 미리보기 하세요.')
        pinned = Path(guidance['root'])
        for relative, raw in files.items():
            destination = pinned / relative
            self.api.no_symlink_path(destination)
            if destination.exists() and destination.read_bytes() != raw:
                self.fail('고정 지침 사본이 변조되었습니다.')
        for relative, raw in files.items():
            self.api.atomic_write(pinned / relative, raw)
        data['tasks'].append(task)
        self.save(data)

    def assign(self):
        data = self.read()
        task = self.task(data)
        actor, worker = self.args.actor, self.args.worker
        requested = [self.args.role] if self.args.role else self.args.roles.split(',')
        roles = task.get('workers', {})
        policy = self.archive_policy()
        if (actor != task['coordinator'] or not worker.strip() or len(set(requested)) != len(requested)
                or set(requested) - {*ARCHIVE_ROLES, 'implement'} or set(requested) & roles.keys()):
            self.fail('코디네이터, 배정할 역할과 기존 배정을 확인하세요.')
        identity = worker.removeprefix('orca_session_id:')
        combined = [role for role, who in roles.items() if who.removeprefix('orca_session_id:') == identity] + requested
        if (any(self.independent(role, policy, task) for role in combined)
                and (identity == actor.removeprefix('orca_session_id:') or len(combined) > 1)):
            self.fail('판정 역할에 독립 워커를 배정해야 합니다.')
        work = Path(task['worktree'])
        head = self.stage_head(work, task['branch'])
        if not head and 'accept' in requested:
            return self.stage_pending(task, 'accept', 'worktree_changed')
        details = dict(task=task, roles=requested, worker=worker, policy=policy, head=head)
        if len(requested) == 1:
            details['role'] = requested[0]
        plan = self.api.preview('task-assign', details)
        if self.api.require_apply(self.args, plan):
            status = self.approval.stage_host_status(self, task, 'assign', work, head)
            if status:
                return self.stage_pending(task, requested[0], status, requested_actor=actor)
            task.setdefault('workers', {}).update(dict.fromkeys(requested, worker))
            if re.fullmatch(r'[0-9a-f-]{36}', identity) and self.approval.uses_installed_orca(self.base):
                task['orca_stage_roles'] = sorted(set(task.get('orca_stage_roles', [])) | set(requested))
            self.save(data)

    def resource_observation(self, task, path, kind):
        work = Path(task['worktree'])
        if (not path.is_absolute() or '..' in path.parts or path == work
                or not (path.is_relative_to(work) or path.parent == work.parent)):
            self.fail('작업 worktree 내부 또는 바로 옆의 보조 자원 절대 경로가 필요합니다.')
        self.api.no_symlink_path(path.parent)
        for row in self.checkout_rows():
            checkout = Path(row['worktree']).resolve()
            if checkout.is_relative_to(path) or (checkout not in (work, self.base) and path.is_relative_to(checkout)):
                self.fail('체크아웃에 속하거나 체크아웃을 포함한 보조 자원은 등록할 수 없습니다.')
        info = path.lstat()
        tag = getattr(info, 'st_reparse_tag', 0)
        if kind == 'junction':
            if tag != getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003):
                self.fail('등록한 경로가 Windows junction이 아닙니다.')
        elif not stat.S_ISDIR(info.st_mode) or tag or any(path.iterdir()):
            self.fail('dir은 비어 있는 실제 디렉터리여야 합니다.')
        return dict(path=str(path), kind=kind, device=info.st_dev, inode=info.st_ino,
                    target=os.readlink(path) if kind == 'junction' else None)

    def register_resource(self):
        data = self.read()
        task = self.task(data)
        if task['coordinator'] != self.args.actor or task.get('archive', {}).get('state') in (
                'push_pending', 'submission_pending', 'cleanup_pending'):
            self.fail('병합 전 소유 코디네이터만 보조 자원을 등록할 수 있습니다.')
        entry = self.resource_observation(task, self.args.path, self.args.kind)
        for row in data['tasks']:
            for owned in row.get('resources', []):
                existing = Path(owned['path'])
                if existing.is_relative_to(self.args.path) or self.args.path.is_relative_to(existing):
                    self.fail('이미 소유자가 있는 보조 자원입니다.')
        plan = self.api.preview('task-resource', dict(task=task['task_id'], resource=entry))
        if self.api.require_apply(self.args, plan):
            task.setdefault('resources', []).append(entry)
            self.save(data)

    def remaining_resources(self, task):
        result = []
        for entry in task.get('resources', []):
            path = Path(entry['path'])
            if not os.path.lexists(path):
                continue
            if self.resource_observation(task, path, entry['kind']) != entry:
                self.fail('등록한 보조 자원이 교체되어 보존합니다.')
            result.append(entry)
        return result

    def archive_policy(self):
        return archive_policy(self.common)

    @staticmethod
    def independent(role, policy, task=None):
        return (role == 'implement' or policy == 'always'
                or (policy == 'judgment_only' and (role == 'accept'
                    or (role == 'verify' and (task or {}).get('final_approval_required', False)))))

    def stage_actor(self, task, action, policy):
        actor = task.get('workers', {}).get(action)
        if self.independent(action, policy, task):
            if not actor:
                return None
            identity = actor.removeprefix('orca_session_id:')
            if (identity == task['coordinator'].removeprefix('orca_session_id:') or
                    [worker.removeprefix('orca_session_id:') for worker in task['workers'].values()].count(identity) != 1):
                return None
            return actor
        return actor or task['coordinator']

    def stage_head(self, root, branch=None):
        common = self.git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False)
        if common.returncode or Path(common.stdout.strip()).resolve() != self.common:
            return None
        if branch and self.git(root, 'symbolic-ref', '--short', 'HEAD', check=False).stdout.strip() != branch:
            return None
        return self.git(root, 'rev-parse', '--verify', 'HEAD', check=False).stdout.strip() or None

    def stage_context(self, task, role, code=None):
        actor = None if code == 'independent_verification_required' else self.stage_actor(task, role, self.archive_policy())
        phase = task.get('archive', {}).get('state')
        work = Path(task['worktree'])
        root = work if role == 'accept' else self.base
        head = self.stage_head(root, task['branch'] if role == 'accept' else None)
        coordinator = task['coordinator']
        script = str(Path(__file__).resolve().with_name('project-workflow.py'))
        command = [sys.executable, script]
        if actor:
            next_action = dict(operation='archive', actor=actor, checkout=str(root), needs=['verify_command'])
            next_action['argv'] = command + ['archive', str(self.base), '--task', task['task_id'], '--stage', role,
                                             '--actor', actor, '--verify-command', '<JSON argv>']
            if role == 'accept':
                next_action['needs'].append('uat_evidence_or_not_required')
        else:
            next_action = dict(operation='task-assign', actor=coordinator, checkout=str(work),
                               needs=['independent_host_session'], host_action='start_or_locate_independent_session')
            if launcher := self.approval.installed_orca_host():
                target = work if role == 'accept' else self.base
                next_action['host_argv'] = [launcher[-2], 'agent', 'launch', '--agent', '<codex|claude>', '--surface',
                                            'chat', '--worktree', 'path:' + target.as_posix(), '--environment', 'local', '--json']
            next_action['argv'] = command + ['task-assign', str(self.base), '--task', task['task_id'], '--actor',
                                             coordinator, '--role', role, '--worker', '<host session>']
        next_action['apply'] = ['--apply', '--expect-plan', '<PLAN_SHA256>']
        if code in ('approval_host_failed', 'approval_host_unconfigured'):
            next_action['host_action'] = 'connect_approval_host'
        return dict(status=code or ('acceptance_pending' if actor else 'assignment_pending'), phase=phase,
                    stage=role, role=role, actor=actor, coordinator=coordinator, task=task['task_id'],
                    checkout=str(self.base), worktree=str(work), branch=task['branch'], head=head,
                    next_action=next_action)

    def stage_pending(self, task, role, code=None, **fields):
        context = self.stage_context(task, role, code)
        return self.approval.pending(self, context.pop('status'), **context, **fields)

    def release(self):
        data = self.read()
        task = self.task(data)
        if task['coordinator'] != self.args.coordinator or any(row.get('parent_task') == task['task_id'] for row in data['tasks']):
            self.fail('소유 코디네이터만 자식 배정 종료 후 해제할 수 있습니다.')
        archive = task.get('archive')
        if archive:
            if archive.get('state') != 'cleanup_pending' or not archive.get('host_cleanup_ready'):
                self.fail('아카이빙을 재개해 자료 보존과 호스트 정리 준비를 확인한 뒤 해제하세요.')
            self.confirm_local_release(task)
            if self.remaining_resources(task):
                self.fail('등록한 보조 자원을 먼저 정리하세요.')
            remote = archive.get('remote_task') or {}
            if archive.get('batch') and remote.get('expected') and not remote.get('removed'):
                self.fail('묶음 게시 단계를 재개해 원격 작업 ref까지 확인하세요.')
            self.verify_preserved(archive)
        plan = self.api.preview('task-release', dict(before=data, task=task, active_work=self.active_notice(task)))
        if self.api.require_apply(self.args, plan):
            if archive:
                self.confirm_local_release(task)
            self.release_registration(data, task)

    def active_notice(self, task):
        path = self.base / 'ACTIVE_WORK.md'
        self.api.no_symlink_path(path)
        if path.is_file() and re.search(r'(?<![\w.-])' + re.escape(task['task_id']) + r'(?![\w.-])',
                                        path.read_text(encoding='utf-8')):
            return f"ACTIVE_WORK.md에서 {task['task_id']} 작업 항목을 확인하세요."
        return None

    def release_registration(self, data, task):
        notice = self.active_notice(task)
        if notice:
            print('[경고] ' + notice)
        key = task.get('archive', {}).get('batch')
        if key:
            batch = data['archive_batches'][key]
            state = task['archive']
            knowledge = state['knowledge']
            batch['released'].append(task['task_id'])
            batch.setdefault('receipts', {})[task['task_id']] = dict(
                product_status=state['product_status'], integrated=state['integrated'], cleanup='released',
                knowledge_status=knowledge['status'], decision=(knowledge.get('decision') or {}).get('choice'),
                submitted=knowledge['submitted'])
        if task.get("product_delivery"):
            delivery = importlib.import_module('.delivery', load_ownership().__package__)
            record = delivery.status(self.base, task["task_id"])
            state = task.get("archive", {})
            if state.get("verified_head"):
                record.update(status="archived", merge_sha=state["integrated"], verified_sha=state["verified_head"],
                              verified_by=state.get("verified_by") or record.get("verified_by") or task["coordinator"],
                              cleanup="released")
                if state.get("handoff"):
                    record["handoff"] = state["handoff"]
                delivery.save(record)
        if task.get('archive', {}).get('verified_head'):
            state = task['archive']
            data.setdefault('archive_receipts', {})[task['task_id']] = {
                key: state[key] for key in ('source', 'integrated', 'verified_head', 'verified_by', 'accepted_by', 'uat',
                                            'accept_verification', 'verification', 'product_status', 'handoff') if key in state}
            if self.approval.required(task):
                data['archive_receipts'][task['task_id']].update(
                    final_approval=(dict(portfolio=task['portfolio'], request_id=state.get('approval_request_id'))
                                    if task.get('portfolio') else task['final_approval']),
                    integration_actor=state.get('integration_actor'),
                    integration_generation=state.get('integration_generation'), knowledge=state['knowledge'])
        data['tasks'].remove(task)
        self.save(data)

    def clean(self, root):
        return not self.git(root, 'status', '--porcelain', '--untracked-files=all').stdout.strip()

    def cleanup_path(self, task):
        original = Path(task['worktree'])
        self.api.no_symlink_path(original)
        locations = [original]
        for name in task.get('archive', {}).get('cleanup_moves', []):
            if not re.fullmatch(r'\.jal-clean-[0-9a-f]{32}', name):
                self.fail('정리 중 이동한 경로 기록이 올바르지 않습니다.')
            candidate = original.with_name(name)
            self.api.no_symlink_path(candidate)
            locations.append(candidate)
        present = [path for path in locations if path.exists()]
        if len(present) > 1:
            self.fail('원래 작업 경로와 이동 경로가 함께 존재합니다. 호스트에서 확인하세요.')
        return present[0] if present else original

    def cleanup_resources(self, task, scoped=None, data=None):
        work = self.scoped_cleanup_observation(scoped, task, data)[0] if scoped else self.cleanup_path(task)
        ref = 'refs/heads/' + task['branch']
        tip = self.git(self.base, 'rev-parse', '--verify', '--quiet', ref, check=False)
        if tip.returncode not in (0, 1):
            self.fail('로컬 작업 ref 상태를 확인할 수 없습니다.')
        checkouts = [row for row in self.checkout_rows()
                     if row.get('branch') == ref or Path(row['worktree']).resolve().is_relative_to(work)]
        return dict(path=str(work), exists=work.exists(), local_tip=tip.stdout.strip() or None,
                    checkouts=checkouts)

    def checkout_rows(self):
        raw = self.git(self.base, 'worktree', 'list', '--porcelain', '-z').stdout
        for block in raw.split('\0\0'):
            fields = dict(line.partition(' ')[::2] for line in block.split('\0') if line)
            if 'worktree' in fields:
                yield fields

    def confirm_local_release(self, task, scoped=None, data=None):
        current = self.cleanup_resources(task, scoped, data)
        if current['exists'] or current['checkouts'] or current['local_tip']:
            self.fail('호스트에서 해당 작업 worktree·브랜치를 정리한 뒤 소유권을 해제하세요.')

    def cleanup_git(self, root, *args):
        return self.git(root, *args).stdout

    def scoped_cleanup(self, task):
        if os.name != 'nt' and not task.get('archive', {}).get('cleanup_move'):
            return None
        cleanup = importlib.import_module('.cleanup_scope', load_ownership().__package__)
        profile = cleanup.approved_profile(self.base, self.common, task)
        if profile is not None:
            return cleanup.checked_scope(profile, self.base, self.common, task, self.cleanup_git)

    def scoped_cleanup_observation(self, scoped, task, data):
        cleanup = importlib.import_module('.cleanup_scope', load_ownership().__package__)
        return cleanup.observe(scoped, task, data['tasks'], self.cleanup_git, self.checkout_rows())

    def remove_worktree(self, task, work, state, checkpoint, *, scoped=None, data=None, intended=None,
                        check_windows_idle=False):
        def check_occupancy(path):
            if check_windows_idle:
                from goal_runtime.windows_cleanup import tree_is_idle
                if not tree_is_idle(path):
                    self.fail('작업 경로에 열린 파일이나 프로세스가 있어 정리 상태를 보존합니다.')

        if scoped:
            current, observed = self.scoped_cleanup_observation(scoped, task, data)
            if current != work or intended != observed or self.scoped_cleanup(task) != scoped:
                self.fail('archive_cleanup_intent_changed')
            def check_ready(path):
                if (Path.cwd().resolve().is_relative_to(path) or self.git(path, '--no-optional-locks', 'status',
                        '--porcelain', '--untracked-files=all').stdout.strip()):
                    self.fail('사용 중이거나 dirty인 작업 worktree입니다. 정리 위치와 작업 기록을 보존합니다.')

            check_ready(work)
            state['cleanup_move'] = intended
            checkpoint('cleanup_pending')
            moved = Path(intended['destination'])
            if work != moved:
                if self.scoped_cleanup_observation(scoped, task, data) != (work, intended):
                    self.fail('archive_cleanup_registration_changed')
                self.git(self.base, 'worktree', 'move', str(work), str(moved))
            if self.scoped_cleanup_observation(scoped, task, data) != (moved, intended):
                self.fail('archive_cleanup_registration_changed')
            check_ready(moved)
            check_occupancy(moved)
            self.require_outbox_preserved(moved, state)
            self.git(self.base, 'worktree', 'remove', str(moved))
            return
        if os.name == 'nt':
            # Windows는 사용 중인 현재 디렉터리나 그 상위 디렉터리의 이동을 원자적으로 거부한다.
            # 새 임시 이름으로 먼저 이동해 검사와 재귀 삭제 사이에 원래 경로로 진입하는 경합을 막는다.
            moved = work.with_name('.jal-clean-' + uuid.uuid4().hex)
            state['cleanup_moves'] = ([work.name] if work != Path(task['worktree']) else []) + [moved.name]
            checkpoint('cleanup_pending')
            self.git(self.base, 'worktree', 'move', str(work), str(moved))
            work = moved
        check_occupancy(work)
        self.require_outbox_preserved(work, state)
        self.git(self.base, 'worktree', 'remove', str(work))

    def default(self, allow_project_branch=False):
        origin = self.git(self.base, 'config', '--get-all', 'remote.origin.url', check=False)
        if origin.returncode == 0 and len(origin.stdout.splitlines()) != 1:
            self.fail('origin URL이 여러 개여서 아카이빙 대상을 확정할 수 없습니다.')
        if origin.returncode == 0:
            output = self.git(self.base, 'ls-remote', '--symref', 'origin', 'HEAD').stdout
            pattern = r'ref: refs/heads/([^\s]+)\s+HEAD' if allow_project_branch else r'ref: refs/heads/(main|master)\s+HEAD'
            match = re.search(pattern, output)
            if not match:
                self.fail('origin 기본 main/master 브랜치를 확인할 수 없습니다.')
            branch = match[1]
        else:
            branch = self.git(self.base, 'symbolic-ref', '--short', 'HEAD').stdout.strip()
        if ((not allow_project_branch and branch not in ('main', 'master')) or
                self.git(self.base, 'symbolic-ref', '--short', 'HEAD').stdout.strip() != branch):
            self.fail('기준 checkout은 확인된 프로젝트 기본 브랜치에 있어야 합니다.')
        return branch, origin.stdout.strip() if origin.returncode == 0 else None

    def verification_key(self, root, argv, head):
        tree = self.git(root, 'rev-parse', head + '^{tree}').stdout.strip()
        command = Path(argv[0])
        binary = str(root / command) if command.parent != Path('.') or os.sep in argv[0] or '/' in argv[0] else shutil.which(argv[0])
        if binary and not Path(binary).is_file():
            binary = None
        executable = Path(binary).resolve() if binary else None
        # 트리에 속하지 않는 별도 검사 스크립트는 외부 입력을 고정할 수 없다.
        external = any((Path(value).is_absolute() and not Path(value).is_relative_to(root)) or '..' in Path(value).parts
                       for value in argv[1:])
        environment = dict(interpreter=sys.executable, version=sys.version, platform=sys.platform,
                           executable=str(executable) if executable else None,
                           configuration_sha256=hashlib.sha256(json.dumps(
                               [os.environ.get(name) for name in ('VIRTUAL_ENV', 'CONDA_PREFIX', 'PYTHONPATH',
                                                                  'PYTHONHOME', 'PATH')]).encode()).hexdigest())
        if executable:
            info = executable.stat()
            environment.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
        return dict(tree=tree, argv=argv, environment=environment, reusable=bool(executable and not external))

    def artifact(self, work, relative):
        path = PurePosixPath(relative)
        if (not relative or path.is_absolute() or PureWindowsPath(relative).drive or '\\' in relative
                or path.as_posix() != relative or any(part in ('..', '.git') for part in path.parts)):
            self.fail('인수 산출물은 작업 checkout 안의 상대 경로여야 합니다.')
        target = work / path
        self.api.no_symlink_path(target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        return dict(path=relative, sha256=digest)

    @cached_property
    def validation(self):
        return importlib.import_module('.validation', load_ownership().__package__)

    def acceptance_error(self, task, work, source, argv):
        state = task.get('archive', {})
        proof = state.get('accept_verification', {})
        if (proof.get('exit_code') != 0 or not proof.get('environment')
                or state.get('accepted_by') != self.stage_actor(task, 'accept', self.archive_policy())):
            return dict(reason='verification_missing')
        if state.get('source') != source:
            return dict(reason='source_changed', expected=state.get('source'), observed=source)
        current = dict(argv=argv, tree=self.git(work, 'rev-parse', source + '^{tree}').stdout.strip())
        expected = {key: proof.get(key) for key in current}
        if expected != current:
            return dict(reason='verification_changed', expected=expected, observed=current)
        try:
            uat = self.validation.archive_uat(self.base, work, task, source)
        except self.validation.GoalError as exc:
            return dict(reason='uat_incomplete', observed=str(exc))
        if not state.get('uat') or (uat and uat != state['uat']):
            return dict(reason='uat_incomplete', expected=state.get('uat'), observed=uat)
        for accepted in state.get('artifacts', []):
            observed = self.artifact(work, accepted['path'])
            if observed != accepted:
                return dict(reason='artifact_changed', expected=accepted, observed=observed)

    def verify(self, root, argv, head):
        result = subprocess.run(argv, cwd=root, check=False, timeout=900)
        if result.returncode or not self.clean(root) or self.git(root, 'rev-parse', 'HEAD').stdout.strip() != head:
            self.fail('검증 실패 또는 검증 중 코드·dirty 상태 변경: 자원을 보존합니다.')

    def material(self, root, candidates=()):
        paths = set()
        for prefix in ('.jal-harness/submissions', '.jal-harness/submission-archive'):
            self.api.no_symlink_path(root / prefix)
            paths.update((root / prefix).rglob('*'))
        paths.update(root / relative for relative in ('.ai_planning/knowledge/outbox/.gitkeep',
                     '.jal-harness/submission-policy.json', '.jal-harness/submission-discovery.json'))
        for candidate in candidates:
            paths.add(root / candidate['candidate_path'])
            paths.update(root / entry['path'] for entry in candidate['evidence_files'])
        result = {}
        for path in sorted(paths):
            self.api.no_symlink_path(path)
            if path.is_file():
                result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    def tracked_blob(self, root, relative):
        """Git 기준 미변경인 stage 0 일반 추적 파일이면 index blob id를, 아니면 None을 돌려준다."""
        spec = ':(literal)' + relative
        rows = [row for row in self.git(root, 'ls-files', '-s', '-z', '--', spec).stdout.split('\0') if row]
        if len(rows) != 1:
            return None
        info, _, path = rows[0].partition('\t')
        fields = info.split()
        if path != relative or len(fields) != 3 or fields[0] not in ('100644', '100755') or fields[2] != '0':
            return None
        # 상태 조회가 index를 갱신해 쓰지 않도록 선택적 잠금을 끈다.
        if self.git(root, '--no-optional-locks', 'status', '--porcelain', '--untracked-files=no', '--', spec).stdout.strip():
            return None
        return fields[1]

    def same_material(self, work, relative, target, raw):
        """원 바이트가 같거나, 양쪽이 미변경 추적 파일이고 index blob이 같으면 같은 자료다.

        미추적 자료는 원 바이트 계약을 유지하며 줄바꿈 변환 차이만 Git 기준으로 동등하게 본다.
        """
        if not target.is_file():
            return False
        if target.read_bytes() == raw:
            return True
        blob = self.tracked_blob(work, relative)
        return blob is not None and blob == self.tracked_blob(self.base, relative)

    def material_target(self, relative):
        """기준 checkout 보존 경로와 부모 경로의 파일 충돌을 검사한다."""
        self.scope(relative)
        target = self.base / relative
        for parent in target.parents:
            if parent == self.base:
                break
            if parent.exists() and not parent.is_dir():
                self.fail(f'기준 checkout의 기존 파일이 보존 경로와 충돌합니다: {relative}')
        return target

    def check_existing(self, work, relative, target, raw):
        """기존 기준 자료가 같은 자료가 아니면 preserve와 사전 검사에서 같은 문구로 거부한다."""
        if target.exists() and not self.same_material(work, relative, target, raw):
            self.fail(f'기준 checkout의 기존 자료와 충돌합니다: {relative}')

    def precheck_material(self, work, source, base_head, material):
        """병합이 바꾸지 않는 보존 경로의 확실한 충돌을 미리보기 전에 거부한다."""
        found = self.git(self.base, 'merge-base', base_head, source, check=False)
        merge_base = found.stdout.strip() if found.returncode == 0 else ''
        if not merge_base:
            return
        def entry(rev, relative):
            result = self.git(self.base, 'rev-parse', '--verify', '--quiet', f'{rev}:{relative}', check=False)
            return result.returncode == 0, result.stdout.strip()
        for relative in material:
            # 병합이 바꾸는 경로는 병합 뒤 기준 내용이 달라지므로 preserve 단계에서만 판정한다.
            if entry(source, relative) != entry(merge_base, relative):
                continue
            path = work / relative
            self.api.no_symlink_path(path)
            if not path.is_file():
                continue
            target = self.material_target(relative)
            self.check_existing(work, relative, target, path.read_bytes())

    def preserve(self, work, material):
        """후보·참조 근거·제출 기록의 전체 충돌을 검사한 뒤 원래 경로에 보존한다."""
        copies = []
        for relative, expected in material.items():
            path = work / relative
            self.api.no_symlink_path(path)
            if not path.is_file():
                self.fail(f'보존할 원본 자료가 사라졌습니다: {relative}')
            target = self.material_target(relative)
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                self.fail(f'보존할 원본 자료의 바이트가 변경되었습니다: {relative}')
            self.check_existing(work, relative, target, raw)
            copies.append((relative, target, raw))
        for relative, target, raw in copies:
            self.api.no_symlink_path(target)
            if target.exists():
                # 같은 자료로 판정된 기준 파일은 덮어쓰지 않아 줄바꿈 바이트를 보존한다.
                if not self.same_material(work, relative, target, raw):
                    self.fail(f'자료 보존 중 기준 checkout의 바이트가 변경되었습니다: {target.relative_to(self.base)}')
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # 완성한 임시 파일을 새 이름으로만 연결하여 경합 때 기존 바이트를 덮어쓰지 않는다.
            with tempfile.NamedTemporaryFile(prefix='.jal-harness-', dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(raw)
            try:
                self.api.no_symlink_path(target)
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    self.api.no_symlink_path(target)
                    if not self.same_material(work, relative, target, raw):
                        self.fail(f'자료 보존 중 기존 자료와 경합했습니다: {target.relative_to(self.base)}')
            finally:
                temporary.unlink(missing_ok=True)

    @cached_property
    def submission(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('jal_archive_submission', Path(__file__).with_name('knowledge_submission.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def candidate_context(self, work, origin):
        """기준 checkout의 프로젝트 식별자로 로컬 후보를 읽는다."""
        holder = self.submission.Submission.__new__(self.submission.Submission)
        holder.api, holder.project = self.api, work
        _, holder.project_manifest = self.api.project_state(self.base)
        manifest = holder.project_manifest
        holder.targets = dict(schema_version=1, project_id=manifest['id'], central_id=manifest['central_id'],
                              central_remote=(manifest.get('central_remote') or '').rstrip('/') or None,
                              project_remote=origin.rstrip('/') if origin else None)
        return holder

    def discover(self, reader, directories, explicit, _policy):
        """후보 이름공간만 탐색하고 이관으로 식별한 혼재 근거는 제외한다."""
        paths = {path.relative_to(reader.project).as_posix()
                 for path in reader.candidate_paths(dict(candidate_paths=directories))}
        for relative in explicit:
            path = reader.project / reader.relative(relative)
            if path.is_file():
                paths.add(relative)
        excluded = reader.discovery(None, selected_paths=paths)
        explicit_paths = set(explicit)
        if overlap := sorted(explicit_paths & excluded.keys()):
            self.fail('이관된 공유 근거를 후보로 선택할 수 없습니다: ' + ', '.join(overlap))
        paths -= excluded.keys()
        recognized, _ = reader.discovery_objects(reader.project / relative for relative in sorted(paths))
        selected_first = recognized.keys() | (paths & explicit_paths)
        result = {}
        evidence = set()
        for relative in sorted(paths, key=lambda path: (path not in selected_first, path)):
            if relative not in selected_first and relative in evidence:
                continue
            if relative.casefold().startswith(('.jal-harness/submission-archive/', '.jal-harness/submissions/')):
                self.fail(f'제출 기록·보관 경로는 후보로 선택할 수 없습니다: {relative}')
            candidate = reader.candidate(relative)
            result[relative] = {key: candidate[key] for key in ('candidate_path', 'candidate_sha256', 'evidence_files')}
            evidence.update(entry['path'] for entry in candidate['evidence_files'])
        return result

    def candidate_warnings(self, reader, checkout, directory, selected, policy):
        """범위 밖 자료는 경로와 바이트만 확인해 인수 미리보기에 표시한다."""
        scopes = {Path(self.submission.OUTBOX), *(Path(path) for path in (policy or {}).get('candidate_paths', []))}
        task_root = Path(directory)
        candidates = {Path(item['candidate_path']) for item in selected}
        evidence = {Path(entry['path']) for item in selected for entry in item['evidence_files']}

        def safe_info(path):
            try:
                reader.relative(path.relative_to(reader.project).as_posix())
                info = path.lstat()
            except (self.api.WorkflowError, OSError):
                return None
            if not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return info

        warnings = []
        for scope in sorted(scopes):
            root = reader.project / scope
            if any(parent in scopes for parent in scope.parents) or not safe_info(root):
                continue
            for folder, dirs, names in os.walk(root):
                folder = Path(folder)
                dirs[:] = [name for name in dirs if safe_info(folder / name)]
                for name in names:
                    path = folder / name
                    relative = path.relative_to(reader.project)
                    is_evidence = relative in evidence or reader.evidence_path(relative.as_posix())
                    if relative in candidates or (not is_evidence and
                            (path.suffix.lower() != '.json' or relative.is_relative_to(task_root))):
                        continue
                    info = safe_info(path)
                    if not info or not stat.S_ISREG(info.st_mode):
                        continue
                    reason = '근거 경로이므로 자동 후보에서 제외' if is_evidence else '이번 작업 후보인지 확인 필요'
                    digest = None
                    try:
                        hasher = hashlib.sha256()
                        with path.open('rb') as stream:
                            for block in iter(lambda: stream.read(65536), b''):
                                hasher.update(block)
                        digest = hasher.hexdigest()
                    except OSError:
                        reason += ' (바이트 SHA 확인 불가)'
                    warnings.append(dict(checkout=checkout, path=relative.as_posix(), sha256=digest, reason=reason))
        return sorted(warnings, key=lambda item: item['path'])

    def explicit_candidates(self, reader, data, task, paths):
        """명시 후보의 경로와 다른 작업의 이름공간·편집 소유권을 대조한다."""
        if not paths:
            return
        reserved = {'submissions', 'submission-archive'}
        claims = load_ownership().active_claims(self.common)
        tasks = {row['task_id']: row for row in data['tasks']}
        ancestors = set()
        parent = task.get('parent_task')
        while parent in tasks and parent not in ancestors:
            ancestors.add(parent)
            parent = tasks[parent].get('parent_task')
        for relative in paths:
            path = Path(reader.relative(relative))
            if reader.evidence_path(relative) or (
                    path.parts[0].casefold() == '.jal-harness' and len(path.parts) > 1
                    and path.parts[1].casefold() in reserved):
                self.fail(f'근거·제출 기록·보관 경로는 후보로 선택할 수 없습니다: {relative}')
            for other in tasks.values():
                if other['task_id'] == task['task_id']:
                    continue
                owners = [Path(self.submission.OUTBOX) / other['task_id']]
                delegated = other['task_id'] in ancestors and any(path.is_relative_to(scope) for scope in task['scopes'])
                if not delegated and not other.get('editing_released'):
                    owners.extend(Path(scope) for scope in other['scopes'])
                if any(path.is_relative_to(owner) for owner in owners):
                    self.fail(f"다른 작업이 소유한 후보 경로입니다: {relative} ({other['task_id']})")
            for claim in claims:
                if any(path.is_relative_to(scope) for scope in claim['scope']):
                    self.fail(f"다른 목표 작업이 소유한 후보 경로입니다: {relative} ({claim['task_id']})")

    def work_candidates(self, reader, directories, explicit, policy):
        candidates = self.discover(reader, directories, explicit, policy)
        material = list(candidates.values())
        # 이미 작업 사본에서 이동한 후보도 그 근거를 보존한다.
        for _, record in reader.records():
            if not record.get('archive_path'):
                continue
            digest, relative = record['candidate_sha256'], record['candidate_path']
            archive = reader.archive_relative(digest, policy)
            if record['archive_path'] != archive:
                self.fail('기존 제출 기록의 archive 경로가 후보와 다릅니다.')
            if not (reader.project / archive).exists() and candidates.get(relative, {}).get('candidate_sha256') == digest:
                continue
            candidate = reader.candidate(relative, archive=archive)
            if candidate['candidate_sha256'] != digest or record.get('project_id') != reader.targets['project_id']:
                self.fail('기존 archive 후보의 프로젝트·원본 바이트가 제출 기록과 다릅니다.')
            material.append(candidate)
        return candidates, material

    def resumed_material(self, reader, material, selected):
        """같은 제출의 갱신 기록과 검증된 archive를 예전 사본으로 되돌리지 않는다."""
        copies = dict(material)
        if not reader.targets['project_remote']:
            return copies
        work = reader.project
        for item in selected:
            relative, digest = item['candidate_path'], item['candidate_sha256']
            target = self.base / relative
            self.api.no_symlink_path(target)
            record_relative = '.jal-harness/submissions/' + digest + '.json'
            record_path = self.base / record_relative
            self.api.no_symlink_path(record_path)
            if not record_path.is_file():
                continue
            record = self.api.read_json(record_path)
            if record.get('status') not in ('pending', 'submitted'):
                continue
            # 재시도에서 변경될 수 있는 것은 같은 승인 대상·후보의 제출 기록뿐이다.
            if record.get('candidate_sha256') != digest:
                self.fail('갱신된 제출 기록의 승인 대상·후보를 확인할 수 없습니다.')
            reader.check_record(record)
            if record_relative in material:
                old_path = work / record_relative
                self.api.no_symlink_path(old_path)
                old_record = self.api.read_json(old_path)
                reader.check_record(old_record)
                if old_record.get('candidate_sha256') != digest:
                    self.fail('원본 제출 기록의 후보가 갱신 기록과 다릅니다.')
                copies.pop(record_relative, None)
            if record.get('status') != 'submitted' or target.exists():
                continue
            archive = reader.archive_relative(digest, None)
            archived = self.base / archive
            self.api.no_symlink_path(archived)
            if (record.get('candidate_sha256') != digest or record.get('archive_path') != archive
                    or not archived.is_file() or hashlib.sha256(archived.read_bytes()).hexdigest() != digest):
                self.fail('정리 재개 시 제출 완료 후보의 archive 원본 바이트를 확인할 수 없습니다.')
            copies.pop(relative, None)
        return copies

    def remote_tip(self, ref):
        rows = self.git(self.base, 'ls-remote', 'origin', ref).stdout.splitlines()
        matched = [line.split()[0] for line in rows if line.split()[1] == ref]
        if len(matched) > 1:
            self.fail('원격 작업 ref 조회가 모호합니다.')
        return matched[0] if matched else None

    def ancestor(self, older, newer):
        return self.git(self.base, 'merge-base', '--is-ancestor', older, newer, check=False).returncode == 0

    def published_tip(self, default):
        remote = self.remote_tip('refs/heads/' + default)
        if not remote:
            self.fail('제품 기본 원격 ref가 사라졌습니다.')
        if self.git(self.base, 'cat-file', '-e', remote + '^{commit}', check=False).returncode:
            self.git(self.base, 'fetch', 'origin', remote)
        return remote

    def verify_published(self, integrated, default):
        remote = self.published_tip(default)
        if not self.ancestor(integrated, remote):
            self.fail('최초 제품 push 커밋이 현재 원격 기본 이력에 없습니다.')

    def publish(self, integrated, default, *, approved=None):
        remote = self.published_tip(default)
        if not self.ancestor(integrated, remote):
            if not self.ancestor(remote, integrated):
                self.fail('원격 기본 이력이 최초 검증한 통합 커밋과 갈라져 자원을 보존합니다.')
            ref = f'refs/heads/{default}'
            if approved and remote != approved['remote_base_sha']:
                self.fail('게시 직전 원격 기본 SHA가 바뀌었습니다.')
            if approved and not self.approval.allows_direct(self, approved):
                self.fail('현재 원격 정책에서 직접 게시할 수 없습니다.')
            # Git push가 광고된 원격 SHA를 대조한다. 승인 SHA의 조상 검사도 이미 통과했다.
            lease = [f'--force-with-lease={ref}:{remote}'] if approved else []
            self.git(self.base, 'push', *lease, 'origin', f'{integrated}:{ref}')
        self.verify_published(integrated, default)

    def cleanup_remote(self, task, state, default):
        remote = state.get('remote_task')
        if not remote or not remote.get('expected') or remote.get('removed'):
            return
        ref, expected = remote['ref'], remote['expected']
        if ref != 'refs/heads/' + task['branch'] or task['branch'] in ('main', 'master') or task['branch'].startswith('jal-harness/'):
            self.fail('보호 ref 또는 배정 밖 원격 ref는 정리할 수 없습니다.')
        actual = self.remote_tip(ref)
        if actual is None:
            remote['removed'] = True
            return
        if actual != expected:
            self.fail('원격 작업 tip이 승인 SHA에서 변경되어 보존합니다.')
        if self.git(self.base, 'cat-file', '-e', expected + '^{commit}', check=False).returncode:
            self.git(self.base, 'fetch', 'origin', expected)
        if not self.ancestor(expected, state['source']) or not self.ancestor(expected, 'HEAD'):
            self.fail('원격 작업 tip의 소유·통합 이력을 확인할 수 없어 보존합니다.')
        self.verify_published(state['integrated'], default)
        self.git(self.base, 'push', '--force-with-lease=' + ref + ':' + expected, 'origin', ':' + ref)
        if self.remote_tip(ref) is not None:
            self.fail('원격 작업 ref 삭제 후 부재를 확인할 수 없습니다.')
        remote['removed'] = True

    def knowledge_scope(self, reader, state, work_items, explicit, policy, task_id, other_tasks):
        """최초 발견한 작업 후보와 승인 경계를 재개 가능한 형태로 고정한다."""
        module = self.submission
        directory = module.OUTBOX + '/' + task_id
        other_dirs = [Path(module.OUTBOX) / name for name in other_tasks]
        def other_owner(path):
            return any(folder in Path(path).parents for folder in other_dirs)
        if any(other_owner(path) for path in explicit):
            self.fail('다른 활성 작업의 outbox 후보가 명시 목록에 있습니다.')
        base_items = self.discover(reader, [directory], explicit, policy)
        selected = dict(base_items)
        for relative, item in work_items.items():
            if other_owner(relative):
                continue
            original = self.material_target(relative)
            if relative in selected and selected[relative] != item:
                self.fail(f'두 checkout의 작업 후보·근거가 다릅니다: {relative}')
            if relative not in explicit and relative not in base_items and original.is_file():
                if hashlib.sha256(original.read_bytes()).hexdigest() == item['candidate_sha256']:
                    continue
            selected[relative] = item
        # 0.6.0에서 고정한 후보는 이미 기준 checkout에 복사되었을 수 있다.
        for saved in state.get('candidates', []):
            path = saved['candidate_path']
            if path in selected and selected[path] != saved:
                self.fail(f'기존 중단 기록의 후보·근거가 변경되었습니다: {path}')
            selected[path] = saved
        if set(explicit) - selected.keys():
            self.fail('명시한 작업 후보를 양쪽 checkout에서 찾을 수 없습니다.')
        evidence = {entry['path'] for item in selected.values() for entry in item['evidence_files']}
        if selected.keys() & evidence:
            self.fail('후보와 공유 근거의 경로가 겹칩니다. 자료를 보존합니다.')
        by_digest = {}
        for item in selected.values():
            if by_digest.setdefault(item['candidate_sha256'], item['evidence_files']) != item['evidence_files']:
                self.fail('같은 후보의 참조 근거 바이트가 다릅니다.')
        matches = policy and all(policy.get(k) == v for k, v in reader.targets.items())
        approved, outside = [], {}
        for path, item in selected.items():
            missing = self.missing_directories(item, policy if matches else None)
            if matches and not any(missing.values()):
                approved.append(path)
            else:
                outside[path] = missing
        return dict(targets=reader.targets, original_policy=policy, explicit=explicit,
                    base_paths=sorted(base_items), policy_approved=sorted(approved), outside_policy=outside,
                    candidates=[selected[key] for key in sorted(selected)], submitted={}, decision=None,
                    status='submission_pending' if selected else 'no_candidates')

    def missing_directories(self, item, policy):
        paths = dict(candidate_paths=[item['candidate_path']], evidence_paths=[e['path'] for e in item['evidence_files']])
        return {key: sorted({str(PurePosixPath(path).parent) for path in files if not any(
            PurePosixPath(scope) in PurePosixPath(path).parents for scope in (policy or {}).get(key, []))})
                for key, files in paths.items()}

    def knowledge_plan(self, knowledge, choice, stage, origin):
        pending = [item for item in knowledge['candidates'] if item['candidate_path'] not in
                   knowledge['policy_approved'] and item['candidate_path'] not in knowledge['submitted']]
        if choice and (stage != 'submission_pending' or not origin or not pending):
            self.fail('제품 게시를 확인한 뒤 공유 결정 대기 중인 작업에서 선택하세요.')
        existing = knowledge.get('decision')
        if choice and existing and existing['choice'] in ('once', 'persist') and choice != existing['choice']:
            self.fail('이미 기록한 승인의 제출을 재개하세요.')
        decision = existing
        if choice and not (existing and existing['choice'] == choice):
            decision = dict(choice=choice, targets=knowledge['targets'], candidates=pending)
            if choice == 'persist':
                old = knowledge['original_policy'] or {}
                if old and any(old.get(k) != v for k, v in knowledge['targets'].items()):
                    self.fail('이전 정책의 제출 대상이 다릅니다. 지속 정책의 대상을 별도 검토하세요.')
                proposed = dict(old or knowledge['targets'])
                for key in ('candidate_paths', 'evidence_paths'):
                    additions = {folder for item in pending for folder in self.missing_directories(item, old)[key]}
                    if '.' in additions:
                        self.fail('저장소 전체를 지속 승인할 수 없습니다. 이번만 공유를 선택하세요.')
                    proposed[key] = sorted(set(old.get(key, [])) | additions)
                decision['policy'] = proposed
        return decision

    def check_pinned(self, reader, knowledge, work_items):
        """기준 checkout 전용 자료와 완료 기록도 원래 승인 바이트와 대조한다."""
        for item in knowledge['candidates']:
            relative, digest = item['candidate_path'], item['candidate_sha256']
            completed = knowledge['submitted'].get(relative)
            if completed:
                receipt_path = self.material_target(self.submission.RECORDS + '/' + digest + '.json')
                receipt = self.api.read_json(receipt_path)
                reader.check_record(receipt)
                archive = reader.archive_relative(digest, None)
                if (receipt.get('status') != 'submitted'
                        or any(receipt.get(key) != value for key, value in completed.items())
                        or completed.get('archive_path') != archive or reader.file_hash(archive) != digest):
                    self.fail(f'이미 제출한 후보의 성공 기록·PR·보관 파일이 변경되었습니다: {relative}')
            if relative in work_items and work_items[relative] != item:
                self.fail(f'작업 후보·근거 바이트가 변경되었습니다: {relative}')
            files = {relative: digest, **{e['path']: e['sha256'] for e in item['evidence_files']}}
            for path, expected in files.items():
                actual = reader.file_hash(path)
                if actual is None and path == relative:
                    actual = reader.file_hash(reader.archive_relative(digest, None))
                if actual is None and relative in work_items and relative not in knowledge['base_paths']:
                    continue
                if actual != expected:
                    self.fail(f'고정한 후보·근거 바이트가 변경되었습니다: {path}')

    def submit_knowledge(self, state, checkpoint):
        module = self.submission
        knowledge = state['knowledge']
        decision = knowledge['decision'] or {}
        submission = None
        policy_path = self.base / module.POLICY
        if decision.get('choice') == 'persist':
            proposed = decision['policy']
            after = module.sha(self.api.encoded(proposed))
            self.api.no_symlink_path(policy_path)
            current = module.sha(policy_path.read_bytes()) if policy_path.is_file() else None
            if current != after:
                if current != state['policy_sha256']:
                    self.fail('지속 정책이 변경되었습니다. 원본을 보존합니다.')
                self.api.atomic_write(policy_path, self.api.encoded(proposed))
            state['policy_sha256'] = after
            checkpoint('submission_pending')
        for item in knowledge['candidates']:
            relative, digest = item['candidate_path'], item['candidate_sha256']
            if relative in knowledge['submitted']:
                continue
            covered = relative in knowledge['policy_approved']
            if not covered and not (decision.get('choice') in ('once', 'persist') and item in decision['candidates']):
                continue
            if submission is None:
                submission = module.Submission(SimpleNamespace(project=str(self.base)), self.api)
                if submission.targets != knowledge['targets']:
                    self.fail('승인한 중앙·프로젝트 대상이 바뀌었습니다.')
            if submission.file_hash(module.POLICY) != state['policy_sha256']:
                self.fail('승인 이후 지속 정책이 변경되었습니다.')
            policy = submission.load_policy() if covered or decision.get('choice') == 'persist' else None
            path = self.material_target(relative)
            archive = None
            if not path.exists():
                record = self.api.read_json(self.base / module.RECORDS / (digest + '.json'))
                submission.check_record(record)
                archive = submission.archive_relative(digest, policy)
                if record.get('archive_path') != archive or record.get('candidate_sha256') != digest:
                    self.fail('후보 보관 경로와 제출 기록이 다릅니다.')
            candidate = submission.candidate(relative, policy, archive=archive)
            if any(candidate[k] != v for k, v in item.items()):
                self.fail(f'게시 직전 후보·근거 바이트가 바뀌었습니다: {relative}')
            # 같은 바이트의 다른 이름은 이미 검증한 출처를 유지하고 승인된 로컬 별칭만 이동한다.
            alias = next((other for other in knowledge['candidates']
                          if other['candidate_path'] in knowledge['submitted'] and other['candidate_sha256'] == digest), None)
            if alias:
                completed = knowledge['submitted'][alias['candidate_path']]
                if alias['evidence_files'] != item['evidence_files']:
                    self.fail('같은 후보의 참조 근거 바이트가 다릅니다.')
                if policy is None and completed['source_path'] not in (
                        knowledge['policy_approved'] + [entry['candidate_path'] for entry in decision['candidates']]):
                    self.fail('이 작업에서 승인한 후보 목록에 기존 PR의 출처 경로가 없습니다.')
                submission.archive_candidate(candidate, completed, policy)
            else:
                approved_files = None
                if policy is None:
                    aliases = [other['candidate_path'] for other in decision['candidates']
                               if other['candidate_sha256'] == digest and other['evidence_files'] == item['evidence_files']]
                    approved_files = dict(candidate_paths=aliases, candidate_sha256=digest, evidence_files=item['evidence_files'])
                record = submission.submit_candidate(candidate, policy, approved_files=approved_files)
                completed = {k: record[k] for k in ('candidate_path', 'pr_url', 'head_sha', 'source_commit', 'source_path', 'archive_path')}
                if approved_files is not None:
                    completed['approved_files'] = approved_files
            knowledge['submitted'][relative] = completed
            checkpoint('submission_pending')
        if len(knowledge['submitted']) != len(knowledge['candidates']):
            knowledge['status'] = 'deferred' if decision.get('choice') == 'defer' else 'approval_pending'
            checkpoint('submission_pending')
            print(f"[대기] 제품 {state['integrated']} 게시 확인, 지식 {knowledge['status']}. "
                  "submission_pending 상태에 작업·원본·참조 근거를 보존했습니다.")
            return False
        knowledge['status'] = 'submitted'
        return True

    def verify_preserved(self, state):
        for relative, expected in state.get('preserved_material', {}).items():
            path = self.material_target(relative)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                self.fail(f'정리 직전 보존 자료 변경을 발견해 작업 자원을 보존합니다: {relative}')

    def outbox_cleanup_pending(self, work, material):
        """Git 정리에서 지워질 ignored outbox 파일의 보존 상태만 확인한다."""
        approved = {Path(path): digest for path, digest in material.items()}
        listing = self.git(work, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z',
                           '--', ':(literal)' + self.submission.OUTBOX + '/').stdout
        pending = []
        for relative in sorted(set(listing.split('\0')) - {''}):
            path, base_path = work / relative, self.base / relative
            try:
                self.api.no_symlink_path(path)
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() == approved.get(Path(relative)):
                    continue
                self.api.no_symlink_path(base_path)
                if base_path.is_file() and base_path.read_bytes() == raw:
                    continue
                reason = '기준 checkout에 같은 바이트의 보존본이 없는 미선택 자료'
            except (self.api.WorkflowError, OSError):
                reason = '원본 또는 보존본의 안전한 경로와 바이트를 확인할 수 없는 자료'
            pending.append(dict(path=str(path), reason=reason))
        return pending

    def require_outbox_preserved(self, work, state):
        if pending := self.outbox_cleanup_pending(work, state.get('material') or {}):
            state['host_cleanup_ready'] = False
            reasons = ', '.join(f"{item['path']} ({item['reason']})" for item in pending)
            self.fail(f'cleanup_pending 상태에서 작업공간을 보존합니다. {reasons}')

    def preserved_files(self, reader, material, selected):
        paths = set(material)
        for item in selected:
            paths.add(item['candidate_path'])
            paths.update(entry['path'] for entry in item['evidence_files'])
            digest = item['candidate_sha256']
            paths.add(reader.archive_relative(digest, None))
            paths.add(self.submission.RECORDS + '/' + digest + '.json')
        return {path: value for path in sorted(paths) if (value := reader.file_hash(path)) is not None}

    def archive_preview(self, operation, details):
        plan = dict(operation=operation, details=details)
        # 표시 전용 경고는 이전 빈 목록의 승인 해시 형식을 유지한다.
        identity = dict(plan, details=dict(details, candidate_warnings=[])) if 'candidate_warnings' in details else plan
        digest = self.api.digest(identity)
        if getattr(self.args, 'plan_hash_only', False):
            print(digest)
        else:
            verbose = not getattr(self.args, 'summary', False)
            if verbose and details['action'] == 'accept':
                print(json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2))
            print(f"PLAN_SHA256={digest}")
            print(f"stage={details['action']} HEAD={details['base_head']} "
                  f"push={details['default'] if details['origin'] else '-'} "
                  f"cleanup={len(details['cleanup_targets'])}")
            if verbose and details['action'] != 'accept':
                print(json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2))
        return digest

    def archive_all(self):
        data = self.read()
        task = self.task(data)
        if self.args.actor != task['coordinator']:
            self.fail('전체 단계를 실행할 작업 코디네이터가 필요합니다.')
        if self.approval.required(task):
            self.fail('신규 작업은 final-approval 사용자 확인 후 배정된 단계별 archive로 실행하세요.')
        if task.get('product_delivery'):
            self.fail('제품 PR은 승인된 PR 묶음 통합 또는 단계별 절차를 사용하세요.')
        if any(row.get('parent_task') == task['task_id'] for row in data['tasks']):
            self.fail('자식 작업이 남아 있습니다.')
        state = task.get('archive', {})
        phase = state.get('state')
        first = {'accepted': 'integrate', 'push_pending': 'verify', 'submission_pending': 'publish',
                 'cleanup_pending': 'publish'}.get(phase, 'accept')
        if phase == 'push_pending' and state.get('verified_head') == state.get('integrated') and not self.args.reverify:
            first = 'publish'
        stages = ARCHIVE_ROLES[ARCHIVE_ROLES.index(first):]
        policy = self.archive_policy()
        if (first != 'accept' and self.independent('accept', policy)
                and state.get('accepted_by', task.get('workers', {}).get('accept')) in (None, self.args.actor)):
            self.fail('현재 정책에 맞는 독립 인수 기록이 필요합니다.')
        if any(self.stage_actor(task, stage, policy) != self.args.actor for stage in stages):
            self.fail('단계별 절차에서 배정된 독립 인수를 먼저 완료하거나 배정·세션 정책을 확인하세요.')
        if (state.get('uat') or self.args.uat) not in ('passed', 'not-required'):
            self.fail('단계별 절차에서 필수 UAT를 확인하거나 --uat로 확인 결과를 기록하세요.')
        if self.args.knowledge_decision:
            self.fail('공유 결정은 단계별 publish 미리보기에서 확인하세요.')
        self.args.stage = first
        try:
            details = self.archive(inspect_stage=True)
            if (phase not in ('submission_pending', 'cleanup_pending') and
                    not self.ancestor(details['base_head'], details['source'])):
                self.fail('fast-forward가 불가능합니다. 단계별 통합 절차를 사용하세요.')
            if details['knowledge']['outside_policy']:
                self.fail('승인 범위 밖 후보가 있습니다. 단계별 절차를 사용하세요.')
            remote_head = details['remote_default_tip']
            if remote_head and remote_head not in (details['base_head'], details['source']):
                self.fail('원격 기본 HEAD가 다릅니다. 단계별 절차를 사용하세요.')
            approved = dict(details, action='all', stages=stages, uat=state.get('uat') or self.args.uat)
            if not self.api.require_apply(self.args, self.archive_preview('archive-all', approved)):
                return
            for stage in stages:
                self.args.stage = stage
                result = self.archive(approved_fast=approved)
                if result:
                    return result
        finally:
            self.args.stage = 'all'

    def final_approval(self):
        data = self.read()
        task = self.task(data)
        if self.args.actor != task['coordinator']:
            self.fail('최종 확인은 등록된 코디네이터 세션에서 요청하세요.')
        if not self.approval.required(task):
            return self.approval.pending(self, 'legacy_task', task=task['task_id'])
        if task.get('portfolio'):
            return self.approval.pending(self, 'portfolio_final_approval_required', **task['portfolio'])
        children = [dict(task=row['task_id'], coordinator=row['coordinator'], scopes=row['scopes'],
                         phase=row.get('archive', {}).get('state'), head=row.get('archive', {}).get('source'))
                    for row in data['tasks'] if row.get('parent_task') == task['task_id']]
        if children:
            return self.approval.pending(self, 'subordinate_work_pending', task=task['task_id'], assignments=children)
        archive = task.get('archive', {})
        phase = archive.get('state')
        if phase not in ('accepted', 'submission_pending'):
            if task.get('final_approval') and phase in ('push_pending', 'cleanup_pending'):
                print(json.dumps(task['final_approval'], ensure_ascii=False, indent=2))
                return
            return self.stage_pending(task, 'accept')
        if phase == 'accepted':
            if not self.stage_actor(task, 'accept', self.archive_policy()):
                return self.stage_pending(task, 'accept')
            work = Path(task['worktree'])
            source = self.stage_head(work, task['branch'])
            if not source:
                return self.stage_pending(task, 'accept', 'worktree_changed')
            error = self.acceptance_error(task, work, source, archive.get('verify_command'))
            if error:
                return self.stage_pending(task, 'accept', 'acceptance_evidence_required', **error)
        role = 'integrate' if phase == 'accepted' else 'publish'
        if not self.stage_actor(task, role, self.archive_policy()):
            return self.stage_pending(task, role)
        self.args.stage = role
        self.args.verify_command = json.dumps(archive['verify_command'])
        details = self.archive(inspect_stage=True, inspect_final=True)
        return self.approval.issue(self, data, task, details, role)

    def archive(self, *, member=None, registry=None, apply_member=False, inspect_stage=False, approved_fast=None,
                inspect_final=False,
                retain=None, choice=None, host_ready=True, hold_reason=None, approved_resources=None):
        data = registry if member else self.read()
        task = member or self.task(data)
        if not member:
            retain = self.args.retain_resources
            choice = None if inspect_final else self.args.knowledge_decision
            if task.get('archive', {}).get('batch'):
                self.fail('진행 중인 묶음은 archive-batch로 재개하세요.')
        if task['branch'] in ('main', 'master') or task['branch'].startswith('jal-harness/'):
            self.fail('기본·출처·승격 보호 ref는 작업 정리 대상이 아닙니다.')
        if not member and self.args.stage in ('integrate', 'publish') and any(row.get('parent_task') == task['task_id'] for row in data['tasks']):
            self.fail('자식 작업이 남아 있습니다.')
        action = self.args.stage
        policy_mode = self.archive_policy()
        actor = self.stage_actor(task, action, policy_mode)
        if not inspect_final and not actor:
            return self.stage_pending(task, action)
        if not inspect_final and self.args.actor != actor:
            return self.stage_pending(task, action, 'assignment_actor_mismatch', requested_actor=self.args.actor)
        approval_required = self.approval.required(task)
        approval_grant = task.get('final_approval', {})
        if approval_required and not inspect_final and action != 'accept':
            if task.get('portfolio'):
                from goal_runtime.portfolio_approval import grant_for
                try:
                    approval_grant = grant_for(self, task, action)
                except ValueError as exc:
                    self.fail(str(exc))
            if approval_grant.get('status') != 'approved':
                return self.approval.pending(self, 'final_approval_required', task=task['task_id'], stage=action,
                                             role=action, actor=actor, request_id=approval_grant.get('request_id'),
                                             next_action=dict(operation='final-approval', actor=task['coordinator'],
                                                              checkout=str(self.base)))
            if choice:
                self.fail('지식 선택은 코디네이터의 final-approval 화면에서 확인하세요.')
        if choice and action != 'publish':
            self.fail('게시 단계에서 지식 공유 결정을 적용하세요.')
        state = dict(task.get('archive', {}))
        stage = state.get('state')
        resumable = stage in ('push_pending', 'submission_pending', 'cleanup_pending')
        scoped = self.scoped_cleanup(task) if action == 'publish' else None
        intended = None
        if scoped:
            work, intended = self.scoped_cleanup_observation(scoped, task, data)
        else:
            work = self.cleanup_path(task)
        if work == self.base:
            self.fail('기준 checkout은 정리할 수 없습니다.')
        exists = work.exists()
        if exists:
            if self.api.RESOLVER.git_common_dir(work) != self.common or self.git(work, 'symbolic-ref', '--short', 'HEAD').stdout.strip() != task['branch']:
                self.fail('배정된 worktree·브랜치의 실제 상태가 다릅니다.')
            source = self.git(work, 'rev-parse', 'HEAD').stdout.strip()
            if not self.clean(work):
                self.fail('작업 worktree에 미커밋 자료가 있습니다.')
        elif stage == 'cleanup_pending' or (stage == 'submission_pending' and (
                state.get('work_removed_after_preservation') or (task.get('editing_released') and state.get('handoff')))):
            source = state['source']
            if task.get('editing_released') and state.get('handoff'):
                state['work_removed_after_preservation'] = True
        else:
            self.fail('정리 단계 이전에 작업 worktree가 없어졌습니다. 근거와 소유권을 보존합니다.')
        if not inspect_stage and not inspect_final and not member:
            status = self.approval.stage_host_status(self, task, action, work, source)
            if status:
                return self.stage_pending(task, action, status, source_sha=source)
        try:
            argv = json.loads(self.args.verify_command)
        except ValueError:
            self.fail('검증 명령은 JSON argv 배열이어야 합니다.')
        if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv):
            self.fail('검증 명령은 비어 있지 않은 문자열 argv 배열이어야 합니다.')
        uat_runs = getattr(self.args, 'uat_run', [])
        artifact_paths = getattr(self.args, 'artifact', [])
        if action != 'accept' and (uat_runs or artifact_paths):
            self.fail('UAT 실행과 산출물은 인수 단계에서 지정하세요.')
        artifacts = []
        uat = state.get('uat')
        if action == 'accept':
            try:
                verified_uat = self.validation.archive_uat(self.base, work, task, source, uat_runs)
            except self.validation.GoalError as exc:
                self.fail(str(exc))
            uat = verified_uat or getattr(self.args, 'uat', None)
            artifacts = [self.artifact(work, path) for path in sorted(set(artifact_paths))]
            if any(not item['sha256'] for item in artifacts):
                self.fail('지정한 인수 산출물이 없습니다.')
        default, origin = self.default(approval_required)
        if task['branch'] == default:
            self.fail('프로젝트 기본 브랜치는 작업 정리 대상이 아닙니다.')
        product = None
        delivery_row = None
        if task.get("product_delivery"):
            delivery = importlib.import_module('.delivery', load_ownership().__package__)
            delivery_pr = importlib.import_module('.delivery_pr', delivery.__package__)
            product = delivery_row = delivery.status(self.base, task["task_id"])
            if (not product or product["target_branch"] != default or product["feature_branch"] != task["branch"]
                    or product["worktree"] != task["worktree"] or product["lead"] != task["coordinator"]):
                self.fail("제품 전달 배정과 아카이빙 대상이 다릅니다.")
            if origin and product["repository"] != delivery.remote_identity(self.base, product['publish_product']):
                self.fail("제품 전달 배정의 원격 저장소가 바뀌었습니다.")
            if product['publish_product'] and not origin:
                self.fail("제품 PR의 원격 저장소를 확인할 수 없습니다.")
            if not product['publish_product']:
                product = None
        intent = state.get('integration_intent') or {}
        base_head = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
        interrupted_checkout = (approval_required and action == 'integrate' and not inspect_final
                                and base_head == intent.get('base') and intent.get('result')
                                and self.approval.prepared_index(self, intent['result']))
        if not self.clean(self.base) and not interrupted_checkout:
            self.fail('기준 checkout에 미커밋 자료가 있습니다.')
        if resumable and (state.get('origin') != origin or state.get('default') != default):
            self.fail('최초 승인한 제품 원격·기본 브랜치가 바뀌었습니다. 범위를 다시 확인하세요.')
        if resumable and (state.get('source') != source or not self.ancestor(state['integrated'], base_head)):
            self.fail('재개 소스가 바뀌었거나 최초 제품 통합 커밋이 기본 이력에서 사라졌습니다.')
        if action == 'accept' and resumable:
            self.fail('통합 후에는 소스 인수를 다시 실행할 수 없습니다.')
        if action == 'integrate' and (stage != 'accepted' or state.get('source') != source):
            if not inspect_final:
                code = 'acceptance_evidence_required' if stage == 'accepted' else None
                return self.stage_pending(task, 'accept', code, source_sha=source)
            self.fail('현재 작업 HEAD의 인수 통과 기록이 필요합니다.')
        group = None
        if getattr(self.args, 'with_task', None) or state.get('pr_group'):
            import product_pr_group
            group = product_pr_group.members(self, data, task, action, argv, default, origin)
        merges = None
        if group and action == 'verify':
            merges = product_pr_group.prepare_verify(self, data, group, base_head, default, policy_mode)
        if action == 'integrate' and any(
                row != task and row.get('archive', {}).get('state') == 'push_pending'
                and (not group or row['archive'].get('pr_group') != group)
                for row in data['tasks']):
            self.fail('다른 작업의 통합 HEAD 검증·게시가 끝난 뒤 병합하세요.')
        if action == 'integrate' and any(not batch.get('published') for batch in data.get('archive_batches', {}).values()):
            self.fail('진행 중인 묶음의 통합·검증·게시가 끝난 뒤 병합하세요.')
        if action in ('verify', 'publish'):
            if not resumable or not self.ancestor(source, state['integrated']):
                self.fail('인수한 소스가 포함된 통합 HEAD 기록이 필요합니다.')
            verified = state.get('verified_head')
            grouped_proof = (state.get('pr_group') and verified and
                             state.get('verification', {}).get('members') == state['pr_group'] and
                             self.ancestor(state['integrated'], verified) and self.ancestor(verified, base_head))
            if ((action == 'verify' or stage == 'push_pending') and state['integrated'] != base_head
                    and not merges and not (action == 'publish' and grouped_proof and verified == base_head)):
                self.fail('기록한 통합 HEAD와 현재 기본 브랜치가 일치해야 합니다.')
            if state.get('integration_intent', {}).get('recovered'):
                verifier = task.get('workers', {}).get('verify')
                if not verifier or verifier in (task['coordinator'], state.get('accepted_by'), state.get('integration_actor')):
                    return self.stage_pending(task, 'verify', 'independent_verification_required')
                if action == 'publish' and (state.get('verified_by') != verifier
                                            or state.get('verification', {}).get('exit_code') != 0):
                    return self.stage_pending(task, 'verify', 'integration_verification_required')
        if action == 'publish' and state.get('verified_head') != state['integrated'] and not grouped_proof:
            self.fail('독립 검증 워커의 통합 HEAD 확인 기록이 필요합니다.')
        if action != 'accept' and state.get('verify_command', argv) != argv:
            self.fail('인수 단계의 검증 명령이 변경되었습니다.')
        policy_path = self.base / '.jal-harness/submission-policy.json'
        self.api.no_symlink_path(policy_path)
        policy_sha256 = hashlib.sha256(policy_path.read_bytes()).hexdigest() if policy_path.is_file() else None
        knowledge = None if action == 'accept' else state.get('knowledge')
        allowed_policy = {state.get('policy_sha256')}
        batch_policy = None
        if member:
            batch_policy = data['archive_batches'][state['batch']].get('persisted_policy')
            if batch_policy:
                allowed_policy.add(hashlib.sha256(self.api.encoded(batch_policy)).hexdigest())
        previous_decision = (knowledge or {}).get('decision') or {}
        if member and stage == 'cleanup_pending' and choice == previous_decision.get('choice'):
            choice = None
        if previous_decision.get('choice') == 'persist':
            allowed_policy.add(hashlib.sha256(self.api.encoded(previous_decision['policy'])).hexdigest())
        handed_off = task.get('editing_released') and state.get('handoff')
        if handed_off:
            # 다른 작업이 정책을 갱신해도 이미 인수한 정확한 후보의 정리 범위는 유지한다.
            policy_sha256 = state.get('policy_sha256')
        if resumable and 'policy_sha256' in state and policy_sha256 not in allowed_policy:
            self.fail('최초 자료 보존·제출의 승인 정책이 바뀌었습니다. 범위를 다시 확인하세요.')
        resources = self.cleanup_resources(task, scoped, data)
        if approved_resources is not None and approved_resources != resources:
            self.fail('승인 후 작업 경로 또는 로컬 ref가 변경되었습니다.')
        if resources['local_tip'] not in (None, source):
            self.fail('로컬 작업 ref의 tip이 바뀌어 보존합니다.')
        remote_current = self.remote_tip('refs/heads/' + task['branch']) if origin else None
        reader = self.candidate_context(self.base, origin)
        from goal_runtime import archive_handoff
        handoff_items = archive_handoff.observations(self, task, delivery_row, source)
        if knowledge and reader.targets != knowledge['targets']:
            self.fail('고정한 프로젝트·중앙 식별자나 제출 원격이 변경되었습니다.')
        policy = knowledge['original_policy'] if knowledge else (self.api.read_json(policy_path) if policy_path.is_file() else None)
        if policy is not None:
            reader.check_policy_scopes(policy)
        explicit = [] if member else sorted(set(self.args.candidate or []))
        if task.get('handoff_protocol') and explicit:
            self.fail('확정 노트는 delivery.complete에서 지정하세요.')
        additions = set()
        pinned_knowledge = knowledge
        if knowledge:
            additions = set(explicit) - set(knowledge['explicit'])
            explicit = sorted(set(explicit) | set(knowledge['explicit']))
            if additions:
                if member or stage in ('submission_pending', 'cleanup_pending'):
                    self.fail('제품 게시 전에만 새 작업 후보를 선택할 수 있습니다.')
                knowledge = None
        self.explicit_candidates(reader, data, task, explicit)
        directories = [self.submission.OUTBOX + '/' + task['task_id']]
        pinned_paths = {item['candidate_path'] for item in state.get('candidates', [])}
        work_reader = self.candidate_context(work, origin)
        def discover_work():
            if task.get('handoff_protocol'):
                return {}, []
            # 기존 인수에서 고정한 구형 경로는 탐색 범위를 넓히지 않고 재검증한다.
            return self.work_candidates(work_reader, directories, sorted(set(explicit) | pinned_paths), policy)
        work_items, material_candidates = discover_work() if exists else ({}, [])
        pinned_material = state.get('material') or {}

        def observed_material(candidates):
            if task.get('handoff_protocol'):
                # 이전 인수에서 고정한 로컬 파일만 계속 확인한다. 다음 작업의 자료는 추가하지 않는다.
                paths = (work_reader.relative(path) for path in pinned_material)
                return {path: digest for path in paths if (digest := work_reader.file_hash(path)) is not None}
            return self.material(work, candidates)

        local_material = (observed_material(material_candidates) if exists else
                          pinned_material if task.get('handoff_protocol') else None)
        copied = set(state.get('approval_base_material', []))
        if approval_required and stage == 'submission_pending' and knowledge and inspect_final and not handoff_items:
            knowledge, refreshed = self.approval.refresh_knowledge(
                self, reader, knowledge, state, work_items, policy, task['task_id'],
                [row['task_id'] for row in data['tasks'] if row != task])
            copied.update(refreshed)
            policy = knowledge['original_policy']
        elif approval_required and stage == 'submission_pending' and knowledge and action == 'publish':
            approved = approval_grant['scope']
            if approved['stages'] == ['publish'] and not handoff_items:
                knowledge, refreshed = self.approval.refresh_knowledge(
                    self, reader, knowledge, state, work_items, policy, task['task_id'],
                    [row['task_id'] for row in data['tasks'] if row != task])
                copied.update(refreshed)
        if origin and local_material and self.submission.POLICY in local_material and policy_sha256 is None:
            self.fail('작업 사본에만 있는 지속 정책은 기준 checkout의 공유 승인이 아닙니다. 해당 정책을 별도 보존한 뒤 재개하세요.')
        accepted = state.get('accept_verification')
        if action == 'accept':
            state = dict(state='prepared', source=source, origin=origin, default=default,
                         material=local_material, policy_sha256=policy_sha256,
                         remote_task=dict(ref='refs/heads/' + task['branch'], expected=remote_current, removed=False) if remote_current else None)
        legacy = resumable and knowledge is None and not additions
        if knowledge is None:
            others = [row['task_id'] for row in data['tasks'] if row != task]
            if additions:
                self.check_pinned(reader, pinned_knowledge, work_items)
            if task.get('handoff_protocol'):
                knowledge = dict(targets=reader.targets, original_policy=policy, explicit=[], base_paths=[],
                                 policy_approved=[], outside_policy={}, candidates=[], submitted={}, decision=None,
                                 status='no_candidates')
            else:
                knowledge = self.knowledge_scope(reader, state, work_items, explicit, policy, task['task_id'], others)
            if product and not approval_required:
                # 레거시 자료는 로컬에 보존하고 중앙 제출은 리드가 확정한 DB 노트로 한정한다.
                knowledge.update(candidates=[], policy_approved=[], outside_policy={}, status="no_candidates")
            if stage == 'cleanup_pending':
                # 구형 정리 기록이 놓친 작업 후보가 있으면 제품을 재게시하지 않고 제출 단계만 연다.
                if any(item not in state.get('candidates', []) for item in knowledge['candidates']):
                    if not exists:
                        if 'preserved_material' not in state:
                            self.fail('작업 사본 제거 전 보존 기록을 확인할 수 없습니다.')
                        self.verify_preserved(state)
                        state['work_removed_after_preservation'] = True
                    stage = 'submission_pending'
                else:
                    knowledge['status'] = 'submitted' if origin and knowledge['candidates'] else 'preserved_locally'
        state['knowledge'] = knowledge
        selected = knowledge['candidates']
        state['candidates'] = selected
        if exists and (resumable or action == 'integrate'):
            if 'material' in state and state['material'] != local_material:
                added_paths = {path for candidate in selected if candidate['candidate_path'] in additions
                               for path in [candidate['candidate_path'], *(entry['path'] for entry in candidate['evidence_files'])]}
                if ((not legacy and not (additions and set(local_material) - state['material'].keys() <= added_paths))
                        or any(local_material.get(path) != value for path, value in state['material'].items())):
                    self.fail('최초 아카이빙의 로컬 자료가 변경되어 원본과 작업 자원을 보존합니다.')
                state['material'] = local_material
        if resumable and stage in ('submission_pending', 'cleanup_pending'):
            approved_work_items = {path: item for path, item in work_items.items()
                                   if not copied.intersection([path, *(entry['path'] for entry in item['evidence_files'])])}
            self.check_pinned(reader, knowledge, approved_work_items)
        if exists and stage not in ('submission_pending', 'cleanup_pending'):
            # 최초 실행·push_pending은 검증·병합·push·상태 기록 전에 확실한 자료 충돌을 거부한다.
            self.precheck_material(work, source, base_head, state.get('material', local_material))
        central_enabled = (reader.project_manifest.get("knowledge_mode") != "local"
                           and (not task.get('handoff_protocol') or bool(reader.targets['central_remote'])))
        decision = self.knowledge_plan(knowledge, choice, stage, origin if central_enabled else None)
        if batch_policy and choice == 'persist' and previous_decision.get('choice') != 'persist':
            for field in ('candidate_paths', 'evidence_paths'):
                decision['policy'][field] = sorted(set(batch_policy[field]) | set(decision['policy'][field]))
        base_material = self.preserved_files(reader, local_material or state.get('material', {}), selected)
        details = dict(session_policy=policy_mode, reverify=getattr(self.args, 'reverify', False), task=task, action=action, actor=self.args.actor, source=source, default=default, origin=origin,
                       base_head=base_head, verify_command=argv, retain_resources=retain,
                       selected_candidates=selected, knowledge=knowledge, decision=decision,
                       policy_sha256=policy_sha256, remote_task_tip=remote_current,
                       local_material=local_material, base_material=base_material, resources=resources)
        if group:
            details['pr_group'] = group
            details['merge_commits'] = merges
        details['uat'] = uat
        if artifacts:
            details['artifacts'] = artifacts
        details['cleanup_targets'] = ([resources['path']] if resources['exists'] else []) + (
            ['refs/heads/' + task['branch']] if resources['local_tip'] else []) + (
            ['origin/' + task['branch']] if remote_current and not approval_required else [])
        details['auxiliary_resources'] = self.remaining_resources(task)
        details['cleanup_targets'].extend(entry['path'] for entry in details['auxiliary_resources'])
        details['verification_key'] = self.verification_key(work if exists else self.base, argv, source)
        if not member:
            details['remote_default_tip'] = self.remote_tip('refs/heads/' + default) if origin else None
        if action == 'accept':
            details['candidate_warnings'] = self.candidate_warnings(reader, 'base', directories[0], selected, policy)
            if exists:
                details['candidate_warnings'].extend(
                    self.candidate_warnings(work_reader, 'worktree', directories[0], selected, policy))
        if action == 'publish' and exists:
            if pending := self.outbox_cleanup_pending(work, state.get('material') or {}):
                details['outbox_cleanup_pending'] = pending
        if scoped:
            details['cleanup_move'] = intended
        if product:
            details["product_pr"] = dict(repository=product["repository"], number=product.get("number"),
                                         head_sha=source, base_sha=product["base_sha"],
                                         observed_target=self.remote_tip("refs/heads/" + default),
                                         url=product.get("url"))
        details['central_enabled'] = central_enabled
        if handoff_items:
            from project_discovery import note_policy
            details['handoff_items'] = handoff_items
            details['note_policy'] = note_policy(self.api.RESOLVER, self.base, reader.targets['central_id'],
                                                 reader.targets['project_id'])
        details['approval_base_material'] = sorted(copied)
        grant = None
        if approval_required and action in ('integrate', 'publish') and not inspect_final:
            grant = self.approval.reconcile(self, details, action, approval_grant)
        if member:
            if not apply_member:
                return details
        elif inspect_stage:
            return details
        elif approved_fast is not None:
            for field in ('actor', 'source', 'default', 'origin', 'session_policy', 'verify_command',
                          'remote_task_tip', 'resources', 'selected_candidates', 'verification_key',
                          'policy_sha256', 'remote_default_tip', 'retain_resources', 'auxiliary_resources'):
                if details[field] != approved_fast[field]:
                    self.fail('전체 계획 승인 이후 상태 변경: ' + field)
            if base_head != (approved_fast['base_head'] if action in ('accept', 'integrate') else source):
                self.fail('전체 계획 승인 이후 기본 HEAD가 변경되었습니다.')
        elif not self.api.require_apply(self.args, self.archive_preview('archive', details)):
            return
        def checkpoint(next_stage, error=None):
            state.update(state=next_stage, last_error=error)
            if member:
                state['cleanup_hold'] = hold_reason
            task['archive'] = state
            if member and choice == 'persist' and previous_decision.get('choice') != 'persist':
                # 정책 파일 교체 직후 중단한 경우도 다른 멤버가 같은 승인으로 재개한다.
                data['archive_batches'][state['batch']]['persisted_policy'] = decision['policy']
            self.save(data)
        try:
            if scoped and self.scoped_cleanup(task) != scoped:
                self.fail('archive_cleanup_intent_changed')
            if exists:
                state.setdefault('material', local_material)
            state.setdefault('policy_sha256', policy_sha256)
            if legacy:
                checkpoint(stage)
            if choice:
                if batch_policy and choice == 'persist' and previous_decision.get('choice') != 'persist':
                    state['policy_sha256'] = policy_sha256
                knowledge['decision'] = decision
                knowledge['status'] = 'deferred' if decision['choice'] == 'defer' else 'submission_pending'
                checkpoint('submission_pending')
            if action == 'accept':
                state['verify_command'] = argv
                state['accepted_by'] = self.args.actor
                checkpoint('prepared')
                evidence = dict(owner=task["task_id"], command=argv, worktree=str(work), sha=source, exit_code=0)
                intent = product.get("ready_intent") if product else None

                def record_draft(pr):
                    product["ready_intent"]["draft_recovery"] = dict(number=pr["number"], sha=pr["head_sha"])
                    delivery.save(product)

                reused = False
                if intent:
                    observed = delivery_pr.stage(product, "ready", intent["sha"], record_draft=record_draft)
                    if source != intent["sha"]:
                        product.pop("ready_intent")
                        product.update(status="needs_revalidation", observed_remote_head_sha=observed["head_sha"])
                        self.fail("로컬 HEAD가 변경되었습니다. 현재 HEAD를 게시한 뒤 다시 인수하세요.")
                    reused = (not observed["draft"] and not intent.get("draft_recovery")
                              and intent["actor"] == self.args.actor and intent["verification"] == evidence)
                key = self.verification_key(work, argv, source)
                if not (reused or (not getattr(self.args, 'reverify', False) and key['reusable']
                                   and accepted == dict(key, exit_code=0))):
                    self.verify(work, argv, source)
                if any(self.artifact(work, item['path']) != item for item in artifacts):
                    self.fail('검증 실행 중 인수 산출물이 변경되었습니다.')
                if isinstance(uat, list) and self.validation.archive_uat(self.base, work, task, source) != uat:
                    self.fail('검증 실행 중 UAT 근거가 변경되었습니다.')
                if product:
                    def begin_ready(pr):
                        product.pop("accepted_sha", None)
                        product.pop("accepted_by", None)
                        product.pop("accept_evidence", None)
                        product.pop("observed_remote_head_sha", None)
                        product.update(status="ready_confirmation_required", retry_stage="accept",
                                       last_error="원격 ready 상태 확인 필요",
                                       ready_intent=dict(repository=pr["repository"], base=pr["base"], head=pr["head"],
                                                         number=pr["number"], sha=source, actor=self.args.actor,
                                                         verification=evidence))
                        delivery.save(product)

                    if not reused:
                        delivery_pr.stage(product, "ready", source, begin_ready=begin_ready, record_draft=record_draft)
                    product.pop("ready_intent", None)
                    product.pop("retry_stage", None)
                    product.pop("last_error", None)
                    product.pop("observed_remote_head_sha", None)
                    product.update(status="ready", accepted_sha=source, accepted_by=self.args.actor,
                                   accept_evidence=evidence)
                    delivery.save(product)
                state['accept_verification'] = dict(key, exit_code=0)
                if uat:
                    state['uat'] = uat
                if artifacts:
                    state['artifacts'] = artifacts
                checkpoint('accepted')
                return
            if action == 'integrate':
                if state['default'] != default or state['origin'] != origin or state['policy_sha256'] != policy_sha256:
                    self.fail('인수 이후 게시 대상이나 정책이 바뀌었습니다.')
                if grant:
                    waiting = self.approval.authorize_lead(self, task, grant)
                    if waiting:
                        return waiting
                    state['integration_actor'] = self.args.actor
                    state['integration_generation'] = task.get('integration_generation', 1)
                    if task.get('portfolio'):
                        state['approval_request_id'] = grant['request_id']
                if product:
                    if product.get("note_decision") not in ("none", "confirmed"):
                        self.fail("제품 리드가 완료 노트 또는 제출할 지식 없음을 먼저 확정해야 합니다.")
                    if product.get("ready_intent") or product.get("accepted_sha") != source:
                        self.fail("제품 PR 최신 HEAD의 인수 기록이 필요합니다.")
                    if group:
                        state["pr_group"] = group
                        checkpoint(stage)
                    observed = (self.approval.merge_pr(self, product, grant['scope'], state, checkpoint) if grant
                                else delivery_pr.stage(product, "merge", source))
                    integrated = observed["merge_sha"]
                    self.git(self.base, "fetch", "--no-tags", "origin", "refs/heads/" + default)
                    parents = self.git(self.base, "show", "-s", "--format=%P", integrated).stdout.split()
                    if (len(parents) != 2 or parents[1] != source
                            or (grant and parents[0] != grant['scope']['base_sha'])
                            or self.git(self.base, "rev-parse", "FETCH_HEAD").stdout.strip() != integrated):
                        self.fail("원격 병합 SHA와 실제 기본 브랜치가 다릅니다.")
                    if grant:
                        state['integration_intent']['result'] = integrated
                        checkpoint(stage)
                        if base_head != integrated:
                            self.approval.apply_ref(self, grant['scope']['target_ref'], grant['scope']['base_sha'], integrated)
                    else:
                        self.git(self.base, "merge", "--ff-only", integrated)
                    if self.git(self.base, "rev-parse", "HEAD").stdout.strip() != integrated:
                        self.fail("기준 checkout과 호스트 병합 SHA가 다릅니다.")
                    state["integrated"] = integrated
                    product.pop("retry_stage", None)
                    product.pop("last_error", None)
                    product.update(status="merged", merge_sha=integrated)
                    delivery.save(product)
                    checkpoint("push_pending")
                    return
                if grant:
                    self.approval.integrate_local(self, grant['scope'], state, checkpoint,
                                                  recovered=details.get('recovered_integration'))
                    return
                merged = self.git(self.base, 'merge', '--ff-only' if approved_fast else '--no-edit', source, check=False)
                if merged.returncode:
                    self.git(self.base, 'merge', '--abort', check=False)
                    self.fail('기본 브랜치 병합 충돌: 원본과 작업 자원을 보존했습니다.')
                integrated = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
                state['integrated'] = integrated
                if getattr(self.args, 'uat', None):
                    state['uat'] = self.args.uat
                checkpoint('push_pending')
                return
            if action == 'verify':
                if group:
                    product_pr_group.verify(self, data, group, argv, base_head, default)
                    return
                if (approval_required and not getattr(self.args, 'reverify', False)
                        and state.get('verified_head') == base_head
                        and state.get('verification', {}).get('exit_code') == 0):
                    print(f'[확인] 검증 기록이 있는 통합 SHA: {base_head}')
                    return
                state.pop('verified_head', None)
                checkpoint(stage)
                key = self.verification_key(self.base, argv, base_head)
                reuse = (not state.get('integration_intent', {}).get('recovered')
                         and not task.get('handoff_protocol') and not getattr(self.args, 'reverify', False)
                         and key['reusable'] and source == base_head
                         and state.get('accept_verification') == dict(key, exit_code=0))
                if not reuse:
                    self.verify(self.base, argv, base_head)
                state['verification'] = dict(key, exit_code=0, reused=reuse)
                state['verified_by'] = self.args.actor
                state.update(verified_head=base_head, verify_command=argv)
                if product:
                    product.update(verified_sha=base_head, verified_by=self.args.actor,
                                   verification_evidence=dict(owner=task["task_id"], command=argv, worktree=str(self.base),
                                                              sha=base_head, exit_code=0))
                    delivery.save(product)
                checkpoint(stage)
                return
            if stage not in ('submission_pending', 'cleanup_pending'):
                if origin:
                    if product:
                        self.verify_published(state['integrated'], default)
                    else:
                        self.publish(state['integrated'], default, approved=grant['scope'] if grant else None)
                state['product_status'] = 'pushed' if origin else 'integrated_locally'
                checkpoint('submission_pending')
            elif origin:
                self.verify_published(state['integrated'], default)
                state['product_status'] = 'pushed'
            if stage != 'cleanup_pending':
                if handoff_items and not archive_handoff.publish(self, task, state, details, grant, checkpoint):
                    return 2
                if exists:
                    copies = self.resumed_material(work_reader, state['material'], selected) if stage == 'submission_pending' else state['material']
                    if copied:
                        copies = {path: digest for path, digest in copies.items() if path not in copied}
                        state['approval_base_material'] = sorted(copied)
                    if previous_decision.get('choice') == 'persist' or batch_policy:
                        copies.pop('.jal-harness/submission-policy.json', None)
                    self.preserve(work, copies)
                self.check_pinned(reader, knowledge, {})
                if origin and selected and central_enabled:
                    if grant and grant['decision'] and knowledge.get('decision') != grant['decision']:
                        knowledge['decision'] = grant['decision']
                        checkpoint('submission_pending')
                    if not self.submit_knowledge(state, checkpoint):
                        if not grant or (knowledge['decision'] or {}).get('choice') != 'defer':
                            return 2
                else:
                    if not handoff_items:
                        knowledge['status'] = 'preserved_offline' if selected else 'no_candidates'
                state['preserved_material'] = self.preserved_files(reader, state['material'], selected)
                checkpoint('cleanup_pending')
            elif exists:
                # 예전 cleanup_pending은 참조 파일을 복사하지 않았을 수 있으므로 삭제 전에 복구한다.
                copies = self.resumed_material(work_reader, state['material'], selected)
                copies = {path: digest for path, digest in copies.items() if path not in copied}
                if previous_decision.get('choice') == 'persist' or batch_policy:
                    copies.pop('.jal-harness/submission-policy.json', None)
                self.preserve(work, copies)
                if batch_policy and self.submission.POLICY in state.get('preserved_material', {}):
                    state['preserved_material'][self.submission.POLICY] = policy_sha256
                if 'preserved_material' not in state:
                    state['preserved_material'] = self.preserved_files(reader, state['material'], selected)
                checkpoint('cleanup_pending')
            if self.cleanup_resources(task, scoped, data) != resources:
                self.fail('정리 직전 작업 경로 또는 로컬 ref가 변경되었습니다.')
            if scoped and self.scoped_cleanup(task) != scoped:
                self.fail('archive_cleanup_intent_changed')
            if exists:
                self.require_outbox_preserved(work, state)
            if origin and not member and not grant:
                self.cleanup_remote(task, state, default)
                checkpoint('cleanup_pending')
            if not self.clean(self.base) or (exists and not self.clean(work)):
                self.fail('정리 직전 dirty 변경을 발견해 자원을 보존합니다.')
            if exists and observed_material(discover_work()[1]) != state['material']:
                self.fail('정리 직전 원본 자료 변경을 발견해 작업 자원을 보존합니다.')
            self.verify_preserved(state)
            self.git(self.base, 'merge-base', '--is-ancestor', source, 'HEAD')
            print(json.dumps(dict(product=state.get('product_status'), integrated=state['integrated'],
                                  knowledge=knowledge.get('status'), submissions=knowledge['submitted']),
                             ensure_ascii=False))
            if retain or (grant and not self.approval.cleanup_is_idle(self, task, grant, resources)):
                state['host_cleanup_ready'] = host_ready
                checkpoint('cleanup_pending')
                if host_ready:
                    print('[보존] cleanup_pending: 호스트에서 세션 이동·종료와 프로세스 확인 후 해당 로컬 자원 정리 및 task-release를 실행하세요.')
                else:
                    print('[보존] cleanup_pending: 작업 자원 보존 사유를 해소한 뒤 묶음 게시를 재개하세요.')
                return
            if Path.cwd().resolve() == work or Path.cwd().resolve().is_relative_to(work):
                self.fail('사용 중인 worktree입니다. 호스트 세션 위치 이동·종료 확인 후 재개하세요.')
            for entry in self.remaining_resources(task):
                # rmdir는 빈 디렉터리 또는 junction 자체만 제거한다.
                Path(entry['path']).rmdir()
            if exists:
                if self.cleanup_resources(task, scoped, data) != resources:
                    self.fail('정리 직전 작업 경로 또는 로컬 ref가 변경되었습니다.')
                remote = state.get('remote_task') or {}
                if member and remote.get('expected') and self.remote_tip(remote['ref']) not in (None, remote['expected']):
                    self.fail('원격 작업 tip이 승인 SHA에서 변경되어 보존합니다.')
                self.remove_worktree(task, work, state, checkpoint, scoped=scoped, data=data, intended=intended,
                                     check_windows_idle=bool(grant and os.name == 'nt'))
            # worktree 제거 직후 중단해도 다음 실행이 ref 삭제만 이어서 수행한다.
            ref = 'refs/heads/' + task['branch']
            actual = self.cleanup_resources(task, scoped, data)
            if actual['exists'] or actual['checkouts'] or actual['local_tip'] != resources['local_tip']:
                self.fail('작업 경로·등록 또는 로컬 ref가 변경되어 보존합니다.')
            if actual['local_tip']:
                self.git(self.base, 'update-ref', '--no-deref', '-d', ref, source)
            self.confirm_local_release(task, scoped, data)
            if member and origin:
                self.cleanup_remote(task, state, default)
                checkpoint('cleanup_pending')
                self.confirm_local_release(task, scoped, data)
            self.release_registration(data, task)
        except (self.api.WorkflowError, OSError, ValueError, subprocess.SubprocessError) as error:
            if product:
                if isinstance(error, delivery_pr.ReadyHeadChanged):
                    product.update(status="needs_revalidation", observed_remote_head_sha=error.observation["head_sha"])
                    product.pop("accepted_sha", None)
                    product.pop("accepted_by", None)
                    product.pop("accept_evidence", None)
                    if not error.recovery.startswith("unconfirmed"):
                        product.pop("ready_intent", None)
                elif action == "accept" and isinstance(error, delivery_pr.InactivePR):
                    product.update(status=error.observation["state"], observed_remote_head_sha=error.observation["head_sha"])
                    product.pop("ready_intent", None)
                product.update(last_error=str(error), retry_stage=action)
                delivery.save(product)
            checkpoint(state.get('state', 'verification_failed'), str(error))
            raise

def run(args, namespace):
    tasks = Tasks(args, SimpleNamespace(**namespace))
    if args.command == 'ownership-migrate':
        ownership = load_ownership()
        with locked(tasks.lock):
            return ownership.migrate(tasks)
    if args.command == 'archive-batch':
        from batch_archive import BatchArchive
        def command():
            if any(tasks.approval.required(t) and t['task_id'] in args.task for t in tasks.read()['tasks']):
                tasks.fail('신규 작업은 최종 확인이 필요한 단계별 archive로 실행하세요.')
            if any(t.get("product_delivery") and t["task_id"] in args.task for t in tasks.read()["tasks"]):
                tasks.fail("제품 PR이 있는 작업은 배정된 독립 세션의 단계별 archive에서 병합하세요.")
            return BatchArchive(tasks).run()
        if args.apply:
            with locked(tasks.merge_lock), locked(tasks.lock):
                return command()
        return command()
    if args.command == 'task-status':
        data = tasks.read()
        for task in data['tasks']:
            if tasks.approval.required(task):
                task['final_approval_status'] = tasks.approval.observe_status(tasks, task)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if args.command == 'final-approval':
        with locked(tasks.merge_lock), locked(tasks.lock):
            return tasks.final_approval()
    if args.command == 'task-lead-transfer':
        with locked(tasks.merge_lock), locked(tasks.lock):
            return tasks.approval.transfer(tasks)
    if args.command == 'active-work':
        from active_work import rebuild
        if args.apply:
            with locked(tasks.lock):
                return rebuild(tasks)
        return rebuild(tasks)
    command = {'task-start': tasks.start, 'task-assign': tasks.assign, 'task-resource': tasks.register_resource,
               'task-release': tasks.release, 'archive': tasks.archive_all if getattr(args, 'stage', None) == 'all' else tasks.archive}[args.command]
    if not args.apply:
        return command()
    if args.command == 'archive':
        task = tasks.task(tasks.read())
        if task.get("product_delivery"):
            from goal_runtime import host, store
            database = store.database_path(tasks.base)
            from contextlib import ExitStack
            def lock_ids():
                state = tasks.task(tasks.read()).get("archive", {})
                ids = {args.task, *(getattr(args, "with_task", None) or [])}
                if args.stage in ("integrate", "verify"):
                    ids.update(member["task"] for member in state.get("pr_group", []))
                return sorted(ids)
            ids = lock_ids()
            with ExitStack() as locks:
                if binding := task.get('portfolio'):
                    from goal_runtime.portfolio import portfolio_lock
                    locks.enter_context(portfolio_lock(binding['central'], binding['feature']))
                for identifier in ids:
                    locks.enter_context(host.attempt_lock(database, "delivery:" + identifier, wait=True))
                with locked(tasks.merge_lock), locked(tasks.lock):
                    current = tasks.task(tasks.read())
                    if ids != lock_ids() or current.get('portfolio') != task.get('portfolio'):
                        tasks.fail("잠금 대기 중 PR 묶음 구성이 바뀌었습니다. 새 계획을 확인하세요.")
                    return command()
        with locked(tasks.merge_lock), locked(tasks.lock):
            return command()
    with locked(tasks.lock):
        return command()
