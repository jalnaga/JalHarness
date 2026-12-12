"""표시한 최종 범위, 호스트 응답 및 단계별 실행 조건을 연결한다."""

from pathlib import Path, PureWindowsPath
import json
import os
import re
import subprocess
import sys
import tempfile
from uuid import uuid4

from . import changes, delivery, delivery_pr


def required(task):
    if task.get('final_approval_required'):
        return True
    # 이전 CLI가 실제 통합 또는 묶음 실행을 기록한 범위는 그 단계부터 재개한다.
    archive = task.get('archive', {})
    return not (archive.get('batch') or archive.get('pr_group')
                or archive.get('state') in ('push_pending', 'submission_pending', 'cleanup_pending'))


def host_argv(base):
    # 체크아웃 파일과 CLI 인자가 호스트 응답 출처를 선택할 수 없도록 한다.
    raw = changes.git_result(base, 'config', '--local', '--no-includes', '--get-all', 'jalharness.approvalHost')
    if raw.returncode == 1 and not raw.stdout:
        return installed_orca_host()
    if raw.returncode or len(raw.stdout.splitlines()) != 1:
        return None
    try:
        argv = json.loads(raw.stdout)
    except ValueError:
        return None
    if (not isinstance(argv, list) or not argv or not all(isinstance(v, str) and v for v in argv)
            or not Path(argv[0]).is_absolute() or (os.name == 'nt' and Path(argv[0]).suffix.lower() != '.exe')):
        return None
    return argv


def installed_orca_host():
    if os.name != 'nt' or not all(os.environ.get(name) for name in (
            'ORCA_AGENT_SESSION_ID', 'ORCA_STRUCTURED_SESSION', 'ORCA_AGENT_SESSION_SPAWN_TOKEN')):
        return None
    home = Path.home().resolve()
    executable = home / 'AppData/Local/Programs/orca/resources/bin/orca.exe'
    supplied = Path(os.environ.get('ORCA_CLI_COMMAND', ''))
    plugin = Path(__file__).resolve().parents[2]
    adapter = plugin / 'scripts/orca-codex-approval.py'
    installed = any(plugin.parent == home / f'.{host}/plugins/cache/jal-harness/jal-harness'
                    and (plugin / f'.{host}-plugin/plugin.json').is_file() for host in ('codex', 'claude'))
    if (not installed or not re.fullmatch(r'\d+\.\d+\.\d+(?:[+.-][a-zA-Z0-9.]+)?', plugin.name)
            or not supplied.is_absolute() or supplied.resolve() != executable
            or not executable.is_file() or executable.resolve() != executable
            or not adapter.is_file() or adapter.resolve() != adapter):
        return None
    return [sys.executable, '-E', '-s', '-B', str(adapter), str(executable), '--current-orca']


def uses_installed_orca(base):
    installed = installed_orca_host()
    return bool(installed and host_argv(base) == installed)


def observe_host(tasks, packet):
    return host_response(tasks.base, packet)[1]


