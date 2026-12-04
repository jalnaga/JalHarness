#!/usr/bin/env python3

import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys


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


INDEX_PATH = ".agents/references/reference-map.json"
METADATA_FIELDS = ("summary", "applies_when", "read_before")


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
            **{field: entry[field] if entry is not None else None for field in METADATA_FIELDS},
            "metadata_missing": entry is None,
        })
    return paths, documents


def reference_files(inRoot, inDomains):
    return reference_index(inRoot, inDomains)[0]


def central_version(inRoot):
    return checked_version(safe_file(inRoot, ".jal-harness-version").read_text(encoding="utf-8").strip())


def checked_version(inVersion):
    if not isinstance(inVersion, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", inVersion):
        raise ResolveError("중앙 버전 형식이 올바르지 않습니다.")
    return inVersion


def reading_result(inProject, inRoot, inSelected, inDocuments, inVersion):
    verified = [str(inRoot / relative) for relative in inSelected]
    return {
        "startup_files": [str(safe_file(inProject, "AGENTS.md")), str(inRoot / "AGENTS.md")],
        "index_path": str(inRoot / INDEX_PATH),
        "documents": inDocuments,
        "verified_files": verified,
        "files": verified,
        "files_usage": "검증 대상 경로입니다. 전체 본문 읽기 목록이 아닙니다. 시작 시 startup_files와 documents 색인만 읽고 필요한 본문을 선택하세요.",
        "central_version": inVersion,
    }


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


def resolve(inProject):
    project = Path(inProject).resolve()
    manifest = read_json(safe_file(project, ".jal-harness/project.json"))
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("central_id"), str) or not isinstance(manifest.get("domains"), list) or not all(isinstance(domain, str) and re.fullmatch(r"[a-z][a-z0-9-]*", domain) for domain in manifest["domains"]):
        raise ResolveError("프로젝트 연결 정보의 형식이 올바르지 않습니다.")
    common = git_common_dir(project)
    connection = common / "jal-harness-central"
    candidate = None
    if connection.exists() or connection.is_symlink():
        if connection.is_symlink() or not connection.is_file():
            raise ResolveError("중앙 로컬 연결 파일이 올바르지 않습니다.")
        candidate = Path(connection.read_text(encoding="utf-8").strip()).expanduser()
    elif common.name == ".git" and common.parent.parent.name == "repos":
        candidate = common.parent.parent.parent
    if candidate is not None and candidate.is_dir():
        candidate = candidate.resolve()
        marker = read_json(safe_file(candidate, ".jal-harness/central.json"))
        if marker.get("id") != manifest["central_id"]:
            raise ResolveError("연결된 중앙 저장소의 식별자가 프로젝트와 다릅니다.")
        selected, documents = reference_index(candidate, manifest["domains"])
        return {
            "source": "central",
            "stale": False,
            "central_root": str(candidate),
            "central_commit": central_revision(candidate, selected),
            **reading_result(project, candidate, selected, documents, central_version(candidate)),
        }
    snapshot = project / ".jal-harness/snapshot/central"
    saved = read_json(safe_file(project, ".jal-harness/snapshot.json"))
    if saved.get("central_id") != manifest["central_id"] or not isinstance(saved.get("files"), dict):
        raise ResolveError("검증된 중앙 지침 사본이 없습니다.")
    selected, documents = reference_index(snapshot, manifest["domains"])
    if set(selected) != set(saved["files"]):
        raise ResolveError("중앙 지침 사본의 파일 목록이 다릅니다.")
    actual_files = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*") if path.is_file() or path.is_symlink()}
    if actual_files != set(saved["files"]):
        raise ResolveError("중앙 지침 사본에 예상 밖의 파일이 있습니다.")
    for relative, expected in saved["files"].items():
        actual = hashlib.sha256(safe_file(snapshot, relative).read_bytes()).hexdigest()
        if actual != expected:
            raise ResolveError(f"중앙 지침 사본의 해시가 다릅니다: {relative}")
    return {
        "source": "snapshot",
        "stale": True,
        "central_root": None,
        "central_commit": saved.get("central_commit", "unknown"),
        **reading_result(project, snapshot, selected, documents, checked_version(saved["central_version"]) if "central_version" in saved else "unknown"),
    }


def main():
    try:
        result = resolve(Path.cwd())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except ResolveError as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
