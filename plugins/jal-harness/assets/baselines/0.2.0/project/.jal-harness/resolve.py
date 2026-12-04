#!/usr/bin/env python3

import hashlib
import json
from pathlib import Path, PurePosixPath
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
    if not isinstance(inRelative, str):
        raise ResolveError("reference map 경로가 문자열이 아닙니다.")
    relative = PurePosixPath(inRelative)
    if relative.is_absolute() or not relative.parts or any(part in (".", "..") for part in relative.parts):
        raise ResolveError(f"허용하지 않는 경로입니다: {inRelative}")
    path = inRoot
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ResolveError(f"참조 경로에 심볼릭 링크가 있습니다: {path}")
    if not path.is_file():
        raise ResolveError(f"참조 파일이 없습니다: {path}")
    return path


def reference_files(inRoot, inDomains):
    mapping = read_json(safe_file(inRoot, ".agents/references/reference-map.json"))
    if mapping.get("schema_version") != 1 or not isinstance(mapping.get("common"), list) or not isinstance(mapping.get("domains"), dict):
        raise ResolveError("중앙 reference map 형식이 올바르지 않습니다.")
    selected = ["AGENTS.md", ".agents/references/reference-map.json"]
    selected.extend(mapping["common"])
    for domain in inDomains:
        entries = mapping["domains"].get(domain)
        if not isinstance(entries, list):
            raise ResolveError(f"등록되지 않은 도메인입니다: {domain}")
        selected.extend(entries)
    result = []
    for relative in selected:
        safe_file(inRoot, relative)
        if relative not in result:
            result.append(relative)
    return result


def git_output(inRoot, *inArgs):
    result = subprocess.run(["git", "-C", str(inRoot), *inArgs], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise ResolveError(result.stderr.strip() or "Git 저장소를 확인할 수 없습니다.")
    return result.stdout.strip()


def git_common_dir(inProject):
    return Path(git_output(inProject, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def central_revision(inCentral, inPaths):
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
        selected = reference_files(candidate, manifest["domains"])
        return {
            "source": "central",
            "stale": False,
            "central_root": str(candidate),
            "central_commit": central_revision(candidate, selected),
            "files": [str(candidate / relative) for relative in selected],
        }
    snapshot = project / ".jal-harness/snapshot/central"
    saved = read_json(safe_file(project, ".jal-harness/snapshot.json"))
    if saved.get("central_id") != manifest["central_id"] or not isinstance(saved.get("files"), dict):
        raise ResolveError("검증된 중앙 지침 사본이 없습니다.")
    selected = reference_files(snapshot, manifest["domains"])
    if set(selected) != set(saved["files"]):
        raise ResolveError("중앙 지침 사본의 파일 목록이 다릅니다.")
    for relative, expected in saved["files"].items():
        actual = hashlib.sha256(safe_file(snapshot, relative).read_bytes()).hexdigest()
        if actual != expected:
            raise ResolveError(f"중앙 지침 사본의 해시가 다릅니다: {relative}")
    return {
        "source": "snapshot",
        "stale": True,
        "central_root": None,
        "central_commit": saved.get("central_commit", "unknown"),
        "files": [str(snapshot / relative) for relative in selected],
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
