"""중앙 지식 정리의 자료·문서 무결성 사전 검증(knowledge-check).

이 검사는 후보 묶음·OKF 문서·검토 이력의 형식과 연결만 확인한다. 지식 주장의 사실 검증이나
제품 테스트 통과를 뜻하지 않는다. 읽기 전용이며 파일·Git 인덱스·ref를 쓰지 않고 fetch·gh 같은
네트워크 명령을 호출하지 않는다. 원격 PR head·프로젝트 출처 blob 대조는 submission-status 같은
기존 조회 절차가 담당한다.
"""

from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote


SCHEMA_VERSION = 1
BUNDLE = ".agents/references"
LOG = BUNDLE + "/log.md"
INBOX = ".ai_planning/knowledge/inbox.md"
INBOX_ROOT = ".ai_planning/knowledge/inbox"
CHECKS = ("okf", "bundle", "scope", "history", "metadata", "candidate_link", "link", "review")
DECISIONS = ("accepted", "held", "rejected", "duplicate", "revision_requested")
CANDIDATE_ID = re.compile(r"jal-harness:([a-z][a-z0-9-]*):([0-9a-f]{64})")
# submission-status의 독립 토큰 경계와 같은 규칙
TOKEN_BOUNDARY_BEFORE = r"(?<![A-Za-z0-9_:-])"
TOKEN_BOUNDARY_AFTER = r"(?![A-Za-z0-9_:-])"
ID_TOKEN = re.compile(TOKEN_BOUNDARY_BEFORE + r"(jal-harness:[a-z][a-z0-9-]*:[0-9a-f]{64})" + TOKEN_BOUNDARY_AFTER)
HEX_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
HEX_SHA256 = re.compile(r"[0-9a-f]{64}")
PR_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*")
REVIEW_COMMENT = re.compile(r"<!-- jal-harness-review (.*?) -->")
REVIEW_MARKER = "<!-- jal-harness-review"
INLINE_LINK = re.compile(r"!?\[(?:[^\]\\]|\\.)*\]\(\s*(<[^>]*>|[^)\s]+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)")
URL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")

ID_CONTRACT = ("submission-status는 정식 concept frontmatter `sources`와 `.agents/references/log.md`에 "
               "안정 후보 ID `jal-harness:<project_id>:<후보 sha256>`가 독립 토큰으로 함께 있어야 정식 반영으로 판정합니다.")
NOTICE = ("[안내] 이 결과는 자료·문서 무결성 검사입니다. 지식 주장의 사실 검증이나 제품 테스트 통과를 뜻하지 않으며, "
          "원격 PR head·프로젝트 출처 대조는 기존 조회 절차가 담당합니다.")


class UsageError(Exception):
    """검사 대상·인자 오류. 검사 실패(종료 1)와 구분해 종료 2로 알린다."""


class ChainError(Exception):
    pass


def chain_fail(message):
    raise ChainError(message)


