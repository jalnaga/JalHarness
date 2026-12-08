"""작업별 인수와 자료 소유권을 유지하는 누적 아카이빙."""
import hashlib
import json
import os
from pathlib import Path


def windows_directories_idle(work):
    """삭제 접근과 충돌하는 현재 디렉터리 점유를 읽기 전용 미리보기에서 확인한다."""
    import ctypes
    from ctypes import wintypes
    import stat

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    open_handle = kernel.CreateFileW
    open_handle.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_handle.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    pending = [work]
    try:
        while pending:
            directory = pending.pop()
            # DELETE, 공유 읽기·쓰기·삭제, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS.
            handle = open_handle(str(directory), 0x10000, 7, None, 3, 0x02000000, None)
            if handle == wintypes.HANDLE(-1).value:
                return False
            kernel.CloseHandle(handle)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if (entry.is_dir(follow_symlinks=False) and not
                            entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        pending.append(entry.path)
    except OSError:
        return False
    return True


class BatchArchive:
    def __init__(self, tasks):
        self.tasks = tasks
        self.args = tasks.args
        self.api = tasks.api
        self.base = tasks.base
        self.branch = self.args.integration_branch
        self.ref = 'refs/heads/' + self.branch
        self.ids = self.args.task
        self.stage = self.args.stage
        self.key = self.api.digest([self.branch, self.ids])

    def git(self, *args, **kwargs):
        return self.tasks.git(self.base, *args, **kwargs)

    def tip(self, ref):
        result = self.git('rev-parse', '--verify', '--quiet', ref, check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    def evidence(self, path, label, head):
        if not path or not path.is_file():
            self.tasks.fail(f'{label} 근거 파일이 필요합니다.')
        raw = path.read_bytes()
        try:
            row = json.loads(raw)
        except (UnicodeError, ValueError):
            self.tasks.fail(f'{label} JSON 근거를 읽을 수 없습니다.')
        if (not isinstance(row, dict) or row.get('head') != head or row.get('result') != 'passed'
                or not all(isinstance(row.get(k), str) and row[k].strip() for k in ('actor', 'details'))):
            self.tasks.fail(f'{label}에 최종 HEAD·성공 결과·확인자·구체적 근거가 필요합니다.')
        if (label == 'UAT') == (row['actor'] == self.args.actor):
            self.tasks.fail(f'{label} 확인자와 배정된 독립 검증 세션을 확인하세요.')
        return dict(record=row, sha256=hashlib.sha256(raw).hexdigest())

    def member(self, task, role):
        archive = task.get('archive', {})
        name = task['task_id']
        if archive.get('state') not in ('accepted', 'push_pending', 'submission_pending', 'cleanup_pending'):
            self.tasks.fail(f'{name}: 먼저 현재 소스의 인수(accept)를 완료하세요.')
        if archive.get('batch') not in (None, self.key):
            self.tasks.fail(f'{name}: 다른 묶음에 배정되었습니다.')
        if not self.batch and self.stage == 'integrate' and archive['state'] in ('submission_pending', 'cleanup_pending'):
            self.tasks.fail(f'{name}: 게시 후에는 recover로 실제 제품 게시 상태를 확인하세요.')
        if self.args.actor != self.tasks.stage_actor(task, role, self.policy):
            self.tasks.fail(f'{name}: 배정된 {role} 세션을 확인하세요.')
        if archive.get('verify_command') != self.argv:
            self.tasks.fail(f'{name}: 인수 시 검증 명령과 다릅니다.')
        if (archive.get('default'), archive.get('origin')) != (self.default, self.origin):
            self.tasks.fail(f'{name}: 인수 시 기본 브랜치·원격과 다릅니다.')
        if self.stage != 'publish' and archive['state'] in ('accepted', 'push_pending'):
            if 'policy_sha256' in archive and archive['policy_sha256'] != self.policy_sha256:
                self.tasks.fail(f'{name}: 인수 후 공유 정책이 변경되었습니다.')
        source = archive['source']
        if self.stage != 'integrate' and not self.tasks.ancestor(source, self.head):
            self.tasks.fail(f'{name}: 최종 기본 HEAD에 인수 SHA가 포함되지 않았습니다. 통합을 완료하세요.')
        ref = 'refs/heads/' + task['branch']
        work = self.tasks.cleanup_path(task)
        checkout = self.checkouts.get(ref, {})
        if work == self.base or ref == self.ref or task['branch'] in ('main', 'master') or task['branch'].startswith('jal-harness/'):
            self.tasks.fail(f'{name}: 보호된 checkout·ref입니다.')
        if work.exists():
            if (Path(checkout.get('worktree', '')).resolve() != work or self.tip(ref) != source
                    or not self.tasks.clean(work)):
                self.tasks.fail(f'{name}: 작업 위치·인수 SHA 변경 또는 dirty 상태입니다.')
            if self.stage != 'publish':
                knowledge = archive.get('knowledge') or {}
                policy = knowledge.get('original_policy') or {}
                reader = self.tasks.candidate_context(work, self.origin)
                outbox = self.tasks.submission.OUTBOX
                directories = sorted(set(policy.get('candidate_paths', []) + [outbox, outbox + '/' + name]))
                items, candidates = self.tasks.work_candidates(reader, directories, knowledge.get('explicit', []), policy or None)
                if archive.get('material') != self.tasks.material(work, candidates):
                    self.tasks.fail(f'{name}: 인수 시 보존한 후보 또는 참조 자료가 변경되었습니다.')
                if self.stage == 'integrate':
                    self.tasks.precheck_material(work, source, self.head, archive['material'])
                elif knowledge:
                    self.tasks.check_pinned(self.tasks.candidate_context(self.base, self.origin), knowledge, items)
        elif archive['state'] != 'cleanup_pending' or checkout or self.tip(ref) not in (None, source):
            self.tasks.fail(f'{name}: 작업 자원 상태를 확인할 수 없습니다.')
        workers = dict(task['workers'])
        for stage in ('integrate', 'verify', 'publish'):
            actor = self.tasks.stage_actor(task, stage, self.policy)
            if actor:
                workers.setdefault(stage, actor)
        return dict(source=source, worktree=task['worktree'], ref=ref, workers=workers,
                    parent=task.get('parent_task'))

    def cleanup_order(self):
        remaining = list(self.ids)
        order = []
        while remaining:
            parents = {self.members[k]['parent'] for k in remaining}
            leaves = [k for k in remaining if k not in parents]
            if not leaves:
                self.tasks.fail('작업별 부모 관계에 순환이 있습니다.')
            order.extend(leaves)
            remaining = [k for k in remaining if k in parents]
        return order

    def inspect(self):
        t = self.tasks
        if len(set(self.ids)) != len(self.ids):
            t.fail('묶음에 중복된 작업이 있습니다.')
        if (self.branch.casefold() in ('main', 'master') or self.branch.casefold().startswith(('jal-harness/', '-'))
                or self.git('check-ref-format', self.ref, check=False).returncode):
            t.fail('작업 전용 통합 브랜치를 지정하세요.')
        try:
            self.argv = json.loads(self.args.verify_command)
        except ValueError:
            t.fail('검증 명령은 인수 단계의 JSON argv여야 합니다.')
        self.data = t.read()
        rows = {row['task_id']: row for row in self.data['tasks']}
        self.batch = self.data.setdefault('archive_batches', {}).get(self.key, {})
        if (self.stage in ('integrate', 'recover') and set(self.batch.get('released', [])) == set(self.ids)
                and all(name in rows and not rows[name].get('archive', {}).get('batch') for name in self.ids)):
            # 같은 작업 ID를 다시 배정한 경우 이전 완료 근거도 소유권 정본에 남긴다.
            self.data['archive_batches'][self.api.digest([self.key, self.batch])] = self.batch
            self.batch = {}
        if self.args.knowledge_decision and not self.args.decision_task:
            pending = []
            previous = []
            for name in self.ids:
                state = rows.get(name, {}).get('archive', {})
                knowledge = state.get('knowledge', {})
                receipt = self.batch.get('receipts', {}).get(name, {})
                if self.args.knowledge_decision in (receipt.get('decision'), (knowledge.get('decision') or {}).get('choice')):
                    previous.append(name)
                if state.get('state') == 'submission_pending' and set(knowledge.get('outside_policy', {})) - knowledge.get('submitted', {}).keys():
                    pending.append(name)
            pending = pending or previous
            if len(pending) == 1:
                self.args.decision_task = pending[0]
        if self.args.knowledge_decision or self.args.decision_task:
            if self.stage != 'publish' or not self.args.knowledge_decision or self.args.decision_task not in self.ids:
                t.fail('게시 시 --decision-task와 --knowledge-decision으로 적용할 후보 작업을 지정하세요.')
        released = self.batch.get('released', [])
        self.default, self.origin = t.default()
        if self.origin and (self.git('remote', 'get-url', '--push', '--all', 'origin').stdout.splitlines()
                            != self.git('remote', 'get-url', '--all', 'origin').stdout.splitlines()):
            t.fail('origin 조회 URL과 게시 URL이 다릅니다.')
        policy = self.base / t.submission.POLICY
        self.api.no_symlink_path(policy)
        self.policy_sha256 = hashlib.sha256(policy.read_bytes()).hexdigest() if policy.is_file() else None
        self.head = self.tip('HEAD')
        self.shared = self.tip(self.ref)
        self.checkouts = {row.get('branch', row['worktree']): row for row in t.checkout_rows()}
        shared_work = self.checkouts.get(self.ref, {})
        self.work = Path(shared_work['worktree']) if shared_work else None
        if not t.clean(self.base) or (self.work and not t.clean(self.work)):
            t.fail('기준 또는 통합 checkout이 dirty 상태입니다.')
        if self.stage == 'integrate' and 'locked' in shared_work:
            t.fail('잠긴 통합 worktree를 보존합니다.')
        if any(row['branch'].casefold() == self.branch.casefold() for row in rows.values()):
            t.fail('다른 작업이 소유한 통합 브랜치입니다.')
        aliases = self.git('for-each-ref', '--format=%(refname)', 'refs/heads/').stdout.splitlines()
        if any(ref != self.ref and ref.casefold() == self.ref.casefold() for ref in aliases):
            t.fail('통합 브랜치의 실제 ref 대소문자를 확인하세요.')
        self.remote = t.remote_tip('refs/heads/' + self.default) if self.origin else None
        role = 'verify' if self.stage == 'recover' else self.stage
        self.members = {}
        for name in self.ids:
            if name in released:
                saved = self.batch['members'][name]
                if self.stage != 'publish' or saved['workers'].get(role) != self.args.actor:
                    t.fail('정리한 멤버는 배정된 게시 단계에서만 재개할 수 있습니다.')
                self.members[name] = saved
            elif name in rows:
                self.members[name] = self.member(rows[name], role)
            else:
                t.fail(f'{name}: 등록 또는 완료 기록이 없습니다.')
        if self.batch:
            for name, saved in self.batch['members'].items():
                current = self.members[name]
                if any(current[k] != v for k, v in saved.items() if k != 'workers'):
                    t.fail(f'{name}: 묶음의 인수·작업 자원이 변경되었습니다.')
                if not saved['workers'].items() <= current['workers'].items():
                    t.fail(f'{name}: 이미 배정된 세션이 변경되었습니다.')
            if (self.batch['origin'], self.batch['default'], self.batch['argv']) != (self.origin, self.default, self.argv):
                t.fail('묶음의 검증 명령·게시 대상이 변경되었습니다.')
        return rows

    def stage_receipts(self, rows):
        t = self.tasks
        final = self.batch.get('head')
        if final and final != self.head:
            t.fail('기록한 최종 기본 HEAD가 변경되었습니다.')
        if self.stage == 'integrate':
            if any(k != self.key and not b.get('published') for k, b in self.data['archive_batches'].items()):
                t.fail('진행 중인 다른 묶음의 통합·검증·게시를 먼저 마치세요.')
            pending = self.batch.get('next')
            if self.batch:
                allowed = {self.batch['tip']}
                if pending:
                    allowed.add(pending)
                if self.shared not in allowed or self.head not in (self.batch['base'], self.shared):
                    t.fail('통합 중 기본 또는 공유 브랜치가 이동했습니다.')
            elif self.shared and self.shared != self.head:
                t.fail('누적 통합을 시작할 때 공유 브랜치는 기준 HEAD에 있어야 합니다.')
            if any(k not in self.ids and r.get('archive', {}).get('state') == 'push_pending' for k, r in rows.items()):
                t.fail('다른 작업의 통합 HEAD 검증·게시가 대기 중입니다.')
        if self.stage in ('verify', 'publish') and not final:
            t.fail('묶음 통합 또는 게시 복구 후 독립 검증과 UAT를 확인하세요.')
        receipts = {}
        if self.stage in ('verify', 'recover'):
            receipts['uat'] = self.evidence(self.args.uat_evidence, 'UAT', self.head)
            if self.stage == 'recover':
                if not self.origin or self.remote != self.head:
                    t.fail('실제 origin 기본 ref와 현재 HEAD가 일치해야 게시를 복구할 수 있습니다.')
                proof = self.evidence(self.args.verification_evidence, '독립 검증', self.head)
                # CLI 검증 뒤 외부에서 push한 경우 기존 실행 기록과 외부 확인서를 함께 보존한다.
                field = 'verification_evidence' if 'argv' in self.batch.get('verification', {}) else 'verification'
                receipts[field] = proof
            elif self.batch.get('verifying'):
                receipts['verification'] = self.evidence(self.args.verification_evidence, '중단된 독립 검증', self.head)
        if self.args.reverify and (self.stage != 'verify' or self.batch.get('published')):
            t.fail('게시 전 verify 단계에서만 재검증할 수 있습니다.')
        if self.stage == 'verify' and not self.batch.get('verification') and 'verification' not in receipts:
            key = t.verification_key(self.base, self.argv, self.head)
            if key['reusable'] and not self.args.reverify:
                for name in self.ids:
                    accepted = rows[name]['archive']
                    if accepted['source'] == self.head and accepted.get('accept_verification') == dict(key, exit_code=0):
                        receipts['verification'] = dict(actor=self.args.actor, head=self.head, argv=self.argv,
                                                        result='passed', reused_from=name, tree=key['tree'])
                        break
        if self.stage == 'publish' and not self.batch.get('verification'):
            t.fail('최종 HEAD의 독립 검증과 사용자 UAT가 필요합니다.')
        if self.stage == 'publish' and self.origin and self.batch.get('published') and self.remote != final:
            t.fail('게시한 제품 SHA와 실제 origin 기본 ref가 다릅니다.')
        for name, proof in receipts.items():
            if name in self.batch and self.batch[name] != proof:
                t.fail('이미 기록한 최종 근거가 변경되었습니다.')
        return receipts

    def member_plans(self, rows, order):
        t = self.tasks
        released = self.batch.get('released', [])
        plans, actions = {}, {}
        held = {}
        for name in order:
            if name in released:
                actions[name] = '정리 완료'
                continue
            row = rows[name]
            state = row['archive']
            if self.stage != 'publish':
                actions[name] = dict(current=state['state'], next={'recover': 'submission_pending',
                                      'integrate': 'push_pending', 'verify': 'verified'}[self.stage],
                                     resources='작업 경로와 ref 보존')
                continue
            ref = self.members[name]['ref']
            resources = t.cleanup_resources(row)
            work = Path(resources['path'])
            children = [k for k, child in rows.items() if child.get('parent_task') == name]
            reason = None
            cleanup = '작업 경로·ref·등록 정리'
            if 'locked' in self.checkouts.get(ref, {}) or Path.cwd().resolve().is_relative_to(work):
                reason = '사용 중인 worktree'
            elif any(info.get('branch') != ref or Path(info['worktree']).resolve() != work
                     for info in resources['checkouts']):
                reason = '같은 경로 또는 ref를 사용하는 다른 worktree 보존'
            elif any(child not in self.ids or child in held for child in children):
                reason = '등록된 자식 작업 보존'
            elif self.args.retain_resources:
                host_released = (state['state'] == 'cleanup_pending' and state.get('host_cleanup_ready')
                                 and not children and not resources['exists'] and not resources['checkouts']
                                 and resources['local_tip'] is None)
                if host_released:
                    cleanup = '호스트 해제 확인 후 해당 작업의 원격 ref·등록 정리'
                else:
                    reason = '호스트 정리 대기'
            elif resources['exists']:
                if os.name != 'nt':
                    reason = '호스트 정리 대기'
                elif not windows_directories_idle(work):
                    reason = '사용 중이거나 점유를 확인할 수 없는 worktree'
            knowledge = state.get('knowledge', {})
            choice = self.args.knowledge_decision if name == self.args.decision_task else None
            decision = choice or (knowledge.get('decision') or {}).get('choice')
            if self.origin and set(knowledge.get('outside_policy', {})) - knowledge.get('submitted', {}).keys() and decision not in ('once', 'persist'):
                reason = '후보 공유 결정 대기'
            if reason:
                held[name] = reason
            planned = 'released'
            if reason:
                planned = 'submission_pending' if reason == '후보 공유 결정 대기' else 'cleanup_pending'
            actions[name] = dict(current=state['state'], next=planned, reason=reason or cleanup,
                                 worktree=str(work), ref=ref, remote=state.get('remote_task'))
            plans[name] = t.archive(member=row, registry=self.data, retain=bool(reason), choice=choice,
                                    approved_resources=resources)
        return plans, actions, held

    def run(self):
        t = self.tasks
        self.policy = t.archive_policy()
        rows = self.inspect()
        receipts = self.stage_receipts(rows)
        order = self.cleanup_order()
        plans, actions, held = self.member_plans(rows, order)
        final = self.batch.get('head')
        details = dict(stage=self.stage, actor=self.args.actor, members=self.members, actions=actions,
                       integration_branch=self.branch, integration_head=self.shared, integration_worktree=str(self.work or ''),
                       keep_integration_branch=True, default=self.default, head=self.head, origin=self.origin,
                       remote_head=self.remote, receipts=receipts, archive=self.batch, cleanup_order=order,
                       member_plans=plans, verify_command=self.argv, session_policy=self.policy,
                       reverify=self.args.reverify)
        if not self.api.require_apply(self.args, self.api.preview('archive-batch', details)):
            return
        if not self.batch:
            self.batch = dict(members=self.members, released=[], base=self.head, tip=self.shared,
                              default=self.default, origin=self.origin, argv=self.argv)
            self.data['archive_batches'][self.key] = self.batch
            for name in self.ids:
                rows[name]['archive']['batch'] = self.key
            t.save(self.data)
        else:
            self.batch['members'] = self.members
        if self.stage == 'integrate':
            if not final:
                self.integrate()
                self.batch['head'] = self.tip('HEAD')
                for name in self.ids:
                    rows[name]['archive'].update(integrated=self.batch['head'], state='push_pending')
                t.save(self.data)
            return
        if self.stage in ('verify', 'recover'):
            if (not self.batch.get('verification') or self.args.reverify) and 'verification' not in receipts and self.stage == 'verify':
                self.batch.pop('verification', None)
                self.batch['verifying'] = dict(actor=self.args.actor, head=final)
                t.save(self.data)
                try:
                    t.verify(self.base, self.argv, final)
                except (self.api.WorkflowError, OSError):
                    self.batch.pop('verifying')
                    t.save(self.data)
                    raise
                receipts['verification'] = dict(actor=self.args.actor, head=final, argv=self.argv, result='passed')
            self.batch.pop('verifying', None)
            self.batch.update(head=self.head, **receipts)
            for name in self.ids:
                state = rows[name]['archive']
                state.update(integrated=self.head, verified_head=self.head)
                if self.stage == 'recover':
                    self.batch['published'] = True
                    if state['state'] not in ('submission_pending', 'cleanup_pending'):
                        state['state'] = 'submission_pending'
                    state['product_status'] = 'pushed'
            t.save(self.data)
            return
        return self.publish(rows, order, held, plans)

    def publish(self, rows, order, held, plans):
        t = self.tasks
        final = self.batch['head']
        released = self.batch['released']
        if not self.batch.get('published'):
            if self.origin:
                t.publish(final, self.default)
                if t.remote_tip('refs/heads/' + self.default) != final:
                    t.fail('게시한 원격 기본 HEAD를 확인할 수 없습니다.')
            self.batch['published'] = True
            for name in self.ids:
                rows[name]['archive'].update(state='submission_pending',
                    product_status='pushed' if self.origin else 'integrated_locally')
            t.save(self.data)
        pending_submission = False
        for name in order:
            if name in released:
                continue
            row = rows[name]
            children = any(r.get('parent_task') == name for r in self.data['tasks'])
            choice = self.args.knowledge_decision if name == self.args.decision_task else None
            result = t.archive(member=row, registry=self.data, apply_member=True,
                               retain=name in held or children, choice=choice,
                               hold_reason=held.get(name) or ('등록된 자식 작업 보존' if children else None),
                               host_ready=held.get(name) == '호스트 정리 대기' and not children,
                               approved_resources=plans[name]['resources'])
            pending_submission |= result == 2
        return 2 if pending_submission else 0

    def integrate(self):
        # 병합 객체를 먼저 확정해 ref 이동과 체크포인트 사이에서 종료해도 같은 SHA로 재개한다.
        batch = self.batch
        for source in [batch['base'], *(item['source'] for item in self.members.values())]:
            old = batch['tip']
            if old and self.tasks.ancestor(source, old):
                continue
            new = batch.get('next')
            if not new:
                if not old or self.tasks.ancestor(old, source):
                    new = source
                else:
                    merge = self.git('merge-tree', '--write-tree', old, source, check=False)
                    if merge.returncode:
                        self.tasks.fail(f'누적 병합 실패: {source}\n{merge.stdout}{merge.stderr}')
                    tree = merge.stdout.strip()
                    new = self.git('commit-tree', tree, '-p', old, '-p', source,
                                   '-m', f'Merge {source} into {self.branch}').stdout.strip()
                batch['next'] = new
                self.tasks.save(self.data)
            actual = self.tip(self.ref)
            if actual != new:
                if actual != old:
                    self.tasks.fail('통합 ref가 변경되었습니다.')
                if self.work:
                    self.tasks.git(self.work, 'merge', '--ff-only', new)
                else:
                    self.git('update-ref', self.ref, new, old or '0' * len(new))
            batch['tip'] = new
            del batch['next']
            self.tasks.save(self.data)
        if self.tip('HEAD') != batch['tip']:
            if self.tip('HEAD') != batch['base']:
                self.tasks.fail('누적 통합 중 기준 HEAD가 변경되었습니다.')
            self.git('merge', '--ff-only', batch['tip'])
