"""검토 이력과 exact head가 확인된 중앙 임시 ref만 조건부 삭제한다."""
from collections import Counter, defaultdict
import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace


def load(name):
    spec = importlib.util.spec_from_file_location('jal_cleanup_' + name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


submission = load('knowledge_submission')
SUBMISSION = re.compile(r'jal-harness/submission/([a-z][a-z0-9-]*)/([a-f0-9]{64})')
PROMOTION = re.compile(r'jal-harness/promotion/[A-Za-z0-9_.-]+')
PR_FIELDS = submission.PR_FIELDS + ',isCrossRepository'


def pr_response(raw, *, many):
    """PR 목록이나 단건 응답의 구조 오류는 전체 조회 실패로 처리한다."""
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ValueError('PR 조회 응답이 올바른 JSON이 아닙니다.') from error
    rows = data if many else [data]
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get('headRefName'), str)
            and isinstance(row.get('url'), str) and type(row.get('number')) is int
            and isinstance(row.get('state'), str) for row in rows):
        raise ValueError('PR 조회 응답 형식이 잘못되었습니다.')
    return data


class Cleanup(submission.Submission):
    def __init__(self, args, api, central, marker):
        self.api, self.args, self.project = api, args, central
        origin = self.git(central, 'config', '--get', 'remote.origin.url').stdout.strip()
        self.central_url = api.checked_remote(origin)
        self.central_repo = self.github_repo(self.central_url)
        self.central_id = marker['id']
        self.aliases = defaultdict(list)
        self.source_attempts = {}
        for mapping in args.project_remote_alias:
            if mapping.count('=') != 1:
                self.fail('프로젝트 원격 별칭은 OLD=NEW 형식이어야 합니다.')
            old, new = (api.checked_remote(url) for url in mapping.split('='))
            old_id, new_id = self.repository_id(old), self.repository_id(new)
            if self.repository_id(self.central_url) in (old_id, new_id):
                self.fail('프로젝트 원격 별칭에 중앙 저장소를 사용할 수 없습니다.')
            if new not in self.aliases[old_id]:
                self.aliases[old_id].append(new)

    def manifest_target_matches(self, key, actual, expected):
        if key == 'central_remote':
            return self.repository_id(actual) == self.repository_id(expected)
        return super().manifest_target_matches(key, actual, expected)

    def check_bundle_scope(self, manifest):
        # 중앙에는 프로젝트의 현지 제출 정책이 없다. 접수 당시 경로와 Git blob을 대조한다.
        for entry in manifest['evidence_files']:
            self.relative(entry['source_path'])

    def source_repository(self, root, source):
        attempts = []
        self.source_attempts[self.branch] = attempts
        endpoints = [self.project_url, *self.aliases.get(self.repository_id(self.project_url), [])]
        for i, url in enumerate(endpoints):
            attempt = dict(remote=url, alias=i > 0)
            attempts.append(attempt)
            try:
                project = self.fetch_source(url, root / f'source-{i}', source)
            except self.api.WorkflowError as error:
                attempt['error'] = str(error)
                continue
            attempt['source_commit'] = source
            return project
        self.fail(f'출처 커밋 {source} 확보 실패: ' + ', '.join(a['remote'] + ' (' + a['error'] + ')' for a in attempts))

    def command_failure(self, argv, message):
        # 계획에 임시 clone 경로·진행률·현지화된 stderr가 들어가지 않게 한다.
        if argv[0] == 'git':
            parts = iter(argv[1:])
            for part in parts:
                if part in ('-C', '-c'):
                    next(parts)
                else:
                    cause = message.casefold()
                    for token, reason in (('not our ref', '출처 객체 없음'), ('unadvertised object', '객체 fetch 거부'),
                                          ('authentication failed', '인증 실패'), ('permission denied', '권한 거부'),
                                          ('repository not found', '원격 저장소 없음'), ('could not resolve host', '호스트 확인 실패'),
                                          ("couldn't find remote ref", '원격 ref 없음'), ('stale info', '예상 tip 변경')):
                        if token in cause:
                            return f'Git {part} 실패 ({reason})'
                    return f'Git {part} 실패'
        return ' '.join(argv[:3]) + ' 실패'

    def list_prs(self, branch=None):
        argv = ['gh', 'pr', 'list', '--repo', self.central_repo, '--state', 'all']
        if branch:
            argv.extend(['--head', branch])
        return pr_response(self.execute([*argv, '--limit', '100', '--json', PR_FIELDS]).stdout, many=True)

    def relevant_prs(self, refs, reviews, kept):
        rows = self.list_prs()
        if len(rows) < 100:
            return rows
        # 전역 조회 한도에 도달하면 정리 대상 ref와 공유 승격의 제출 PR을 각각 조회한다.
        collected = {}
        def collect(branch):
            if branch in collected:
                return
            result = self.list_prs(branch)
            if len(result) >= 100:
                kept[branch] = 'ref별 PR 조회 한도에 도달했습니다.'
                collected[branch] = []
            else:
                collected[branch] = [pr for pr in result if pr['headRefName'] == branch]

        for ref in sorted(refs):
            branch = ref.removeprefix('refs/heads/')
            if SUBMISSION.fullmatch(branch) or PROMOTION.fullmatch(branch):
                collect(branch)
        promotion_numbers = {str(pr['number']) for branch, group in collected.items()
                             if PROMOTION.fullmatch(branch) for pr in group}
        for review in reviews:
            if any(self.pull_number(link['pr_url']) in promotion_numbers for link in review['promotions']):
                _, project, digest = review['candidate_id'].split(':')
                collect(f'jal-harness/submission/{project}/{digest}')
        return [pr for group in collected.values() for pr in group]

    def verify_submission_pr(self, repo, base, pr, match, reviews):
        project_id, digest = match.groups()
        self.branch = pr['headRefName']
        prefix = f'.ai_planning/knowledge/inbox/{project_id}/{digest}'
        self.pr_identity(pr, branch=self.branch, marker=f'jal-harness:{project_id}:{digest}')
        head = self.exact_head(repo, pr)
        manifest = self.object(self.regular_blob(repo, head, prefix + '/manifest.json'), 'manifest')
        self.project_url = self.api.checked_remote(manifest.get('project_remote'))
        if self.repository_id(self.project_url) == self.repository_id(self.central_url):
            self.fail('프로젝트 출처와 중앙 원격이 같습니다.')
        self.targets = dict(schema_version=1, project_id=project_id, central_id=self.central_id,
                            central_remote=self.central_url, project_remote=self.project_url)
        path = self.relative(manifest.get('candidate_path'))
        candidate = self.status_candidate(repo, pr, dict(candidate_path=path, candidate_sha256=digest))
        self.verified_submission(repo, pr, candidate)
        merge = self.merge_oid(pr)
        if self.git(repo, 'merge-base', '--is-ancestor', merge, base, check=False).returncode:
            self.fail('접수 merge가 중앙 기본 이력에 없습니다.')
        review = self.select_review(reviews, self.identity(digest), head)
        if review is None or not review.get('reason'):
            self.fail('기본 이력의 검토 결정·이유가 없습니다.')
        for relative in (prefix + '/candidate.json', prefix + '/manifest.json', *[e['bundle_path'] for e in manifest['evidence_files']]):
            if self.regular_blob(repo, head, relative) != self.regular_blob(repo, base, relative):
                self.fail('기본 이력의 접수 자료가 원본과 다릅니다.')
        return review

    def merge_oid(self, pr):
        merge = pr.get('mergeCommit')
        if not isinstance(merge, dict):
            self.fail('병합 커밋의 이력을 확인할 수 없습니다.')
        return self.full_sha(merge.get('oid'))

    def verify_promotion_pr(self, repo, base, listed, reviews, verified):
        self.pr_identity(listed)
        number = str(listed['number'])
        result = self.execute(['gh', 'pr', 'view', number, '--repo', self.central_repo, '--json', PR_FIELDS])
        pr = pr_response(result.stdout, many=False)
        self.pr_identity(pr, branch=listed['headRefName'])
        head = self.exact_head(repo, pr)
        if (str(pr['number']) != number or pr['state'] != 'MERGED' or pr.get('isCrossRepository')
                or head != listed.get('headRefOid')):
            self.fail('승격 PR의 소유·병합·head가 조회한 ref와 다릅니다.')
        members = set()
        for review in reviews:
            for link in review['promotions']:
                if self.pull_number(link['pr_url']) == number:
                    if link['head_sha'] != head:
                        self.fail('승격 PR의 검토 head와 현재 head가 다릅니다.')
                    members.add((review['candidate_id'], review['submission_head']))
        if not members:
            self.fail('기본 이력에 이 승격 PR의 검토 연결이 없습니다.')
        payload = [dict(candidate_id=cid, head_sha=oid) for cid, oid in sorted(members)]
        marker = 'jal-harness-promotion:' + submission.sha(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode())
        self.pr_identity(pr, marker=marker)
        merge = self.merge_oid(pr)
        for cid, oid in sorted(members):
            review = verified.get((cid, oid))
            if review is None:
                self.fail(f'승격에 연결된 제출의 exact head를 검증할 수 없습니다: {cid}')
            links = [link for link in review['promotions'] if self.pull_number(link['pr_url']) == number]
            if not links or any(link['head_sha'] != head for link in links):
                self.fail(f'현재 검토 사슬과 승격 head의 연결이 다릅니다: {cid}')
            self.pr_identity(pr, marker=cid)
            for link in links:
                self.reflected_documents(repo, merge, link['documents'], cid, base)