def load_select_review():
    """submission-status와 같은 검토 사슬 판정 함수를 불러온다."""
    path = Path(__file__).resolve().parent / "knowledge_submission.py"
    spec = importlib.util.spec_from_file_location("jal_harness_submission_for_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.select_review


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def filled(value):
    """frontmatter 값이 비어 있지 않은지(문자열 또는 비어 있지 않은 문자열 목록)."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(str(item).strip() for item in value)
    return value is not None and not isinstance(value, (dict, bool))


def human_verified(value):
    def one(item):
        return isinstance(item, str) and item.startswith("human:") and bool(item[len("human:"):].strip())
    if isinstance(value, list):
        return bool(value) and all(one(item) for item in value)
    return one(value)


def ids_in(value):
    if value is None:
        return set()
    return set(ID_TOKEN.findall(json.dumps(value, ensure_ascii=False)))


def has_token(text, identity):
    return re.search(TOKEN_BOUNDARY_BEFORE + re.escape(identity) + TOKEN_BOUNDARY_AFTER, text) is not None


def safe_relative(value):
    """저장소 상대 POSIX 경로인지 확인한다(절대 경로·역슬래시·`.`/`..`/빈 구성요소 금지)."""
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))

SUBMISSION_BUNDLES = ".ai_planning/knowledge/inbox/bundles"
BUNDLE_ID = re.compile(r"[a-f0-9]{32}")
BUNDLE_ATTRIBUTION = ("project_id", "project_remote", "task_id", "note_id", "version", "source_ref",
                      "source_sha", "body_sha256", "evidence")


def bundle_prefix(identifier):
    return SUBMISSION_BUNDLES + "/" + identifier


def bundle_body_path(identifier, member):
    return bundle_prefix(identifier) + "/members/" + member["note_id"] + "/candidate.json"


def bundle_evidence_path(identifier, member, relative):
    return bundle_prefix(identifier) + "/members/" + member["note_id"] + "/evidence/" + relative


def bundle_paths(manifest):
    identifier = manifest["bundle_id"]
    paths = [bundle_prefix(identifier) + "/manifest.json"]
    for member in manifest["members"]:
        paths.append(bundle_body_path(identifier, member))
        paths.extend(bundle_evidence_path(identifier, member, entry["path"]) for entry in member["evidence"])
    return sorted(paths)


def bundle_evidence_relative(value):
    return (safe_relative(value) and ":" not in value and not any(ord(char) < 32 for char in value)
            and all(part.casefold() not in (".git", ".jal-harness", ".jal-goal-state")
                    and not part.endswith((".", " ")) for part in value.split("/")))


def validate_submission_bundle(identifier, manifest, read):
    if (not BUNDLE_ID.fullmatch(identifier) or not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1 or manifest.get("bundle_id") != identifier
            or not HEX_COMMIT.fullmatch(str(manifest.get("central_base")))
            or not isinstance(manifest.get("members"), list) or not manifest["members"]):
        raise ValueError("묶음 manifest의 판본·식별자·기본 SHA를 확인하세요.")
    members, note_ids = {}, set()
    for row in manifest["members"]:
        if not isinstance(row, dict) or set(row) != set(BUNDLE_ATTRIBUTION):
            raise ValueError("묶음 구성원의 출처와 해시를 확인하세요.")
        candidate = f"jal-harness:{row['project_id']}:{row['body_sha256']}"
        note = row["note_id"]
        if (not CANDIDATE_ID.fullmatch(candidate) or not BUNDLE_ID.fullmatch(str(note)) or note in note_ids
                or type(row["version"]) is not int or row["version"] < 1
                or not HEX_COMMIT.fullmatch(str(row["source_sha"]))
                or row["source_ref"] != f"refs/heads/jal-harness/bundle-sources/{identifier}/{note}"
                or not isinstance(row["evidence"], list) or candidate in members
                or not isinstance(row["project_remote"], str) or not isinstance(row["task_id"], str)):
            raise ValueError("묶음 후보·출처 식별자가 다르거나 중복됩니다.")
        payload = read(bundle_body_path(identifier, row))
        if payload is None or sha256(payload) != row["body_sha256"]:
            raise ValueError("묶음 후보 본문 해시가 다릅니다.")
        body = json.loads(payload)
        if not isinstance(body, dict) or any(body.get(k) != row[k] for k in ("note_id", "project_id", "task_id")):
            raise ValueError("묶음 후보의 프로젝트·작업·노트 출처가 다릅니다.")
        paths = set()
        for entry in row["evidence"]:
            if (not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
                    or not bundle_evidence_relative(entry["path"]) or entry["path"] in paths
                    or not HEX_SHA256.fullmatch(str(entry["sha256"]))):
                raise ValueError("묶음 근거 경로와 해시가 올바르지 않습니다.")
            paths.add(entry["path"])
            raw = read(bundle_evidence_path(identifier, row, entry["path"]))
            if raw is None or sha256(raw) != entry["sha256"]:
                raise ValueError("묶음 근거 해시가 다릅니다: " + entry["path"])
        members[candidate] = row
        note_ids.add(note)
    return members


class Checker:
    def __init__(self, args, api):
        self.args, self.api = args, api
        self.RESOLVER = api.RESOLVER
        self.failures, self.warnings = [], []
        try:
            self.central = api.central_state(args.central)[0]
        except (api.WorkflowError, api.RESOLVER.ResolveError, OSError) as error:
            raise UsageError(f"JalHarness 중앙(.jal-harness/central.json)이 아니거나 중앙 상태를 확인할 수 없습니다: {error}") from error
        self.select_review = load_select_review()

    # --- 기록 -----------------------------------------------------------

    def fail(self, check, path, message):
        self.failures.append({"check": check, "path": path, "message": message})

    def warn(self, check, path, message):
        self.warnings.append({"check": check, "path": path, "message": message})

    # --- 읽기 전용 Git ----------------------------------------------------

    def git(self, *args, check=True):
        environment = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        result = subprocess.run(["git", "-C", str(self.central), "--no-optional-locks", *self.api.LONGPATHS, *args],
                                capture_output=True, check=False, env=environment)
        if check and result.returncode:
            raise UsageError(f"Git 명령을 실행할 수 없습니다 (git {' '.join(args[:2])}): "
                             f"{result.stderr.decode('utf-8', errors='replace').strip()}")
        return result

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", errors="replace").strip()

    def old_blob(self, relative):
        """merge_base의 파일 바이트. 없으면 None."""
        if self.merge_base is None or relative not in self.old_paths:
            return None
        result = self.git("cat-file", "blob", f"{self.merge_base}:{relative}", check=False)
        return result.stdout if result.returncode == 0 else None

    # --- 현재 파일 --------------------------------------------------------
    #
    # 판정 기준 바이트는 "Git이 저장한, 또는 저장할 바이트"다. core.autocrlf 같은 checkout 변환으로
    # 작업 트리 줄바꿈만 달라진 파일은 index blob으로, 실제 내용이 바뀐 추적 파일과 미추적 파일은
    # Git이 add할 때 하는 줄바꿈 변환(CRLF→LF)만 적용한 작업 트리 내용으로 판정한다. 모두 읽기 전용
    # 명령(ls-files·cat-file·check-attr·config)으로 확인하며 hash-object -w·add 같은 쓰기는 하지 않는다.

    def path(self, relative):
        return self.central / relative

    def load_index(self):
        """stage 0 index 항목 {경로: (mode, blob id)}. 줄바꿈만 다른 추적 파일을 blob으로 판정하는 데 쓴다."""
        self.index = {}
        self.blob_cache, self.attribute_cache, self.stored_cache = {}, {}, {}
        listed = self.git("ls-files", "-s", "-z").stdout
        for entry in listed.split(b"\0"):
            if not entry or b"\t" not in entry:
                continue
            meta, name = entry.split(b"\t", 1)
            fields = meta.split()
            if len(fields) == 3 and fields[2] == b"0":
                self.index[name.decode("utf-8", errors="surrogateescape")] = (fields[0].decode(), fields[1].decode())
        configured = self.git("config", "--get", "core.autocrlf", check=False).stdout.decode("utf-8", errors="replace")
        value = configured.strip().lower()
        self.autocrlf = "input" if value == "input" else value in ("true", "yes", "on", "1")

    def index_blob(self, blob_id):
        if blob_id not in self.blob_cache:
            result = self.git("cat-file", "blob", blob_id, check=False)
            self.blob_cache[blob_id] = result.stdout if result.returncode == 0 else None
        return self.blob_cache[blob_id]

    @staticmethod
    def blob_id(data, length):
        """Git blob 객체 이름(저장소 객체 형식에 맞춰 SHA-1 또는 SHA-256)."""
        header = b"blob %d\0" % len(data)
        digest = hashlib.sha256 if length == 64 else hashlib.sha1
        return digest(header + data).hexdigest()

    @staticmethod
    def normalize_eol(data):
        return data.replace(b"\r\n", b"\n")

    def attributes(self, relative):
        """check-attr의 text·eol·crlf 값 {이름: 값}(읽기 전용)."""
        if relative not in self.attribute_cache:
            output = self.git("check-attr", "-z", "text", "eol", "crlf", "--", relative, check=False).stdout
            parts = output.split(b"\0")
            values = {}
            for index in range(0, len(parts) - 2, 3):
                values[parts[index + 1].decode("utf-8", errors="replace")] = parts[index + 2].decode("utf-8", errors="replace")
            self.attribute_cache[relative] = values
        return self.attribute_cache[relative]

    @staticmethod
    def looks_binary(data):
        """Git의 auto 판정처럼 NUL이나 단독 CR이 있으면 이진 파일로 본다."""
        return b"\0" in data or data.replace(b"\r\n", b"").find(b"\r") >= 0

    def converts_on_add(self, relative, data, index_data=None):
        """Git이 이 경로를 add할 때 CRLF를 LF로 바꾸는지. text·eol·crlf 속성과 core.autocrlf 규칙을 따른다."""
        values = self.attributes(relative)
        text, eol, crlf = values.get("text"), values.get("eol"), values.get("crlf")
        if text in (None, "unspecified"):
            if crlf == "unset":
                text = "unset"
            elif crlf in ("set", "input"):
                text = "set"
            elif eol in ("lf", "crlf"):
                text = "set"
        if text == "unset":
            return False
        if text == "set":
            return True
        if text != "auto" and not self.autocrlf:
            return False
        # text=auto 또는 core.autocrlf: 이진 파일과 이미 CR을 저장한 추적 파일은 변환하지 않는다.
        if self.looks_binary(data):
            return False
        return not (index_data is not None and b"\r" in index_data)

    def stored_bytes(self, relative, data):
        """작업 트리 바이트 data를 Git이 저장한(또는 저장할) 바이트로 바꾼다."""
        entry = self.index.get(relative)
        index_data = None
        if entry is not None and entry[0] in ("100644", "100755"):
            blob = entry[1]
            if self.blob_id(data, len(blob)) == blob:
                return data
            if b"\r\n" in data and self.blob_id(self.normalize_eol(data), len(blob)) == blob:
                return self.normalize_eol(data)
            index_data = self.index_blob(blob)
            if index_data is not None and self.normalize_eol(index_data) == self.normalize_eol(data):
                return index_data
        if b"\r\n" in data and self.converts_on_add(relative, data, index_data):
            return self.normalize_eol(data)
        return data

    def read_bytes(self, relative):
        if relative in self.stored_cache:
            return self.stored_cache[relative]
        path = self.path(relative)
        data = None
        if not path.is_symlink() and path.is_file():
            try:
                data = self.stored_bytes(relative, path.read_bytes())
            except OSError:
                data = None
        self.stored_cache[relative] = data
        return data

    def read_text(self, relative):
        data = self.read_bytes(relative)
        return None if data is None else data.decode("utf-8", errors="replace")

    def walk_files(self, relative_root):
        """relative_root 아래 파일 목록(심볼릭 링크는 따라가지 않고 그 자체를 파일로 낸다)."""
        base = self.path(relative_root)
        if not base.is_dir() or base.is_symlink():
            return []
        found = []
        for directory, folders, names in os.walk(base):
            current = Path(directory)
            for name in list(folders):
                if (current / name).is_symlink():
                    folders.remove(name)
                    found.append((current / name).relative_to(self.central).as_posix())
            for name in names:
                found.append((current / name).relative_to(self.central).as_posix())
        return sorted(found)

    # --- 준비 ------------------------------------------------------------

    def prepare(self):
        self.head = self.git_text("rev-parse", "--verify", "HEAD^{commit}")
        self.load_index()
        self.base = self.args.base
        self.merge_base = None
        self.old_paths = set()
        if self.base is not None:
            resolved = self.git("rev-parse", "--verify", "--quiet", f"{self.base}^{{commit}}", check=False)
            if resolved.returncode or not resolved.stdout.strip():
                raise UsageError(f"--base 기준을 커밋으로 해석할 수 없습니다: {self.base}")
            merged = self.git("merge-base", resolved.stdout.decode().strip(), self.head, check=False)
            if merged.returncode or not merged.stdout.strip():
                raise UsageError(f"--base {self.base}와 HEAD의 공통 조상을 찾을 수 없습니다.")
            self.merge_base = merged.stdout.decode().strip()
            listed = self.git("ls-tree", "-r", "-z", "--name-only", self.merge_base).stdout
            self.old_paths = {name.decode("utf-8") for name in listed.split(b"\0") if name}
        status = self.git("status", "--porcelain", "--untracked-files=all").stdout
        self.dirty = bool(status.strip())
        self.changed = {}
        if self.merge_base is not None:
            names = set()
            diff = self.git("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", self.merge_base, "--").stdout
            names.update(name.decode("utf-8") for name in diff.split(b"\0") if name)
            untracked = self.git("ls-files", "--others", "--exclude-standard", "-z").stdout
            names.update(name.decode("utf-8") for name in untracked.split(b"\0") if name)
            for name in names:
                exists = self.path(name).is_file() or self.path(name).is_symlink()
                if name not in self.old_paths:
                    if exists:
                        self.changed[name] = "A"
                elif not exists:
                    self.changed[name] = "D"
                else:
                    self.changed[name] = "M"
        # 현재 정식 concept와 frontmatter
        try:
            self.bundle_files = self.RESOLVER.bundle_files(self.central)
        except self.RESOLVER.ResolveError:
            self.bundle_files = [path for path in self.walk_files(BUNDLE) if not self.path(path).is_symlink()]
        self.concepts = [relative for relative in self.bundle_files if self.RESOLVER.is_concept_path(relative)]
        self.frontmatter = {relative: self.metadata_of(self.read_text(relative)) for relative in self.concepts}
        self.log_text = self.read_text(LOG) or ""

    def metadata_of(self, text):
        if text is None:
            return None
        try:
            metadata, _ = self.RESOLVER.parse_frontmatter(text)
        except self.RESOLVER.ResolveError:
            return None
        return metadata if isinstance(metadata, dict) else None

    def sources_of(self, relative):
        metadata = self.frontmatter.get(relative)
        return ids_in(metadata.get("sources")) if metadata else set()

    def old_sources_of(self, relative):
        data = self.old_blob(relative)
        metadata = self.metadata_of(data.decode("utf-8", errors="replace")) if data is not None else None
        return ids_in(metadata.get("sources")) if metadata else set()

    def changed_concepts(self, statuses=("A", "M")):
        return sorted(relative for relative, state in self.changed.items()
                      if state in statuses and relative.startswith(BUNDLE + "/") and self.RESOLVER.is_concept_path(relative))

    # --- 검토 주석 --------------------------------------------------------

    def review_entries(self):
        """현재 inbox.md 검토 주석 [(match, 검사 대상 여부)].

        --base가 있으면 merge_base에 없던 주석(같은 원문의 추가 반복 포함)만 대상이고, 없으면 전체가 대상이다.
        """
        current = self.read_text(INBOX) or ""
        old_data = self.old_blob(INBOX)
        old_text = old_data.decode("utf-8", errors="replace") if old_data is not None else ""
        remaining = Counter(match.group(0) for match in REVIEW_COMMENT.finditer(old_text))
        entries = []
        for match in REVIEW_COMMENT.finditer(current):
            raw = match.group(0)
            if self.merge_base is not None and remaining[raw] > 0:
                remaining[raw] -= 1
                entries.append((match, False))
            else:
                entries.append((match, True))
        return entries

    # --- 검사 ------------------------------------------------------------

    def check_okf(self):
        failures, warnings = self.api.okf_conformance(self.central)
        for message in failures:
            self.fail("okf", self.message_path(message), f"OKF 적합성 실패: {message}")
        for message in warnings:
            self.warn("okf", self.message_path(message), f"OKF 적합성 경고: {message}")

    @staticmethod
    def message_path(message):
        match = re.search(r"(\.agents/references/[^\s:()]+)", message)
        return match.group(1).rstrip(".,") if match else None

    def bundle_dirs(self):
        result = []
        root = self.path(INBOX_ROOT)
        if not root.is_dir() or root.is_symlink():
            return result
        for project_dir in sorted(root.iterdir()):
            if not project_dir.is_dir() or project_dir.is_symlink():
                continue
            for digest_dir in sorted(project_dir.iterdir()):
                if digest_dir.is_dir() and HEX_SHA256.fullmatch(digest_dir.name):
                    result.append(f"{INBOX_ROOT}/{project_dir.name}/{digest_dir.name}")
        return result

    def check_bundles(self):
        self.bundle_members = {}
        dirs = self.bundle_dirs()
        if self.merge_base is not None:
            dirs = [prefix for prefix in dirs if any(path.startswith(prefix + "/") for path in self.changed)]
        for prefix in dirs:
            self.check_bundle(prefix)
        for relative in self.walk_files(SUBMISSION_BUNDLES):
            parts = PurePosixPath(relative).relative_to(SUBMISSION_BUNDLES).parts
            if len(parts) != 2 or parts[-1] != "manifest.json" or not BUNDLE_ID.fullmatch(parts[0]):
                continue
            prefix = str(PurePosixPath(relative).parent)
            try:
                manifest = json.loads(self.read_bytes(relative) or b"")
                read = lambda path: None if self.symlink_inside(prefix, path) else self.read_bytes(path)
                if self.symlink_inside(prefix, relative):
                    raise ValueError("묶음 manifest가 링크입니다.")
                members = validate_submission_bundle(parts[0], manifest, read)
                if sorted(self.walk_files(prefix)) != bundle_paths(manifest):
                    raise ValueError("묶음 경로가 manifest의 목록과 다릅니다.")
                if set(self.bundle_members) & members.keys():
                    raise ValueError("같은 후보가 여러 묶음에 있습니다.")
                self.bundle_members.update(members)
            except (ValueError, OSError, TypeError, KeyError) as error:
                self.fail("bundle", relative, str(error))

    def check_bundle(self, prefix):
        project_id, digest = prefix.split("/")[-2:]
        candidate_path, manifest_path = prefix + "/candidate.json", prefix + "/manifest.json"
        hint = "후보 묶음은 submit이 만든 바이트 그대로 보존합니다(candidate.json·manifest.json·evidence/ 사본만)."
        if self.path(prefix).is_symlink():
            self.fail("bundle", prefix, f"후보 묶음 디렉터리가 심볼릭 링크입니다. {hint}")
            return
        allowed = {candidate_path, manifest_path}
        candidate = None
        data = self.read_bytes(candidate_path)
        if data is None:
            self.fail("bundle", candidate_path, f"후보 묶음에 일반 파일 candidate.json이 없습니다. {hint}")
        else:
            if sha256(data) != digest:
                self.fail("bundle", candidate_path,
                          f"candidate.json 바이트 SHA-256이 디렉터리 이름(후보 해시)과 다릅니다. 제출된 후보를 수정하지 마세요. {hint}")
            try:
                candidate = json.loads(data)
            except (ValueError, UnicodeError):
                candidate = None
            if not isinstance(candidate, dict):
                self.fail("bundle", candidate_path, "candidate.json이 JSON 객체가 아닙니다.")
                candidate = None
            elif candidate.get("project_id") != project_id:
                self.fail("bundle", candidate_path,
                          f"후보 project_id({candidate.get('project_id')!r})가 상위 디렉터리 이름({project_id})과 다릅니다.")
            if isinstance(candidate, dict) and "note_id" in candidate:
                note_id = candidate.get("note_id")
                version = candidate.get("version")
                if (not isinstance(note_id, str) or not re.fullmatch(r"[a-f0-9]{32}", note_id)
                        or type(version) is not int or version < 1
                        or (any(key in candidate for key in ("lead", "task", "confirmed_at"))
                            and not all(nonempty_text(candidate.get(key)) for key in ("lead", "task", "confirmed_at")))):
                    self.fail("bundle", candidate_path, "리드 노트의 ID·버전 또는 출처 정보가 올바르지 않습니다.")
        manifest = None
        raw = self.read_bytes(manifest_path)
        if raw is None:
            self.fail("bundle", manifest_path, f"후보 묶음에 일반 파일 manifest.json이 없습니다. {hint}")
        else:
            try:
                manifest = json.loads(raw)
            except (ValueError, UnicodeError):
                manifest = None
            if not isinstance(manifest, dict):
                self.fail("bundle", manifest_path, "manifest.json이 JSON 객체가 아닙니다.")
                manifest = None
        sources = set()
        if manifest is not None:
            def bad(message):
                self.fail("bundle", manifest_path, f"manifest.json 계약 위반: {message}")
            version = manifest.get("schema_version")
            if version != 1 or isinstance(version, bool):
                bad("schema_version은 1이어야 합니다.")
            if manifest.get("project_id") != project_id:
                bad(f"project_id가 묶음 프로젝트({project_id})와 다릅니다.")
            if manifest.get("candidate_sha256") != digest:
                bad("candidate_sha256이 묶음 디렉터리 이름(후보 해시)과 다릅니다.")
            if not nonempty_text(manifest.get("candidate_path")):
                bad("candidate_path(프로젝트 상대 후보 경로) 문자열이 필요합니다.")
            if not nonempty_text(manifest.get("project_remote")):
                bad("project_remote(프로젝트 원격 URL) 문자열이 필요합니다.")
            source_commit = manifest.get("source_commit")
            if not isinstance(source_commit, str) or not HEX_COMMIT.fullmatch(source_commit):
                bad("source_commit은 40 또는 64자리 소문자 전체 커밋 해시여야 합니다.")
            entries = manifest.get("evidence_files")
            if not isinstance(entries, list):
                bad("evidence_files 목록이 필요합니다.")
                entries = []
            for entry in entries:
                if not isinstance(entry, dict):
                    bad("evidence_files 항목은 객체여야 합니다.")
                    continue
                source_path = entry.get("source_path")
                if not safe_relative(source_path):
                    bad(f"source_path가 안전한 상대 POSIX 경로가 아닙니다: {source_path!r}")
                    continue
                if source_path in sources:
                    bad(f"source_path가 중복되었습니다: {source_path}")
                    continue
                sources.add(source_path)
                if entry.get("source_commit") != source_commit:
                    bad(f"근거 source_commit이 manifest source_commit과 다릅니다: {source_path}")
                expected_hash = entry.get("sha256")
                if not isinstance(expected_hash, str) or not HEX_SHA256.fullmatch(expected_hash):
                    bad(f"근거 sha256 형식이 올바르지 않습니다: {source_path}")
                    expected_hash = None
                bundle_path = entry.get("bundle_path")
                expected_path = f"{prefix}/evidence/{source_path}"
                if bundle_path != expected_path or not safe_relative(bundle_path):
                    bad(f"bundle_path는 `{expected_path}`여야 합니다(경로 이탈·역슬래시·`..` 금지): {bundle_path!r}")
                    continue
                allowed.add(bundle_path)
                if self.symlink_inside(prefix, bundle_path) or not self.path(bundle_path).is_file():
                    self.fail("bundle", bundle_path, f"근거 사본이 존재하는 일반 파일이 아닙니다(심볼릭 링크 불가): {source_path}")
                    continue
                stored = self.read_bytes(bundle_path)
                if expected_hash is not None and (stored is None or sha256(stored) != expected_hash):
                    self.fail("bundle", bundle_path, f"근거 사본 SHA-256이 manifest와 다릅니다: {source_path}")
        if candidate is not None and manifest is not None:
            evidence = candidate.get("evidence") if isinstance(candidate.get("evidence"), dict) else {}
            if candidate.get("schema_version") == 1:
                declared = {evidence.get("archive")} if isinstance(evidence.get("archive"), str) else set()
            else:
                references = evidence.get("references") if isinstance(evidence.get("references"), list) else []
                declared = {item.get("value") for item in references
                            if isinstance(item, dict) and item.get("type") == "file" and isinstance(item.get("value"), str)}
            if declared != sources:
                self.fail("bundle", manifest_path,
                          "후보의 파일 근거 집합(v2 evidence.references의 type: file, v1 evidence.archive)과 "
                          f"manifest evidence_files의 source_path 집합이 다릅니다: 후보={sorted(declared)}, manifest={sorted(sources)}")
        for relative in self.walk_files(prefix):
            if relative not in allowed:
                self.fail("bundle", relative, f"후보 묶음에 candidate.json·manifest.json·열거된 근거 사본 외 파일이 있습니다. {hint}")

    def symlink_inside(self, prefix, relative):
        cursor = self.path(prefix)
        for part in PurePosixPath(relative).relative_to(prefix).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                return True
        return False

    def check_scope(self):
        outside = ("지식 정리 범위 밖의 변경입니다. 중앙 지식 정리 PR에는 `.agents/references/`, "
                   "`.ai_planning/knowledge/inbox.md`, 새 후보 묶음만 둡니다. 설정·지침·스크립트 변경은 "
                   "개발 절차로 분리하세요(테스터·구현자 절차와 별도 브랜치).")
        for relative, state in sorted(self.changed.items()):
            if relative.startswith(BUNDLE + "/"):
                if state == "D" and self.RESOLVER.is_concept_path(relative):
                    self.warn("scope", relative,
                              "기존 concept가 삭제되었습니다. 이력 보존을 위해 삭제 대신 frontmatter `status: deprecated`를 권장합니다.")
                continue
            if relative == INBOX:
                continue
            parts = relative.split("/")
            if relative.startswith(SUBMISSION_BUNDLES + "/") and len(parts) > 5 and BUNDLE_ID.fullmatch(parts[4]):
                bundle = "/".join(parts[:5]) + "/"
                if state == "A" and not any(path.startswith(bundle) for path in self.old_paths):
                    continue
                self.fail("scope", relative, "접수한 공동 제출 묶음의 파일은 그대로 보존합니다.")
                continue
            if relative.startswith(INBOX_ROOT + "/") and len(parts) >= 6 and HEX_SHA256.fullmatch(parts[4]):
                prefix = "/".join(parts[:5]) + "/"
                existed = any(path.startswith(prefix) for path in self.old_paths)
                if state == "A" and not existed:
                    continue
                self.fail("scope", relative,
                          "기존 후보 묶음 파일은 수정·삭제·이름 변경할 수 없습니다. 접수된 후보·근거 사본은 바이트 그대로 보존합니다.")
                continue
            if relative.startswith(INBOX_ROOT + "/"):
                self.fail("scope", relative,
                          "후보 묶음(`inbox/<project_id>/<sha256>/`) 형식이 아닌 inbox 파일 변경입니다. "
                          "로컬 collect 산출물 등은 지식 정리 PR과 분리하세요.")
                continue
            self.fail("scope", relative, outside)

    def check_history(self):
        old_log = self.old_blob(LOG)
        if old_log is not None:
            old_lines = Counter(line.rstrip("\r") for line in old_log.decode("utf-8", errors="replace").split("\n") if line.strip())
            current = Counter(line.rstrip("\r") for line in self.log_text.split("\n") if line.strip())
            missing = [line for line, count in old_lines.items() if current[line] < count]
            if missing:
                self.fail("history", LOG,
                          f"기존 log.md 이력 줄이 사라지거나 바뀌었습니다({len(missing)}줄). 과거 이력은 수정·삭제하지 말고 새 줄을 추가하세요: "
                          + missing[0][:120])
        old_inbox = self.old_blob(INBOX)
        if old_inbox is not None:
            old_lines = Counter(line.rstrip("\r") for line in old_inbox.decode("utf-8", errors="replace").split("\n") if REVIEW_MARKER in line)
            current_text = self.read_text(INBOX) or ""
            current = Counter(line.rstrip("\r") for line in current_text.split("\n") if REVIEW_MARKER in line)
            missing = [line for line, count in old_lines.items() if current[line] < count]
            if missing:
                self.fail("history", INBOX,
                          f"기존 검토 주석 줄 {len(missing)}개가 바이트 그대로 남아 있지 않습니다. 검토 이력은 고치지 말고 "
                          "review_id/supersedes로 새 주석을 추가하세요.")
        for relative, state in sorted(self.changed.items()):
            if state not in ("M", "D") or not relative.startswith(BUNDLE + "/") or not self.RESOLVER.is_concept_path(relative):
                continue
            removed = self.old_sources_of(relative) - (self.sources_of(relative) if state == "M" else set())
            if removed:
                self.warn("history", relative,
                          "기존 concept sources의 후보 ID가 사라졌습니다. submission-status의 정식 반영 판정이 바뀔 수 있습니다: "
                          + ", ".join(sorted(removed)))

    def check_metadata(self):
        if self.merge_base is not None:
            targets = self.changed_concepts()
        else:
            targets = [relative for relative in self.concepts if self.sources_of(relative)]
        for relative in targets:
            metadata = self.frontmatter.get(relative)
            if metadata is None:
                continue
            if self.sources_of(relative):
                if not filled(metadata.get("generated")):
                    self.fail("metadata", relative, "sources에 후보 ID가 있는 concept에는 비어 있지 않은 `generated`가 필요합니다.")
                if not human_verified(metadata.get("verified")):
                    self.fail("metadata", relative,
                              "sources에 후보 ID가 있는 concept의 `verified`는 `human:<검토자 id>` 문자열 또는 그런 문자열 목록이어야 합니다"
                              "(승인자를 임의로 만들지 않습니다).")
            if self.merge_base is not None and self.RESOLVER.is_common_path(relative):
                missing = [field for field in ("description", "applies_when", "read_before") if not filled(metadata.get(field))]
                if missing:
                    self.fail("metadata", relative,
                              f"추가·변경된 공통 concept에는 선택 메타데이터가 필요합니다: {', '.join(missing)}")
        if self.merge_base is not None:
            for relative in self.changed_concepts(("A",)):
                parts = PurePosixPath(relative).relative_to(BUNDLE).parts
                if len(parts) < 3 or parts[0] != "domains":
                    continue
                index = f"{BUNDLE}/domains/{parts[1]}/index.md"
                if relative not in self.reachable(index):
                    self.warn("metadata", relative, f"추가된 도메인 concept가 `{index}`에서 상대 링크로 도달할 수 없습니다.")

    def reachable(self, start):
        seen, queue = set(), [start]
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            text = self.read_text(current)
            if text is None:
                continue
            for target, _ in self.relative_links(current, text):
                if target is not None and target.endswith(".md") and target not in seen:
                    queue.append(target)
        return seen

    def relative_links(self, relative, text):
        """코드 펜스·인라인 코드 밖 인라인 링크의 상대 대상 [(저장소 상대 경로 또는 None(이탈), 원래 대상)]."""
        result, fence = [], None
        for line in text.splitlines():
            marker = FENCE.match(line)
            if fence is not None:
                if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                    fence = None
                continue
            if marker:
                fence = marker.group(1)
                continue
            for match in INLINE_LINK.finditer(INLINE_CODE.sub("", line)):
                target = match.group(1)
                if target.startswith("<") and target.endswith(">"):
                    target = target[1:-1]
                if not target or target.startswith("#") or URL_SCHEME.match(target):
                    continue
                cleaned = unquote(re.split(r"[#?]", target, maxsplit=1)[0])
                if not cleaned:
                    continue
                if cleaned.startswith("/"):
                    joined = cleaned.lstrip("/")
                else:
                    joined = posixpath.join(posixpath.dirname(relative), cleaned)
                normalized = posixpath.normpath(joined)
                if normalized == ".." or normalized.startswith("../") or "\\" in cleaned:
                    result.append((None, target))
                else:
                    result.append((normalized, target))
        return result

    def check_links(self):
        if self.merge_base is not None:
            targets = [relative for relative, state in self.changed.items() if state in ("A", "M")
                       and ((relative.startswith(BUNDLE + "/") and relative.endswith(".md")) or relative == INBOX)]
        else:
            targets = [relative for relative in self.bundle_files if relative.endswith(".md")]
        for relative in sorted(targets):
            text = self.read_text(relative)
            if text is None:
                continue
            for resolved, target in self.relative_links(relative, text):
                if resolved is None:
                    self.fail("link", relative, f"상대 링크가 저장소 밖을 가리킵니다: {target}")
                elif not self.path(resolved).exists():
                    self.fail("link", relative, f"상대 링크 대상이 없습니다: {target} (해석 경로 {resolved})")

    def check_reviews(self):
        """검토 주석 형식·사슬과 승격 연결. 신규 주석의 문서 연결은 candidate_link로 알린다."""
        entries = self.review_entries()
        parsed_all, targets = [], []
        for match, is_target in entries:
            try:
                data = json.loads(match.group(1))
            except ValueError:
                data = None
            if is_target:
                targets.append((match, data))
            elif data is None:
                self.warn("review", INBOX, "기존 검토 주석을 JSON으로 읽을 수 없습니다. 과거 기록이므로 소급 수정하지 않고 경고만 남깁니다.")
            if isinstance(data, dict):
                parsed_all.append(data)
        valid = []
        for match, data in targets:
            errors = self.review_errors(data)
            for message in errors:
                self.fail("review", INBOX, f"검토 주석 계약 위반: {message} — {match.group(0)[:160]}")
            if not errors:
                valid.append(data)
        pairs = sorted({(data["candidate_id"], data["submission_head"]) for data in valid})
        for candidate, head in pairs:
            try:
                scoped = [r for r in valid if r["candidate_id"] == candidate and r["submission_head"] == head]
                for row in scoped:
                    self.select_review(parsed_all, candidate, head, chain_fail, bundle_member=row.get("bundle_member"))
            except ChainError as error:
                self.fail("review", INBOX, f"검토 사슬 위반({candidate}, {head}): {error} "
                          "review_id/supersedes는 후보 이력 전체에서 유일한 선형 사슬이어야 하고 구형 주석과 섞지 않습니다.")
        links = [link for data in parsed_all if isinstance(data.get("promotions"), list)
                 for link in data["promotions"] if isinstance(link, dict)]
        urls = sorted({link["pr_url"] for data in valid for link in data["promotions"]})
        for url in urls:
            heads = {link.get("head_sha") for link in links if link.get("pr_url") == url}
            if len(heads) > 1:
                self.fail("review", INBOX, f"같은 승격 PR을 가리키는 검토 주석의 head_sha가 서로 다릅니다: {url}")
        self.new_reviews = valid if self.merge_base is not None else []
        self.parsed_reviews = parsed_all

    @staticmethod
    def review_errors(data):
        if not isinstance(data, dict):
            return ["`<!-- jal-harness-review {JSON 객체} -->` 형식이어야 합니다."]
        errors = []
        candidate = data.get("candidate_id")
        if not isinstance(candidate, str) or not CANDIDATE_ID.fullmatch(candidate):
            errors.append("candidate_id는 `jal-harness:<project_id>:<64자리 소문자 sha256>`이어야 합니다.")
        if not isinstance(data.get("submission_head"), str) or not HEX_COMMIT.fullmatch(data["submission_head"]):
            errors.append("submission_head는 후보 PR의 40/64자리 전체 커밋 해시여야 합니다.")
        if data.get("decision") not in DECISIONS:
            errors.append(f"decision은 {'/'.join(DECISIONS)} 중 하나여야 합니다.")
        if not isinstance(data.get("reason"), str):
            errors.append("reason 문자열이 필요합니다.")
        promotions = data.get("promotions")
        if not isinstance(promotions, list):
            errors.append("promotions 목록이 필요합니다(승격이 없으면 []).")
        else:
            for link in promotions:
                if not isinstance(link, dict):
                    errors.append("promotions 항목은 객체여야 합니다.")
                    continue
                if not isinstance(link.get("pr_url"), str) or not PR_URL.fullmatch(link["pr_url"]):
                    errors.append("promotions[].pr_url은 `https://github.com/<owner>/<repo>/pull/<n>`이어야 합니다.")
                if not isinstance(link.get("head_sha"), str) or not HEX_COMMIT.fullmatch(link["head_sha"]):
                    errors.append("promotions[].head_sha는 승격 PR의 40/64자리 전체 커밋 해시여야 합니다.")
                documents = link.get("documents")
                if not isinstance(documents, list) or not documents or not all(isinstance(item, str) for item in documents):
                    errors.append("promotions[].documents는 비어 있지 않은 정식 concept 경로 목록이어야 합니다.")
        if "remaining" in data and not isinstance(data["remaining"], list):
            errors.append("remaining은 목록이어야 합니다.")
        if "bundle_member" in data:
            member = data["bundle_member"]
            if (not isinstance(member, dict) or set(member) != set(BUNDLE_ATTRIBUTION)
                    or candidate != f"jal-harness:{member.get('project_id')}:{member.get('body_sha256')}"):
                errors.append("bundle_member는 검토한 묶음 구성원에 귀속되어야 합니다.")
        if data.get("decision") == "duplicate":
            other = data.get("duplicate_of")
            if not isinstance(other, str) or not CANDIDATE_ID.fullmatch(other) or other == candidate:
                errors.append("decision: duplicate에는 자신과 다른 형식 올바른 duplicate_of 후보 ID가 필요합니다.")
        if "already_reflected" in data:
            prior = data["already_reflected"]
            if not isinstance(prior, dict) or not isinstance(prior.get("documents"), list) or not prior["documents"] \
                    or not all(isinstance(item, str) for item in prior["documents"]):
                errors.append("already_reflected는 비어 있지 않은 documents 목록을 가진 객체여야 합니다.")
        return errors

    def candidate_set(self):
        selected = set(self.args.candidate or [])
        if self.merge_base is not None:
            for relative in self.changed_concepts():
                selected |= self.sources_of(relative) - self.old_sources_of(relative)
            for data in self.new_reviews:
                documents = [doc for link in data.get("promotions", []) for doc in link.get("documents", [])]
                if documents or "already_reflected" in data:
                    selected.add(data["candidate_id"])
        else:
            for relative in self.concepts:
                selected |= self.sources_of(relative)
        return sorted(selected)

    def check_candidate_links(self):
        self.candidates = self.candidate_set()
        for identity in self.candidates:
            match = CANDIDATE_ID.fullmatch(identity)
            if not match:
                self.fail("candidate_link", None,
                          f"후보 ID 형식이 올바르지 않습니다: {identity!r}. {ID_CONTRACT}")
                continue
            bundle = f"{INBOX_ROOT}/{match.group(1)}/{match.group(2)}/candidate.json"
            prefix = bundle.rsplit("/", 1)[0] + "/"
            raw = self.read_bytes(bundle) if bundle in self.changed else None
            # 후보 PR의 도입 diff는 승격 문서 없이 노트 묶음 자체를 검사한다.
            if raw and all(path.startswith(prefix) for path in self.changed):
                try:
                    note = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    note = None
                if isinstance(note, dict) and note.get("note_id") and sha256(raw) == match.group(2):
                    continue
            if not any(identity in self.sources_of(relative) for relative in self.concepts):
                self.fail("candidate_link", None,
                          f"정식 concept의 frontmatter sources에 후보 ID가 없습니다: {identity}. {ID_CONTRACT} "
                          "승격한 concept의 sources와 log.md 항목에 같은 ID를 함께 적으세요.")
            if not has_token(self.log_text, identity):
                self.fail("candidate_link", LOG,
                          f"log.md에 후보 ID가 없습니다: {identity}. {ID_CONTRACT} 승격 항목에 같은 ID를 적으세요.")
            if not self.path(bundle).is_file():
                if identity not in self.bundle_members:
                    self.warn("candidate_link", bundle,
                              f"현재 트리에 후보 묶음이 없습니다: {identity}. 후보 PR이 아직 병합되지 않았다면 원격 PR head에서 묶음을 대조하세요.")
            bundle_review = any(row.get("candidate_id") == identity and "bundle_member" in row
                                for row in self.parsed_reviews)
            if identity in self.bundle_members or bundle_review:
                try:
                    member = self.bundle_members.get(identity)
                    if member is None:
                        raise ChainError("현재 트리에서 검토할 묶음 구성원을 확인할 수 없습니다.")
                    vote = self.select_review(self.parsed_reviews, identity, None, chain_fail, bundle_member=member)
                    if not vote or vote.get("decision") not in ("accepted", "duplicate"):
                        raise ChainError("현재 구성원에 적용되는 승인 판정이 없습니다.")
                except ChainError as error:
                    self.fail("candidate_link", None, f"묶음 후보 {identity}: {error}")
        for data in self.new_reviews:
            identity = data["candidate_id"]
            documents = [doc for link in data.get("promotions", []) for doc in link.get("documents", [])]
            if isinstance(data.get("already_reflected"), dict):
                documents += data["already_reflected"].get("documents", [])
            for document in dict.fromkeys(documents):
                is_concept = (safe_relative(document) and document.startswith(BUNDLE + "/")
                              and self.RESOLVER.is_concept_path(document) and document in self.concepts)
                if not is_concept:
                    self.fail("candidate_link", document if safe_relative(document) else None,
                              f"검토 주석의 반영 문서가 존재하는 정식 concept가 아닙니다: {document}. {ID_CONTRACT}")
                elif identity not in self.sources_of(document):
                    self.fail("candidate_link", document,
                              f"검토 주석의 반영 문서 sources에 후보 ID가 없습니다: {identity}. {ID_CONTRACT}")

    # --- 해시·출력 --------------------------------------------------------

    def check_hash(self):
        files = set(self.bundle_files) | set(self.walk_files(INBOX_ROOT)) | {INBOX} | set(self.changed)
        digests = {}
        for relative in sorted(files):
            data = self.read_bytes(relative)
            digests[relative] = sha256(data) if data is not None else None
        material = {
            "schema_version": SCHEMA_VERSION, "merge_base": self.merge_base, "head": self.head,
            "candidates": self.candidates, "changed": sorted(self.changed.items()), "files": digests,
        }
        return sha256(json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))

    def run(self):
        self.prepare()
        self.check_okf()
        self.check_bundles()
        if self.merge_base is not None:
            self.check_scope()
            self.check_history()
        self.check_metadata()
        self.check_links()
        self.check_reviews()
        self.check_candidate_links()
        order = {name: index for index, name in enumerate(CHECKS)}
        key = lambda item: (order[item["check"]], item["path"] or "", item["message"])
        return {
            "schema_version": SCHEMA_VERSION, "kind": "integrity", "central": str(self.central),
            "base": self.base, "merge_base": self.merge_base, "head": self.head, "dirty": self.dirty,
            "candidates": self.candidates, "check_sha256": self.check_hash(),
            "failures": sorted(self.failures, key=key), "warnings": sorted(self.warnings, key=key),
        }


def print_text(payload):
    for group, label in (("failures", "FAIL"), ("warnings", "WARN")):
        for item in payload[group]:
            where = f" {item['path']}" if item["path"] else ""
            print(f"[{label}] {item['check']}{where}: {item['message']}")
    base = f"--base {payload['base']} (merge-base {payload['merge_base']})" if payload["base"] is not None else "전체 감사(--base 없음)"
    print(f"[INFO] 대상 {payload['central']}, {base}, HEAD {payload['head']}, dirty={str(payload['dirty']).lower()}")
    print(f"[INFO] 검사 후보: {', '.join(payload['candidates']) or '없음'}")
    if payload["failures"]:
        print(f"[RESULT] 실패 {len(payload['failures'])}개, 경고 {len(payload['warnings'])}개")
    else:
        print(f"[RESULT] 실패 없음, 경고 {len(payload['warnings'])}개")
    print(f"CHECK_SHA256: {payload['check_sha256']}")
    print(NOTICE)


def run(args, namespace):
    """knowledge-check 진입점. 종료 코드: 0 통과(경고 허용), 1 실패 항목 있음, 2 사용 오류."""
    from types import SimpleNamespace
    api = SimpleNamespace(**namespace)
    try:
        payload = Checker(args, api).run()
    except UsageError as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_text(payload)
    return 1 if payload["failures"] else 0