def host_response(base, packet):
    argv = host_argv(base)
    if argv is None:
        return 'approval_host_unconfigured', {}
    try:
        result = subprocess.run(argv, cwd=base, input=json.dumps(packet, ensure_ascii=False).encode('utf-8'),
                                capture_output=True, check=True, timeout=30,
                                env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        response = json.loads(result.stdout)
        if isinstance(response, dict):
            return 'awaiting_user', response
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return 'approval_host_failed', {}


def waiting(current, session):
    if current.get('status') not in ('awaiting_user', 'approval_host_unconfigured', 'approval_host_failed'):
        return current
    status = current['status']
    return dict(current, next_action=dict(
        operation='show_final_approval' if status == 'awaiting_user' else 'connect_approval_host', session=session,
        request_id=current['request_id'], retry='final-approval',
        confirmation=f"JalHarness final {current['request_id']} {current['scope_sha256']} approve"))


def settings(tasks, preferred=None):
    choice = tasks.args.knowledge_decision
    paths = {key: sorted(set(getattr(tasks.args, 'persist_' + key[:-1], [])))
             for key in ('candidate_paths', 'evidence_paths')}
    notes = getattr(tasks.args, 'persist_note_candidates', False)
    if (any(paths.values()) or notes) and choice != 'persist':
        tasks.fail('지속 공유를 선택한 경우에만 표시할 정책 경로를 지정하세요.')
    coordinator = getattr(tasks.args, 'bundle_coordinator', None)
    if not choice and not coordinator and preferred:
        return preferred
    selection = dict(knowledge=choice, **paths)
    if notes:
        selection['note_candidates'] = True
    if coordinator is not None:
        if not coordinator.strip():
            tasks.fail('묶음 담당 코디네이터 세션을 확인하세요.')
        selection['bundle_coordinator'] = coordinator
    elif preferred and preferred.get('bundle_coordinator'):
        selection['bundle_coordinator'] = preferred['bundle_coordinator']
    return selection


def knowledge_decision(tasks, details, selection):
    from .archive_handoff import sharing_scope
    knowledge = sharing_scope(tasks, details)
    choice = selection['knowledge']
    pending = [item for item in knowledge['candidates'] if item['candidate_path'] not in
               knowledge['policy_approved'] and item['candidate_path'] not in knowledge['submitted']]
    if not details['origin'] or not details['central_enabled'] or not pending:
        if choice is not None:
            tasks.fail('최종 화면에 별도 공유 결정이 필요한 자료가 없습니다.')
        return None
    if not choice:
        return None
    decision = dict(choice=choice, targets=knowledge['targets'], candidates=pending)
    if choice == 'persist':
        old = knowledge['original_policy'] or {}
        if old and any(old.get(k) != v for k, v in knowledge['targets'].items()):
            tasks.fail('기존 지속 정책과 이번 제출 대상이 다릅니다.')
        policy = dict(old or knowledge['targets'])
        for key in ('candidate_paths', 'evidence_paths'):
            allowed = {path for item in pending for path in knowledge['outside_policy'][item['candidate_path']][key]}
            proposed = set(selection[key])
            if '.' in proposed or not proposed <= allowed:
                tasks.fail('최종 화면에 표시된 자료의 상위 경로만 지속 승인할 수 있습니다.')
            policy[key] = sorted(set(old.get(key, [])) | proposed)
        if selection.get('note_candidates'):
            if not any(knowledge['outside_policy'][item['candidate_path']].get('note_candidates') for item in pending):
                tasks.fail('최종 화면에서 표시한 확정 노트의 공유 종류를 확인하세요.')
            policy['note_candidates'] = True
        if details.get('handoff_items'):
            proposed_details = dict(details, knowledge=dict(details['knowledge'], original_policy=policy))
            missing = set(sharing_scope(tasks, proposed_details)['outside_policy'])
            unapproved = any(item['candidate_path'] in missing for item in pending)
        else:
            unapproved = any(any(tasks.missing_directories(item, policy).values()) for item in pending)
        if unapproved:
            tasks.fail('모든 자료에 해당하는 표시 경로를 선택하거나 이번만 공유·보류를 선택하세요.')
        decision['policy'] = policy
    return decision


def merge_method(tasks, product):
    if product:
        return 'pr-merge'
    value = tasks.git(tasks.base, 'config', '--get', 'jalharness.mergeMethod', check=False).stdout.strip()
    merge_ff = tasks.git(tasks.base, 'config', '--get', 'merge.ff', check=False).stdout.strip()
    method = value or {'false': 'no-ff', 'only': 'ff-only'}.get(merge_ff, 'merge')
    if method not in ('ff-only', 'merge', 'no-ff'):
        tasks.fail('프로젝트의 jalharness.mergeMethod 설정을 확인하세요.')
    return method


def scope(tasks, details, stage):
    from .archive_handoff import sharing_scope
    task = details['task']
    remote = details['origin']
    target = 'refs/heads/' + details['default']
    method = merge_method(tasks, details.get('product_pr'))
    pushes = (tasks.git(tasks.base, 'remote', 'get-url', '--push', '--all', 'origin').stdout.splitlines()
              if remote else [])
    fetches = (tasks.git(tasks.base, 'remote', 'get-url', '--all', 'origin').stdout.splitlines()
               if remote else [])
    if remote and (len(pushes) != 1 or pushes != fetches):
        tasks.fail('제품 원격의 읽기 및 push 대상이 일치해야 합니다.')
    knowledge = sharing_scope(tasks, details)
    acceptance = dict(actor=task['archive']['accepted_by'],
                      verification=task['archive']['accept_verification'], uat=details['uat'])
    if task['archive'].get('artifacts'):
        acceptance['artifacts'] = task['archive']['artifacts']
    return dict(task=task['task_id'], checkout=str(tasks.base), target_ref=target, remote=remote,
                remote_name='origin' if remote else None, push_url=pushes[0] if remote else None,
                merge_method=method, integration_role='integrate',
                integration_order=[member['task'] for member in details.get('pr_group') or [{'task': task['task_id']}]],
                stages=['integrate', 'verify', 'publish'] if stage == 'integrate' else ['publish'],
                base_sha=details['base_head'], remote_base_sha=details['remote_default_tip'],
                head_sha=details['source'], pr=details.get('product_pr'),
                acceptance=acceptance,
                push_ref=target if remote and not details.get('product_pr') else None,
                knowledge=dict(targets=knowledge['targets'], policy_sha256=details['policy_sha256'],
                               candidates=knowledge['candidates'], outside_policy=knowledge['outside_policy'],
                               submitted=knowledge['submitted'], enabled=details['central_enabled'] and bool(remote),
                               explicit=knowledge['explicit'],
                               material=details['local_material'], preserved=details['base_material']),
                cleanup=dict(worktree=details['resources'], local_branch='refs/heads/' + task['branch'],
                             auxiliary=details['auxiliary_resources'], retain=bool(details['retain_resources']),
                             subordinate_branches=[], remote_branch=(dict(ref='refs/heads/' + task['branch'],
                                                                         head=details['remote_task_tip'])
                                                                    if details['remote_task_tip'] else None),
                             remote_delete=False))


def pending(tasks, code, **fields):
    print(json.dumps(dict(status=code, **fields), ensure_ascii=False, indent=2))
    return 2


def management_scope(tasks, approved):
    # 제품 반영으로 별도 승인 대상인 관리 전용 커밋을 함께 게시하지 않는다.
    base, head = approved['remote_base_sha'], approved['head_sha']
    if not approved['remote_name'] or not base:
        return None
    history = f'{base}..{head}'
    commits = tasks.git(tasks.base, 'log', '--no-merges', '--format=%H%x00%s', history).stdout.splitlines()
    managed = set()
    for row in commits:
        sha, _, subject = row.partition('\0')
        if re.fullmatch(r'JalHarness managed update \d+\.\d+\.\d+ -> \d+\.\d+\.\d+', subject):
            managed.add(sha)
    version = '.jal-harness-version'
    prior = tasks.git(tasks.base, 'log', '--full-history', '--no-merges', '--format=%H', history, '--', version)
    for sha in set(prior.stdout.splitlines()) - managed:
        files = set(tasks.git(tasks.base, 'diff-tree', '--no-commit-id', '--name-only', '--no-renames',
                              '-r', '-z', sha).stdout.rstrip('\0').split('\0'))
        if not files <= {version, 'AGENTS.md', 'CLAUDE.md', '.gitattributes', '.gitignore', '.jal-harness/resolve.py',
                         '.ai_planning/templates/prd.md', '.ai_planning/templates/tasklist.md'}:
            continue
        versions = [tasks.git(tasks.base, 'show', f'{rev}:{version}', check=False).stdout.strip()
                    for rev in (sha + '^', sha)]
        if versions[0] != versions[1] and all(re.fullmatch(r'\d+\.\d+\.\d+', value) for value in versions):
            managed.add(sha)
    if managed:
        return dict(status='managed_update_approval_required', commits=sorted(managed), scope=approved,
                    next_action=dict(operation='separate_or_publish_managed_update', ref=approved['target_ref'],
                                     retry='final-approval'))


def proposal(tasks, details, action, previous_selection=None):
    observed = scope(tasks, details, action)
    selection = settings(tasks, previous_selection)
    if selection.get('bundle_coordinator') and not details.get('handoff_items'):
        tasks.fail('인계할 리드 확정 노트가 있을 때 묶음 담당 세션을 지정하세요.')
    outstanding = set(observed['knowledge']['outside_policy']) - observed['knowledge']['submitted'].keys()
    if observed['knowledge']['enabled'] and outstanding and not selection['knowledge']:
        return dict(status='knowledge_selection_required', scope=observed, choices=['once', 'persist', 'defer'])
    decision = knowledge_decision(tasks, details, selection)
    if action == 'integrate' and observed['remote_name'] and observed['remote_base_sha'] != observed['base_sha']:
        from managed_update import UpdateError, diagnosis_text, ref_diagnosis
        result = dict(status='base_ref_changed', scope=observed)
        try:
            diagnosis = ref_diagnosis(tasks.base, observed['target_ref'], observed['base_sha'],
                                       f"{observed['remote_name']} {observed['target_ref']}", observed['remote_base_sha'])
        except (UpdateError, OSError):
            diagnosis = None
        if diagnosis:
            result['managed_update'] = dict(diagnosis, message=diagnosis_text(diagnosis))
        return result
    if action == 'integrate' and not observed['pr'] and not allows_direct(tasks, observed):
        return dict(status='protected_or_unknown_target_pr_required', scope=observed)
    if action == 'integrate' and (managed := management_scope(tasks, observed)):
        return managed
    return dict(scope=observed, selection=selection, decision=decision)


def observe_response(tasks, current, session, consumed):
    status, reply = host_response(tasks.base, dict(current, action='final_approval', session=session,
                                                  status='awaiting_user'))
    current['status'] = status
    outcome = reply.get('decision')
    text, event = reply.get('text'), reply.get('event_id')
    if (reply.get('source') == 'human' and reply.get('session') == session
            and reply.get('request_id') == current['request_id'] and reply.get('scope_sha256') == current['scope_sha256']
            and reply.get('selection') == current['selection'] and outcome in ('approve', 'defer', 'reject')
            and isinstance(text, str) and text.strip() and isinstance(event, str) and event.strip()
            and event not in consumed):
        current.update(status={'approve': 'approved', 'defer': 'deferred', 'reject': 'rejected'}[outcome],
                       receipt=dict(event_id=event, text=text, session=session, decision=outcome, **{
                           key: reply[key] for key in ('host_message_id', 'thread_id', 'turn_id')
                           if isinstance(reply.get(key), str)}))
        return event
    return None


def issue(tasks, data, task, details, action):
    current = task.get('final_approval', {})
    selection = settings(tasks, current.get('selection'))
    if current.get('status') == 'approved' and selection == current['selection']:
        try:
            reconcile(tasks, details, action)
        except tasks.api.WorkflowError:
            approved = current['scope']
            if (action == 'integrate' and not approved['pr'] and details['base_head'] != approved['base_sha']
                    and details['source'] == approved['head_sha'] and tasks.ancestor(details['source'], details['base_head'])):
                return pending(tasks, 'manual_integration_evidence_required', task=task['task_id'], stage='integrate',
                               request_id=current['request_id'], target_ref=approved['target_ref'],
                               expected_parents=[approved['base_sha'], approved['head_sha']], actual_head=details['base_head'],
                               next_action=dict(operation='inspect_integration', actor=task['coordinator'],
                                                checkout=str(tasks.base)))
        else:
            print(json.dumps(current, ensure_ascii=False, indent=2))
            return
    grant = proposal(tasks, details, action, selection)
    if 'status' in grant:
        print(json.dumps(grant, ensure_ascii=False, indent=2))
        return 2
    digest = tasks.api.digest(grant)
    if current.get('status') == 'approved' and current.get('scope_sha256') == digest:
        return pending(tasks, 'approval_scope_verification_required', task=task['task_id'], stage=action,
                       request_id=current['request_id'], next_action=dict(operation='task-status',
                       actor=task['coordinator'], checkout=str(tasks.base)))
    if current.get('scope_sha256') != digest or (tasks.args.reopen and current.get('status') in ('deferred', 'rejected')):
        current = dict(request_id=str(uuid4()), scope_sha256=digest, status='awaiting_user', **grant)
        task['final_approval_required'] = True
        task['final_approval'] = current
        tasks.save(data)
    if current['status'] in ('awaiting_user', 'approval_host_unconfigured', 'approval_host_failed'):
        before = current['status']
        event = observe_response(tasks, current, task['coordinator'], data.get('final_approval_events', {}))
        if event:
            data.setdefault('final_approval_events', {})[event] = current['request_id']
        if event or before != current['status']:
            tasks.save(data)
    print(json.dumps(waiting(current, task['coordinator']), ensure_ascii=False, indent=2))
    return None if current['status'] == 'approved' else 2


def lead_packet(tasks, task, action):
    lead = tasks.stage_actor(task, 'integrate', tasks.archive_policy())
    return dict(action=action, task=task['task_id'], coordinator=task['coordinator'],
                worktree=task['worktree'], lead=lead, generation=task.get('integration_generation', 1),
                request_id=task.get('final_approval', {}).get('request_id'))


def stage_host_status(tasks, task, role, work, source):
    actor = tasks.args.actor
    # 외부의 기존 역할 등록은 유지하고, Orca 역할은 실제 세션과 대조한다.
    if not (role in task.get('orca_stage_roles', []) or actor.startswith('orca_session_id:')
            or (re.fullmatch(r'[0-9a-f-]{36}', actor) and uses_installed_orca(tasks.base))):
        return None
    packet = dict(action='stage_execution', session=actor, role=role, task=task['task_id'],
                  checkout=str(tasks.base), worktree=str(work), head=source)
    status, reply = host_response(tasks.base, packet)
    expected = {key: packet[key] for key in ('session', 'role', 'task', 'checkout', 'worktree', 'head')}
    if reply != dict(expected, status='confirmed'):
        return status if status != 'awaiting_user' else 'stage_session_pending'


def authorize_lead(tasks, task, grant):
    packet = lead_packet(tasks, task, 'lead_execution')
    packet['request_id'] = grant['request_id']
    packet['execution_session'] = next((os.environ[name] for name in (
        'ORCA_AGENT_SESSION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CLAUDE_CODE_SESSION_ID') if os.environ.get(name)), None)
    status, reply = host_response(tasks.base, packet)
    if (reply.get('status') != 'confirmed' or reply.get('session') != tasks.args.actor
            or reply.get('generation') != packet['generation'] or reply.get('request_id') != packet['request_id']):
        code = status if status != 'awaiting_user' else 'lead_session_pending'
        return tasks.stage_pending(task, 'integrate', code, request_id=packet['request_id'],
                                   generation=packet['generation'], execution_session=packet['execution_session'])


def cleanup_is_idle(tasks, task, grant, worktree):
    packet = dict(action='cleanup_observe', task=task['task_id'], request_id=grant['request_id'],
                  cleanup=grant['scope']['cleanup'])
    if worktree != packet['cleanup']['worktree']:
        packet['current_worktree'] = worktree
    reply = observe_host(tasks, packet)
    return (reply.get('status') == 'confirmed' and reply.get('request_id') == packet['request_id']
            and reply.get('cleanup') == packet['cleanup'] and reply.get('idle') is True)


def transfer(tasks):
    data = tasks.read()
    task = tasks.task(data)
    packet = lead_packet(tasks, task, 'lead_transfer')
    successor = tasks.args.successor
    if (not required(task) or tasks.args.actor != packet['coordinator']
            or not packet['lead'] or packet['generation'] != tasks.args.expected_generation
            or not successor.strip() or successor == packet['lead']
            or successor in task.get('workers', {}).values()):
        tasks.fail('기존 리드 소유권·세대와 새 세션을 확인하세요.')
    if task.get('archive', {}).get('state') != 'accepted':
        tasks.fail('아직 통합하지 않은 등록 작업만 통합 담당 리드를 인계할 수 있습니다.')
    reply = observe_host(tasks, dict(packet, successor=successor))
    if (reply.get('lead') != packet['lead'] or reply.get('generation') != packet['generation']
            or reply.get('status') != 'confirmed' or reply.get('prior_session') != 'exited'
            or reply.get('resumable') is not False or reply.get('editing_stopped') is not True
            or reply.get('successor') != successor or reply.get('worktree') != task['worktree']
            or not isinstance(reply.get('event_id'), str) or not reply['event_id'].strip()):
        return pending(tasks, 'lead_session_pending', task=task['task_id'], generation=packet['generation'])
    task.setdefault('workers', {})['integrate'] = successor
    task['integration_generation'] = packet['generation'] + 1
    task.setdefault('integration_transfers', []).append(dict(previous=packet['lead'], successor=successor,
                                                           generation=task['integration_generation'],
                                                           event_id=reply['event_id']))
    tasks.save(data)
    print(json.dumps(task['integration_transfers'][-1], ensure_ascii=False))


def manual_integration(tasks, approved, head):
    """승인된 fast-forward 결과 또는 정확한 부모와 병합 트리만 승계한다."""
    base, source = approved['base_sha'], approved['head_sha']
    if (head == base or approved['pr']
            or tasks.git(tasks.base, 'symbolic-ref', 'HEAD').stdout.strip() != approved['target_ref']
            or tasks.git(tasks.base, 'rev-parse', approved['target_ref']).stdout.strip() != head
            or not tasks.clean(tasks.base)):
        return False
    if head == source:
        return approved['merge_method'] != 'no-ff' and tasks.ancestor(base, source)
    if approved['merge_method'] == 'ff-only':
        return False
    parents = tasks.git(tasks.base, 'show', '-s', '--format=%P', head).stdout.split()
    if parents != [base, source]:
        return False
    objects = tasks.git(tasks.base, 'rev-parse', '--path-format=absolute', '--git-path', 'objects').stdout.strip()
    # 미리보기와 상태 조회에서는 계산한 트리를 저장소 객체 경로에 쓰지 않는다.
    with tempfile.TemporaryDirectory(prefix='jal-manual-merge-') as scratch:
        expected = tasks.git(tasks.base, 'merge-tree', '--write-tree', base, source, check=False,
                             env_overrides=dict(GIT_OBJECT_DIRECTORY=scratch,
                                                GIT_ALTERNATE_OBJECT_DIRECTORIES=json.dumps(objects, ensure_ascii=False)))
    return expected.returncode == 0 and (expected.stdout.splitlines() or [None])[0] == tasks.git(
        tasks.base, 'rev-parse', head + '^{tree}').stdout.strip()


def reconcile(tasks, details, action, grant=None):
    task = details['task']
    if grant is None:
        grant = task.get('final_approval', {})
    if grant.get('status') != 'approved' or grant.get('receipt', {}).get('decision') != 'approve':
        tasks.fail('최종 사용자 확인 대기: 코디네이터가 final-approval을 조회하세요.')
    if not task.get('portfolio') and grant['receipt'].get('session') != task['coordinator']:
        tasks.fail('등록된 코디네이터의 사용자 승인 영수증을 확인할 수 없습니다.')
    approved = grant['scope']
    if tasks.api.digest({k: grant[k] for k in ('scope', 'selection', 'decision')}) != grant['scope_sha256']:
        tasks.fail('기록한 최종 승인 범위를 확인할 수 없습니다.')
    stage = approved['stages'][0]
    current = scope(tasks, details, stage)
    if 'explicit' not in approved['knowledge']:
        current['knowledge'].pop('explicit', None)
    state = task['archive']
    if action == 'integrate':
        if stage != 'integrate':
            tasks.fail('현재 승인은 게시만 허용합니다.')
        error = tasks.acceptance_error(task, Path(task['worktree']), details['source'], details['verify_command'])
        if error:
            tasks.fail('인수 근거 변경: ' + json.dumps(error, ensure_ascii=False))
        intent = state.get('integration_intent') or {}
        if intent.get('base') == approved['base_sha'] and current['base_sha'] == intent.get('result'):
            if intent.get('recovered') and current['remote_base_sha'] == intent['result']:
                current['remote_base_sha'] = approved['remote_base_sha']
            current['base_sha'] = approved['base_sha']
        elif not intent and manual_integration(tasks, approved, current['base_sha']):
            details['recovered_integration'] = current['base_sha']
            if current['remote_base_sha'] == current['base_sha']:
                current['remote_base_sha'] = approved['remote_base_sha']
            current['base_sha'] = approved['base_sha']
        if approved['pr'] and intent and current['remote_base_sha'] != approved['remote_base_sha']:
            if current['pr']:
                current['pr']['observed_target'] = approved['pr']['observed_target']
            current['remote_base_sha'] = approved['remote_base_sha']
        if current != approved:
            tasks.fail('최종 승인 이후 작업 범위가 바뀌었습니다. 변경된 범위를 다시 확인하세요.')
        recovered = details.get('recovered_integration') or (intent.get('result') if intent.get('recovered') else None)
        already_remote = recovered and details['remote_default_tip'] == recovered
        if not already_remote and management_scope(tasks, approved):
            tasks.fail('제품 이력에 관리 업데이트 커밋이 포함되어 있습니다. 관리 변경을 분리하거나 별도 승인 후 반영하세요.')
        if not already_remote and not approved['pr'] and not allows_direct(tasks, approved):
            tasks.fail('현재 기본 브랜치에 직접 반영할 수 없습니다. 프로젝트의 PR 정책을 확인하세요.')
    elif action == 'publish':
        invariant = ('task', 'checkout', 'target_ref', 'remote', 'remote_name', 'push_url',
                     'merge_method', 'head_sha', 'push_ref', 'acceptance')
        if any(current[k] != approved[k] for k in invariant):
            tasks.fail('최종 승인 이후 제품 게시 범위가 바뀌었습니다.')
        if state['state'] == 'push_pending' and current['remote_base_sha'] not in (
                approved['remote_base_sha'], state['integrated']):
            tasks.fail('승인한 원격 기본 SHA가 변경되었습니다. 원본을 보존합니다.')
        if (state['state'] == 'push_pending' and current['remote_base_sha'] != state['integrated']
                and management_scope(tasks, approved)):
            tasks.fail('게시할 제품 이력에 승인 범위 밖 관리 업데이트 커밋이 있습니다.')
        original, actual = approved['knowledge'], current['knowledge']
        policy_sha = original['policy_sha256']
        decision = grant['decision'] or {}
        permitted = {policy_sha}
        if decision.get('choice') == 'persist':
            permitted.add(tasks.api.digest(decision['policy']))
        if (actual['targets'] != original['targets'] or actual['candidates'] != original['candidates']
                or actual['policy_sha256'] not in permitted or actual['material'] != original['material']
                or any(actual['submitted'].get(k) != v for k, v in original['submitted'].items())):
            tasks.fail('최종 승인 이후 게시할 자료가 바뀌었습니다. 남은 범위를 다시 확인하세요.')
        old_cleanup, new_cleanup = approved['cleanup'], current['cleanup']
        if any(old_cleanup[key] != new_cleanup[key] for key in ('local_branch', 'retain', 'remote_delete')):
            tasks.fail('최종 승인 이후 정리 범위가 바뀌었습니다.')
        external_cleanup = (task.get('editing_released') and state.get('handoff')
                            and not new_cleanup['worktree']['exists'])
        if state['state'] != 'cleanup_pending' and not external_cleanup and old_cleanup != new_cleanup:
            changed = ', '.join(k for k in old_cleanup if old_cleanup[k] != new_cleanup[k])
            tasks.fail('최종 승인 이후 작업 자원이 바뀌었습니다: ' + changed)
        if state['state'] == 'cleanup_pending' or external_cleanup:
            old_work, new_work = old_cleanup['worktree'], new_cleanup['worktree']
            if (any(entry not in old_cleanup['auxiliary'] for entry in new_cleanup['auxiliary'])
                    or any(entry not in old_work['checkouts'] for entry in new_work['checkouts']
                           if Path(entry['worktree']).name not in state.get('cleanup_moves', []))
                    or new_work['local_tip'] not in (None, old_work['local_tip'])
                    or (new_work['path'] != old_work['path']
                        and Path(new_work['path']).name not in state.get('cleanup_moves', []))):
                tasks.fail('최종 승인 이후 정리 자원이 추가되거나 변경되었습니다.')
    return grant


def refresh_knowledge(tasks, reader, prior, state, items, policy, task_id, other_tasks):
    """보존한 기준 checkout의 바뀐 자료만 새 확인 대상으로 올린다."""
    completed = prior['submitted']
    saved = {item['candidate_path']: item for item in prior['candidates']}
    finished = [saved[path] for path in completed]
    tasks.check_pinned(reader, dict(prior, candidates=finished), items)
    if not state.get('preserved_material') and not state.get('product_status'):
        return prior, set()
    base_items = tasks.discover(reader, [tasks.submission.OUTBOX + '/' + task_id], prior['explicit'], policy)
    copied = set()
    remaining = dict(items)
    for path, item in base_items.items():
        if path not in completed and path in items and items[path] == saved.get(path) and item != items[path]:
            old_files = {v['path']: v['sha256'] for v in items[path]['evidence_files']}
            new_files = {v['path']: v['sha256'] for v in item['evidence_files']}
            copied.update(path for path in old_files | new_files if old_files.get(path) != new_files.get(path))
            if item['candidate_sha256'] != items[path]['candidate_sha256']:
                copied.add(path)
            remaining.pop(path)
    refreshed = tasks.knowledge_scope(reader, dict(candidates=finished), remaining, prior['explicit'], policy,
                                      task_id, other_tasks)
    refreshed['submitted'] = completed
    if refreshed['candidates'] == prior['candidates']:
        return prior, set()
    return refreshed, copied


def local_remote(origin, base):
    if origin.startswith('file://'):
        return True
    path = Path(origin)
    if ':' in origin and not PureWindowsPath(origin).drive:
        return False
    return (base / path).is_dir()


def allows_direct(tasks, approved):
    remote = approved['push_url']
    if not remote or local_remote(remote, tasks.base):
        return True
    try:
        repository = delivery.repository(remote)
        branch = approved['target_ref'].removeprefix('refs/heads/')
        from urllib.parse import quote
        result = json.loads(delivery_pr.gh(tasks.base, 'api', '--hostname', 'github.com',
                                          f'repos/{repository}/branches/{quote(branch, safe="")}'))
        return (result.get('protected') is False and result.get('name') == branch
                and result.get('commit', {}).get('sha') == approved['remote_base_sha'])
    except delivery_pr.REMOTE_ERRORS:
        return False


def observe_status(tasks, task):
    grant = task.get('final_approval') or {}
    phase = task.get('archive', {}).get('state')
    if task.get('portfolio'):
        return dict(status='portfolio_confirmation', phase=phase, **task['portfolio'])
    if not grant:
        return dict(status='confirmation_required' if phase == 'accepted' else 'acceptance_pending', phase=phase)
    result = dict(status=grant['status'], request_id=grant['request_id'], phase=phase)
    if phase != 'accepted':
        return result
    scope = grant['scope']
    state = task['archive']
    refs = {scope['target_ref']: [scope['base_sha'], (state.get('integration_intent') or {}).get('result')],
            'refs/heads/' + task['branch']: [scope['head_sha']]}
    for ref, expected in refs.items():
        actual = tasks.git(tasks.base, 'rev-parse', '--verify', ref, check=False).stdout.strip()
        if actual not in expected:
            if (grant['status'] == 'approved' and ref == scope['target_ref'] and actual
                    and manual_integration(tasks, scope, actual)):
                result.update(status='manual_integration_recovery_ready', integrated_sha=actual)
                continue
            return dict(result, status='scope_changed', ref=ref, observed_sha=actual or None)
    return result


def apply_ref(tasks, target, base, result):
    """기록한 결과로 checkout을 준비하고 기본 ref의 이전 SHA를 비교해 갱신한다."""
    if base == result:
        return
    if (tasks.git(tasks.base, 'symbolic-ref', 'HEAD').stdout.strip() != target
            or tasks.git(tasks.base, 'rev-parse', target).stdout.strip() != base):
        tasks.fail('통합 직전 승인 대상 checkout 또는 ref가 바뀌었습니다.')
    if not prepared_index(tasks, result):
        if not tasks.clean(tasks.base):
            tasks.fail('기준 checkout에 미커밋 자료가 있습니다.')
        tasks.git(tasks.base, 'read-tree', '-u', '-m', base, result)
        if not prepared_index(tasks, result):
            tasks.fail('준비한 통합 결과와 index/worktree가 일치하지 않습니다.')
    tasks.git(tasks.base, 'update-ref', '--no-deref', '-m', 'JalHarness approved integration', target, result, base)


def prepared_index(tasks, result):
    return (tasks.git(tasks.base, 'diff-files', '--quiet', check=False).returncode == 0
            and not tasks.git(tasks.base, 'ls-files', '--others', '--exclude-standard').stdout
            and tasks.git(tasks.base, 'diff-index', '--cached', '--quiet', result, '--', check=False).returncode == 0)


def integrate_local(tasks, approved, state, checkpoint, recovered=None):
    base, head = approved['base_sha'], approved['head_sha']
    target = approved['target_ref']
    intent = state.get('integration_intent')
    if recovered:
        if not manual_integration(tasks, approved, recovered):
            tasks.fail('수동 병합 결과가 승인 대상과 달라졌습니다.')
        intent = dict(base=base, source=head, method=approved['merge_method'], result=recovered, recovered=True)
        state['integration_intent'] = intent
        checkpoint('accepted')
    if not intent or intent.get('base') != base or intent.get('source') != head or intent.get('method') != approved['merge_method']:
        method = approved['merge_method']
        if tasks.ancestor(head, base):
            result = base
        elif method != 'no-ff' and tasks.ancestor(base, head):
            result = head
        else:
            if method == 'ff-only':
                tasks.fail('프로젝트의 fast-forward 조건을 충족하지 못했습니다.')
            tree = tasks.git(tasks.base, 'merge-tree', '--write-tree', base, head).stdout.splitlines()[0]
            result = tasks.git(tasks.base, 'commit-tree', tree, '-p', base, '-p', head,
                               '-m', 'Merge ' + state['source']).stdout.strip()
        intent = dict(base=base, source=head, method=method, result=result)
        state['integration_intent'] = intent
        checkpoint('accepted')
    current = tasks.git(tasks.base, 'rev-parse', target).stdout.strip()
    if current != intent['result']:
        apply_ref(tasks, target, base, intent['result'])
    if not tasks.clean(tasks.base) or tasks.git(tasks.base, 'rev-parse', target).stdout.strip() != intent['result']:
        tasks.fail('실제 기본 SHA 또는 checkout이 승인된 통합 결과와 다릅니다.')
    state['integrated'] = intent['result']
    checkpoint('push_pending')


def merge_pr(tasks, product, approved, state, checkpoint):
    work = product['worktree']
    identity = (product['repository'], product['target_branch'], product['feature_branch'])
    source, base = approved['head_sha'], approved['remote_base_sha']
    number = approved['pr']['number']

    def observe(action='final_observe'):
        result = delivery_pr.call(work, action, *identity, number=number, head_sha=source, base_sha=base)
        return delivery_pr.check(result, *identity, number, source)

    observed = observe()
    if observed['state'] == 'merged':
        if not state.get('integration_intent') or observed.get('base_sha') != base:
            tasks.fail('이 작업의 승인된 병합 요청과 원격 PR 병합 기록이 일치하지 않습니다.')
        return observed
    if observed['state'] != 'open' or observed['draft'] or observed.get('base_sha') != base:
        tasks.fail('승인된 기본 SHA·소스 SHA의 열린 PR을 확인할 수 없습니다.')
    if observed.get('required_reviews_satisfied') is not True:
        tasks.fail('필수 PR 리뷰 대기')
    if observed.get('required_checks_satisfied') is not True:
        tasks.fail('승인된 PR SHA의 필수 CI 대기')
    if observed.get('atomic_pair') is not True or observed.get('mergeable') is not True:
        tasks.fail('호스트가 승인된 기본 SHA·소스 SHA를 병합 시점에 함께 검증할 때까지 대기합니다.')
    state['integration_intent'] = dict(base=base, source=source, method='pr-merge', number=number)
    checkpoint('accepted')
    result = observe('final_merge')
    if result['state'] != 'merged' or result.get('base_sha') != base:
        tasks.fail('실제 PR 병합 상태를 확인한 뒤 같은 작업을 재개하세요.')
    return result
