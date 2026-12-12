#!/usr/bin/env python3

import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlsplit


class ResolveError(Exception):
    pass


def read_json(inPath):
    if not inPath.is_file() or inPath.is_symlink():
        raise ResolveError(f"필수 JSON 파일이 없습니다: {inPath}")
    try:
        value = json.loads(inPath.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ResolveError(f"JSON 파일을 읽을 수 없습니다: {inPath}: {error}") from error
    if not isinstance(value, dict):
        raise ResolveError(f"JSON 최상위 값이 객체가 아닙니다: {inPath}")
    return value


def safe_file(inRoot, inRelative):
    # 검증 사본의 루트나 바로 위 디렉터리를 바꿔 경로 검사를 우회하지 못하게 한다.
    if inRoot.is_symlink() or inRoot.parent.is_symlink():
        raise ResolveError(f"참조 루트에 심볼릭 링크가 있습니다: {inRoot}")
    if not isinstance(inRelative, str):
        raise ResolveError("reference map 경로가 문자열이 아닙니다.")
    relative = PurePosixPath(inRelative)
    if relative.is_absolute() or PureWindowsPath(inRelative).drive or "\\" in inRelative or not relative.parts or any(part in (".", "..") for part in relative.parts):
        raise ResolveError(f"허용하지 않는 경로입니다: {inRelative}")
    path = inRoot
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ResolveError(f"참조 경로에 심볼릭 링크가 있습니다: {path}")
    if not path.is_file():
        raise ResolveError(f"참조 파일이 없습니다: {path}")
    return path


# ---------------------------------------------------------------------------
# OKF frontmatter

FRONTMATTER_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*:(?:\s+(.*?))?\s*$")
LIST_ITEM = re.compile(r"^\s*-\s+(.*?)\s*$")


def frontmatter_value(inRaw):
    """frontmatter 단일 값을 해석한다. JSON 흐름 값은 json으로, 나머지는 문자열로 읽는다."""
    value = inRaw.strip()
    if value[:1] in ('"', "[", "{"):
        try:
            return json.loads(value)
        except json.JSONDecodeError as error:
            raise ResolveError(f"frontmatter 값을 해석할 수 없습니다: {value}: {error}") from error
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def parse_frontmatter(inText):
    """`---`로 감싼 frontmatter를 (dict, 본문)으로 나눈다. frontmatter가 없으면 (None, 원문)이다."""
    text = inText[1:] if inText.startswith("\ufeff") else inText
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n").rstrip() != "---":
        return None, inText
    metadata = {}
    current = None
    for index in range(1, len(lines)):
        line = lines[index].rstrip("\r\n")
        if line.rstrip() == "---":
            return metadata, "".join(lines[index + 1:])
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = LIST_ITEM.match(line)
        if item and current is not None and isinstance(metadata.get(current), list):
            metadata[current].append(frontmatter_value(item.group(1)))
            continue
        if line[:1] in (" ", "\t"):
            # 들여쓴 중첩 값은 최상위 키가 아니므로 오류 없이 넘긴다.
            continue
        match = FRONTMATTER_KEY.match(line)
        if not match:
            raise ResolveError(f"frontmatter 줄을 해석할 수 없습니다: {line}")
        key, raw = match.group(1), match.group(2)
        if raw is None or not raw.strip():
            # 값이 없으면 다음 `- item` 줄을 리스트로 모은다. 중첩 매핑이면 빈 리스트로 남는다.
            metadata[key] = []
            current = key
        else:
            metadata[key] = frontmatter_value(raw)
            current = None
    raise ResolveError("frontmatter가 `---`로 닫히지 않았습니다.")


# ---------------------------------------------------------------------------
# 지식 색인 (OKF 번들과 구형 reference map)

BUNDLE = ".agents/references"
OKF_INDEX_PATH = BUNDLE + "/index.md"
INDEX_PATH = BUNDLE + "/reference-map.json"
METADATA_FIELDS = ("summary", "applies_when", "read_before")
RESERVED_NAMES = ("index.md", "log.md")
STATUSES = ("draft", "stable", "deprecated")
DOMAIN_NAME = re.compile(r"[a-z][a-z0-9-]*")


def heading_title(inBody):
    for line in inBody.splitlines():
        match = re.match(r"^#\s+(.+?)\s*#*\s*$", line)
        if match:
            return match.group(1).strip()
    return None


def text_field(inValue):
    """색인 필드는 문자열로 낸다. 리스트는 항목을 이어 붙인다."""
    if isinstance(inValue, str):
        return inValue.strip() or None
    if isinstance(inValue, list):
        items = [str(item).strip() for item in inValue if str(item).strip()]
        return "; ".join(items) or None
    return None


def concept_entry(inRelative, inText):
    """concept 문서의 frontmatter를 검사해 색인 정보를 만든다."""
    metadata, body = parse_frontmatter(inText)
    if metadata is None:
        raise ResolveError(f"OKF concept에 frontmatter가 없습니다: {inRelative}")
    kind = metadata.get("type")
    if not isinstance(kind, str) or not kind.strip():
        raise ResolveError(f"OKF concept의 type이 없습니다: {inRelative}")
    status = metadata.get("status", "stable")
    if status not in STATUSES:
        raise ResolveError(f"OKF concept의 status가 올바르지 않습니다: {inRelative}: {status}")
    title = metadata.get("title")
    title = title.strip() if isinstance(title, str) and title.strip() else heading_title(body) or PurePosixPath(inRelative).stem
    entry = {
        "relative_path": inRelative, "title": title, "type": kind.strip(), "status": status,
        "summary": text_field(metadata.get("description")),
        "applies_when": text_field(metadata.get("applies_when")),
        "read_before": text_field(metadata.get("read_before")),
    }
    entry["metadata_missing"] = not all(entry[field] for field in METADATA_FIELDS)
    return entry


def is_okf_root(inRoot):
    """루트 index.md frontmatter에 okf_version이 있으면 OKF 번들이다."""
    path = inRoot / OKF_INDEX_PATH
    if not path.is_file() or path.is_symlink():
        return False
    try:
        metadata, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return False
    return isinstance(metadata, dict) and "okf_version" in metadata


def bundle_files(inRoot):
    """번들 아래 파일의 상대 경로 목록. 심볼릭 링크는 거부한다."""
    base = inRoot / BUNDLE
    if base.is_symlink():
        raise ResolveError(f"참조 경로에 심볼릭 링크가 있습니다: {base}")
    found = []
    for directory, folders, names in os.walk(base):
        current = Path(directory)
        for name in folders:
            if (current / name).is_symlink():
                raise ResolveError(f"참조 경로에 심볼릭 링크가 있습니다: {current / name}")
        for name in names:
            path = current / name
            if path.is_symlink():
                raise ResolveError(f"참조 경로에 심볼릭 링크가 있습니다: {path}")
            found.append(path.relative_to(inRoot).as_posix())
    return sorted(found)


def is_concept_path(inRelative):
    path = PurePosixPath(inRelative)
    return path.suffix == ".md" and path.name not in RESERVED_NAMES


def is_common_path(inRelative):
    parts = PurePosixPath(inRelative).relative_to(BUNDLE).parts
    return not (parts and parts[0] == "domains")


def domain_title(inText, inDomain):
    _, body = parse_frontmatter(inText)
    return heading_title(body) or inDomain


def okf_index(inRoot, inDomains):
    """OKF 번들에서 공통 concept 색인과 선택 도메인 index를 구성한다."""
    root_index = safe_file(inRoot, OKF_INDEX_PATH)
    metadata, _ = parse_frontmatter(root_index.read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or "okf_version" not in metadata:
        raise ResolveError("중앙 OKF 루트 index.md에 okf_version이 없습니다.")
    files = bundle_files(inRoot)
    documents = []
    common = []
    for relative in files:
        if not is_common_path(relative) or not is_concept_path(relative):
            continue
        entry = concept_entry(relative, safe_file(inRoot, relative).read_text(encoding="utf-8"))
        if entry["status"] == "deprecated":
            continue
        common.append(relative)
        documents.append({"path": str(inRoot / relative), **entry})
    domain_indexes = []
    domain_paths = []
    for domain in inDomains:
        prefix = f"{BUNDLE}/domains/{domain}/"
        index = prefix + "index.md"
        if not DOMAIN_NAME.fullmatch(domain) or index not in files:
            raise ResolveError(f"등록되지 않은 도메인입니다: {domain}")
        text = safe_file(inRoot, index).read_text(encoding="utf-8")
        domain_indexes.append({"domain": domain, "path": str(inRoot / index), "relative_path": index, "title": domain_title(text, domain)})
        domain_paths.extend(relative for relative in files if relative.startswith(prefix) and PurePosixPath(relative).name == "index.md")
    paths = list(dict.fromkeys(["AGENTS.md", OKF_INDEX_PATH, *common, *domain_paths]))
    for relative in paths:
        safe_file(inRoot, relative)
    return paths, documents, domain_indexes


def okf_generated(inConcepts, inDomains):
    """루트 index.md와 host-adapters/index.md의 생성 내용을 만든다.

    inConcepts는 공통 concept 색인 항목 목록, inDomains는 (도메인, 제목) 목록이다.
    """
    def line(inEntry, inBase):
        target = PurePosixPath(inEntry["relative_path"]).relative_to(inBase).as_posix()
        return f"* [{inEntry['title']}]({target}) - {inEntry['summary'] or inEntry['type']}"

    adapters_base = f"{BUNDLE}/host-adapters"
    adapters = [entry for entry in inConcepts if entry["relative_path"].startswith(adapters_base + "/")]
    others = [entry for entry in inConcepts if entry not in adapters]
    active = [entry for entry in others if entry["status"] != "deprecated"]
    retired = [entry for entry in others if entry["status"] == "deprecated"]
    notice = "이 파일은 `project-workflow.py index`가 concept frontmatter로 생성한다. 직접 고치지 말고 문서 frontmatter를 갱신한 뒤 다시 생성한다."
    lines = ['---', 'okf_version: "0.2"', '---', '', '# 중앙 지식 색인', '', notice, '', '## 공통 지침', '']
    lines += [line(entry, BUNDLE) for entry in active]
    if adapters:
        lines.append("* [호스트 어댑터](host-adapters/index.md) - 호스트별 작업공간·역할 실행·질문·종료와 지원 한계")
    if retired:
        lines += ['', '## 폐기 문서', '']
        lines += [line(entry, BUNDLE) for entry in retired]
    lines += ['', '## 도메인', '']
    if inDomains:
        lines += [f"* [{title}](domains/{domain}/index.md) - {domain} 도메인 지식 색인" for domain, title in inDomains]
    else:
        lines.append("등록된 도메인이 없습니다. `domains/<도메인>/index.md`를 만들면 도메인으로 등록됩니다.")
    generated = {OKF_INDEX_PATH: "\n".join(lines) + "\n"}
    if adapters:
        body = ['# 호스트 어댑터', '', notice, '']
        body += [line(entry, adapters_base) for entry in adapters]
        generated[adapters_base + "/index.md"] = "\n".join(body) + "\n"
    return generated


def okf_bundle_state(inRoot):
    """디스크의 번들에서 생성 색인 입력(공통 concept 전체와 도메인)을 읽는다."""
    files = bundle_files(inRoot)
    concepts = [
        concept_entry(relative, safe_file(inRoot, relative).read_text(encoding="utf-8"))
        for relative in files if is_common_path(relative) and is_concept_path(relative)
    ]
    domains = []
    for relative in files:
        parts = PurePosixPath(relative).relative_to(BUNDLE).parts
        if len(parts) == 3 and parts[0] == "domains" and parts[2] == "index.md":
            domains.append((parts[1], domain_title(safe_file(inRoot, relative).read_text(encoding="utf-8"), parts[1])))
    return concepts, domains


EXTERNAL_EXCLUDED = (".agents", ".git", ".ai_planning", "repos", "worktrees")


def git_root_files(inRoot):
    """inRoot가 독립 Git 루트면 추적 파일 목록, 아니면 None."""
    top = subprocess.run(["git", "-C", str(inRoot), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if top.returncode != 0 or not top.stdout.strip() or Path(top.stdout.strip()).resolve() != Path(inRoot).resolve():
        return None
    listed = subprocess.run(["git", "-C", str(inRoot), "-c", "core.quotepath=false", "ls-files", "-z"], capture_output=True, check=False)
    if listed.returncode != 0:
        return None
    return sorted(item.decode("utf-8") for item in listed.stdout.split(b"\0") if item)


def external_bundles(inRoot):
    """중앙 루트의 .agents 등 밖에서 루트 index.md에 okf_version이 있는 최상위 디렉터리 목록."""
    root = Path(inRoot)
    files = git_root_files(root)
    if files is None:
        files = []
        for directory, folders, names in os.walk(root):
            current = Path(directory)
            relative = current.relative_to(root).as_posix()
            if relative == ".":
                folders[:] = [name for name in folders if name not in EXTERNAL_EXCLUDED]
            # 중첩된 별도 Git 저장소는 중앙 지식이 아니다.
            folders[:] = [name for name in folders if not (current / name / ".git").exists() and not (current / name).is_symlink()]
            files.extend((current / name).relative_to(root).as_posix() for name in names)
    found = []
    for relative in files:
        path = PurePosixPath(relative)
        if path.name != "index.md" or len(path.parts) < 2 or path.parts[0] in EXTERNAL_EXCLUDED:
            continue
        directory = path.parent.as_posix()
        if any(directory == parent or directory.startswith(parent + "/") for parent in found):
            continue
        target = root / relative
        if target.is_symlink() or not target.is_file():
            continue
        try:
            metadata, _ = parse_frontmatter(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ResolveError):
            continue
        if isinstance(metadata, dict) and "okf_version" in metadata:
            found = [parent for parent in found if not parent.startswith(directory + "/")]
            found.append(directory)
    return sorted(found)


def reference_index(inRoot, inDomains):
    """경로 검증과 본문 읽기를 구분해 적용되는 색인만 구성한다."""
    mapping = read_json(safe_file(inRoot, INDEX_PATH))
    common, domains = mapping.get("common"), mapping.get("domains")
    if mapping.get("schema_version") != 1 or not isinstance(common, list) or not isinstance(domains, dict) or not all(isinstance(entries, list) for entries in domains.values()):
        raise ResolveError("중앙 reference map 형식이 올바르지 않습니다.")
    registered = common + [relative for entries in domains.values() for relative in entries]
    for relative in registered:
        if not isinstance(relative, str) or not relative or PurePosixPath(relative).is_absolute() or any(part in (".", "..") for part in relative.split("/")):
            raise ResolveError(f"허용하지 않는 reference map 경로입니다: {relative}")
    metadata = mapping.get("documents", {})
    if not isinstance(metadata, dict):
        raise ResolveError("중앙 문서 색인 형식이 올바르지 않습니다.")
    for relative, entry in metadata.items():
        if relative not in registered or not isinstance(entry, dict) or not all(isinstance(entry.get(field), str) and entry[field].strip() for field in METADATA_FIELDS):
            raise ResolveError(f"중앙 문서 색인 정보가 올바르지 않습니다: {relative}")
    selected = list(common)
    for domain in inDomains:
        entries = domains.get(domain)
        if entries is None:
            raise ResolveError(f"등록되지 않은 도메인입니다: {domain}")
        selected.extend(entries)
    paths = list(dict.fromkeys(["AGENTS.md", INDEX_PATH, *selected]))
    for relative in paths:
        safe_file(inRoot, relative)
    documents = []
    for relative in dict.fromkeys(selected):
        entry = metadata.get(relative)
        documents.append({
            "path": str(inRoot / relative), "relative_path": relative,
            "title": None, "type": None, "status": None,
            **{field: entry[field] if entry is not None else None for field in METADATA_FIELDS},
            "metadata_missing": entry is None,
        })
    return paths, documents


def knowledge_index(inRoot, inDomains):
    """중앙 형식을 판별해 (검증 경로, 문서 색인, 도메인 index, 색인 경로)를 돌려준다."""
    if is_okf_root(inRoot):
        paths, documents, domain_indexes = okf_index(inRoot, inDomains)
        return paths, documents, domain_indexes, OKF_INDEX_PATH
    paths, documents = reference_index(inRoot, inDomains)
    return paths, documents, [], INDEX_PATH


def reference_files(inRoot, inDomains):
    return knowledge_index(inRoot, inDomains)[0]


def central_version(inRoot):
    return checked_version(safe_file(inRoot, ".jal-harness-version").read_text(encoding="utf-8").strip())


def checked_version(inVersion):
    if not isinstance(inVersion, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", inVersion):
        raise ResolveError("중앙 버전 형식이 올바르지 않습니다.")
    return inVersion


def reading_result(inProject, inRoot, inIndex, inVersion):
    selected, documents, domain_indexes, index_path = inIndex
    verified = [str(inRoot / relative) for relative in selected]
    return {
        "startup_files": [str(safe_file(inProject, "AGENTS.md")), str(inRoot / "AGENTS.md")],
        "index_path": str(inRoot / index_path),
        "documents": documents,
        "domain_indexes": domain_indexes,
        "verified_files": verified,
        "files": verified,
        "files_usage": "검증 대상 경로입니다. 전체 본문 읽기 목록이 아닙니다. 시작 시 startup_files와 documents 색인만 읽고, 도메인 본문은 domain_indexes의 index에서 필요한 것만 선택하세요.",
        "central_version": inVersion,
    }


# ---------------------------------------------------------------------------
# Git과 원격 중앙

def git_output(inRoot, *inArgs):
    result = subprocess.run(["git", "-C", str(inRoot), *inArgs], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise ResolveError(result.stderr.strip() or "Git 저장소를 확인할 수 없습니다.")
    return result.stdout.strip()


def git_common_dir(inProject):
    return Path(git_output(inProject, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def central_revision(inCentral, inPaths):
    # 버전 변경도 중앙 근거에 포함하되 구형 snapshot 파일 집합은 바꾸지 않는다.
    inPaths = list(dict.fromkeys([*inPaths, ".jal-harness-version"]))
    result = subprocess.run(["git", "-C", str(inCentral), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    head = result.stdout.strip() if result.returncode == 0 else "unborn"
    status = subprocess.run(["git", "-C", str(inCentral), "status", "--porcelain", "--", *inPaths], capture_output=True, text=True, check=False)
    if status.returncode != 0:
        raise ResolveError(status.stderr.strip() or "중앙 Git 상태를 확인할 수 없습니다.")
    if not status.stdout.strip() and head != "unborn":
        return head
    checksum = hashlib.sha256()
    for relative in inPaths:
        checksum.update(relative.encode("utf-8"))
        checksum.update(safe_file(inCentral, relative).read_bytes())
    return f"{head}+uncommitted:{checksum.hexdigest()}"


SCP_REMOTE = re.compile(r"^(?P<user>[A-Za-z0-9._-]+)@(?P<host>[A-Za-z0-9.-]+):(?P<path>[^\s:\\]+)$")
REMOTE_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")


def remote_parts(inUrl):
    """원격 URL을 (scheme, host, 경로 조각)으로 검사한다. 자격 증명·query·fragment는 거부한다."""
    if not isinstance(inUrl, str) or not inUrl or inUrl != inUrl.strip() or any(character.isspace() for character in inUrl) or "\\" in inUrl:
        raise ResolveError(f"원격 중앙 URL 형식이 올바르지 않습니다: {inUrl!r}")
    # project.json의 값은 신뢰할 수 없으므로 git 옵션으로 해석될 수 있는 '-' 시작 값을 거부한다.
    if inUrl.startswith("-"):
        raise ResolveError(f"원격 중앙 URL은 '-'로 시작할 수 없습니다: {inUrl}")
    scp = SCP_REMOTE.match(inUrl)
    if scp and "://" not in inUrl:
        if scp.group("user").startswith("-") or scp.group("host").startswith("-"):
            raise ResolveError(f"원격 중앙 URL의 사용자·호스트는 '-'로 시작할 수 없습니다: {inUrl}")
        scheme, host, path = "scp", scp.group("host").lower(), scp.group("path")
    else:
        try:
            parsed = urlsplit(inUrl)
            port = parsed.port
        except ValueError as error:
            raise ResolveError(f"원격 중앙 URL 형식이 올바르지 않습니다: {inUrl}") from error
        scheme = parsed.scheme.lower()
        if scheme not in ("https", "ssh", "file") or parsed.query or parsed.fragment or "?" in inUrl or "#" in inUrl:
            raise ResolveError(f"허용하지 않는 원격 중앙 URL입니다(https, ssh, git@host:path, file만 허용): {inUrl}")
        if parsed.password is not None or (scheme == "https" and parsed.username is not None):
            raise ResolveError("원격 중앙 URL에 자격 증명을 넣을 수 없습니다.")
        if scheme == "file":
            if parsed.netloc not in ("", "localhost") or not parsed.path.strip("/"):
                raise ResolveError(f"file 원격 중앙 URL 형식이 올바르지 않습니다: {inUrl}")
            parts = [part for part in unquote(parsed.path).split("/") if part]
            if any(part.startswith("-") for part in parts):
                raise ResolveError(f"원격 중앙 URL 경로 조각은 '-'로 시작할 수 없습니다: {inUrl}")
            return scheme, "file", parts
        if not parsed.hostname:
            raise ResolveError(f"원격 중앙 URL에 호스트가 없습니다: {inUrl}")
        if parsed.hostname.startswith("-") or (parsed.username or "").startswith("-"):
            raise ResolveError(f"원격 중앙 URL의 사용자·호스트는 '-'로 시작할 수 없습니다: {inUrl}")
        host = parsed.hostname.lower() + (f"_{port}" if port else "")
        path = parsed.path
    segments = [part for part in path.strip("/").split("/") if part]
    if not segments or any(part in (".", "..") or part.startswith("-") or not REMOTE_SEGMENT.fullmatch(part) for part in segments):
        raise ResolveError(f"원격 중앙 URL 경로가 올바르지 않습니다: {inUrl}")
    return scheme, host, segments


def checked_remote(inUrl):
    """허용한 원격 URL만 정규화해 돌려준다. 실패하면 ResolveError."""
    scheme, _, _ = remote_parts(inUrl)
    if scheme in ("https", "ssh"):
        return inUrl.rstrip("/")
    return inUrl


def harness_home():
    configured = os.environ.get("JAL_HARNESS_HOME")
    return Path(configured).expanduser() if configured else Path("~").expanduser() / ".jal-harness"


def remote_cache_path(inUrl):
    """원격 중앙의 홈 공용 캐시 경로. file URL은 이름과 URL 해시로 구분한다."""
    normalized = checked_remote(inUrl)
    scheme, host, segments = remote_parts(normalized)
    central = harness_home() / "central"
    if scheme == "file":
        name = re.sub(r"[^A-Za-z0-9._-]", "_", segments[-1].removesuffix(".git")) or "central"
        return central / "file" / f"{name}-{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:8]}"
    segments = [*segments[:-1], segments[-1].removesuffix(".git")]
    if not segments[-1]:
        raise ResolveError(f"원격 중앙 URL 경로가 올바르지 않습니다: {inUrl}")
    return central.joinpath(host, *segments)


# 원격 중앙 캐시의 clone·sync에 적용하는 Windows 긴 경로 설정 키
LONGPATHS_CONFIG = "core.longpaths"


def remove_tree(inPath):
    """Windows의 읽기 전용 Git 객체도 지울 수 있게 권한을 바꿔 다시 시도한다."""
    def retry(inFunction, inTarget, *_):
        os.chmod(inTarget, stat.S_IWRITE)
        inFunction(inTarget)
    if sys.version_info >= (3, 12):
        shutil.rmtree(inPath, onexc=retry)
    else:
        shutil.rmtree(inPath, onerror=retry)


def clone_remote(inUrl, inCache, inExpectedId=None):
    """임시 위치에 clone하고 중앙 식별자를 확인한 뒤 캐시 위치로 옮긴다."""
    url = checked_remote(inUrl)
    cache = Path(inCache)
    if cache.exists() or cache.is_symlink():
        raise ResolveError(f"원격 중앙 캐시 위치가 이미 있습니다: {cache}")
    cache.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{cache.name}.clone-", dir=cache.parent))
    try:
        environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        # Windows는 core.longpaths가 꺼져 있으면 260자를 넘는 작업 트리 경로를 만들지 못한다.
        # clone 실행과 새 캐시의 로컬 설정에 모두 적용해 이후 fetch·merge·checkout도 같은 설정을 쓴다(비Windows에서는 무해).
        command = ["git", "-c", f"{LONGPATHS_CONFIG}=true", "clone", "-q", "-c", f"{LONGPATHS_CONFIG}=true", "--", url, str(staging / "repo")]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, env=environment, timeout=900)
        except subprocess.TimeoutExpired as error:
            raise ResolveError(f"원격 중앙 clone 시간이 초과되었습니다: {url}") from error
        if result.returncode != 0:
            raise ResolveError(f"원격 중앙을 clone할 수 없습니다: {url}: {result.stderr.strip()}")
        marker = staging / "repo/.jal-harness/central.json"
        if not marker.is_file() or marker.is_symlink():
            raise ResolveError(f"원격 저장소가 JalHarness 중앙이 아닙니다: {url}")
        identity = read_json(marker).get("id")
        if inExpectedId is not None and identity != inExpectedId:
            raise ResolveError(f"원격 중앙의 식별자가 프로젝트와 달라 clone을 삭제했습니다: {url}")
        os.replace(staging / "repo", cache)
    finally:
        remove_tree(staging)
    return cache.resolve()


def remote_status(inCentral):
    """로컬 tracking ref 기준 ahead/behind. fetch하지 않으며 upstream이 없으면 None."""
    result = subprocess.run(["git", "-C", str(inCentral), "rev-list", "--left-right", "--count", "HEAD...@{upstream}"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    try:
        ahead, behind = (int(value) for value in result.stdout.split())
    except ValueError:
        return None
    return {"ahead": ahead, "behind": behind}


# ---------------------------------------------------------------------------
# 관리 홈 캐시 자동 최신화와 공용 잠금 (resolver CLI와 project-workflow.py sync가 함께 쓴다)

REFRESH_LOCK_NAME = "jal-harness-refresh.lock"
FETCH_TIMEOUT_DEFAULT = 30.0
# 명시적 sync의 fetch 제한 시간 기본값(clone과 같음). 자동 최신화의 짧은 제한과 분리한다.
SYNC_FETCH_TIMEOUT_DEFAULT = 900.0
MERGE_WAIT_DEFAULT = 30.0
LOCK_STALE_DEFAULT = 600.0
LOCK_POLL_SECONDS = 0.1
NO_FETCH_VALUES = ("1", "true", "yes")
# fetch stderr에서 인증 실패로 분류하는 표지(대소문자 무시)
AUTH_MARKERS = (
    "authentication failed", "permission denied", "could not read username", "could not read password",
    "terminal prompts disabled", "invalid username or password",
)
# "403"은 HTTP 오류 문맥일 때만 인증 실패로 본다(경로·해시·포트 속 숫자는 제외).
HTTP_FORBIDDEN = re.compile(r"(?:returned error:|\bhttp(?:/[0-9.]+)?|\berror:?)\s*403\b", re.IGNORECASE)


def env_seconds(inName, inDefault):
    """환경 변수의 양수 초 값을 읽는다. 없거나 잘못된 값이면 기본값이다."""
    raw = os.environ.get(inName)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return inDefault
    return value if value > 0 and value != float("inf") else inDefault


def fetch_disabled():
    """JAL_HARNESS_NO_FETCH가 1/true/yes(대소문자 무시)이면 네트워크 호출을 끈다."""
    return os.environ.get("JAL_HARNESS_NO_FETCH", "").strip().lower() in NO_FETCH_VALUES


def fetch_environment():
    """프롬프트를 막는 환경만 더하고 사용자의 GIT_SSH_COMMAND 등 기존 환경은 그대로 둔다."""
    return dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")


def kill_process_tree(inProcess):
    """제한 시간을 넘긴 git과 그 하위(ssh 등) 프로세스를 함께 끝낸다."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(inProcess.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        import signal
        try:
            os.killpg(inProcess.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        inProcess.kill()
    except OSError:
        pass


def run_limited(inCommand, inEnvironment, inTimeout):
    """명령을 제한 시간 안에 실행한다. 시간 초과면 None, 아니면 (종료 코드, stderr 문자열)."""
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(inCommand, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=inEnvironment, **options)
    try:
        _, error = process.communicate(timeout=inTimeout)
    except subprocess.TimeoutExpired:
        kill_process_tree(process)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # 손자 프로세스가 파이프를 쥐고 있어도 더 기다리지 않는다.
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
        return None
    return process.returncode, error.decode("utf-8", errors="replace")


def fetch_origin(inRepo, inTimeout=None):
    """origin을 제한 시간 안에 fetch한다. 성공이면 (None, None), 실패면 (오류 코드, 사람용 설명).

    inTimeout이 없으면 자동 최신화의 JAL_HARNESS_FETCH_TIMEOUT(기본 30초)을 쓴다.
    """
    timeout = env_seconds("JAL_HARNESS_FETCH_TIMEOUT", FETCH_TIMEOUT_DEFAULT) if inTimeout is None else inTimeout
    command = ["git", "-C", str(inRepo), "-c", f"{LONGPATHS_CONFIG}=true", "fetch", "-q", "origin"]
    try:
        outcome = run_limited(command, fetch_environment(), timeout)
    except OSError as error:
        return "fetch_failed", f"원격 중앙 fetch를 실행할 수 없습니다: {error}"
    if outcome is None:
        return "timeout", f"원격 중앙 fetch가 제한 시간 {timeout:g}초를 넘어 중단했습니다."
    code, stderr = outcome
    if code == 0:
        return None, None
    message = stderr.strip() or f"git fetch 종료 코드 {code}"
    if any(marker in message.lower() for marker in AUTH_MARKERS) or HTTP_FORBIDDEN.search(message):
        return "auth", f"원격 중앙 인증에 실패했습니다: {message}"
    return "fetch_failed", f"원격 중앙을 fetch할 수 없습니다: {message}"


def upstream_state(inRepo):
    """fetch 후 upstream·작업 트리·ahead/behind를 분류한다.

    (오류 코드 또는 None, 상세 dict). 상세에는 upstream, head, target, ahead, behind가 들어간다.
    """
    upstream = subprocess.run(["git", "-C", str(inRepo), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
                              capture_output=True, text=True, check=False)
    if upstream.returncode != 0 or not upstream.stdout.strip():
        return "no_upstream", {}
    dirty = git_output(inRepo, "-c", f"{LONGPATHS_CONFIG}=true", "status", "--porcelain")
    if dirty:
        return "dirty", {"dirty": dirty}
    status = remote_status(inRepo)
    if status is None:
        return "no_upstream", {}
    details = {
        "upstream": upstream.stdout.strip(), "head": git_output(inRepo, "rev-parse", "HEAD"),
        "target": git_output(inRepo, "rev-parse", "@{upstream}"), **status,
    }
    if status["ahead"] and status["behind"]:
        return "diverged", details
    return None, details


def target_central_id(inRepo, inTarget):
    """upstream 대상 커밋의 .jal-harness/central.json id. 읽을 수 없으면 None."""
    shown = subprocess.run(["git", "-C", str(inRepo), "show", f"{inTarget}:.jal-harness/central.json"],
                           capture_output=True, check=False)
    if shown.returncode != 0:
        return None
    try:
        value = json.loads(shown.stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    return value.get("id") if isinstance(value, dict) else None


def process_alive(inPid):
    """같은 host의 pid가 살아 있는지 확인한다. Windows에서는 os.kill(pid, 0)을 쓰지 않는다."""
    if not isinstance(inPid, int) or isinstance(inPid, bool) or inPid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, inPid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # 접근 거부는 다른 사용자의 살아 있는 프로세스다.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(inPid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def refresh_lock_path(inRepo):
    """저장소 Git 디렉터리 안의 공용 최신화 잠금 경로."""
    dot_git = Path(inRepo) / ".git"
    git_dir = dot_git if dot_git.is_dir() else Path(git_output(inRepo, "rev-parse", "--absolute-git-dir"))
    return git_dir / REFRESH_LOCK_NAME


class RefreshLock:
    """O_CREAT|O_EXCL로 만든 최신화 잠금. 자신이 만든 잠금만 바꾸거나 지운다."""

    def __init__(self, inPath):
        self.path = Path(inPath)
        self.owned = None
        self.reclaimed = False
        self.holder = None

    def payload(self, inPhase):
        return {"pid": os.getpid(), "host": socket.gethostname(), "created_at": self.owned, "phase": inPhase}

    def create(self):
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        self.owned = time.time()
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(json.dumps(self.payload("fetch")).encode("utf-8"))
        return True

    def inspect(self):
        """남의 잠금을 읽어 (정보 dict 또는 None, stale 여부)를 돌려준다. 파일이 사라졌으면 (None, None)."""
        try:
            raw = self.path.read_bytes()
            modified = self.path.stat().st_mtime
        except FileNotFoundError:
            return None, None
        except OSError:
            return None, False
        try:
            info = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            info = None
        if not isinstance(info, dict):
            info = None
        stale_after = env_seconds("JAL_HARNESS_REFRESH_LOCK_STALE", LOCK_STALE_DEFAULT)
        created = info.get("created_at") if info else None
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            created = modified
        if time.time() - created > stale_after:
            return info, True
        if info and info.get("host") == socket.gethostname() and isinstance(info.get("pid"), int) and not process_alive(info["pid"]):
            return info, True
        return info, False

    def acquire(self):
        """잠금을 잡으면 True. 다른 프로세스가 잡고 있으면 False이며 holder에 그 정보를 남긴다."""
        if self.create():
            return True
        info, stale = self.inspect()
        if stale is None:
            # 사이에 해제되었으면 한 번만 다시 시도한다.
            if self.create():
                return True
            info, stale = self.inspect()
            stale = False
        if stale:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
            except OSError:
                self.holder = info or {}
                return False
            if self.create():
                self.reclaimed = True
                return True
            info, _ = self.inspect()
        self.holder = info or {}
        return False

    def set_phase(self, inPhase):
        if self.owned is None:
            return
        self.path.write_bytes(json.dumps(self.payload(inPhase)).encode("utf-8"))

    def release(self):
        """자신이 만든 잠금일 때만 제거한다."""
        if self.owned is None:
            return
        try:
            info = json.loads(self.path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            info = None
        if isinstance(info, dict) and info.get("pid") == os.getpid() and info.get("created_at") == self.owned:
            try:
                os.remove(self.path)
            except OSError:
                pass
        self.owned = None

    def wait_released(self, inSeconds):
        """잠금 파일이 사라질 때까지 최대 inSeconds초 기다린다. 해제되면 True."""
        deadline = time.monotonic() + inSeconds
        while time.monotonic() < deadline:
            if not self.path.exists():
                return True
            time.sleep(LOCK_POLL_SECONDS)
        return not self.path.exists()

    def holder_text(self):
        holder = self.holder or {}
        return f"pid={holder.get('pid', '?')}, host={holder.get('host', '?')}, phase={holder.get('phase', '?')}"


def head_commit(inRepo):
    result = subprocess.run(["git", "-C", str(inRepo), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


REFRESH_DETAILS = {
    "no_upstream": "중앙 캐시 브랜치에 upstream이 없어 최신화하지 않고 기존 캐시를 사용했습니다.",
    "dirty": "중앙 캐시 작업 트리에 커밋하지 않은 변경이 있어 최신화하지 않고 기존 캐시를 사용했습니다.",
}


def refresh_cache(inCache, inCentralId):
    """관리 홈 캐시를 fetch하고 조건이 맞을 때만 fast-forward한다. refresh 결과 dict를 돌려준다."""
    before = head_commit(inCache)
    result = {"attempted": True, "updated": False, "from": before, "to": before, "error": None, "detail": None}

    def failed(inCode, inDetail):
        result.update(error=inCode, detail=inDetail, to=head_commit(inCache))
        return result

    try:
        lock = RefreshLock(refresh_lock_path(inCache))
        if not lock.acquire():
            if (lock.holder or {}).get("phase") == "merge":
                waited = env_seconds("JAL_HARNESS_REFRESH_MERGE_WAIT", MERGE_WAIT_DEFAULT)
                released = lock.wait_released(waited)
                suffix = "해제를 기다린 뒤 캐시를 읽었습니다." if released else f"{waited:g}초를 기다려도 해제되지 않아 현재 캐시를 읽었습니다."
                return failed("locked", f"다른 프로세스({lock.holder_text()})가 중앙 캐시를 fast-forward하고 있어 {suffix}")
            return failed("locked", f"다른 프로세스({lock.holder_text()})가 중앙 캐시를 최신화하고 있어 기존 캐시를 사용했습니다.")
    except (ResolveError, OSError) as error:
        return failed("locked", f"중앙 캐시 최신화 잠금을 확인할 수 없어 기존 캐시를 사용했습니다: {error}")
    if lock.reclaimed:
        result["lock_reclaimed"] = True
    try:
        code, detail = fetch_origin(inCache)
        if code:
            return failed(code, detail)
        code, state = upstream_state(inCache)
        if code == "diverged":
            return failed(code, f"중앙 캐시가 원격과 갈라져(ahead={state['ahead']}, behind={state['behind']}) 기존 캐시를 사용했습니다.")
        if code:
            return failed(code, REFRESH_DETAILS[code])
        if not state["behind"]:
            result["to"] = head_commit(inCache)
            return result
        if target_central_id(inCache, state["target"]) != inCentralId:
            return failed("central_id_mismatch", f"원격 중앙의 새 커밋({state['target']})이 프로젝트의 중앙 식별자와 달라 기존 캐시를 사용했습니다.")
        lock.set_phase("merge")
        merged = subprocess.run(["git", "-C", str(inCache), "-c", f"{LONGPATHS_CONFIG}=true", "merge", "--ff-only", "-q", state["target"]],
                                capture_output=True, text=True, check=False)
        if merged.returncode != 0:
            return failed("dirty", "중앙 캐시를 fast-forward할 수 없어 기존 캐시를 사용했습니다: " + (merged.stderr.strip() or "git merge 실패"))
        result.update(updated=True, to=head_commit(inCache))
        return result
    except (ResolveError, OSError) as error:
        return failed("fetch_failed", f"중앙 캐시를 최신화할 수 없어 기존 캐시를 사용했습니다: {error}")
    finally:
        lock.release()


def idle_refresh(inCache):
    """최신화를 끈 실행의 refresh 결과."""
    head = head_commit(inCache)
    return {"attempted": False, "updated": False, "from": head, "to": head, "error": None, "detail": None}


def same_location(inLeft, inRight):
    """두 경로를 resolve한 뒤 정규화해 같은 위치인지 비교한다(Windows는 대소문자 무시)."""
    try:
        left, right = Path(inLeft).expanduser().resolve(), Path(inRight).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def is_managed_cache_connection(inTarget, inRemote):
    """연결 파일 대상이 central_remote의 관리 홈 캐시(remote_cache_path)와 같은 위치인지 판정한다.

    central_remote가 없거나 캐시 경로를 계산할 수 없으면 관리 캐시가 아니다(사용자 중앙 사본으로 본다).
    """
    if inRemote is None:
        return False
    try:
        cache = remote_cache_path(inRemote)
    except ResolveError:
        return False
    return same_location(inTarget, cache)


def is_central(inPath):
    marker = inPath / ".jal-harness/central.json"
    return inPath.is_dir() and not inPath.is_symlink() and marker.is_file() and not marker.is_symlink()


def central_result(inProject, inCentral, inManifest, inOrigin, inRemote, inRefresh=None):
    marker = read_json(safe_file(inCentral, ".jal-harness/central.json"))
    if marker.get("id") != inManifest["central_id"]:
        raise ResolveError("연결된 중앙 저장소의 식별자가 프로젝트와 다릅니다.")
    index = knowledge_index(inCentral, inManifest["domains"])
    return {
        "source": "central",
        "stale": False,
        "central_root": str(inCentral),
        "central_commit": central_revision(inCentral, index[0]),
        "central_remote": inRemote,
        "central_origin": inOrigin,
        "remote_status": remote_status(inCentral),
        "remote_error": inRefresh["detail"] if inRefresh else None,
        "refresh": inRefresh,
        **reading_result(inProject, inCentral, index, central_version(inCentral)),
    }


def lock_phase(inLock):
    """잠금 파일의 phase. 파일이 없거나 읽을 수 없으면 None."""
    info, _ = inLock.inspect()
    return info.get("phase") if info else None


def locked_cache_result(inProject, inCache, inManifest, inRemote, inRefresh):
    """잠금 때문에 최신화하지 않고 읽은 결과가 같은 HEAD에서 계산되도록 확인한다.

    계산 전후 HEAD가 다르거나 다른 프로세스가 merge 단계이면 잠금 해제를 merge 대기 규칙으로 기다린 뒤
    한 번만 다시 계산한다. 그래도 확인할 수 없으면 그 상태를 refresh.detail에 남긴다(error는 locked 유지).
    """
    try:
        lock = RefreshLock(refresh_lock_path(inCache))
    except (ResolveError, OSError):
        return central_result(inProject, inCache, inManifest, "remote-cache", inRemote, inRefresh)

    def compute():
        before = head_commit(inCache)
        refresh = dict(inRefresh, to=before)
        result = central_result(inProject, inCache, inManifest, "remote-cache", inRemote, refresh)
        return result, head_commit(inCache) == before and lock_phase(lock) != "merge"

    result, stable = compute()
    if stable:
        return result
    lock.wait_released(env_seconds("JAL_HARNESS_REFRESH_MERGE_WAIT", MERGE_WAIT_DEFAULT))
    result, stable = compute()
    if not stable:
        refresh = result["refresh"]
        refresh["detail"] = (f"{refresh['detail']} 다시 계산하는 동안에도 다른 프로세스가 중앙 캐시를 바꾸고 있어 "
                             f"읽은 결과가 한 HEAD({refresh['to']})에서 계산되었는지 확인하지 못했습니다.")
        result["remote_error"] = refresh["detail"]
    return result


def resolve(inProject, allow_clone=True, allow_fetch=False):
    """프로젝트의 중앙 지침을 찾는다.

    allow_fetch=True일 때만 관리 홈 캐시(remote-cache)를 fetch·조건부 fast-forward한다.
    JAL_HARNESS_NO_FETCH가 켜져 있으면 fetch와 clone을 모두 하지 않는다.
    """
    if fetch_disabled():
        allow_clone, allow_fetch = False, False
    project = Path(inProject).resolve()
    manifest = read_json(safe_file(project, ".jal-harness/project.json"))
    if manifest.get("schema_version") != 1 or (manifest.get("knowledge_mode") != "local" and not isinstance(manifest.get("central_id"), str)) or not isinstance(manifest.get("domains"), list) or not all(isinstance(domain, str) and re.fullmatch(r"[a-z][a-z0-9-]*", domain) for domain in manifest["domains"]):
        raise ResolveError("프로젝트 연결 정보의 형식이 올바르지 않습니다.")
    if manifest.get("knowledge_mode") == "local":
        return dict(source="local", stale=False, central_root=None, central_version=None, central_commit=None,
                    startup_files=[str(safe_file(project, "AGENTS.md"))], documents=[], domain_indexes=[],
                    central_remote=None, remote_error=None, refresh=None)
    remote = manifest.get("central_remote")
    if remote is not None:
        remote = checked_remote(remote)
    common = git_common_dir(project)
    connection = common / "jal-harness-central"
    candidate, origin = None, None
    if connection.exists() or connection.is_symlink():
        if connection.is_symlink() or not connection.is_file():
            raise ResolveError("중앙 로컬 연결 파일이 올바르지 않습니다.")
        candidate, origin = Path(connection.read_text(encoding="utf-8").strip()).expanduser(), "connection"
    elif common.name == ".git" and common.parent.parent.name == "repos":
        candidate, origin = common.parent.parent.parent, "repos"
    if candidate is not None and candidate.is_dir():
        # 관리 홈 캐시를 가리키는 연결 파일(init/link --central <URL>)은 관리 캐시로 보고 아래 규칙을 적용한다.
        if not (origin == "connection" and is_managed_cache_connection(candidate, remote)):
            return central_result(project, candidate.resolve(), manifest, origin, remote)
    remote_error = None
    if remote is not None:
        cache = remote_cache_path(remote)
        if cache.exists() or cache.is_symlink():
            if is_central(cache):
                cached = cache.resolve()
                if not allow_fetch:
                    return central_result(project, cached, manifest, "remote-cache", remote, idle_refresh(cached))
                refresh = refresh_cache(cached, manifest["central_id"])
                if refresh["error"] == "locked":
                    return locked_cache_result(project, cached, manifest, remote, refresh)
                return central_result(project, cached, manifest, "remote-cache", remote, refresh)
            remote_error = f"원격 중앙 캐시 위치에 중앙이 아닌 항목이 있어 보존하고 사용하지 않았습니다: {cache}"
        elif allow_clone:
            try:
                cloned = clone_remote(remote, cache, manifest["central_id"])
            except (ResolveError, OSError) as error:
                remote_error = str(error)
            else:
                return central_result(project, cloned, manifest, "remote-clone", remote)
        else:
            remote_error = f"원격 중앙 캐시가 없고 clone을 생략했습니다: {cache}"
    try:
        result = snapshot_result(project, manifest)
    except ResolveError as error:
        if remote_error:
            raise ResolveError(f"{error} (원격 중앙: {remote_error})") from error
        raise
    return {**result, "central_remote": remote, "remote_error": remote_error, "refresh": None}


def snapshot_result(inProject, inManifest):
    snapshot = inProject / ".jal-harness/snapshot/central"
    saved = read_json(safe_file(inProject, ".jal-harness/snapshot.json"))
    if saved.get("central_id") != inManifest["central_id"] or not isinstance(saved.get("files"), dict):
        raise ResolveError("검증된 중앙 지침 사본이 없습니다.")
    if snapshot.is_symlink() or snapshot.parent.is_symlink():
        raise ResolveError(f"참조 루트에 심볼릭 링크가 있습니다: {snapshot}")
    actual_files = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*") if path.is_file() or path.is_symlink()}
    if actual_files != set(saved["files"]):
        raise ResolveError("중앙 지침 사본의 파일 목록과 실제 파일이 다릅니다.")
    # 본문을 해석하기 전에 해시를 확인해 변조된 사본을 먼저 거부한다.
    for relative, expected in saved["files"].items():
        actual = hashlib.sha256(safe_file(snapshot, relative).read_bytes()).hexdigest()
        if actual != expected:
            raise ResolveError(f"중앙 지침 사본의 해시가 다릅니다: {relative}")
    index = knowledge_index(snapshot, inManifest["domains"])
    if set(index[0]) != set(saved["files"]):
        raise ResolveError("중앙 지침 사본의 파일 목록이 다릅니다.")
    return {
        "source": "snapshot",
        "stale": True,
        "central_root": None,
        "central_commit": saved.get("central_commit", "unknown"),
        "central_remote": None,
        "central_origin": "snapshot",
        "remote_status": None,
        "remote_error": None,
        "refresh": None,
        **reading_result(inProject, snapshot, index, checked_version(saved["central_version"]) if "central_version" in saved else "unknown"),
    }


def main(inArgs=None):
    args = sys.argv[1:] if inArgs is None else inArgs
    if any(arg not in ("--no-clone", "--no-fetch") for arg in args):
        print("사용법: python3 .jal-harness/resolve.py [--no-clone] [--no-fetch]\n"
              "  --no-clone  원격 중앙 캐시가 없을 때 clone하지 않습니다(있는 캐시의 최신화는 수행).\n"
              "  --no-fetch  네트워크를 호출하지 않습니다(관리 홈 캐시 fetch·clone 모두 생략).\n"
              "  환경 변수 JAL_HARNESS_NO_FETCH=1/true/yes도 --no-fetch와 같습니다.", file=sys.stderr)
        return 2
    try:
        no_fetch = "--no-fetch" in args
        result = resolve(Path.cwd(), allow_clone="--no-clone" not in args and not no_fetch, allow_fetch=not no_fetch)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except ResolveError as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
