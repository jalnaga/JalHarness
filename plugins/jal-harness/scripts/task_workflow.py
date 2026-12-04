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
import subprocess
import sys
import tempfile
import time
import uuid
from types import SimpleNamespace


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
            self.base = Path(self.api.read_json(self.registry)['base_checkout']).resolve()
        else:
            self.base = root if args.command == 'task-start' else locations[0]
        if self.base not in locations:
            self.fail('공유 소유권의 기준 checkout이 실제 Git worktree 목록에 없습니다.')
        self.lock = self.common / 'jal-harness-task-ownership.lock'
        self.merge_lock = self.common / 'jal-harness-archive.lock'

    def fail(self, message):
        raise self.api.WorkflowError(message)

    def git(self, root, *args, check=True, binary=False):
        result = subprocess.run(['git', '-C', str(root), *self.api.LONGPATHS, *map(str, args)],
                                capture_output=True, text=not binary, check=False,
                                **({} if binary else {'encoding': 'utf-8', 'errors': 'replace'}),
                                env=dict(os.environ, GIT_TERMINAL_PROMPT='0'), timeout=900)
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

    def guidance(self, root):
        """원격 기본 이력에서 읽고 실패 때만 검증된 snapshot을 사용한다."""
        _, manifest = self.api.project_state(self.base)
        if manifest.get("knowledge_mode") == "local":
            head = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
            data = (self.base / 'AGENTS.md').read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            return dict(central_commit=head, central_version=None, source='local', stale=False,
                        root=str(self.common / 'jal-harness-guidance' / digest),
                        files={'AGENTS.md': digest}, domain_bodies=False), {'AGENTS.md': data}
        error = None
        try:
            central = self.api.RESOLVER.clone_remote(manifest['central_remote'], root / 'central', manifest['central_id'])
            paths = self.api.RESOLVER.reference_files(central, manifest['domains'])
            paths = sorted(set(paths) | {relative for relative in self.api.RESOLVER.bundle_files(central) if any(relative.startswith('.agents/references/domains/' + domain + '/') for domain in manifest['domains'])})
            head = self.git(central, 'rev-parse', 'HEAD').stdout.strip()
            files = {relative: self.git(central, 'show', f'{head}:{relative}', binary=True).stdout for relative in paths}
            version = self.api.RESOLVER.central_version(central)
            source, stale = 'central', False
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, KeyError) as failure:
            error = str(failure).replace(str(root), '<temporary>').replace(str(root).replace('\\', '/'), '<temporary>')
            pinned = [task['guidance'] for task in reversed(self.read()['tasks']) if task.get('guidance')]
            verified = None
            for saved in pinned:
                folder = Path(saved['root'])
                if all((folder / path).is_file() and not (folder / path).is_symlink() and hashlib.sha256((folder / path).read_bytes()).hexdigest() == digest for path, digest in saved['files'].items()):
                    verified = saved
                    break
            if verified:
                files = {path: (Path(verified['root']) / path).read_bytes() for path in verified['files']}
                return dict(verified, stale=True, remote_error='원격 최신 지침 확보 실패; 검증된 고정 사본 사용: ' + error), files
            snapshot = self.api.snapshot_current(self.base)
            files = {relative: (self.base / '.jal-harness/snapshot/central' / relative).read_bytes() for relative in snapshot['files']}
            head, version = snapshot['central_commit'], snapshot['central_version']
            source, stale = 'snapshot', True
        if not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', str(head)) or 'AGENTS.md' not in files:
            self.fail('확인 커밋의 유효한 중앙 지침이 없습니다.')
        hashes = {relative: hashlib.sha256(raw).hexdigest() for relative, raw in files.items()}
        result = dict(central_commit=head, central_version=version, source=source, stale=stale,
                      root=str(self.common / 'jal-harness-guidance' / head), files=hashes, domain_bodies=not stale)
        # 원격 실패 문자열의 임시 경로는 승인 해시를 불안정하게 만들지 않는다.
        if error:
            result['remote_error'] = '원격 최신 지침 확보 실패; 검증된 snapshot 사용: ' + error
        return result, files

    def start(self):
        identifier = self.identifier(self.args.task)
        data = self.read()
        if any(row['task_id'] == identifier for row in data['tasks']):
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
        load_ownership().check_legacy_start(self.common, scopes)
        parent = next((row for row in data['tasks'] if row['task_id'] == self.args.parent_task), None)
        within = lambda child, root: child == root or child.startswith(root + '/')
        if self.args.parent_task and (parent is None or not all(any(within(scope, area) for area in parent['scopes']) for scope in scopes)):
            self.fail('부모 작업의 소유 범위 안에서만 재배정할 수 있습니다.')
        ancestors = set()
        cursor = parent
        while cursor:
            ancestors.add(cursor['task_id'])
            cursor = next((row for row in data['tasks'] if row['task_id'] == cursor.get('parent_task')), None)
        for row in data['tasks']:
            if row['task_id'] not in ancestors and any(within(a, b) or within(b, a) for a in scopes for b in row['scopes']):
                self.fail(f"다른 작업과 편집 범위가 겹칩니다: {row['task_id']}")
        with tempfile.TemporaryDirectory(prefix='jh-task-') as temporary:
            guidance, files = self.guidance(Path(temporary))
        task = dict(task_id=identifier, coordinator=self.args.coordinator, worktree=str(work), branch=branch,
                    scopes=scopes, guidance=guidance)
        if self.args.parent_task:
            task['parent_task'] = self.args.parent_task
        details = dict(before=data, task=task, head=self.git(work, 'rev-parse', 'HEAD').stdout.strip())
        plan = self.api.preview('task-start', details)
        if not self.api.require_apply(self.args, plan):
            return
        pinned = Path(guidance['root'])
        for relative, raw in files.items():
            destination = pinned / relative
            if destination.exists() and destination.read_bytes() != raw:
                self.fail('고정 지침 사본이 변조되었습니다.')
        for relative, raw in files.items():
            self.api.atomic_write(pinned / relative, raw)
        data['tasks'].append(task)
        self.save(data)

    def assign(self):
        data = self.read()
        task = self.task(data)
        actor, worker, role = self.args.actor, self.args.worker, self.args.role
        roles = task.get('workers', {})
        if actor != task['coordinator'] or not worker.strip() or worker == actor:
            self.fail('작업 코디네이터가 독립 워커를 배정해야 합니다.')
        if worker in roles.values() or role in roles:
            self.fail('이미 배정된 역할이나 세션입니다.')
        plan = self.api.preview('task-assign', dict(task=task, role=role, worker=worker))
        if self.api.require_apply(self.args, plan):
            task.setdefault('workers', {})[role] = worker
            self.save(data)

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
            remote = archive.get('remote_task') or {}
            if archive.get('batch') and remote.get('expected') and not remote.get('removed'):
                self.fail('묶음 게시 단계를 재개해 원격 작업 ref까지 확인하세요.')
            self.verify_preserved(archive)
        plan = self.api.preview('task-release', dict(before=data, task=task))
        if self.api.require_apply(self.args, plan):
            if archive:
                self.confirm_local_release(task)
            self.release_registration(data, task)

    def release_registration(self, data, task):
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

    def cleanup_resources(self, task):
        work = self.cleanup_path(task)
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

    def confirm_local_release(self, task):
        current = self.cleanup_resources(task)
        if current['exists'] or current['checkouts'] or current['local_tip']:
            self.fail('호스트에서 해당 작업 worktree·브랜치를 정리한 뒤 소유권을 해제하세요.')

    def remove_worktree(self, task, work, state, checkpoint):
        if os.name == 'nt':
            # Windows는 사용 중인 현재 디렉터리나 그 상위 디렉터리의 이동을 원자적으로 거부한다.
            # 새 임시 이름으로 먼저 이동해 검사와 재귀 삭제 사이에 원래 경로로 진입하는 경합을 막는다.
            moved = work.with_name('.jal-clean-' + uuid.uuid4().hex)
            state['cleanup_moves'] = ([work.name] if work != Path(task['worktree']) else []) + [moved.name]
            checkpoint('cleanup_pending')
            self.git(self.base, 'worktree', 'move', str(work), str(moved))
            work = moved
        self.git(self.base, 'worktree', 'remove', str(work))

    def default(self):
        origin = self.git(self.base, 'config', '--get-all', 'remote.origin.url', check=False)
        if origin.returncode == 0 and len(origin.stdout.splitlines()) != 1:
            self.fail('origin URL이 여러 개여서 아카이빙 대상을 확정할 수 없습니다.')
        if origin.returncode == 0:
            output = self.git(self.base, 'ls-remote', '--symref', 'origin', 'HEAD').stdout
            match = re.search(r'ref: refs/heads/(main|master)\s+HEAD', output)
            if not match:
                self.fail('origin 기본 main/master 브랜치를 확인할 수 없습니다.')
            branch = match[1]
        else:
            branch = self.git(self.base, 'symbolic-ref', '--short', 'HEAD').stdout.strip()
        if branch not in ('main', 'master') or self.git(self.base, 'symbolic-ref', '--short', 'HEAD').stdout.strip() != branch:
            self.fail('기준 checkout은 확인된 기본 main/master에 있어야 합니다.')
        return branch, origin.stdout.strip() if origin.returncode == 0 else None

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

    def discover(self, reader, directories, explicit, policy):
        """후보 이름공간만 탐색하고 이관으로 식별한 혼재 근거는 제외한다."""
        scopes = dict(candidate_paths=sorted(set(directories)))
        excluded = reader.discovery(policy or dict(candidate_paths=scopes['candidate_paths'], evidence_paths=['.']))
        paths = {path.relative_to(reader.project).as_posix() for path in reader.candidate_paths(scopes)}
        evidence_dirs = [PurePosixPath(folder) / 'evidence' for folder in directories]
        paths = {path for path in paths if not any(folder in PurePosixPath(path).parents for folder in evidence_dirs)}
        for relative in explicit:
            path = reader.project / reader.relative(relative)
            if path.is_file():
                if relative in excluded:
                    self.fail(f'이관된 공유 근거를 후보로 선택할 수 없습니다: {relative}')
                paths.add(relative)
        result = {}
        for relative in sorted(paths - set(excluded)):
            if relative.startswith(('.jal-harness/submission-archive/', '.jal-harness/submissions/')):
                self.fail(f'제출 기록·보관 경로는 후보로 선택할 수 없습니다: {relative}')
            candidate = reader.candidate(relative)
            result[relative] = {key: candidate[key] for key in ('candidate_path', 'candidate_sha256', 'evidence_files')}
        return result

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

    def publish(self, integrated, default):
        remote = self.published_tip(default)
        if not self.ancestor(integrated, remote):
            if not self.ancestor(remote, integrated):
                self.fail('원격 기본 이력이 최초 검증한 통합 커밋과 갈라져 자원을 보존합니다.')
            self.git(self.base, 'push', 'origin', f'{integrated}:refs/heads/{default}')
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

    def preserved_files(self, reader, material, selected):
        paths = set(material)
        for item in selected:
            paths.add(item['candidate_path'])
            paths.update(entry['path'] for entry in item['evidence_files'])
            digest = item['candidate_sha256']
            paths.add(reader.archive_relative(digest, None))
            paths.add(self.submission.RECORDS + '/' + digest + '.json')
        return {path: value for path in sorted(paths) if (value := reader.file_hash(path)) is not None}

    def archive(self, *, member=None, registry=None, apply_member=False,
                retain=None, choice=None, host_ready=True, hold_reason=None, approved_resources=None):
        data = registry if member else self.read()
        task = member or self.task(data)
        if not member:
            retain, choice = self.args.retain_resources, self.args.knowledge_decision
            if task.get('archive', {}).get('batch'):
                self.fail('진행 중인 묶음은 archive-batch로 재개하세요.')
        if task['branch'] in ('main', 'master') or task['branch'].startswith('jal-harness/'):
            self.fail('기본·출처·승격 보호 ref는 작업 정리 대상이 아닙니다.')
        if not member and self.args.stage in ('integrate', 'publish') and any(row.get('parent_task') == task['task_id'] for row in data['tasks']):
            self.fail('자식 작업이 남아 있습니다.')
        action = self.args.stage
        if self.args.actor != task.get('workers', {}).get(action):
            self.fail('이 단계에 배정된 세션만 실행할 수 있습니다.')
        if choice and action != 'publish':
            self.fail('게시 단계에서 지식 공유 결정을 적용하세요.')
        state = dict(task.get('archive', {}))
        stage = state.get('state')
        resumable = stage in ('push_pending', 'submission_pending', 'cleanup_pending')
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
        elif stage == 'cleanup_pending' or (stage == 'submission_pending' and state.get('work_removed_after_preservation')):
            source = state['source']
        else:
            self.fail('정리 단계 이전에 작업 worktree가 없어졌습니다. 근거와 소유권을 보존합니다.')
        try:
            argv = json.loads(self.args.verify_command)
        except ValueError:
            self.fail('검증 명령은 JSON argv 배열이어야 합니다.')
        if not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv):
            self.fail('검증 명령은 비어 있지 않은 문자열 argv 배열이어야 합니다.')
        default, origin = self.default()
        if not self.clean(self.base):
            self.fail('기준 checkout에 미커밋 자료가 있습니다.')
        base_head = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
        if resumable and (state.get('origin') != origin or state.get('default') != default):
            self.fail('최초 승인한 제품 원격·기본 브랜치가 바뀌었습니다. 범위를 다시 확인하세요.')
        if resumable and (state.get('source') != source or not self.ancestor(state['integrated'], base_head)):
            self.fail('재개 소스가 바뀌었거나 최초 제품 통합 커밋이 기본 이력에서 사라졌습니다.')
        if action == 'accept' and resumable:
            self.fail('통합 후에는 소스 인수를 다시 실행할 수 없습니다.')
        if action == 'integrate' and (stage != 'accepted' or state.get('source') != source):
            self.fail('현재 작업 HEAD의 인수 통과 기록이 필요합니다.')
        if action == 'integrate' and any(
                row != task and row.get('archive', {}).get('state') == 'push_pending'
                for row in data['tasks']):
            self.fail('다른 작업의 통합 HEAD 검증·게시가 끝난 뒤 병합하세요.')
        if action == 'integrate' and any(not batch.get('published') for batch in data.get('archive_batches', {}).values()):
            self.fail('진행 중인 묶음의 통합·검증·게시가 끝난 뒤 병합하세요.')
        if action in ('verify', 'publish'):
            if not resumable or not self.ancestor(source, state['integrated']):
                self.fail('인수한 소스가 포함된 통합 HEAD 기록이 필요합니다.')
            if (action == 'verify' or stage == 'push_pending') and state['integrated'] != base_head:
                self.fail('기록한 통합 HEAD와 현재 기본 브랜치가 일치해야 합니다.')
        if action == 'publish' and state.get('verified_head') != state['integrated']:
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
        if resumable and 'policy_sha256' in state and policy_sha256 not in allowed_policy:
            self.fail('최초 자료 보존·제출의 승인 정책이 바뀌었습니다. 범위를 다시 확인하세요.')
        resources = self.cleanup_resources(task)
        if approved_resources is not None and approved_resources != resources:
            self.fail('승인 후 작업 경로 또는 로컬 ref가 변경되었습니다.')
        if resources['local_tip'] not in (None, source):
            self.fail('로컬 작업 ref의 tip이 바뀌어 보존합니다.')
        remote_current = self.remote_tip('refs/heads/' + task['branch']) if origin else None
        reader = self.candidate_context(self.base, origin)
        if knowledge and reader.targets != knowledge['targets']:
            self.fail('고정한 프로젝트·중앙 식별자나 제출 원격이 변경되었습니다.')
        policy = knowledge['original_policy'] if knowledge else (self.api.read_json(policy_path) if policy_path.is_file() else None)
        if policy is not None:
            reader.check_policy_scopes(policy)
        explicit = [] if member else sorted(set(self.args.candidate or []))
        if knowledge:
            if explicit and explicit != knowledge['explicit']:
                self.fail('처음 선택한 작업별 후보 목록과 다릅니다.')
            explicit = knowledge['explicit']
        outbox = self.submission.OUTBOX
        directories = sorted(set((policy or {}).get('candidate_paths', []) + [outbox, outbox + '/' + task['task_id']]))
        work_reader = self.candidate_context(work, origin)
        def discover_work():
            return self.work_candidates(work_reader, directories, explicit, policy)
        work_items, material_candidates = discover_work() if exists else ({}, [])
        local_material = self.material(work, material_candidates) if exists else None
        if origin and local_material and self.submission.POLICY in local_material and policy_sha256 is None:
            self.fail('작업 사본에만 있는 지속 정책은 기준 checkout의 공유 승인이 아닙니다. 해당 정책을 별도 보존한 뒤 재개하세요.')
        if action == 'accept':
            state = dict(state='prepared', source=source, origin=origin, default=default,
                         material=local_material, policy_sha256=policy_sha256,
                         remote_task=dict(ref='refs/heads/' + task['branch'], expected=remote_current, removed=False) if origin else None)
        legacy = resumable and knowledge is None
        if knowledge is None:
            others = [row['task_id'] for row in data['tasks'] if row != task]
            knowledge = self.knowledge_scope(reader, state, work_items, explicit, policy, task['task_id'], others)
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
                if not legacy or any(local_material.get(path) != value for path, value in state['material'].items()):
                    self.fail('최초 아카이빙의 로컬 자료가 변경되어 원본과 작업 자원을 보존합니다.')
                state['material'] = local_material
        if resumable and stage in ('submission_pending', 'cleanup_pending'):
            self.check_pinned(reader, knowledge, work_items)
        if exists and stage not in ('submission_pending', 'cleanup_pending'):
            # 최초 실행·push_pending은 검증·병합·push·상태 기록 전에 확실한 자료 충돌을 거부한다.
            self.precheck_material(work, source, base_head, state.get('material', local_material))
        central_enabled = reader.project_manifest.get("knowledge_mode") != "local"
        decision = self.knowledge_plan(knowledge, choice, stage, origin if central_enabled else None)
        if batch_policy and choice == 'persist' and previous_decision.get('choice') != 'persist':
            for field in ('candidate_paths', 'evidence_paths'):
                decision['policy'][field] = sorted(set(batch_policy[field]) | set(decision['policy'][field]))
        base_material = self.preserved_files(reader, local_material or state.get('material', {}), selected)
        details = dict(task=task, action=action, actor=self.args.actor, source=source, default=default, origin=origin,
                       base_head=base_head, verify_command=argv, retain_resources=retain,
                       selected_candidates=selected, knowledge=knowledge, decision=decision,
                       policy_sha256=policy_sha256, remote_task_tip=remote_current,
                       local_material=local_material, base_material=base_material, resources=resources)
        if member:
            if not apply_member:
                return details
        elif not self.api.require_apply(self.args, self.api.preview('archive', details)):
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
                checkpoint('prepared')
                self.verify(work, argv, source)
                checkpoint('accepted')
                return
            if action == 'integrate':
                if state['default'] != default or state['origin'] != origin or state['policy_sha256'] != policy_sha256:
                    self.fail('인수 이후 게시 대상이나 정책이 바뀌었습니다.')
                merged = self.git(self.base, 'merge', '--no-edit', source, check=False)
                if merged.returncode:
                    self.git(self.base, 'merge', '--abort', check=False)
                    self.fail('기본 브랜치 병합 충돌: 원본과 작업 자원을 보존했습니다.')
                integrated = self.git(self.base, 'rev-parse', 'HEAD').stdout.strip()
                state['integrated'] = integrated
                checkpoint('push_pending')
                return
            if action == 'verify':
                state.pop('verified_head', None)
                checkpoint(stage)
                self.verify(self.base, argv, base_head)
                state.update(verified_head=base_head, verify_command=argv)
                checkpoint(stage)
                return
            if stage not in ('submission_pending', 'cleanup_pending'):
                if origin:
                    self.publish(state['integrated'], default)
                state['product_status'] = 'pushed' if origin else 'integrated_locally'
                checkpoint('submission_pending')
            elif origin:
                self.verify_published(state['integrated'], default)
                state['product_status'] = 'pushed'
            if stage != 'cleanup_pending':
                if exists:
                    copies = self.resumed_material(work_reader, state['material'], selected) if stage == 'submission_pending' else state['material']
                    if previous_decision.get('choice') == 'persist' or batch_policy:
                        copies.pop('.jal-harness/submission-policy.json', None)
                    self.preserve(work, copies)
                self.check_pinned(reader, knowledge, {})
                if origin and selected and central_enabled:
                    if not self.submit_knowledge(state, checkpoint):
                        return 2
                else:
                    knowledge['status'] = 'preserved_offline' if selected else 'no_candidates'
                state['preserved_material'] = self.preserved_files(reader, state['material'], selected)
                checkpoint('cleanup_pending')
            elif exists:
                # 예전 cleanup_pending은 참조 파일을 복사하지 않았을 수 있으므로 삭제 전에 복구한다.
                copies = self.resumed_material(work_reader, state['material'], selected)
                if previous_decision.get('choice') == 'persist' or batch_policy:
                    copies.pop('.jal-harness/submission-policy.json', None)
                self.preserve(work, copies)
                if batch_policy and self.submission.POLICY in state.get('preserved_material', {}):
                    state['preserved_material'][self.submission.POLICY] = policy_sha256
                if 'preserved_material' not in state:
                    state['preserved_material'] = self.preserved_files(reader, state['material'], selected)
                checkpoint('cleanup_pending')
            if self.cleanup_resources(task) != resources:
                self.fail('정리 직전 작업 경로 또는 로컬 ref가 변경되었습니다.')
            if origin and not member:
                self.cleanup_remote(task, state, default)
                checkpoint('cleanup_pending')
            if not self.clean(self.base) or (exists and not self.clean(work)):
                self.fail('정리 직전 dirty 변경을 발견해 자원을 보존합니다.')
            if exists and self.material(work, discover_work()[1]) != state['material']:
                self.fail('정리 직전 원본 자료 변경을 발견해 작업 자원을 보존합니다.')
            self.verify_preserved(state)
            self.git(self.base, 'merge-base', '--is-ancestor', source, 'HEAD')
            print(json.dumps(dict(product=state.get('product_status'), integrated=state['integrated'],
                                  knowledge=knowledge.get('status'), submissions=knowledge['submitted']),
                             ensure_ascii=False))
            if retain:
                state['host_cleanup_ready'] = host_ready
                checkpoint('cleanup_pending')
                if host_ready:
                    print('[보존] cleanup_pending: 호스트에서 세션 이동·종료와 프로세스 확인 후 해당 로컬 자원 정리 및 task-release를 실행하세요.')
                else:
                    print('[보존] cleanup_pending: 작업 자원 보존 사유를 해소한 뒤 묶음 게시를 재개하세요.')
                return
            if Path.cwd().resolve() == work or Path.cwd().resolve().is_relative_to(work):
                self.fail('사용 중인 worktree입니다. 호스트 세션 위치 이동·종료 확인 후 재개하세요.')
            if exists:
                if self.cleanup_resources(task) != resources:
                    self.fail('정리 직전 작업 경로 또는 로컬 ref가 변경되었습니다.')
                remote = state.get('remote_task') or {}
                if member and remote.get('expected') and self.remote_tip(remote['ref']) not in (None, remote['expected']):
                    self.fail('원격 작업 tip이 승인 SHA에서 변경되어 보존합니다.')
                self.remove_worktree(task, work, state, checkpoint)
            # worktree 제거 직후 중단해도 다음 실행이 ref 삭제만 이어서 수행한다.
            ref = 'refs/heads/' + task['branch']
            actual = self.cleanup_resources(task)
            if actual['exists'] or actual['checkouts'] or actual['local_tip'] != resources['local_tip']:
                self.fail('작업 경로·등록 또는 로컬 ref가 변경되어 보존합니다.')
            if actual['local_tip']:
                self.git(self.base, 'update-ref', '--no-deref', '-d', ref, source)
            self.confirm_local_release(task)
            if member and origin:
                self.cleanup_remote(task, state, default)
                checkpoint('cleanup_pending')
                self.confirm_local_release(task)
            self.release_registration(data, task)
        except (self.api.WorkflowError, OSError, subprocess.SubprocessError) as error:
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
        command = BatchArchive(tasks).run
        if args.apply:
            with locked(tasks.merge_lock), locked(tasks.lock):
                return command()
        return command()
    if args.command == 'task-status':
        print(json.dumps(tasks.read(), ensure_ascii=False, indent=2))
        return
    command = {'task-start': tasks.start, 'task-assign': tasks.assign,
               'task-release': tasks.release, 'archive': tasks.archive}[args.command]
    if not args.apply:
        return command()
    if args.command == 'archive':
        with locked(tasks.merge_lock), locked(tasks.lock):
            return command()
    with locked(tasks.lock):
        return command()