def run(args, namespace):
    api = SimpleNamespace(**namespace)
    central, marker, _, _ = api.central_state(args.central)
    helper = Cleanup(args, api, central, marker)
    if helper.git(central, 'status', '--porcelain', '--untracked-files=all').stdout.strip():
        helper.fail('중앙 현지 변경이 있어 검증·정리를 보류합니다.')
    current = helper.git(central, 'rev-parse', 'HEAD').stdout.strip()
    local_refs = helper.git(central, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/').stdout
    integrity = load('knowledge_check').Checker(SimpleNamespace(central=str(central), base=None, candidate=None), api).run()
    if integrity['failures']:
        helper.fail('중앙 자료·문서 무결성 실패: 임시 ref와 근거를 보존합니다.')
    with helper.scratch() as root:
        repo = helper.clone(helper.central_url, root / 'central')
        base = helper.git(repo, 'rev-parse', 'refs/remotes/origin/HEAD').stdout.strip()
        if current != base:
            helper.fail('중앙 기준 checkout이 원격 기본 이력과 다릅니다.')
        default = helper.git(repo, 'symbolic-ref', 'refs/remotes/origin/HEAD').stdout.strip().removeprefix('refs/remotes/origin/')
        refs_raw = helper.execute(['git', 'ls-remote', helper.central_url, 'refs/heads/*']).stdout
        refs = {ref: head for head, ref in (line.split() for line in refs_raw.splitlines())}
        reviews_raw = helper.regular_blob(repo, base, '.ai_planning/knowledge/inbox.md').decode('utf-8')
        reviews = [helper.object(match[1], '검토 이력') for match in re.finditer(r'<!-- jal-harness-review (.*?) -->', reviews_raw)]
        kept, deletions, verified = {}, {}, {}
        prs = helper.relevant_prs(refs, reviews, kept)
        counts = Counter(pr['headRefName'] for pr in prs)
        checked_out = helper.git(central, 'worktree', 'list', '--porcelain').stdout.splitlines()
        local = dict(row.split() for row in local_refs.splitlines())
        # 제출 검증을 먼저 완료해야 여러 후보가 공유하는 승격 ref도 판정할 수 있다.
        for pattern in (SUBMISSION, PROMOTION):
            for pr in prs:
                branch = pr['headRefName']
                match = pattern.fullmatch(branch)
                if not match or branch in kept:
                    continue
                ref = 'refs/heads/' + branch
                try:
                    if counts[branch] != 1 or pr['state'] != 'MERGED' or pr.get('isCrossRepository'):
                        helper.fail('다른 PR이 사용 중이거나 중앙 소유의 병합 PR이 아닙니다.')
                    if ref in refs and refs[ref] != pr.get('headRefOid'):
                        helper.fail('현재 원격 tip과 검토한 PR head가 다릅니다.')
                    if pattern == SUBMISSION:
                        review = helper.verify_submission_pr(repo, base, pr, match, reviews)
                        verified[review['candidate_id'], review['submission_head']] = review
                    else:
                        helper.verify_promotion_pr(repo, base, pr, reviews, verified)
                    if ref not in refs:
                        continue
                    if branch == default or 'branch ' + ref in checked_out or local.get(ref, refs[ref]) != refs[ref]:
                        helper.fail('기본 브랜치·사용 중인 worktree 또는 다른 현지 tip을 보존합니다.')
                    deletions[branch] = refs[ref]
                except api.WorkflowError as error:
                    kept[branch] = str(error)
        for ref in refs:
            branch = ref.removeprefix('refs/heads/')
            if (SUBMISSION.fullmatch(branch) or PROMOTION.fullmatch(branch)) and branch not in deletions:
                kept.setdefault(branch, '이 ref에 연결된 중앙 PR을 확인할 수 없습니다.')
        details = dict(central=str(central), central_remote=helper.central_url, head=current, refs=refs,
                       local_refs=local_refs, prs=prs, check_sha256=integrity['check_sha256'], delete=deletions,
                       kept=kept, project_remote_aliases=args.project_remote_alias, source_attempts=helper.source_attempts)
        plan = api.preview('knowledge-cleanup', details)
        if not api.require_apply(args, plan):
            return
        checked_out = helper.git(central, 'worktree', 'list', '--porcelain').stdout.splitlines()
        for branch, head in deletions.items():
            ref = 'refs/heads/' + branch
            if 'branch ' + ref in checked_out:
                helper.fail('다른 worktree가 사용 중인 임시 ref입니다.')
            helper.git(central, 'push', '--force-with-lease=' + ref + ':' + head, helper.central_url, ':' + ref)
            observed = helper.git(central, 'rev-parse', '--verify', ref, check=False)
            if observed.returncode == 0 and observed.stdout.strip() == head:
                helper.git(central, 'update-ref', '-d', ref, head)
        print('[OK] 검증된 중앙 임시 ref를 정리하고 기본 검토 이력을 보존했습니다.')
