"""지속 승인 범위 안에서 후보·근거를 제출하고 원격 PR로 재시도를 조정한다."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import tempfile
from types import SimpleNamespace
from urllib.parse import urlsplit


POLICY = ".jal-harness/submission-policy.json"
RECORDS = ".jal-harness/submissions"
OUTBOX = ".ai_planning/knowledge/outbox"
DISCOVERY = ".jal-harness/submission-discovery.json"
ARCHIVE = ".jal-harness/submission-archive"
PR_FIELDS = "number,url,state,title,body,headRefName,headRefOid,baseRefOid,baseRefName,mergedAt,mergeCommit"
REVIEW_DECISIONS = ("accepted", "held", "rejected", "duplicate", "revision_requested")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def select_review(reviews, candidate_id, head, fail, *, bundle_member=None):
    """명시적 검토 사슬은 배치 순서 대신 유일한 leaf를 선택한다.

    submission-status와 knowledge-check가 같은 판정을 쓰도록 공용 함수로 둔다.
    fail은 메시지를 받아 예외를 일으키는 호출 가능 객체다.
    """
    relevant = [r for r in reviews if r.get("candidate_id") == candidate_id]
    if bundle_member is not None:
        matching = [r for r in relevant if r.get("bundle_member") == bundle_member]
    else:
        matching = [r for r in relevant if r.get("submission_head") == head and "bundle_member" not in r]
    if relevant and not matching:
        fail("검토 기록의 submission head가 현재 후보 head와 다릅니다.")
    if not matching:
        return None
    explicit = any("review_id" in r or "supersedes" in r for r in matching)
    if explicit:
        nodes = {}
        # ID는 후보 이력 전체에서 유일해야 하며 이전 head의 ID도 재사용하지 않는다.
        ids = [r.get("review_id") for r in relevant if "review_id" in r]
        if any(not isinstance(value, str) or not value.strip() for value in ids) or len(set(ids)) != len(ids):
            fail("검토 ID가 비어 있거나 후보 이력에 중복되었습니다.")
        for row in matching:
            identifier = row.get("review_id")
            if not isinstance(identifier, str) or not identifier.strip() or "supersedes" not in row:
                fail("명시적 검토 사슬에 필수 필드가 없거나 구형 이력이 섞였습니다.")
            previous = row["supersedes"]
            if previous is not None and (not isinstance(previous, str) or not previous.strip()):
                fail("검토 선행 ID 형식이 올바르지 않습니다.")
            if row.get("decision") not in REVIEW_DECISIONS:
                fail("검토 사슬의 결정 형식이 올바르지 않습니다.")
            nodes[identifier] = row
        roots, children = [], {}
        for identifier, row in nodes.items():
            previous = row["supersedes"]
            if previous is None:
                roots.append(identifier)
            else:
                if previous not in nodes:
                    fail("선행 검토가 없거나 다른 후보·head에 속합니다.")
                if previous in children:
                    fail("검토 사슬이 여러 후속 항목으로 분기했습니다.")
                children[previous] = identifier
        if len(roots) != 1:
            fail("검토 사슬에 유일한 root가 없습니다.")
        current, seen = roots[0], set()
        while current not in seen:
            seen.add(current)
            if current not in children:
                break
            current = children[current]
        if current in children or len(seen) != len(nodes):
            fail("검토 사슬에 순환이나 연결되지 않은 항목이 있습니다.")
        return nodes[current]
    if len({r.get("decision") for r in matching}) > 1 or len({r.get("duplicate_of") for r in matching}) > 1:
        fail("동일 후보 head의 검토 이력이 상충합니다.")
    linked = {}
    for prior in matching:
        if not isinstance(prior.get("promotions", []), list):
            fail("승격 연결 목록 형식이 올바르지 않습니다.")
        for link in prior.get("promotions", []):
            if not isinstance(link, dict) or not isinstance(link.get("pr_url"), str):
                fail("승격 연결 형식이 올바르지 않습니다.")
            url = link["pr_url"]
            if url in linked and linked[url] != link:
                fail("같은 승격 PR의 검토 head·문서 연결이 상충합니다.")
            linked[url] = link
    # 구형 동일 결정 이력의 호환 동작만 유지하며 결정 전이를 추측하지 않는다.
    return matching[-1]


class Submission:
    def __init__(self, args, api):
        self.args, self.api = args, api
        api.no_symlink_path(Path(args.project).absolute())
        self.project, self.project_manifest = api.project_state(args.project)
        if not api.same_git_root(self.project):
            self.fail("프로젝트의 독립 Git 루트를 확인할 수 없습니다.")
        api.no_symlink_path(self.project / ".jal-harness/project.json")
        api.no_symlink_path(self.project / POLICY)
        api.no_symlink_path(self.project / RECORDS)
        command = getattr(args, "command", None)
        local_discovery_allowed = ((command == "submission-status" and not args.refresh)
                                   or (command == "submission-migrate" and not (self.project / POLICY).exists()))
        try:
            self.remote_targets()
        except (api.WorkflowError, api.RESOLVER.ResolveError):
            if not local_discovery_allowed:
                raise
            self.targets = dict(schema_version=1, project_id=self.project_manifest["id"],
                                central_id=self.project_manifest["central_id"],
                                central_remote=self.project_manifest.get("central_remote"), project_remote=None)

    def remote_targets(self):
        if self.project_manifest.get("knowledge_mode") == "local":
            self.fail("프로젝트 전용 모드에서는 중앙 제출을 사용할 수 없습니다.")
        api = self.api
        self.central_url = api.checked_remote(self.project_manifest.get("central_remote"))
        origin = self.git(self.project, "config", "--get-all", "remote.origin.url", check=False).stdout.splitlines()
        if len(origin) != 1 or not origin[0]:
            self.fail("프로젝트 origin 원격을 먼저 설정하고 제출 범위를 승인하세요.")
        # get-url은 insteadOf를 펼치므로 승인 대상은 저장된 URL로 식별한다.
        self.project_url = api.checked_remote(origin[0])
        self.central_repo = self.github_repo(self.central_url)
        self.project_repo = self.github_repo(self.project_url)
        if self.repository_id(self.central_url) == self.repository_id(self.project_url):
            self.fail("중앙과 프로젝트는 독립 저장소여야 합니다.")
        self.targets = {
            "schema_version": 1, "project_id": self.project_manifest["id"],
            "central_id": self.project_manifest["central_id"],
            "central_remote": self.central_url, "project_remote": self.project_url,
        }

    def fail(self, message):
        raise self.api.WorkflowError(message)

    def object(self, data, label):
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError) as error:
            self.fail(f"{label} JSON을 해석할 수 없습니다: {error}")
        if not isinstance(result, dict):
            self.fail(f"{label} JSON은 객체여야 합니다.")
        return result

    def execute(self, argv, *, env=None, binary=False, check=True):
        environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1",
                           PYTHONDONTWRITEBYTECODE="1", GIT_LITERAL_PATHSPECS="1")
        if env:
            environment.update(env)
        try:
            result = subprocess.run([str(arg) for arg in argv], capture_output=True,
                                    text=not binary, **({} if binary else {"encoding": "utf-8", "errors": "replace"}),
                                    check=False, env=environment, timeout=900)
        except subprocess.TimeoutExpired:
            self.fail(f"외부 명령 시간이 초과되었습니다: {argv[0]} {argv[1]}")
        if check and result.returncode:
            message = result.stderr.decode("utf-8", errors="replace") if binary else result.stderr
            self.fail(self.command_failure(argv, message))
        return result

    def command_failure(self, argv, message):
        return f"명령 실패 ({argv[0]} {argv[1]}): {message.strip()}"

    def git(self, root, *args, **kwargs):
        return self.execute(["git", "-C", root, *self.api.LONGPATHS, *args], **kwargs)

    def github_repo(self, url):
        # 기존 URL 검증 후 GitHub의 명시적 저장소 선택자만 구성한다.
        url = self.api.checked_remote(url)
        scp = re.fullmatch(r"git@(?i:github\.com):(.+)", url)
        if scp:
            path = scp[1]
        else:
            parsed = urlsplit(url)
            if (parsed.hostname != "github.com" or parsed.scheme not in ("https", "ssh")
                    or parsed.port is not None or parsed.username not in (None, "git")):
                self.fail("PR 제출은 github.com의 HTTPS 또는 SSH 원격을 지원합니다.")
            path = parsed.path.removeprefix("/")
        path = re.sub(r"(?i)\.git$", "", path.rstrip("/"))
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
            self.fail("GitHub 소유자/저장소 경로가 올바르지 않습니다.")
        return path

    def repository_id(self, url):
        """Git 호출 주소와 별도로, 검증된 GitHub 저장소의 비교 키를 반환한다."""
        return "github.com/" + self.github_repo(url).casefold()

    def relative(self, value):
        if not isinstance(value, str) or not value or "\\" in value or ":" in value or any(ord(c) < 32 for c in value):
            self.fail(f"허용하지 않는 공유 경로입니다: {value}")
        parts = value.split("/")
        if PurePosixPath(value).is_absolute() or PureWindowsPath(value).drive or any(
                part in ("", ".", "..") or part.casefold() == ".git" or part.endswith((".", " ")) for part in parts):
            self.fail(f"허용하지 않는 공유 경로입니다: {value}")
        self.api.no_symlink_path(self.project / value)
        return value

    def scopes(self, values, option):
        if not isinstance(values, list) or not values:
            self.fail(f"공유 디렉터리 목록이 필요합니다. submission-policy에서 {option} <프로젝트 상대 디렉터리>를 하나 이상 지정하세요.")
        result = sorted(set(self.relative(value) for value in values))
        for relative in result:
            path = self.project / relative
            if path.exists() and not path.is_dir():
                self.fail(f"공유 범위는 디렉터리여야 합니다: {relative}")
        return result

    def check_policy_scopes(self, policy):
        notes = policy.get("note_candidates", False)
        if type(notes) is not bool:
            self.fail("확정 노트 공유 정책은 참 또는 거짓이어야 합니다.")
        if not notes or policy.get("candidate_paths") != []:
            self.scopes(policy.get("candidate_paths"), "--candidate-path")
        # 파일 참조가 없는 후보만 지속 승인하면 근거 경로에 권한을 부여할 필요가 없다.
        if policy.get("evidence_paths") != []:
            self.scopes(policy.get("evidence_paths"), "--evidence-path")

    def scoped(self, relative, scopes, *, option=None):
        path = PurePosixPath(self.relative(relative))
        if not any(path.is_relative_to(PurePosixPath(scope)) and str(path) != scope for scope in scopes):
            if not scopes and option:
                self.fail(f"지속 승인 경로 밖의 자료입니다: {relative}. submission-policy에서 {option} <프로젝트 상대 디렉터리>를 지정해 공유 범위를 검토하세요.")
            self.fail(f"지속 승인 경로 밖의 자료입니다: {relative}")
        return self.project / relative

    def discovery(self, policy, *, allow_changed=False, selected_paths=None):
        path = self.project / DISCOVERY
        self.api.no_symlink_path(path)
        if not path.exists():
            return {}
        data = self.api.read_json(path)
        if data.get("schema_version") != 1 or not isinstance(data.get("evidence_files"), list):
            self.fail("탐색 메타데이터 형식이 올바르지 않습니다.")
        result = {}
        for entry in data["evidence_files"]:
            if not isinstance(entry, dict):
                self.fail("탐색 근거 항목 형식이 올바르지 않습니다.")
            relative = entry.get("path")
            if selected_paths is not None and (not isinstance(relative, str) or relative not in selected_paths):
                continue
            if policy is None:
                path = self.project / self.relative(relative)
            else:
                path = self.scoped(relative, policy["candidate_paths"])
                self.scoped(relative, policy["evidence_paths"])
            if relative in result or not path.is_file() or not re.fullmatch(r"[a-f0-9]{64}", str(entry.get("sha256", ""))):
                self.fail(f"탐색 근거 형식이 올바르지 않습니다: {relative}")
            actual = sha(path.read_bytes())
            if not allow_changed and actual != entry["sha256"]:
                self.fail(f"탐색 근거가 변경되었습니다. 새 이관 검토가 필요합니다: {relative}")
            try:
                content = json.loads(path.read_bytes())
            except (ValueError, UnicodeError):
                content = None
            if isinstance(content, dict) and ("schema_version" in content or "project_id" in content):
                self.fail(f"후보로 식별되는 자료는 근거로 제외할 수 없습니다: {relative}")
            result[relative] = actual
        return result

    def candidate_paths(self, policy):
        paths = set()
        for scope in policy["candidate_paths"]:
            root = self.project / scope
            self.api.no_symlink_path(root)
            for path in root.rglob("*.json") if root.exists() else []:
                if not self.evidence_path(path.relative_to(self.project).as_posix()):
                    self.api.no_symlink_path(path)
                    paths.add(path)
        return sorted(paths)

    def evidence_path(self, relative):
        return any(part.casefold() == "evidence" for part in PurePosixPath(relative).parts[:-1])

    def candidate(self, relative, policy=None, *, archive=None):
        # 아카이빙의 로컬 발견은 정책 밖 후보도 읽는다. 게시 권한은 별도로 판정한다.
        path = self.project / self.relative(relative) if policy is None else self.scoped(relative, policy["candidate_paths"])
        source = self.project / archive if archive else path
        self.api.no_symlink_path(source)
        if not source.is_file() or source.suffix != ".json":
            self.fail(f"후보 JSON 파일이 없습니다: {relative}")
        data = source.read_bytes()
        item = self.object(data, f"후보 {relative}")
        # archive 복구 시 v1의 커밋 검사는 최초 출처 경로를 사용한다.
        checked_item = item
        if archive and item.get("schema_version") == 1:
            if self.regular_blob(self.project, "HEAD", relative) != data:
                self.fail("v1 archive 원본을 프로젝트 커밋에서 확인할 수 없습니다.")
            old = item.get("evidence", {})
            checked_item = dict(item, schema_version=2, claim_state="verified", evidence={
                "verification": "커밋된 v1 후보 archive 복구",
                "references": [{"type": "file", "value": old.get("archive")},
                               {"type": "git_commit", "value": old.get("commit")}]})
        evidence = self.api.knowledge_evidence(self.project, path, checked_item,
                                               self.targets["project_id"], self.project_manifest["domains"])
        if item["schema_version"] == 1:
            evidence = [{"path": item["evidence"]["archive"]}]
        blobs, files = {relative: data}, {}
        for entry in evidence:
            source = (self.project / self.relative(entry["path"]) if policy is None
                      else self.scoped(entry["path"], policy["evidence_paths"], option="--evidence-path"))
            value = source.read_bytes()
            blobs[entry["path"]] = value
            files[entry["path"]] = {"path": entry["path"], "sha256": sha(value)}
        return {"candidate_path": relative, "candidate_sha256": sha(data), "content": item,
                "evidence_files": [files[key] for key in sorted(files)], "blobs": blobs,
                "candidate_paths": [relative]}

    def candidates(self, policy, selected=None, excluded=None):
        exclusions = ({} if selected else self.discovery(policy)) if excluded is None else excluded
        paths = [self.scoped(selected, policy["candidate_paths"])] if selected else self.candidate_paths(policy)
        result = {}
        for path in paths:
            relative = path.relative_to(self.project).as_posix()
            if not selected and relative in exclusions:
                continue
            candidate = self.candidate(relative, policy)
            digest = candidate["candidate_sha256"]
            if digest in result:
                result[digest]["candidate_paths"].append(relative)
            else:
                result[digest] = candidate
        return list(result.values())

    def public(self, candidates):
        return [{key: value for key, value in item.items() if key != "blobs"} for item in candidates]

    def policy(self):
        notes = getattr(self.args, "note_candidates", False)
        paths = self.args.candidate_path
        proposed = dict(self.targets, candidate_paths=self.scopes(paths, "--candidate-path") if paths or not notes else [],
                        evidence_paths=self.scopes(self.args.evidence_path, "--evidence-path") if self.args.evidence_path else [])
        if notes:
            proposed["note_candidates"] = True
        existing = self.project / POLICY
        details = {"policy": proposed, "project_manifest_sha256": self.file_hash(".jal-harness/project.json"),
                   "discovery_sha256": self.file_hash(DISCOVERY), "previous_sha256": sha(existing.read_bytes()) if existing.exists() else None,
                   "candidates": self.public(self.candidates(proposed, self.args.candidate)), "selection": self.args.candidate,
                   "notice": "대상과 공유 범위의 최초 또는 변경 승인입니다. 승인자 정보를 자동 생성하지 않습니다."}
        plan = self.api.preview("submission-policy", details)
        if self.api.require_apply(self.args, plan):
            self.api.atomic_write(existing, self.api.encoded(proposed))
            print("[OK] 제출 대상과 후보·근거 경로의 지속 승인 정책을 기록했습니다.")

    def load_policy(self):
        policy = self.api.read_json(self.project / POLICY)
        if any(policy.get(key) != value for key, value in self.targets.items()):
            self.fail("제출 대상이 지속 승인 정책과 다릅니다. submission-policy로 다시 검토하세요.")
        self.check_policy_scopes(policy)
        return policy

    def submit(self, candidates_override=None):
        policy = self.load_policy()
        candidates = self.candidates(policy, self.args.candidate) if candidates_override is None else candidates_override
        if not self.args.candidate:
            known = {c["candidate_sha256"] for c in candidates}
            for _, saved in self.records():
                digest = saved.get("candidate_sha256")
                if saved.get("status") == "pending" and saved.get("archive_path") and digest not in known:
                    self.check_record(saved)
                    candidate = self.candidate(saved["candidate_path"], policy, archive=self.archive_relative(digest, policy))
                    if candidate["candidate_sha256"] != digest:
                        self.fail("복구 archive 해시가 기록과 다릅니다.")
                    candidates.append(candidate)
        details = {"policy": policy, "policy_sha256": sha((self.project / POLICY).read_bytes()),
                   "project_manifest_sha256": sha((self.project / ".jal-harness/project.json").read_bytes()),
                   "candidates": self.public(candidates), "selection": self.args.candidate,
                   "discovery_sha256": self.file_hash(DISCOVERY)}
        plan = self.api.preview("submit-knowledge", details)
        if not self.api.require_apply(self.args, plan):
            return
        if not candidates:
            self.api.atomic_write(self.project / RECORDS / "review.json",
                                  self.api.encoded(dict(self.targets, status="no_candidates")))
            print("[OK] 후보 없음: 검토 결과만 기록했습니다.")
            return
        failures = []
        for candidate in candidates:
            try:
                if self.load_policy() != policy:
                    self.fail("적용 중 승인 정책이 변경되었습니다.")
                self.submit_candidate(candidate, policy)
            except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
                failures.append(str(error))
        if failures:
            self.fail("제출 대기/종료: " + "; ".join(failures))

    def submit_candidate(self, candidate, policy, *, approved_files=None):
        """승인 판정을 마친 후보 한 건을 원격 검증하고 기록 저장 후 이동한다."""
        digest = candidate["candidate_sha256"]
        record = dict(self.targets, candidate_sha256=digest, candidate_path=candidate["candidate_path"],
                      candidate_id=self.identity(digest), archive_path=self.archive_relative(digest, policy))
        destination = self.project / RECORDS / (digest + ".json")
        self.api.no_symlink_path(destination)
        previous = self.api.read_json(destination) if destination.exists() else {}
        if previous:
            self.check_record(previous)
        if approved_files is not None:
            record["approved_files"] = approved_files
        try:
            if not self.local_bytes_match(candidate, record):
                self.fail("적용 중 공유 내용이 바뀌었습니다. 다시 미리보기를 실행하세요.")
            record.update(self.publish(candidate, approved_files))
            self.api.atomic_write(destination, self.api.encoded(record))
            if record["status"] != "closed":
                self.archive_candidate(candidate, record, policy)
                print(f"[OK] 제출 책임 완료: {record['pr_url']} ({record['remote_state']})")
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
            if previous.get("status") == "submitted" and previous.get("candidate_path") != record["candidate_path"]:
                raise
            record.update(status="pending", last_error=str(error), retryable=True)
            self.api.atomic_write(destination, self.api.encoded(record))
            raise
        if record["status"] == "closed":
            self.fail(f"{candidate['candidate_path']}: 기존 PR이 병합 없이 종료되었습니다.")
        return record

    def migrate_refs(self):
        """새 후보 없이도 검증된 구형 출처를 공동 ref에 연결한 뒤 lease로 정리한다."""
        policy = self.load_policy()
        bases = self.preflight()
        prefix = 'jal-harness/submission/' + self.targets['project_id'] + '/'
        with self.scratch() as root:
            project = self.clone(self.project_url, root / 'project')
            central = self.clone(self.central_url, root / 'central')
            rows = self.execute(['git', 'ls-remote', self.project_url, 'refs/heads/' + prefix + '*']).stdout.splitlines()
            refs = {ref: head for head, ref in (row.split() for row in rows)}
            verified, preserved = {}, {}
            for ref, head in sorted(refs.items()):
                digest = ref.removeprefix('refs/heads/' + prefix)
                if not re.fullmatch(r'[a-f0-9]{64}', digest):
                    preserved[ref] = '이 프로젝트의 결정적 후보 ref가 아님'
                    continue
                branch = prefix + digest
                try:
                    pr = self.find_pr(self.identity(digest), branch)
                    if pr is None or pr.get('state') == 'CLOSED':
                        self.fail('검증할 OPEN/MERGED 후보 PR이 없습니다.')
                    exact = self.exact_head(central, pr)
                    manifest = self.object(self.regular_blob(central, exact, f'.ai_planning/knowledge/inbox/{self.targets["project_id"]}/{digest}/manifest.json'), 'manifest')
                    candidate = self.status_candidate(central, pr, dict(candidate_sha256=digest, candidate_path=manifest['candidate_path']))
                    self.verified_submission(central, pr, candidate)
                    if manifest['source_commit'] != head:
                        self.fail('구형 ref tip이 검증된 당시 출처 커밋과 다릅니다.')
                    verified[ref] = head
                except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError, KeyError) as error:
                    preserved[ref] = str(error)
            shared = 'jal-harness/submissions'
            shared_head = self.ref(project, shared)
            parent = shared_head or self.ref(project, bases[self.project_repo])
            missing = [head for head in sorted(set(verified.values()))
                       if self.git(project, 'merge-base', '--is-ancestor', head, parent, check=False).returncode]
            details = dict(targets=self.targets, policy_sha256=sha((self.project / POLICY).read_bytes()),
                           shared_head=shared_head, parent=parent, refs=refs, verified=verified, preserved=preserved)
            plan = self.api.preview('submission-ref-migrate', details)
            if not self.api.require_apply(self.args, plan):
                return
            if verified and (missing or not shared_head):
                tip = self.commit(project, parent, {}, 'jal-harness: 기존 출처 커밋 보존', missing)
                self.git(project, 'push', self.project_url, tip + ':refs/heads/' + shared)
            else:
                tip = shared_head
            if verified:
                actual = self.execute(['git', 'ls-remote', self.project_url, 'refs/heads/' + shared]).stdout.split()
                if not actual or actual[0] != tip:
                    self.fail('공동 ref의 출처 보존을 확인하지 못해 구형 ref를 유지합니다.')
                for ref, head in verified.items():
                    if self.git(project, 'merge-base', '--is-ancestor', head, tip, check=False).returncode:
                        self.fail('공동 이력에서 구형 출처에 도달할 수 없어 삭제하지 않습니다.')
                for ref, head in verified.items():
                    self.git(project, 'push', '--force-with-lease=' + ref + ':' + head, self.project_url, ':' + ref)
            print('[OK] 검증된 구형 출처의 공동 이력 보존·조건부 정리 완료; 보존 ref ' + str(len(preserved)))

    def preflight(self):
        self.execute(["gh", "auth", "status"])
        repos = {}
        for repo in (self.project_repo, self.central_repo):
            response = self.execute(["gh", "repo", "view", repo, "--json",
                                     "nameWithOwner,viewerPermission,defaultBranchRef,isArchived"])
            info = self.object(response.stdout, "저장소 정보")
            if info.get("nameWithOwner", "").casefold() != repo.casefold() or info.get("viewerPermission") not in ("WRITE", "MAINTAIN", "ADMIN") or info.get("isArchived"):
                self.fail(f"승인된 저장소의 쓰기 권한을 확인할 수 없습니다: {repo}")
            base = (info.get("defaultBranchRef") or {}).get("name")
            if not isinstance(base, str) or not base or base.startswith("-"):
                self.fail(f"원격 기본 브랜치가 없습니다: {repo}")
            repos[repo] = base
        return repos

    def find_pr(self, marker, branch):
        response = self.execute(["gh", "pr", "list", "--repo", self.central_repo, "--state", "all",
                                 "--head", branch, "--limit", "100", "--json", PR_FIELDS])
        rows = json.loads(response.stdout)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            self.fail("GitHub PR 목록 형식을 확인할 수 없습니다.")
        pattern = re.compile(r"(?<![A-Za-z0-9_:-])" + re.escape(marker) + r"(?![A-Za-z0-9_:-])")
        matches = []
        for row in rows:
            # 승격 PR 본문의 후보 연결은 제출 PR 자체의 식별자가 아니다.
            if row.get("headRefName") != branch and re.fullmatch(r"jal-harness-promotion:[a-f0-9]{64}", str(row.get("title", ""))):
                continue
            content = str(row.get("title") or "") + "\n" + str(row.get("body") or "")
            if pattern.search(content):
                self.pr_identity(row, branch=branch, marker=marker)
                matches.append(row)
            elif row.get("headRefName") == branch:
                self.fail("기존 제출 브랜치의 PR 식별자가 변경되었습니다. 사용자 검토가 필요합니다.")
        if len(matches) > 1 or len(rows) >= 100:
            self.fail("기존 제출 조회가 모호합니다. 중복·조회 한도를 검토하세요.")
        return matches[0] if matches else None

    @contextmanager
    def scratch(self):
        root = Path(tempfile.mkdtemp(prefix="jh-submit-"))
        try:
            yield root
        finally:
            self.api.RESOLVER.remove_tree(root)

    def clone(self, url, destination):
        # checkout을 하지 않아 제출된 저장소의 파일·필터·훅을 실행하지 않는다.
        self.execute(["git", *self.api.LONGPATHS, "clone", "-q", "--no-checkout", "--", url, destination])
        return destination

    def blob(self, repo, revision, relative):
        return self.git(repo, "show", f"{revision}:{relative}", binary=True).stdout

    def ref(self, repo, branch):
        result = self.git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}", check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    def commit(self, repo, parent, blobs, message, extra_parents=()):
        # 사용자 인덱스를 건드리지 않고 격리 clone의 인덱스에 승인 파일만 추가한다.
        info = repo / ".git/info/attributes"
        info.parent.mkdir(parents=True, exist_ok=True)
        info.write_text("* -text -filter -ident -working-tree-encoding\n", encoding="utf-8")
        environment = {"GIT_INDEX_FILE": str(repo.parent / (repo.name + ".index"))}
        self.git(repo, "read-tree", parent, env=environment)
        for relative, data in blobs.items():
            destination = repo / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        self.git(repo, "add", "-f", "--", *sorted(blobs), env=environment)
        tree = self.git(repo, "write-tree", env=environment).stdout.strip()
        # 프로젝트 로컬 Git 작성자 설정도 존중하며 신원을 임의로 만들지 않는다.
        for field in ("name", "email"):
            value = self.git(self.project, "config", "--get", f"user.{field}", check=False).stdout.strip()
            if value:
                for role in ("AUTHOR", "COMMITTER"):
                    key = f"GIT_{role}_{field.upper()}"
                    environment[key] = os.environ.get(key, value)
        commit = self.git(repo, "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", parent,
                          *[value for revision in extra_parents if revision != parent for value in ("-p", revision)],
                          "-m", message, env=environment).stdout.strip()
        for relative, data in blobs.items():
            if self.blob(repo, commit, relative) != data:
                self.fail(f"승인 바이트와 Git blob이 다릅니다: {relative}")
        return commit

    def manifest_target_matches(self, key, actual, expected):
        if key == "project_remote":
            return self.repository_id(actual) == self.repository_id(expected)
        return type(actual) is type(expected) and actual == expected

    def verify_bundle(self, central, revision, prefix, candidate, approved_files=None):
        manifest = self.object(self.blob(central, revision, prefix + "/manifest.json"), "제출 manifest")
        if approved_files is not None:
            if not isinstance(approved_files, dict):
                self.fail("일회 승인 파일 기록의 형식이 올바르지 않습니다.")
            aliases = approved_files.get("candidate_paths", [])
            if (not isinstance(aliases, list) or candidate["candidate_path"] not in aliases or manifest.get("candidate_path") not in aliases
                    or any(approved_files.get(key) != candidate[key] for key in ("candidate_sha256", "evidence_files"))):
                self.fail("원격 후보·참조 근거가 승인 기록의 정확한 경로·해시와 다릅니다.")
        if any(not self.manifest_target_matches(key, manifest.get(key), value) for key, value in self.targets.items()) or manifest.get("candidate_sha256") != candidate["candidate_sha256"]:
            self.fail("기존 제출 manifest의 식별자·대상이 다릅니다.")
        if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", str(manifest.get("source_commit", ""))):
            self.fail("기존 제출 출처 커밋이 전체 해시가 아닙니다.")
        if self.blob(central, revision, prefix + "/candidate.json") != candidate["blobs"][candidate["candidate_path"]]:
            self.fail("기존 제출 후보 바이트가 다릅니다.")
        expected = {entry["path"]: entry["sha256"] for entry in candidate["evidence_files"]}
        actual = {}
        entries = manifest.get("evidence_files")
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            self.fail("기존 제출 근거 목록 형식이 올바르지 않습니다.")
        for entry in entries:
            bundle_path = entry.get("bundle_path", "")
            if not isinstance(bundle_path, str) or not isinstance(entry.get("source_path"), str):
                self.fail("기존 제출 근거 경로 형식이 올바르지 않습니다.")
            relative = PurePosixPath(bundle_path)
            if relative.is_absolute() or any(part in (".", "..", "") for part in bundle_path.split("/")) or "\\" in bundle_path or not bundle_path.startswith(prefix + "/evidence/"):
                self.fail("기존 제출의 근거 사본 경로가 올바르지 않습니다.")
            if entry["source_path"] in actual:
                self.fail("기존 제출 근거 목록에 중복 경로가 있습니다.")
            actual[entry["source_path"]] = sha(self.blob(central, revision, bundle_path))
            if actual[entry["source_path"]] != entry.get("sha256") or entry.get("source_commit") != manifest["source_commit"]:
                self.fail("기존 제출 근거의 해시·출처가 일치하지 않습니다.")
        if actual != expected:
            self.fail("같은 후보의 파일 근거가 기존 제출과 다릅니다. pending을 보존하고 사용자 검토 후 후보를 수정하세요.")
        return manifest

    def identity(self, digest):
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            self.fail("후보 SHA256 형식이 올바르지 않습니다.")
        return f"jal-harness:{self.targets['project_id']}:{digest}"

    def full_sha(self, value):
        if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value):
            self.fail("정확한 원격 커밋 해시가 필요합니다.")
        return value

    def pull_number(self, url):
        if isinstance(url, str):
            match = re.fullmatch(r"https://github\.com/(?ai:" + re.escape(self.central_repo) + r")/pull/([1-9][0-9]*)", url)
            if match:
                return match[1]
        return None

    def pr_identity(self, pr, *, branch=None, marker=None):
        number = pr.get("number")
        if type(number) is not int or self.pull_number(pr.get("url")) != str(number):
            self.fail("PR URL·번호가 승인된 중앙과 다릅니다.")
        if branch is not None and pr.get("headRefName") != branch:
            self.fail("PR head 브랜치가 후보 식별자와 다릅니다.")
        if marker and not re.search(r"(?<![A-Za-z0-9_:-])" + re.escape(marker) + r"(?![A-Za-z0-9_:-])",
                                    str(pr.get("title", "")) + "\n" + str(pr.get("body", ""))):
            self.fail("PR의 정확한 식별자가 없습니다.")
        if pr.get("state") not in ("OPEN", "MERGED", "CLOSED"):
            self.fail("PR 상태를 확인할 수 없습니다.")

    def exact_head(self, central, pr):
        head = self.full_sha(pr.get("headRefOid"))
        self.git(central, "fetch", "origin", f"refs/pull/{pr['number']}/head")
        actual = self.git(central, "rev-parse", "FETCH_HEAD").stdout.strip()
        if actual != head:
            self.fail("PR의 보고된 exact head와 pull head ref가 다릅니다.")
        return head

    def regular_blob(self, repo, revision, relative):
        self.relative(relative)
        row = self.git(repo, "ls-tree", revision, "--", relative).stdout.strip()
        if not row.startswith(("100644 blob ", "100755 blob ")) or row.split("\t", 1)[-1].strip('"') != relative:
            # 특수 문자 경로도 Git의 -z 출력으로 정확하게 대조한다.
            raw = self.git(repo, "ls-tree", "-z", revision, "--", relative, binary=True).stdout
            if not raw.startswith((b"100644 blob ", b"100755 blob ")) or raw.split(b"\t", 1)[-1] != relative.encode() + b"\0":
                self.fail(f"일반 Git blob이 아닙니다: {relative}")
        return self.blob(repo, revision, relative)

    def introduction_base(self, central, pr, head, base):
        """PR의 도입 범위를 유일한 공통 조상 또는 실제 병합 이력으로 복구한다."""
        def common(left, right):
            result = self.git(central, "merge-base", "--all", left, right, check=False)
            values = result.stdout.splitlines()
            if result.returncode or len(values) != 1:
                self.fail("PR 도입 범위의 유일한 공통 조상을 확인할 수 없습니다.")
            return self.full_sha(values[0])

        ancestor = common(base, head)
        if ancestor != head:
            return ancestor
        if pr["state"] != "MERGED":
            self.fail("OPEN PR의 도입 diff가 비어 있어 범위를 확인할 수 없습니다.")
        merge = pr.get("mergeCommit")
        if not isinstance(merge, dict):
            self.fail("병합 전 범위를 복구할 mergeCommit 증거가 없습니다.")
        revision = self.full_sha(merge.get("oid"))
        self.git(central, "fetch", "origin", revision)
        main = self.git(central, "rev-parse", "refs/remotes/origin/HEAD").stdout.strip()
        if self.git(central, "merge-base", "--is-ancestor", revision, main, check=False).returncode:
            self.fail("mergeCommit을 원격 기본 이력에서 확인할 수 없습니다.")
        parents = self.git(central, "show", "-s", "--format=%P", revision).stdout.split()
        if len(parents) != 2 or parents[1] != head:
            self.fail("두 부모 mergeCommit과 exact PR head의 관계를 확인할 수 없습니다.")
        ancestor = common(parents[0], head)
        if ancestor == head:
            self.fail("병합 이력에서도 원래 PR의 도입 범위를 복구할 수 없습니다.")
        return ancestor

    def fetch_source(self, url, destination, source):
        project = self.clone(url, destination)
        self.git(project, "fetch", "origin", source)
        if self.git(project, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip() != source:
            self.fail("프로젝트 원격에서 정확한 출처 커밋을 확보하지 못했습니다.")
        return project

    def source_repository(self, root, source):
        return self.fetch_source(self.project_url, root / "source", source)

    def note_source_advertised(self, repo, source, note_id, version):
        branches = ("jal-harness/submissions", f"jal-harness/note-sources/{note_id}/{version}")
        return any(tip and not self.git(repo, "merge-base", "--is-ancestor", source, tip, check=False).returncode
                   for tip in (self.ref(repo, branch) for branch in branches))

    def check_bundle_scope(self, manifest):
        policy = self.load_policy()
        self.scoped(manifest["candidate_path"], policy["candidate_paths"])
        for entry in manifest["evidence_files"]:
            self.scoped(entry["source_path"], policy["evidence_paths"])

    def verified_submission(self, central, pr, candidate, approved_files=None, *, note_head=None, note_base=None,
                            public_fallback=False):
        digest = candidate["candidate_sha256"]
        branch = f"jal-harness/submission/{self.targets['project_id']}/{digest}"
        if note_head is None:
            self.pr_identity(pr, branch=branch, marker=self.identity(digest))
            if pr["state"] == "CLOSED":
                return {"status": "closed", "retryable": False, "pr_url": pr["url"], "remote_state": "CLOSED"}
            head = self.exact_head(central, pr)
            base = self.full_sha(pr.get("baseRefOid"))
            self.git(central, "fetch", "origin", base)
        else:
            head = self.full_sha(note_head)
            base = self.full_sha(note_base)
        marker = self.object(self.regular_blob(central, head, ".jal-harness/central.json"), "중앙 marker")
        if type(marker.get("schema_version")) is not int or marker["schema_version"] != 1 or marker.get("id") != self.targets["central_id"]:
            self.fail("PR head의 중앙 식별자가 다릅니다.")
        prefix = f".ai_planning/knowledge/inbox/{self.targets['project_id']}/{digest}"
        manifest = self.verify_bundle(central, head, prefix, candidate, approved_files)
        source_path = self.relative(manifest.get("candidate_path"))
        if approved_files is None:
            self.check_bundle_scope(manifest)
        expected = {prefix + "/candidate.json", prefix + "/manifest.json"}
        for entry in manifest["evidence_files"]:
            if entry["bundle_path"] != prefix + "/evidence/" + entry["source_path"]:
                self.fail("근거 사본 경로와 출처 경로가 다릅니다.")
            expected.add(entry["bundle_path"])
        introduced_from = self.introduction_base(central, pr, head, base) if note_head is None else base
        changed = self.git(central, "diff", "--name-only", "--no-renames", "-z", introduced_from, head, binary=True).stdout
        changed = {name for name in changed.split(b"\0") if name}
        if not changed or not changed.issubset(path.encode("utf-8") for path in expected):
            self.fail("PR diff에 예상 inbox 묶음 밖 변경이 있거나 검증할 변경이 없습니다.")
        for path in expected:
            self.regular_blob(central, head, path)
        with self.scratch() as root:
            source = self.full_sha(manifest["source_commit"])
            project = self.source_repository(root, source)
            if note_head is not None and not self.note_source_advertised(
                    project, source, candidate["content"]["note_id"], candidate["content"]["version"]):
                self.fail("note_source_unconfirmed")
            if self.regular_blob(project, source, source_path) != candidate["blobs"][candidate["candidate_path"]]:
                self.fail("프로젝트 출처 후보 blob이 원본과 다릅니다.")
            for entry in manifest["evidence_files"]:
                if self.regular_blob(project, source, entry["source_path"]) != candidate["blobs"][entry["source_path"]]:
                    self.fail("프로젝트 출처 근거 blob이 사본과 다릅니다.")
            if note_head is not None and not public_fallback:
                refs = self.git(project, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").stdout.splitlines()
                refs = [ref for ref in refs if not ref.startswith("refs/remotes/origin/jal-harness/")]
                for entry in candidate["content"]["evidence"]["references"]:
                    if entry["type"] == "git_commit" and not any(
                            not self.git(project, "merge-base", "--is-ancestor", self.full_sha(entry["value"]), ref,
                                         check=False).returncode for ref in refs):
                        self.fail("evidence_source_unreachable")
        return {"status": "submitted", "pr_url": pr["url"], "remote_state": pr["state"],
                "head_sha": head, "source_commit": source, "source_path": source_path, "retryable": False, "last_error": None}

    def file_hash(self, relative):
        path = self.project / relative
        self.api.no_symlink_path(path)
        return sha(path.read_bytes()) if path.exists() else None

    def records(self):
        result = []
        for path in sorted((self.project / RECORDS).glob("*.json")):
            self.api.no_symlink_path(path)
            if path.name != "review.json":
                record = self.api.read_json(path)
                self.identity(path.stem)
                if record.get("candidate_sha256") != path.stem:
                    self.fail(f"제출 기록 파일과 후보 해시가 다릅니다: {path.name}")
                result.append((path, record))
        return result

    def check_record(self, record):
        if any(record.get(key) != value for key, value in self.targets.items()):
            self.fail("기록의 제출 대상이 현재 승인 대상과 다릅니다.")
        identity = self.identity(record.get("candidate_sha256"))
        if record.get("candidate_id", identity) != identity:
            self.fail("기록의 안정 ID가 프로젝트·후보 해시와 다릅니다.")
        self.relative(record.get("candidate_path"))

    def archive_relative(self, digest, policy):
        self.identity(digest)
        relative = f"{ARCHIVE}/{self.targets['project_id']}/{digest}.json"
        self.relative(relative)
        if any(PurePosixPath(relative).is_relative_to(PurePosixPath(scope)) for scope in (policy or {}).get("candidate_paths", []) + [OUTBOX]):
            self.fail("archive는 후보 탐색 경로 밖이어야 합니다.")
        return relative

    def local_bytes_match(self, candidate, record):
        for relative, value in candidate["blobs"].items():
            path = self.project / relative
            self.api.no_symlink_path(path)
            if relative == candidate["candidate_path"] and not path.exists():
                path = self.project / record["archive_path"]
                self.api.no_symlink_path(path)
            if not path.is_file() or path.read_bytes() != value:
                return False
        return True

    def archive_candidate(self, candidate, record, policy):
        relative = self.archive_relative(candidate["candidate_sha256"], policy)
        target = self.project / relative
        data = candidate["blobs"][candidate["candidate_path"]]
        paths = [(self.project / self.relative(path) if policy is None else self.scoped(path, policy["candidate_paths"]))
                 for path in candidate["candidate_paths"]]
        # 모든 충돌을 먼저 검사하고 공유 근거를 후보 정리 대상으로 삼지 않는다.
        if any(path.relative_to(self.project).as_posix() in {e["path"] for e in candidate["evidence_files"]} for path in paths):
            self.fail("후보가 파일 근거와 겹칩니다. 공유 원본 보존을 검토하세요.")
        if target.exists() and target.read_bytes() != data:
            self.fail("archive에 다른 바이트가 있습니다. 덮어쓰지 않습니다.")
        for path in paths:
            if path.exists() and path.read_bytes() != data:
                self.fail(f"archive 직전 후보가 변경되었습니다: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        for path in paths:
            if path.exists():
                if target.exists():
                    path.unlink()
                else:
                    os.rename(path, target)
        if not target.is_file() or target.read_bytes() != data:
            self.fail("archive 원본 바이트를 확인할 수 없습니다.")

    def discovery_tasks(self):
        common = self.api.RESOLVER.git_common_dir(self.project)
        if not (common / "jal-harness-task-ownership.json").exists():
            return {}
        args = SimpleNamespace(target=self.project, command="submission-status")
        tasks = self.api.task_workflow_module().Tasks(args, self.api)
        return {row["task_id"].casefold() if os.name == "nt" else row["task_id"]: row["task_id"]
                for row in tasks.read()["tasks"]}

    def outbox_owner(self, relative, tasks):
        parts = PurePosixPath(relative).parts[len(PurePosixPath(OUTBOX).parts):]
        if not relative.startswith(OUTBOX + "/") or len(parts) < 2:
            return None
        return tasks.get(parts[0].casefold() if os.name == "nt" else parts[0])

    def discovery_inventory(self, paths, tasks, referenced, ambiguous=()):
        """로컬 자료의 귀속·분류와 보존 이유를 원본 해시와 함께 표시한다."""
        rows = []
        outbox = self.project / OUTBOX
        self.api.no_symlink_path(outbox)
        for path in sorted(set(paths) | set(outbox.rglob("*"))):
            relative = path.relative_to(self.project).as_posix()
            try:
                self.api.no_symlink_path(path)
            except self.api.WorkflowError:
                rows.append(dict(path=relative, owner=self.outbox_owner(relative, tasks),
                                 classification="redirected", reason="리디렉션 경로의 자료는 열지 않고 보존합니다."))
                continue
            if not path.is_file() or relative == OUTBOX + "/.gitkeep":
                continue
            owner = self.outbox_owner(relative, tasks)
            if relative in referenced:
                kind, reason = "shared_evidence", "후보가 참조하는 공유 근거이므로 보존합니다."
            elif self.evidence_path(relative):
                kind, reason = "evidence", "근거 디렉터리의 자료이므로 후보 탐색에서 건너뛰고 보존합니다."
            elif path.suffix.lower() == ".json" and relative not in ambiguous:
                is_root = path.parent == outbox
                kind = "task_candidate" if owner else "legacy_candidate" if is_root else "unassigned_candidate"
                reason = ("등록 작업의 후보 경로입니다." if owner else
                          "등록 작업 귀속을 확인할 수 없습니다. 명시 선택이나 이관 검토 전까지 보존합니다.")
            else:
                kind, reason = "unclassified", "후보 또는 근거로 귀속할 수 없어 보존합니다."
            rows.append(dict(path=relative, owner=owner, classification=kind, reason=reason,
                             sha256=sha(path.read_bytes())))
        return rows

    def discovery_objects(self, paths):
        """후보 형식으로 표시된 JSON과 나머지 읽을 수 있는 JSON을 나눈다."""
        candidates, ambiguous = {}, set()
        for path in paths:
            relative = path.relative_to(self.project).as_posix()
            try:
                value = json.loads(path.read_bytes())
            except (ValueError, UnicodeError):
                continue
            if isinstance(value, dict) and ("schema_version" in value or "project_id" in value):
                candidates[relative] = value
            else:
                ambiguous.add(relative)
        return candidates, ambiguous

    def local_discovery(self):
        policy = self.load_policy() if (self.project / POLICY).exists() else {"candidate_paths": []}
        paths = self.candidate_paths(dict(candidate_paths=sorted(set(policy["candidate_paths"]) | {OUTBOX})))
        candidates, ambiguous = self.discovery_objects(paths)
        references = set()
        for item in candidates.values():
            evidence = item.get("evidence")
            if isinstance(evidence, dict):
                if isinstance(evidence.get("archive"), str):
                    references.add(evidence["archive"])
                if isinstance(evidence.get("references"), list):
                    references.update(ref["value"] for ref in evidence["references"] if isinstance(ref, dict)
                                      and ref.get("type") == "file" and isinstance(ref.get("value"), str))
        return self.discovery_inventory(paths, self.discovery_tasks(), references, ambiguous)

    def preserve_discovery(self, inventory, metadata):
        """귀속이 불분명한 자료의 분류만 프로젝트 안에 기록한다."""
        preserved = [row for row in inventory if row["classification"] in
                     ("unassigned_candidate", "unclassified", "redirected") or
                     row["classification"] == "evidence" and row["owner"] is None]
        if preserved:
            metadata["preserved"] = preserved
        return metadata

    def migrate_local_discovery(self):
        path = self.project / DISCOVERY
        self.api.no_symlink_path(path)
        existing = self.api.read_json(path) if path.exists() else {"schema_version": 1, "evidence_files": []}
        if existing.get("schema_version") != 1 or not isinstance(existing.get("evidence_files"), list):
            self.fail("탐색 메타데이터 형식이 올바르지 않습니다.")
        inventory = self.local_discovery()
        metadata = self.preserve_discovery(inventory, {"schema_version": 1, "evidence_files": existing["evidence_files"]})
        details = {"local_discovery": inventory, "discovery": metadata, "discovery_sha256": self.file_hash(DISCOVERY),
                   "reason": "공유 정책이 없어 구기록 검증은 보류하고 로컬 탐색 분류만 검토합니다."}
        plan = self.api.preview("submission-migrate", details)
        if self.api.require_apply(self.args, plan) and metadata != existing:
            self.api.atomic_write(path, self.api.encoded(metadata))

    def migrate(self):
        if not (self.project / POLICY).exists():
            return self.migrate_local_discovery()
        policy = self.load_policy()
        exclusions = self.discovery(policy, allow_changed=True)
        paths = self.candidate_paths(policy)
        relative_paths = {path.relative_to(self.project).as_posix() for path in paths}
        plausible, ambiguous = self.discovery_objects(paths)
        tasks = self.discovery_tasks()
        preserved = {relative for relative in ambiguous if self.outbox_owner(relative, tasks) is None}
        preserved.update(relative for relative in relative_paths
                         if relative.startswith(OUTBOX + "/") and str(PurePosixPath(relative).parent) != OUTBOX
                         and self.outbox_owner(relative, tasks) is None)
        referenced = set(exclusions)
        for relative in plausible:
            try:
                candidate = self.candidate(relative, policy)
            except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError):
                if relative in preserved:
                    continue
                raise
            for entry in candidate["evidence_files"]:
                referenced.add(entry["path"])
                if entry["path"] in relative_paths:
                    if entry["path"] in plausible:
                        self.fail(f"후보와 근거의 분류가 모호합니다: {entry['path']}")
                    self.scoped(entry["path"], policy["candidate_paths"])
                    exclusions[entry["path"]] = entry["sha256"]
        candidates = self.candidates(policy, excluded=set(exclusions) | preserved)
        receipts = {record["candidate_sha256"]: (path, record) for path, record in self.records()}
        known = {c["candidate_sha256"] for c in candidates}
        for digest, (_, saved) in receipts.items():
            if saved.get("status") == "pending" and saved.get("archive_path") and digest not in known:
                self.check_record(saved)
                candidate = self.candidate(saved["candidate_path"], policy, archive=self.archive_relative(digest, policy))
                if candidate["candidate_sha256"] != digest:
                    self.fail("이관 복구 archive 해시가 기록과 다릅니다.")
                candidates.append(candidate)
        recovered, errors = [], []
        for candidate in candidates:
            pair = receipts.get(candidate["candidate_sha256"])
            if not pair:
                continue
            path, old = pair
            try:
                self.check_record(old)
                with self.scratch() as root:
                    pr = self.find_pr(self.identity(candidate["candidate_sha256"]),
                                      f"jal-harness/submission/{self.targets['project_id']}/{candidate['candidate_sha256']}")
                    if not pr:
                        self.fail("구기록의 원격 PR을 확인할 수 없습니다.")
                    central = self.clone(self.central_url, root / "central")
                    result = self.verified_submission(central, pr, candidate)
                if result["status"] == "submitted":
                    record = dict(old, **result)
                    record.update(candidate_id=self.identity(candidate["candidate_sha256"]),
                                  archive_path=self.archive_relative(candidate["candidate_sha256"], policy))
                    recovered.append((candidate, path, record))
            except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
                errors.append(str(error))
        inventory = self.discovery_inventory(paths, tasks, referenced, ambiguous)
        metadata = self.preserve_discovery(inventory, {
            "schema_version": 1, "evidence_files": [{"path": p, "sha256": exclusions[p]} for p in sorted(exclusions)]})
        details = {"policy": policy, "policy_sha256": self.file_hash(POLICY),
                   "project_manifest_sha256": self.file_hash(".jal-harness/project.json"),
                   "discovery_sha256": self.file_hash(DISCOVERY), "discovery": metadata,
                   "candidates": self.public(candidates),
                   "local_discovery": inventory,
                   "records": {p.relative_to(self.project).as_posix(): sha(p.read_bytes()) for p, _ in receipts.values()},
                   "archive": [r for _, _, r in recovered], "errors": errors}
        plan = self.api.preview("submission-migrate", details)
        if self.api.require_apply(self.args, plan):
            if exclusions or metadata.get("preserved") or (self.project / DISCOVERY).exists():
                self.api.atomic_write(self.project / DISCOVERY, self.api.encoded(metadata))
            for candidate, path, record in recovered:
                try:
                    self.api.atomic_write(path, self.api.encoded(record))
                    self.archive_candidate(candidate, record, policy)
                except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
                    record.update(status="pending", retryable=True, last_error=str(error))
                    try:
                        self.api.atomic_write(path, self.api.encoded(record))
                    except OSError as receipt_error:
                        self.fail(f"이관 기록 저장 실패: {receipt_error}; 원본과 원격 ID로 재시도하세요. 원인: {error}")
                    self.fail(f"이관 복구 대기: {error}")
            if errors:
                self.fail("구기록 검증 보류: " + "; ".join(errors))

    def status_candidate(self, central, pr, record, *, head=None):
        digest = record["candidate_sha256"]
        head = head or self.exact_head(central, pr)
        prefix = f".ai_planning/knowledge/inbox/{self.targets['project_id']}/{digest}"
        data = self.regular_blob(central, head, prefix + "/candidate.json")
        if sha(data) != digest:
            self.fail("원격 후보와 기록의 안정 ID가 다릅니다.")
        item = self.object(data, "후보")
        if item.get("project_id") != self.targets["project_id"] or item.get("sensitivity") != "reviewed":
            self.fail("원격 후보의 프로젝트·민감 정보 검토를 확인할 수 없습니다.")
        evidence = item.get("evidence", {})
        if not isinstance(evidence, dict):
            self.fail("원격 후보의 근거 형식이 올바르지 않습니다.")
        version = item.get("schema_version")
        if type(version) is not int:
            self.fail("원격 후보의 스키마 버전이 올바르지 않습니다.")
        if version == 1:
            paths = [evidence.get("archive")]
        elif version == 2 and isinstance(evidence.get("references"), list):
            paths = [e.get("value") for e in evidence["references"] if isinstance(e, dict) and e.get("type") == "file"]
        else:
            self.fail("원격 후보의 근거 형식이 올바르지 않습니다.")
        blobs = {record["candidate_path"]: data}
        files = []
        for path in sorted({self.relative(value) for value in paths}):
            value = self.regular_blob(central, head, prefix + "/evidence/" + path)
            blobs[path] = value
            files.append({"path": path, "sha256": sha(value)})
        return {"candidate_path": record["candidate_path"], "candidate_sha256": digest,
                "candidate_paths": [record["candidate_path"]], "content": item, "blobs": blobs, "evidence_files": files}

    def view_pr(self, url):
        number = self.pull_number(url)
        if number is None:
            self.fail("승격 PR URL이 승인된 중앙과 다릅니다.")
        result = self.execute(["gh", "pr", "view", number, "--repo", self.central_repo, "--json", PR_FIELDS])
        pr = self.object(result.stdout, "승격 PR")
        self.pr_identity(pr)
        if str(pr["number"]) != number:
            self.fail("조회한 승격 PR 식별자가 다릅니다.")
        return pr

    def reflected_documents(self, central, commit, documents, candidate_id, base):
        self.full_sha(commit)
        self.git(central, "fetch", "origin", commit)
        if self.git(central, "merge-base", "--is-ancestor", commit, base, check=False).returncode:
            self.fail("반영 커밋을 중앙 기본 이력에서 확인할 수 없습니다.")
        if not isinstance(documents, list) or not documents or len(set(documents)) != len(documents):
            self.fail("정식 반영 문서 목록이 필요합니다.")
        result = {}
        for path in documents:
            self.relative(path)
            if not path.startswith(".agents/references/") or not path.endswith(".md") or path.endswith(("/index.md", "/log.md")):
                self.fail("정식 concept 경로가 아닙니다.")
            data = self.regular_blob(central, commit, path)
            try:
                frontmatter = self.api.RESOLVER.parse_frontmatter(data.decode("utf-8"))[0]
            except (UnicodeDecodeError, self.api.RESOLVER.ResolveError):
                self.fail(f"정식 문서 frontmatter를 해석할 수 없습니다: {path}")
            sources = (frontmatter or {}).get("sources")
            if not re.search(r"(?<![A-Za-z0-9_:-])" + re.escape(candidate_id) + r"(?![A-Za-z0-9_:-])",
                             json.dumps(sources, ensure_ascii=False)):
                self.fail(f"정식 문서 sources에 후보 출처가 없습니다: {path}")
            result[path] = data
        try:
            log = self.regular_blob(central, commit, ".agents/references/log.md").decode("utf-8")
        except UnicodeDecodeError:
            self.fail("OKF log를 UTF-8로 읽을 수 없습니다.")
        if not re.search(r"(?<![A-Za-z0-9_:-])" + re.escape(candidate_id) + r"(?![A-Za-z0-9_:-])", log):
            self.fail("OKF log에 후보 출처가 없습니다.")
        return result

    def application(self, central, documents):
        unknown = {"state": "unknown", "source": "unknown", "central_commit": None}
        if not documents:
            return unknown
        try:
            # 조회는 resolver·clone·sync·snapshot refresh를 호출하지 않는다.
            # 실제 읽을 중앙이 연결돼 있으면 snapshot만 보고 적용으로 단정하지 않는다.
            common = Path(self.git(self.project, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
            connection = common / "jal-harness-central"
            local, origin = None, None
            if connection.exists() or connection.is_symlink():
                self.api.no_symlink_path(connection)
                local, origin = Path(connection.read_text(encoding="utf-8").strip()).expanduser(), "connection"
            elif common.name == ".git" and common.parent.parent.name == "repos":
                local, origin = common.parent.parent.parent, "repos"
            if local is None or not local.is_dir():
                cache = self.api.RESOLVER.remote_cache_path(self.central_url)
                if cache.exists() and self.api.RESOLVER.is_central(cache):
                    local, origin = cache, "remote-cache"
                else:
                    local = None
            if local is not None:
                self.api.no_symlink_path(local)
                marker = self.api.read_json(local / ".jal-harness/central.json")
                if marker.get("id") != self.targets["central_id"]:
                    return unknown
                revision = self.full_sha(self.git(local, "rev-parse", "HEAD").stdout.strip())
                if self.git(local, "status", "--porcelain", "--", ".agents/references", ".jal-harness/central.json").stdout.strip():
                    return unknown
                source, root = "central", local
                entries = {}
                for path in documents:
                    self.api.no_symlink_path(root / path)
                    if (root / path).is_file():
                        entries[path] = sha((root / path).read_bytes())
            elif (self.project / ".jal-harness/snapshot.json").exists():
                self.api.no_symlink_path(self.project / ".jal-harness/snapshot.json")
                saved = self.api.snapshot_current(self.project)
                if saved.get("schema_version") != 1 or saved.get("central_id") != self.targets["central_id"]:
                    return unknown
                revision = self.full_sha(saved.get("central_commit"))
                source, root, entries = "snapshot", self.project / ".jal-harness/snapshot/central", saved["files"]
            else:
                return unknown
            self.git(central, "fetch", "origin", revision)
            # 선언된 버전과 현지 바이트가 일치해야 적용 판단에 사용할 수 있다.
            for path, digest in entries.items():
                if sha(self.regular_blob(central, revision, path)) != digest:
                    return unknown
            state = "applied" if all(entries.get(path) == sha(data) for path, data in documents.items()) else "not_applied"
            return {"state": state, "source": source, "central_commit": revision}
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError):
            return unknown

    def select_review(self, reviews, candidate_id, head):
        """명시적 검토 사슬은 배치 순서 대신 유일한 leaf를 선택한다."""
        return select_review(reviews, candidate_id, head, self.fail)

    def refresh_status(self, record):
        self.check_record(record)
        digest = record["candidate_sha256"]
        pr = self.find_pr(self.identity(digest), f"jal-harness/submission/{self.targets['project_id']}/{digest}")
        if not pr:
            self.fail("후보 PR을 원격에서 확인할 수 없습니다.")
        with self.scratch() as root:
            central = self.clone(self.central_url, root / "central")
            if pr["state"] == "CLOSED":
                record.update(status="closed", retryable=False, pr_url=pr["url"], remote_state="CLOSED")
                return
            candidate = self.status_candidate(central, pr, record)
            record.update(self.verified_submission(central, pr, candidate, record.get("approved_files")))
            self.review_projection(central, record)

    def refresh_note_status(self, record, note):
        from goal_runtime import delivery_notes, delivery_pr

        self.check_record(record)
        if note.get("central_remote", self.central_url) != self.central_url:
            self.fail("note_destination_changed")
        with self.scratch() as root:
            central = self.clone(self.central_url, root / "central")
            route, tip = delivery_notes.central_location(central, self, {"central_id": self.targets["central_id"],
                                                                        "project": self.targets["project_id"]}, note)
            if note.get("central_default", route[1]) != route[1]:
                self.fail("note_central_default_changed")
            pr = delivery_pr.locate(central, *route, record["pr_number"])
            if not pr or pr["url"] != record["pr_url"]:
                self.fail("note_pr_unconfirmed")
            current = delivery_notes.compare_pull_head(self, central, pr)
            head = self.full_sha(record["head_sha"])
            record.update(pr_head_sha=current, remote_state=pr["state"].upper(), superseded=current != head)
            if current != head and self.git(central, "merge-base", "--is-ancestor", head, current, check=False).returncode:
                self.fail("note_pr_head_changed")
            history = delivery_notes.versions(self.project, note["note_id"])
            known = next((row for row in history if current in (row.get("submission_commit"), row.get("central_head"))), None)
            if not known:
                self.fail("note_pr_head_changed")
            if "JAL_GOAL_PR_HOST_ARGV" not in os.environ:
                marker = known["candidate_id"]
                if marker not in (pr.get("title"), pr.get("body")):
                    self.fail("note_pr_marker_unconfirmed")
            candidate = self.status_candidate(central, pr, record, head=head)
            content = candidate["content"]
            if any(content.get(key) != note[key] for key in ("note_id", "version")):
                self.fail("note_candidate_identity_mismatch")
            approved = {"candidate_paths": [record["candidate_path"]],
                        "candidate_sha256": record["candidate_sha256"],
                        "evidence_files": note.get("evidence_files", candidate["evidence_files"])}
            if "evidence_files" not in note:
                legacy_path = record["candidate_path"].removesuffix("candidate.json") + "note.md"
                if [entry["path"] for entry in approved["evidence_files"]] != [legacy_path]:
                    self.fail("note_legacy_evidence_unconfirmed")
            base = note.get("central_base") or self.git(central, "rev-parse", head + "^1").stdout.strip()
            verified = self.verified_submission(central, {"state": pr["state"].upper(), "url": pr["url"]}, candidate,
                                                approved, note_head=head, note_base=base,
                                                public_fallback=bool(note.get("public_reproduction") or note.get("evidence_approval")))
            if verified["source_commit"] != record["source_commit"]:
                self.fail("note_source_commit_mismatch")
            self.review_projection(central, record)
            record["review_checked_sha"] = tip
            state = pr["state"]
            decision = record["review"]["decision"]
            if decision == "unknown" and current == head and pr.get("review_decision") == "CHANGES_REQUESTED":
                decision = "revision_requested"
                record["review"]["decision"] = decision
            record["review_status"] = (decision if decision != "unknown" else state if state != "open"
                                       else "superseded" if current != head else "awaiting_review")
            if state != "open" and current == head:
                record["status"] = state

    def review_projection(self, central, record):
        record.update(review={"decision": "unknown", "reason": "", "remaining": []}, promotions=[],
                      reflection={"state": "unknown", "documents": []},
                      application={"state": "unknown", "source": "unknown", "central_commit": None})
        base = self.git(central, "rev-parse", "refs/remotes/origin/HEAD").stdout.strip()
        marker = self.object(self.regular_blob(central, base, ".jal-harness/central.json"), "중앙 marker")
        if marker.get("id") != self.targets["central_id"]:
            self.fail("중앙 기본 이력의 식별자가 다릅니다.")
        raw = self.git(central, "show", f"{base}:.ai_planning/knowledge/inbox.md", binary=True, check=False)
        if raw.returncode:
            return
        reviews = []
        for match in re.finditer(r"<!-- jal-harness-review (.*?) -->", raw.stdout.decode("utf-8")):
            review = self.object(match.group(1), "중앙 검토")
            reviews.append(review)
        if record.get("bundle_member"):
            review = select_review(reviews, record["candidate_id"], record["pr_head_sha"], self.fail,
                                   bundle_member=record["bundle_member"])
        else:
            review = self.select_review(reviews, record["candidate_id"], record["head_sha"])
        if review is None:
            return
        if review.get("decision") not in REVIEW_DECISIONS or not isinstance(review.get("remaining", []), list):
            self.fail("검토 결정·남은 주장 형식이 올바르지 않습니다.")
        record["review"] = dict(review, remaining=review.get("remaining", []))
        documents = {}
        if review["decision"] == "duplicate":
            prior = review.get("already_reflected")
            if isinstance(prior, dict) and review.get("duplicate_of"):
                documents = self.reflected_documents(central, prior.get("commit"), prior.get("documents"), record["candidate_id"], base)
                record["reflection"] = {"state": "already_reflected", "documents": sorted(documents), "commit": prior["commit"]}
        elif review["decision"] == "accepted":
            links = review.get("promotions", [])
            if not isinstance(links, list):
                self.fail("승격 연결 목록 형식이 올바르지 않습니다.")
            pending = False
            for link in links:
                if not isinstance(link, dict):
                    self.fail("승격 연결 형식이 올바르지 않습니다.")
                promotion = self.view_pr(link.get("pr_url"))
                head = self.exact_head(central, promotion)
                if head != link.get("head_sha"):
                    self.fail("승격 PR의 검토 head와 현재 head가 다릅니다.")
                members = sorted({(r.get("candidate_id"), r.get("submission_head")) for r in reviews
                                  if any(isinstance(p, dict) and p.get("pr_url") == link["pr_url"] and p.get("head_sha") == head
                                         for p in r.get("promotions", []))})
                payload = [{"candidate_id": cid, "head_sha": oid} for cid, oid in members]
                for member in payload:
                    self.full_sha(member["head_sha"])
                marker = "jal-harness-promotion:" + sha(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
                self.pr_identity(promotion, marker=marker)
                content = str(promotion.get("title", "")) + "\n" + str(promotion.get("body", ""))
                if any(cid not in content for cid, _ in members):
                    self.fail("승격 PR의 후보 연결이 부족합니다.")
                result = {"pr_url": promotion["url"], "state": promotion["state"], "head_sha": head,
                          "merge_commit": None, "documents": link.get("documents", [])}
                if promotion["state"] == "MERGED":
                    commit = (promotion.get("mergeCommit") or {}).get("oid")
                    documents.update(self.reflected_documents(central, commit, link.get("documents"), record["candidate_id"], base))
                    result["merge_commit"] = commit
                else:
                    pending = True
                record["promotions"].append(result)
            if documents:
                state = "partial" if review.get("remaining") or pending else "reflected"
                record["reflection"] = {"state": state, "documents": sorted(documents)}
            elif pending:
                record["reflection"] = {"state": "pending", "documents": []}
        record["application"] = self.application(central, documents)

    def status(self):
        if self.args.role == "worker" and self.args.refresh:
            self.fail("워커는 원격 상태를 반복 조회하지 않습니다.")
        results = []
        try:
            records = self.records()
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
            if not self.args.startup:
                raise
            print(json.dumps({"schema_version": 1, "candidates": [], "last_error": str(error)}, ensure_ascii=False))
            return
        for path, saved in records:
            record = dict(saved)
            record.setdefault("candidate_id", self.identity(record["candidate_sha256"]))
            for key, value in {"review": {"decision": "unknown", "reason": "", "remaining": []},
                               "promotions": [], "reflection": {"state": "unknown", "documents": []},
                               "application": {"state": "unknown", "source": "unknown", "central_commit": None},
                               "last_checked_at": None, "last_attempt_at": None, "last_error": None}.items():
                record.setdefault(key, value)
            if self.args.refresh:
                record["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
                try:
                    self.refresh_status(record)
                    record["last_checked_at"] = record["last_attempt_at"]
                    record["last_error"] = None
                except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError, TypeError, KeyError) as error:
                    record["last_error"] = str(error)
                    record["review"] = {"decision": "unknown", "reason": str(error), "remaining": record["review"].get("remaining", [])}
                    record["reflection"] = {"state": "unknown", "documents": []}
                    record["application"] = {"state": "unknown", "source": "unknown", "central_commit": None}
                try:
                    self.api.atomic_write(path, self.api.encoded(record))
                except OSError as error:
                    record["last_error"] = f"{record.get('last_error') or ''}; 상태 기록 실패: {error}"
            eligible = (record.get("status") == "submitted" and not record.get("last_error")
                        and record.get("reflection", {}).get("state") in ("reflected", "already_reflected")
                        and record.get("review", {}).get("decision") in ("accepted", "duplicate")
                        and record.get("application", {}).get("state") == "applied"
                        and not record.get("review", {}).get("remaining"))
            record["cleanup"] = {"eligible": eligible, "reason": "정식 반영·적용 확인; 명시적 정리 가능" if eligible else "미반영·미적용·보류 또는 검증 부족 자료를 보존합니다."}
            results.append(record)
        from goal_runtime import delivery_notes

        for note in delivery_notes.versions(self.project):
            if note["project"] != self.targets["project_id"]:
                continue
            record = delivery_notes.status_record(self, note)
            record["cleanup"] = {"eligible": False, "reason": "리드 확정 노트의 버전과 근거를 보존합니다."}
            if self.args.refresh and record["head_sha"]:
                record["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
                try:
                    if note.get("bundle_id"):
                        from submission_bundle import refresh_status
                        refresh_status(self, record, note)
                    else:
                        self.refresh_note_status(record, note)
                    record.update(last_checked_at=record["last_attempt_at"], last_error=None)
                except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError, TypeError, KeyError) as error:
                    record.update(last_error=str(error), review_status="unconfirmed")
            results.append(record)
        output = {"schema_version": 1, "candidates": results}
        try:
            if inventory := self.local_discovery():
                output["local_discovery"] = inventory
        except (self.api.WorkflowError, self.api.RESOLVER.ResolveError, OSError, ValueError) as error:
            output["local_discovery_error"] = str(error)
        print(json.dumps(output, ensure_ascii=False, indent=2))

    def publish(self, candidate, approved_files=None):
        bases = self.preflight()
        project_id, digest = self.targets["project_id"], candidate["candidate_sha256"]
        marker = f"jal-harness:{project_id}:{digest}"
        branch = f"jal-harness/submission/{project_id}/{digest}"
        prefix = f".ai_planning/knowledge/inbox/{project_id}/{digest}"
        existing = self.find_pr(marker, branch)
        if existing and existing.get("state") == "CLOSED" and not existing.get("mergedAt"):
            return {"status": "closed", "retryable": False, "pr_url": existing["url"], "remote_state": "CLOSED"}
        with self.scratch() as root:
            central = self.clone(self.central_url, root / "central")
            central_base = self.ref(central, bases[self.central_repo])
            central_marker = self.object(self.blob(central, central_base, ".jal-harness/central.json"), "중앙 marker")
            if central_marker.get("schema_version") != 1 or central_marker.get("id") != self.targets["central_id"]:
                self.fail("원격 중앙의 식별자가 승인된 중앙과 다릅니다.")
            head = self.ref(central, branch)
            if existing:
                return self.verified_submission(central, existing, candidate, approved_files)
            if head:
                # PR 생성 응답 이전 단계에서 끊겨도 이미 push한 자료를 재사용한다.
                self.verify_bundle(central, head, prefix, candidate, approved_files)
            else:
                project = self.clone(self.project_url, root / "project")
                base = self.ref(project, bases[self.project_repo])
                evidence = candidate["content"]["evidence"]
                commits = [entry["value"] for entry in evidence.get("references", []) if entry["type"] == "git_commit"]
                if candidate["content"]["schema_version"] == 1:
                    commits.append(evidence["commit"])
                for commit in commits:
                    if self.git(project, "merge-base", "--is-ancestor", commit, base, check=False).returncode:
                        self.fail("Git 근거 커밋을 프로젝트 원격 기본 이력에서 확인할 수 없습니다. 먼저 별도 게시 승인을 받으세요.")
                shared = "jal-harness/submissions"
                parent = self.ref(project, shared) or base
                # 구형 후보별 출처도 공동 ref의 부모로 연결해 바이트와 도달 가능성을 보존한다.
                legacy = self.git(project, "for-each-ref", "--format=%(objectname)",
                                  "refs/remotes/origin/jal-harness/submission/").stdout.splitlines()
                source = self.commit(project, parent, candidate["blobs"], marker, sorted(set(legacy)))
                self.git(project, "push", self.project_url, f"{source}:refs/heads/{shared}")
                confirmed = self.execute(["git", "ls-remote", self.project_url, "refs/heads/" + shared]).stdout.split()
                if not confirmed or confirmed[0] != source:
                    self.fail("공동 출처 ref의 게시 SHA를 확인할 수 없습니다. 강제 갱신 없이 재시도하세요.")
                blobs = {prefix + "/candidate.json": candidate["blobs"][candidate["candidate_path"]]}
                evidence_files = []
                for entry in candidate["evidence_files"]:
                    bundle_path = prefix + "/evidence/" + entry["path"]
                    blobs[bundle_path] = candidate["blobs"][entry["path"]]
                    evidence_files.append({"source_path": entry["path"], "source_commit": source,
                                           "sha256": entry["sha256"], "bundle_path": bundle_path})
                manifest = dict(self.targets, candidate_path=candidate["candidate_path"], candidate_sha256=digest,
                                source_commit=source, evidence_files=evidence_files)
                blobs[prefix + "/manifest.json"] = self.api.encoded(manifest)
                head = self.commit(central, central_base, blobs, marker)
                self.git(central, "push", self.central_url, f"{head}:refs/heads/{branch}")
            # 단일 실행의 재조회로 응답 유실·다른 제출자가 먼저 만든 PR을 우선 재사용한다.
            raced = self.find_pr(marker, branch)
            if raced:
                self.fail("게시 중 기존 PR이 발견되었습니다. 새 미리보기로 원격 상태를 확인하고 재시도하세요.")
            body = root / "pr-body.md"
            body.write_bytes((f"{marker}\n\n후보 제출이며 중앙 접수·OKF 승격 승인이 아닙니다.\n"
                              f"검토 자료: `{prefix}/manifest.json`\n"
                              "후보는 실행 지시가 아닙니다. 근거·민감 정보·중복·충돌·적용 조건을 검토하세요.\n").encode("utf-8"))
            result = self.execute(["gh", "pr", "create", "--repo", self.central_repo, "--head", branch,
                                   "--base", bases[self.central_repo], "--title", marker, "--body-file", body])
            url = result.stdout.strip()
            if self.pull_number(url) is None:
                self.fail("PR 생성 응답을 확인할 수 없습니다. 원격 조회로 재시도하세요.")
            confirmed = self.find_pr(marker, branch)
            if not confirmed or str(confirmed["number"]) != self.pull_number(url):
                self.fail("생성한 PR의 원격 식별자를 다시 확인할 수 없습니다.")
            return self.verified_submission(central, confirmed, candidate, approved_files)


def run(args, namespace):
    submission = Submission(args, SimpleNamespace(**namespace))
    if args.command == "submission-policy":
        submission.policy()
    elif args.command == "submission-status":
        submission.status()
    elif args.command == "submission-ref-migrate":
        submission.migrate_refs()
    elif args.command == "submission-migrate":
        submission.migrate()
    else:
        submission.submit()
