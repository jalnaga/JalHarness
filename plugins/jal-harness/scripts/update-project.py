#!/usr/bin/env python3

from __future__ import annotations

import argparse
from contextlib import ExitStack
import datetime
import difflib
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import unquote
import uuid
from dataclasses import dataclass, replace

RESOLVER_PATH = Path(__file__).resolve().parent.parent / "assets/project/.jal-harness/resolve.py"
RESOLVER_SPEC = importlib.util.spec_from_file_location("jal_harness_update_resolver", RESOLVER_PATH)
RESOLVER = importlib.util.module_from_spec(RESOLVER_SPEC)
RESOLVER_SPEC.loader.exec_module(RESOLVER)
ATTR_SPEC = importlib.util.spec_from_file_location("jal_harness_update_attributes", Path(__file__).resolve().parent / "attributes_block.py")
ATTR = importlib.util.module_from_spec(ATTR_SPEC)
ATTR_SPEC.loader.exec_module(ATTR)
IGNORE_SPEC = importlib.util.spec_from_file_location("jal_harness_ignore", Path(__file__).resolve().parent / "project_ignore.py")
IGNORE = importlib.util.module_from_spec(IGNORE_SPEC)
IGNORE_SPEC.loader.exec_module(IGNORE)
MANAGED_SPEC = importlib.util.spec_from_file_location("jal_harness_managed_update", Path(__file__).resolve().parent / "managed_update.py")
MANAGED = importlib.util.module_from_spec(MANAGED_SPEC)
sys.modules[MANAGED_SPEC.name] = MANAGED
MANAGED_SPEC.loader.exec_module(MANAGED)
UpdateError = MANAGED.UpdateError

BUNDLE = ".agents/references"
MAP_PATH = BUNDLE + "/reference-map.json"
LOG_PATH = BUNDLE + "/log.md"
MANAGED_FILES = MANAGED.CENTRAL_MANAGED_FILES
PROJECT_MANAGED_FILES = MANAGED.PROJECT_MANAGED_FILES
# 0.5.0부터 reference-map.json은 배포하지 않는다. 생성 색인(index.md)은 concept frontmatter로 다시 만든다.
CENTRAL_CREATE_ONLY = (
    ".jal-harness/projects.json",
    ".jal-harness/central.json",
    LOG_PATH,
)
VERSION_FILE = MANAGED.VERSION_FILE
# 관리 줄바꿈 속성 블록. 병합 대상 관리 파일이 아니라 빠진 규칙 줄만 덧붙이는 보장 대상이다.
ATTRIBUTES_FILE = ATTR.ATTRIBUTES
OPTIONAL_TEMPLATES = (".ai_planning/templates/prd.md", ".ai_planning/templates/tasklist.md")
# frontmatter를 포함해 관리 원본으로 배포하는 공통 concept
REQUIRED_COMMON = (
    ".agents/references/project-guidance.md",
    ".agents/references/agent-collaboration.md",
    ".agents/references/knowledge-system.md",
    ".agents/references/workflow.md",
    ".agents/references/design-principles.md",
    ".agents/references/worker-task-contract.md",
    ".agents/references/host-adapters/orca.md",
    ".agents/references/host-adapters/vscode.md",
    ".agents/references/host-adapters/claude-code.md",
    ".agents/references/host-adapters/codex.md",
)
ARCHIVE_PREFIX = ".ai_planning/archive/"
DOMAIN_NAME = re.compile(r"[a-z][a-z0-9-]*")


@dataclass(frozen=True)
class Change:
    path: str
    current: bytes | None
    proposed: bytes | None
    action: str


@dataclass(frozen=True)
class Move:
    """Git 이력을 보존하는 `git mv` 이동. digest는 이동 대상 파일 전체의 해시다."""
    source: str
    destination: str
    digest: str
    count: int


@dataclass(frozen=True)
class UpdatePlan:
    current_version: str
    target_version: str
    changes: tuple[Change, ...]
    digest: str
    moves: tuple[Move, ...] = ()
    notes: tuple[str, ...] = ()
    # 이번 계획이 .gitattributes에 새로 더하는 규칙. 적용 후 재checkout 범위를 정한다.
    attribute_rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class CliUpdate:
    workspace: Path
    plan: UpdatePlan
    git: MANAGED.GitState | None
    mode: str
    paths: frozenset[str]
    recheckout: tuple[Change, ...]
    dirty: tuple[str, ...]

    @property
    def commits(self) -> bool:
        return self.mode == "commit"


def read_file(inPath: Path) -> bytes:
    if not inPath.is_file() or inPath.is_symlink():
        raise UpdateError(f"관리 파일이 없거나 심볼릭 링크입니다: {inPath}")
    return inPath.read_bytes()


def read_optional_file(inPath: Path) -> bytes | None:
    if inPath.is_symlink():
        raise UpdateError(f"관리 경로에 심볼릭 링크가 있습니다: {inPath}")
    if not inPath.exists():
        return None
    return read_file(inPath)


def read_version(inPath: Path) -> str:
    data = read_file(inPath)
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise UpdateError(f"버전 파일이 UTF-8이 아닙니다: {inPath}") from error
    if len(lines) != 1 or not lines[0].strip():
        raise UpdateError(f"버전 파일 형식이 올바르지 않습니다: {inPath}")
    version = lines[0].strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise UpdateError(f"버전 파일 형식이 올바르지 않습니다: {inPath}")
    return version


def check_path(inRoot: Path, inRelative: str) -> Path:
    path = inRoot
    for part in Path(inRelative).parts:
        path = path / part
        if path.is_symlink():
            raise UpdateError(f"관리 경로에 심볼릭 링크가 있습니다: {path}")
    return path


def is_subsequence(inNeedle: bytes, inHaystack: bytes) -> bool:
    try:
        wanted = inNeedle.decode("utf-8").splitlines(keepends=True)
        actual = iter(inHaystack.decode("utf-8").splitlines(keepends=True))
    except UnicodeDecodeError as error:
        raise UpdateError("관리 문서는 UTF-8이어야 합니다.") from error
    return all(any(line == candidate for candidate in actual) for line in wanted)


def merge_content(inLocal: Path, inBase: Path, inTarget: Path, inLocalBytes: bytes,
                  inBaseBytes: bytes, inTargetBytes: bytes) -> tuple[bytes, str]:
    if inLocalBytes == inTargetBytes:
        return inLocalBytes, "already-current"
    if inLocalBytes == inBaseBytes:
        return inTargetBytes, "replace"
    # 줄바꿈 변환은 현지 내용 변경과 구분하고 실제 원본 바이트는 미리보기 해시에 보존한다.
    originals = (inLocalBytes, inBaseBytes, inTargetBytes)
    normalized = tuple(data.replace(b"\r\n", b"\n") for data in originals)
    if originals != normalized:
        with tempfile.TemporaryDirectory(prefix="jal-harness-merge-") as directory:
            paths = [Path(directory) / name for name in ("local", "base", "target")]
            for path, data in zip(paths, normalized):
                path.write_bytes(data)
            merged, action = merge_content(*paths, *normalized)
        if merged == normalized[0]:
            return inLocalBytes, action
        if merged == normalized[2]:
            return inTargetBytes, action
        if b"\r\n" in inLocalBytes:
            merged = merged.replace(b"\n", b"\r\n")
        return merged, action
    if inTargetBytes == inBaseBytes:
        return inLocalBytes, "keep-local"
    if is_subsequence(inTargetBytes, inLocalBytes):
        return inLocalBytes, "keep-local-additions"
    if inLocalBytes.startswith(inBaseBytes):
        addition = inLocalBytes[len(inBaseBytes):]
        if addition and addition not in inTargetBytes:
            return inTargetBytes + addition, "merge-local-append"
        return inTargetBytes, "replace"
    # 양쪽의 EOF 추가는 별개 사용자 절과 새 관리 절일 수 있으므로 현지 추가만 분리한다.
    local_lines = inLocalBytes.splitlines(keepends=True)
    base_lines = inBaseBytes.splitlines(keepends=True)
    operations = difflib.SequenceMatcher(a=base_lines, b=local_lines, autojunk=False).get_opcodes()
    if operations and operations[-1][0] == "insert" and operations[-1][1] == len(base_lines):
        _, _, _, start, end = operations[-1]
        suffix = b"".join(local_lines[start:end])
        reduced = b"".join(local_lines[:start])
        with tempfile.TemporaryDirectory(prefix="jal-harness-append-") as temporary:
            local_path = Path(temporary) / "local"
            local_path.write_bytes(reduced)
            proposed, _ = merge_content(local_path, inBase, inTarget, reduced, inBaseBytes, inTargetBytes)
        return proposed + (suffix if suffix not in proposed else b""), "merge-local-append"
    result = subprocess.run(
        ["git", "merge-file", "-p", str(inLocal), str(inBase), str(inTarget)],
        capture_output=True,
        check=False,
    )
    if result.returncode == 0:
        return result.stdout, "merge"
    if 0 < result.returncode < 128:
        raise UpdateError(f"현지 변경과 새 원본이 충돌합니다: {inLocal}")
    detail = result.stderr.decode("utf-8", errors="replace").strip()
    raise UpdateError(f"병합을 실행할 수 없습니다: {inLocal}: {detail}")


def sha(inData: bytes | None) -> str | None:
    return hashlib.sha256(inData).hexdigest() if inData is not None else None


def plan_digest(inCurrentVersion: str, inTargetVersion: str,
                inChanges: tuple[Change, ...], inMoves: tuple[Move, ...] = ()) -> str:
    payload = {
        "current_version": inCurrentVersion,
        "target_version": inTargetVersion,
        "files": [
            {
                "path": change.path,
                "current": sha(change.current),
                "proposed": sha(change.proposed),
                "action": change.action,
            }
            for change in inChanges
        ],
        "moves": [
            {"source": move.source, "destination": move.destination, "digest": move.digest}
            for move in inMoves
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def central_data(inRelative: str, inData: bytes) -> bytes:
    """중앙의 등록부·식별자는 형식만 확인하고 현지 내용을 보존한다."""
    if inRelative == LOG_PATH:
        return inData
    try:
        value = json.loads(inData.decode("utf-8"))
    except (ValueError, UnicodeError) as error:
        raise UpdateError(f"중앙 데이터 파일을 읽을 수 없습니다: {inRelative}") from error
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise UpdateError(f"중앙 데이터 형식이 올바르지 않습니다: {inRelative}")
    if inRelative.endswith("projects.json"):
        if not isinstance(value.get("projects"), dict):
            raise UpdateError("중앙 프로젝트 등록부 형식이 올바르지 않습니다.")
    elif not isinstance(value.get("id"), str) or not value["id"]:
        raise UpdateError("중앙 식별자 형식이 올바르지 않습니다.")
    return inData


# ---------------------------------------------------------------------------
# 0.5.0 지식 이주: 외부 OKF 번들 이동, reference-map 변환, 링크 다시 쓰기

LINK = re.compile(r"(\]\()(<[^>\n]*>|[^)\s]+)((?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\))")
REFERENCE_DEFINITION = re.compile(r"^(\s{0,3}\[[^\]\n]+\]:[ \t]*)(<[^>\n]*>|\S+)")
JSON_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
PLAIN_PATH = re.compile(r"^(\s*(?:-\s+)?(?:[A-Za-z_][\w.-]*:\s+)?)(/[^\s\"'#,\]\}]+)(\s*)$")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


def text_of(inData: bytes, inRelative: str) -> str:
    try:
        return inData.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UpdateError(f"UTF-8 문서가 아니어서 다시 쓸 수 없습니다: {inRelative}") from error


def tree_files(inRoot: Path, inRelative: str) -> list[str]:
    """디스크의 파일 또는 디렉터리 아래 파일 상대 경로 목록(심볼릭 링크 거부)."""
    base = check_path(inRoot, inRelative)
    if base.is_file():
        return [inRelative]
    found = []
    for directory, folders, names in os.walk(base):
        current = Path(directory)
        for name in [*folders, *names]:
            if (current / name).is_symlink():
                raise UpdateError(f"이동 대상에 심볼릭 링크가 있습니다: {current / name}")
        found.extend((current / name).relative_to(inRoot).as_posix() for name in names)
    return sorted(found)


def tree_digest(inRoot: Path, inRelative: str, inOriginal: str | None = None) -> tuple[str, int]:
    checksum = hashlib.sha256()
    files = tree_files(inRoot, inRelative)
    for relative in files:
        name = relative if inOriginal is None else inOriginal + relative[len(inRelative):]
        checksum.update(name.encode("utf-8") + b"\0" + hashlib.sha256((inRoot / relative).read_bytes()).digest())
    return checksum.hexdigest(), len(files)


def table_cell(inValue: str | None) -> str:
    """Markdown 표 셀 값: 줄바꿈은 공백, `|`는 `\\|`로 바꾼다."""
    if not inValue:
        return ""
    return re.sub(r"\r\n|\r|\n", " ", inValue).replace("|", "\\|").strip()


def under(inPath: str, inPrefix: str) -> bool:
    return inPath == inPrefix or inPath.startswith(inPrefix + "/")


class Migration:
    """중앙 지식 이주 계획. 디스크는 읽기만 하고 변경은 pending에 모은다."""

    def __init__(self, inWorkspace: Path, inChanges: dict[str, Change], inDomains: dict[str, str], inTemplates: dict[str, bytes] | None = None):
        self.root = inWorkspace
        self.templates = dict(inTemplates or {})
        self.pending: dict[str, Change] = dict(inChanges)
        self.requested = dict(inDomains)
        self.moves: list[Move] = []
        self.bundles: dict[str, str] = {}
        self.conflicts: list[str] = []
        self.notes: list[str] = []
        self.related: set[str] = set()
        self.log_items: list[str] = []
        self.domain_lines: dict[str, list[str]] = {}
        # OKF 예약 파일(index.md·log.md)에 붙이지 못한 reference-map 메타데이터: (이주 후 경로, 값)
        self.metadata_rows: list[tuple[str, dict[str, str]]] = []

    # --- 경로 대응 ---------------------------------------------------------
    def map_path(self, inPath: str) -> str:
        for move in sorted(self.moves, key=lambda item: -len(item.source)):
            if under(inPath, move.source):
                return move.destination + inPath[len(move.source):]
        return inPath

    def exists(self, inPath: str) -> bool:
        if inPath in ("", "."):
            return True
        if inPath.startswith("../") or inPath == "..":
            return False
        return (self.root / inPath).exists()

    def disk(self, inPath: str) -> bytes | None:
        return read_optional_file(check_path(self.root, inPath))

    def current(self, inPath: str) -> bytes | None:
        """계획 반영 후 예정 내용. 이동한 파일은 새 경로로 조회한다."""
        if inPath in self.pending:
            return self.pending[inPath].proposed
        for move in self.moves:
            if under(inPath, move.destination):
                return self.disk(move.source + inPath[len(move.destination):])
        if any(under(inPath, move.source) for move in self.moves):
            return None
        return self.disk(inPath)

    def put(self, inPath: str, inCurrent: bytes | None, inProposed: bytes | None, inAction: str) -> None:
        previous = self.pending.get(inPath)
        if previous is not None:
            action = previous.action if inAction in previous.action.split("+") else f"{previous.action}+{inAction}"
            self.pending[inPath] = Change(inPath, previous.current, inProposed, action)
        else:
            self.pending[inPath] = Change(inPath, inCurrent, inProposed, inAction)

    # --- 링크 다시 쓰기 ------------------------------------------------------
    def new_target(self, inTarget: str, inOldFile: str, inNewFile: str, inBundle: tuple[str, str] | None) -> str | None:
        wrapped = inTarget.startswith("<") and inTarget.endswith(">")
        target = inTarget[1:-1] if wrapped else inTarget
        if not target or target.startswith(("#", "//")) or SCHEME.match(target):
            return None
        cut = min([index for index in (target.find("#"), target.find("?")) if index >= 0] or [len(target)])
        path, suffix = target[:cut], target[cut:]
        if not path:
            return None
        decoded = unquote(path)
        if decoded.startswith("/"):
            if inBundle is None:
                return None
            relative = posixpath.normpath(decoded.lstrip("/"))
            if relative in (".", "") or relative.startswith(".."):
                return None
            old = f"{inBundle[0]}/{relative}"
            if not self.exists(old):
                return None
            result = "/" + PurePosixPath(self.map_path(old)).relative_to(BUNDLE).as_posix()
        else:
            old_base = posixpath.dirname(inOldFile)
            old = posixpath.normpath(posixpath.join(old_base, decoded))
            if old == ".." or old.startswith("../"):
                return None
            old = "" if old == "." else old
            new = self.map_path(old)
            new_base = posixpath.dirname(inNewFile)
            same = posixpath.normpath(posixpath.join(new_base, decoded))
            if (same if same != "." else "") == new:
                return None
            if new == old and not self.exists(old):
                return None
            result = posixpath.relpath("/" + new, "/" + new_base)
        if path.endswith("/") and not result.endswith("/"):
            result += "/"
        result += suffix
        return f"<{result}>" if wrapped else result

    def bundle_value(self, inValue: str, inBundle: tuple[str, str]) -> str | None:
        """번들 루트 기준 `/x` 문자열이 원본 번들의 실제 경로면 이동 후 경로를 돌려준다."""
        if not isinstance(inValue, str) or not inValue.startswith("/") or inValue.startswith("//"):
            return None
        return self.new_target(inValue, inBundle[0] + "/index.md", inBundle[1] + "/index.md", inBundle)

    def rewrite_strings(self, inText: str, inBundle: tuple[str, str]) -> tuple[str, int]:
        count = 0

        def replace(inMatch):
            nonlocal count
            try:
                value = json.loads(inMatch.group(0))
            except json.JSONDecodeError:
                return inMatch.group(0)
            updated = self.bundle_value(value, inBundle)
            if updated is None or updated == value:
                return inMatch.group(0)
            count += 1
            return json.dumps(updated, ensure_ascii=False)
        return JSON_STRING.sub(replace, inText), count

    def rewrite_markdown(self, inText: str, inOldFile: str, inNewFile: str, inBundle: tuple[str, str] | None) -> tuple[str, int]:
        count = 0
        lines = inText.splitlines(keepends=True)
        start = 0
        if inBundle is not None and lines and lines[0].rstrip("\r\n").rstrip() == "---":
            for index in range(1, len(lines)):
                if lines[index].rstrip("\r\n").rstrip() == "---":
                    for position in range(1, index):
                        body = lines[position].rstrip("\r\n")
                        ending = lines[position][len(body):]
                        updated, changed = self.rewrite_strings(body, inBundle)
                        plain = PLAIN_PATH.match(updated)
                        if plain:
                            target = self.bundle_value(plain.group(2), inBundle)
                            if target is not None and target != plain.group(2):
                                updated = plain.group(1) + target + plain.group(3)
                                changed += 1
                        count += changed
                        lines[position] = updated + ending
                    start = index + 1
                    break
        fence = None

        def replace(inMatch):
            nonlocal count
            updated = self.new_target(inMatch.group(2), inOldFile, inNewFile, inBundle)
            if updated is None or updated == inMatch.group(2):
                return inMatch.group(0)
            count += 1
            return inMatch.group(1) + updated + inMatch.group(3)

        def define(inMatch):
            nonlocal count
            updated = self.new_target(inMatch.group(2), inOldFile, inNewFile, inBundle)
            if updated is None or updated == inMatch.group(2):
                return inMatch.group(0)
            count += 1
            return inMatch.group(1) + updated
        for position in range(start, len(lines)):
            line = lines[position]
            marker = FENCE.match(line)
            if fence is not None:
                if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                    fence = None
                continue
            if marker:
                fence = marker.group(1)
                continue
            lines[position] = REFERENCE_DEFINITION.sub(define, LINK.sub(replace, line))
        return "".join(lines), count

    # --- 계획 단계 -----------------------------------------------------------
    def read_map(self) -> dict | None:
        data = self.disk(MAP_PATH)
        if data is None:
            return None
        try:
            mapping = json.loads(text_of(data, MAP_PATH))
        except ValueError as error:
            raise UpdateError(f"reference-map.json을 읽을 수 없습니다: {error}") from error
        common, domains, documents = mapping.get("common"), mapping.get("domains"), mapping.get("documents", {})
        if not isinstance(mapping, dict) or not isinstance(common, list) or not all(isinstance(item, str) and item for item in common) or not isinstance(domains, dict) or not all(isinstance(items, list) and all(isinstance(item, str) and item for item in items) for items in domains.values()) or not isinstance(documents, dict):
            raise UpdateError("중앙 reference map 형식이 올바르지 않습니다.")
        for relative in [*common, *(item for items in domains.values() for item in items)]:
            if PurePosixPath(relative).is_absolute() or any(part in (".", "..") for part in relative.split("/")) or "\\" in relative:
                raise UpdateError(f"허용하지 않는 reference map 경로입니다: {relative}")
        return mapping

    def plan(self) -> None:
        mapping = self.read_map()
        legacy = mapping is not None or not RESOLVER.is_okf_root(self.root)
        self.plan_bundles(mapping)
        if self.conflicts:
            return
        domain_files = self.plan_domain_files(mapping) if mapping else {}
        if self.conflicts:
            return
        rewritten = self.plan_bundle_rewrites()
        self.plan_bundle_metadata(mapping)
        self.plan_common(mapping, domain_files, legacy)
        self.plan_domain_indexes(mapping)
        inbound = self.plan_inbound()
        if mapping is not None:
            self.put(MAP_PATH, self.disk(MAP_PATH), None, "delete")
            self.related.add(MAP_PATH)
            self.log_items.append("reference-map.json의 공통 메타데이터를 concept frontmatter로 옮기고 파일을 삭제했다.")
        if rewritten or inbound:
            self.log_items.append(f"링크·경로 문자열 다시 쓰기: 이동 번들 {rewritten}건, 들어오는 링크 {inbound}건.")
        self.plan_log()
        self.check_dirty()

    def plan_bundles(self, inMapping: dict | None) -> None:
        detected = RESOLVER.external_bundles(self.root)
        for directory in self.requested:
            if directory not in detected:
                self.conflicts.append(f"--knowledge-domain {directory}: 중앙 루트의 외부 OKF 번들이 아닙니다(감지: {', '.join(detected) or '없음'}).")
        destinations = {}
        for directory in detected:
            domain = self.requested.get(directory)
            if domain is None:
                owners = sorted({name for name, items in (inMapping or {}).get("domains", {}).items() if any(under(item, directory) for item in items)})
                if len(owners) != 1:
                    reason = "reference-map 도메인이 여러 개입니다: " + ", ".join(owners) if owners else "가리키는 reference-map 도메인이 없습니다"
                    self.conflicts.append(f"외부 OKF 번들 {directory}/의 도메인을 정할 수 없습니다({reason}). --knowledge-domain {directory}=<도메인>을 지정하세요.")
                    continue
                domain = owners[0]
            if not DOMAIN_NAME.fullmatch(domain):
                self.conflicts.append(f"도메인 이름이 올바르지 않습니다: {domain}")
                continue
            destination = f"{BUNDLE}/domains/{domain}"
            if destination in destinations.values() or self.exists(destination):
                self.conflicts.append(f"이주 대상이 이미 있거나 겹칩니다: {destination}")
                continue
            destinations[directory] = destination
            digest, count = tree_digest(self.root, directory)
            self.moves.append(Move(directory, destination, digest, count))
            self.bundles[directory] = domain
            self.related.add(directory)
            self.log_items.append(f"{directory}/ OKF 번들을 domains/{domain}/로 이동했다(git mv, 파일 {count}개).")

    def plan_domain_files(self, inMapping: dict) -> dict[str, str]:
        """번들 밖 단일 파일 도메인 문서를 domains/<d>/로 옮길 계획을 세운다."""
        owners: dict[str, list[str]] = {}
        for domain, items in inMapping["domains"].items():
            for item in items:
                owners.setdefault(item, []).append(domain)
        moved = {}
        for item, domains in sorted(owners.items()):
            bundle = next((directory for directory in self.bundles if under(item, directory)), None)
            if bundle is not None:
                for domain in domains:
                    if domain != self.bundles[bundle]:
                        self.domain_lines.setdefault(domain, []).append(("link", item))
                continue
            if item in MANAGED_FILES:
                # 관리 문서는 공통 위치에 두고 도메인 index에서 링크만 건다.
                for domain in domains:
                    self.domain_lines.setdefault(domain, []).append(("link", item))
                continue
            if len(set(domains)) > 1 or item in inMapping["common"]:
                self.conflicts.append(f"한 문서가 여러 도메인·공통에 등록되어 있어 이주할 위치를 정할 수 없습니다: {item} ({', '.join(domains)})")
                continue
            domain = domains[0]
            if not DOMAIN_NAME.fullmatch(domain):
                self.conflicts.append(f"도메인 이름이 올바르지 않습니다: {domain}")
                continue
            source = check_path(self.root, item)
            if not source.is_file():
                self.conflicts.append(f"reference-map에 등록된 도메인 문서가 없습니다: {item}")
                continue
            name = PurePosixPath(item).relative_to(BUNDLE).as_posix() if under(item, BUNDLE) else PurePosixPath(item).name
            destination = f"{BUNDLE}/domains/{domain}/{name}"
            if self.exists(destination) or any(under(destination, move.destination) and self.exists(move.source + destination[len(move.destination):]) for move in self.moves):
                self.conflicts.append(f"이주 대상 파일이 이미 있습니다: {destination}")
                continue
            digest, count = tree_digest(self.root, item)
            self.moves.append(Move(item, destination, digest, count))
            self.related.add(item)
            moved[item] = domain
            self.domain_lines.setdefault(domain, []).append(("file", item))
            self.log_items.append(f"단일 파일 도메인 문서 {item}를 domains/{domain}/{name}로 이동했다.")
        for domain in inMapping["domains"]:
            self.domain_lines.setdefault(domain, [])
        return moved

    def plan_bundle_rewrites(self) -> int:
        total = 0
        for directory, domain in self.bundles.items():
            bundle = (directory, f"{BUNDLE}/domains/{domain}")
            history = f"{directory}/history"
            skipped = 0
            for relative in tree_files(self.root, directory):
                if under(relative, history):
                    skipped += 1
                    continue
                suffix = PurePosixPath(relative).suffix
                if suffix not in (".md", ".json"):
                    continue
                data = self.disk(relative)
                text = text_of(data, relative)
                new_path = self.map_path(relative)
                if suffix == ".json":
                    updated, count = self.rewrite_strings(text, bundle)
                    if count:
                        try:
                            json.loads(updated)
                        except ValueError as error:
                            self.conflicts.append(f"JSON 경로 다시 쓰기 결과를 읽을 수 없습니다: {relative}: {error}")
                            continue
                else:
                    updated, count = self.rewrite_markdown(text, relative, new_path, bundle)
                    if relative == f"{directory}/index.md":
                        updated, stripped = self.strip_okf_frontmatter(updated, relative)
                        count += stripped
                if count:
                    total += count
                    self.related.add(relative)
                    self.put(new_path, data, updated.encode("utf-8"), "rewrite")
            if skipped:
                self.notes.append(f"{history}/ 파일 {skipped}개는 과거 증거라 링크를 고치지 않았습니다. 필요하면 직접 확인하세요.")
        return total

    def plan_bundle_metadata(self, inMapping: dict | None) -> None:
        """이동 번들 안 문서의 reference-map documents 메타데이터를 보존한다.

        concept는 frontmatter에 없는 키만 더하고, OKF 예약 파일(index.md·log.md)은 중앙 log.md 표로 남긴다.
        """
        documents = (inMapping or {}).get("documents", {})
        added = 0
        for item, entry in sorted(documents.items()):
            if not isinstance(item, str) or not isinstance(entry, dict) or "\\" in item or any(part in ("", ".", "..") for part in item.split("/")):
                continue
            if not any(under(item, directory) for directory in self.bundles):
                continue
            values = {key: entry[key] for key in RESOLVER.METADATA_FIELDS if isinstance(entry.get(key), str) and entry[key].strip()}
            if not values:
                continue
            target = self.map_path(item)
            content = self.current(target)
            if content is None or PurePosixPath(target).suffix != ".md":
                self.notes.append(f"reference-map documents 메타데이터를 옮길 Markdown 문서가 없어 건너뛰었습니다: {item}")
                continue
            if PurePosixPath(target).name in RESOLVER.RESERVED_NAMES:
                self.metadata_rows.append((target, values))
                continue
            try:
                text = text_of(content, target)
                updated = self.metadata_text(text, target, values)
            except (UpdateError, RESOLVER.ResolveError) as error:
                self.conflicts.append(f"{item}: {error}")
                continue
            if updated == text:
                continue
            self.related.add(item)
            self.put(target, self.disk(item), updated.encode("utf-8"), "frontmatter")
            added += 1
        if added:
            self.log_items.append(f"이동 번들 문서 {added}개에 reference-map documents 메타데이터를 frontmatter(description·applies_when·read_before)로 더했다.")

    def metadata_text(self, inText: str, inRelative: str, inValues: dict[str, str]) -> str:
        """frontmatter에 없는 description(← summary)·applies_when·read_before만 닫는 `---` 바로 앞에 더한다."""
        metadata, _ = RESOLVER.parse_frontmatter(inText)
        if metadata is None:
            return self.frontmatter_text(inText, inRelative, inValues, "Guideline")
        additions = [
            f"{key}: {json.dumps(inValues[source], ensure_ascii=False)}"
            for key, source in (("description", "summary"), ("applies_when", "applies_when"), ("read_before", "read_before"))
            if key not in metadata and source in inValues
        ]
        if not additions:
            return inText
        lines = inText.splitlines(keepends=True)
        closing = next(index for index in range(1, len(lines)) if lines[index].rstrip("\r\n").rstrip() == "---")
        newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
        lines[closing:closing] = [line + newline for line in additions]
        return "".join(lines)

    def strip_okf_frontmatter(self, inText: str, inRelative: str) -> tuple[str, int]:
        """이동한 번들 index.md의 okf_version frontmatter를 제거한다. 루트 index만 frontmatter를 가진다."""
        metadata, body = RESOLVER.parse_frontmatter(inText)
        if metadata is None:
            return inText, 0
        extra = sorted(key for key in metadata if key != "okf_version")
        if extra:
            self.notes.append(f"{inRelative}의 frontmatter 키 {', '.join(extra)}를 제거했습니다. 필요한 내용은 본문에 옮기세요.")
        return body.lstrip("\r\n"), 1

    def frontmatter_text(self, inText: str, inRelative: str, inEntry: dict | None, inType: str) -> str:
        text = inText[1:] if inText.startswith("﻿") else inText
        metadata, body = RESOLVER.parse_frontmatter(text)
        if metadata is not None:
            raise UpdateError(f"이미 frontmatter가 있어 reference-map 정보를 넣을 수 없습니다. 직접 병합하세요: {inRelative}")
        newline = "\r\n" if "\r\n" in text else "\n"
        entry = inEntry or {}
        fields = [
            ("type", inType),
            ("title", RESOLVER.heading_title(body) or PurePosixPath(inRelative).stem),
            ("description", entry.get("summary")),
            ("applies_when", entry.get("applies_when")),
            ("read_before", entry.get("read_before")),
        ]
        lines = ["---", *(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields if isinstance(value, str) and value.strip()), "---", ""]
        return newline.join(lines) + newline + text

    def plan_common(self, inMapping: dict | None, inDomainFiles: dict[str, str], inLegacy: bool) -> None:
        documents = (inMapping or {}).get("documents", {})
        common = list((inMapping or {}).get("common", []))
        for item in common:
            bundle = next((directory for directory in self.bundles if under(item, directory)), None)
            if bundle is not None:
                self.notes.append(f"공통 → {self.bundles[bundle]} 도메인: {item}은 이동 후 {self.map_path(item)}에 있으며 {self.bundles[bundle]} 도메인 프로젝트만 색인으로 찾습니다.")
        for item in common:
            if item in REQUIRED_COMMON or item in MANAGED_FILES or any(under(item, directory) for directory in self.bundles):
                continue
            if not under(item, BUNDLE) or under(item, f"{BUNDLE}/domains") or not item.endswith(".md"):
                self.conflicts.append(f"공통 문서는 .agents/references/ 안의 Markdown이어야 이주할 수 있습니다: {item}")
                continue
            self.add_frontmatter(item, item, documents.get(item), "Guideline")
        for item, domain in inDomainFiles.items():
            self.add_frontmatter(item, self.map_path(item), documents.get(item), "Guideline")
        if not inLegacy:
            return
        # 색인에 등록되지 않았던 공통 위치의 문서도 OKF concept가 되므로 frontmatter가 필요하다.
        registered = set(common) | set(inDomainFiles) | set(MANAGED_FILES)
        for relative in RESOLVER.bundle_files(self.root):
            if relative in registered or not RESOLVER.is_common_path(relative) or not RESOLVER.is_concept_path(relative):
                continue
            if RESOLVER.parse_frontmatter(text_of(self.disk(relative), relative))[0] is not None:
                continue
            self.add_frontmatter(relative, relative, None, "Reference")
            self.notes.append(f"색인에 등록되지 않았던 공통 위치 문서에 type: Reference frontmatter를 넣었습니다. 내용과 type을 확인하세요: {relative}")

    def add_frontmatter(self, inSource: str, inDestination: str, inEntry: dict | None, inType: str) -> None:
        data = self.disk(inSource)
        if data is None:
            self.conflicts.append(f"reference-map에 등록된 문서가 없습니다: {inSource}")
            return
        try:
            text = self.frontmatter_text(text_of(data, inSource), inSource, inEntry, inType)
        except (UpdateError, RESOLVER.ResolveError) as error:
            self.conflicts.append(str(error))
            return
        text, _ = self.rewrite_markdown(text, inSource, inDestination, None)
        self.related.add(inSource)
        self.put(inDestination, data, text.encode("utf-8"), "frontmatter")

    def plan_domain_indexes(self, inMapping: dict | None) -> None:
        if inMapping is None:
            return
        documents = inMapping.get("documents", {})
        bundle_domains = set(self.bundles.values())
        for domain, items in sorted(self.domain_lines.items()):
            if not DOMAIN_NAME.fullmatch(domain):
                self.conflicts.append(f"도메인 이름이 올바르지 않습니다: {domain}")
                continue
            index = f"{BUNDLE}/domains/{domain}/index.md"
            lines = []
            for kind, item in items:
                target = self.map_path(item)
                entry = documents.get(item) or {}
                title = None
                content = self.current(target)
                if content is not None and target.endswith(".md"):
                    try:
                        metadata, body = RESOLVER.parse_frontmatter(text_of(content, target))
                        title = (metadata or {}).get("title") or RESOLVER.heading_title(body)
                    except RESOLVER.ResolveError:
                        title = None
                link = posixpath.relpath("/" + target, "/" + posixpath.dirname(index))
                lines.append(f"* [{title or PurePosixPath(target).stem}]({link}) - {entry.get('summary') or ('이주한 도메인 문서' if kind == 'file' else '다른 위치의 관련 문서')}")
            if domain in bundle_domains:
                if lines:
                    base = self.current(index)
                    text = text_of(base, index) if base is not None else ""
                    newline = "\r\n" if "\r\n" in text else "\n"
                    addition = newline.join(["", "## reference-map에서 이주한 문서", "", *lines, ""])
                    self.put(index, self.disk(self.reverse(index)), (text.rstrip("\r\n") + newline + addition).encode("utf-8"), "rewrite")
                continue
            if self.exists(index):
                self.conflicts.append(f"도메인 index.md가 이미 있습니다: {index}")
                continue
            heading = f"# {domain}\n\nreference-map.json의 {domain} 도메인에서 이주한 도메인 색인이다. 이 파일은 사용자가 관리한다.\n"
            self.put(index, None, (heading + ("\n" + "\n".join(lines) + "\n" if lines else "")).encode("utf-8"), "create")

    def reverse(self, inPath: str) -> str:
        for move in self.moves:
            if under(inPath, move.destination):
                return move.source + inPath[len(move.destination):]
        return inPath

    def tracked_markdown(self) -> list[str]:
        files = RESOLVER.git_root_files(self.root)
        if files is None:
            files = []
            for directory, folders, names in os.walk(self.root):
                current = Path(directory)
                if current == self.root:
                    folders[:] = [name for name in folders if name not in (".git", "repos", "worktrees")]
                folders[:] = [name for name in folders if not (current / name / ".git").exists()]
                files.extend((current / name).relative_to(self.root).as_posix() for name in names)
        return sorted(relative for relative in files if relative.endswith(".md"))

    def plan_inbound(self) -> int:
        """번들 밖 추적 Markdown에서 이동한 경로를 가리키는 상대 링크를 고친다."""
        if not self.moves:
            return 0
        total = 0
        archived = []
        for relative in self.tracked_markdown():
            if any(under(relative, move.source) for move in self.moves):
                continue
            if relative in self.pending and "frontmatter" in self.pending[relative].action:
                continue
            base = self.current(relative)
            if base is None:
                continue
            try:
                text = text_of(base, relative)
            except UpdateError:
                continue
            updated, count = self.rewrite_markdown(text, relative, relative, None)
            if not count:
                continue
            if relative.startswith(ARCHIVE_PREFIX):
                archived.append(relative)
                continue
            total += count
            self.related.add(relative)
            self.put(relative, self.disk(relative), updated.encode("utf-8"), "rewrite")
        if archived:
            self.notes.append(f"{ARCHIVE_PREFIX} 과거 기록 {len(archived)}개는 이동 전 경로를 가리키지만 고치지 않았습니다: {', '.join(archived[:10])}{' 외' if len(archived) > 10 else ''}")
        return total

    def prose_notes(self) -> None:
        names = [re.escape(directory) for directory in self.bundles]
        pattern = re.compile(r"reference-map|reference map" + "".join(rf"|(?<![\w./-]){name}/" for name in names))
        for path, change in sorted(self.pending.items()):
            if change.proposed is None or not path.endswith(".md") or path == LOG_PATH:
                continue
            try:
                text = change.proposed.decode("utf-8")
                # 관리 문서는 새 원본에 없는 현지 줄만 확인한다.
                template = set(self.templates[path].decode("utf-8").splitlines()) if path in self.templates else set()
            except UnicodeDecodeError:
                continue
            text = "\n".join(line for line in text.splitlines() if line not in template)
            for name in names:
                text = re.sub(rf"\]\([^)\s]*{name}/[^)\s]*\)", "]()", text)
            if pattern.search(text):
                self.notes.append(f"산문에 이전 경로·reference-map 설명이 남아 있습니다. 자동으로 고치지 않았으니 확인하세요: {path}")

    def plan_log(self) -> None:
        current = self.current(LOG_PATH)
        if not self.log_items or current is None:
            return
        text = text_of(current, LOG_PATH)
        newline = "\r\n" if "\r\n" in text else "\n"
        entry = [f"## {datetime.date.today().isoformat()}", "", *(f"- **Migration**: {item}" for item in ["JalHarness 0.5.0 OKF 지식 이주.", *self.log_items])]
        if self.metadata_rows:
            entry += [
                "- **Migration**: OKF 예약 파일(index.md·log.md)은 frontmatter를 두지 않으므로 reference-map documents의 메타데이터를 아래 표로 보존했다.",
                "",
                "| 문서 | 요약 | 적용 조건 | 읽을 시점 |",
                "|---|---|---|---|",
                *(f"| `{path}` | {table_cell(values.get('summary'))} | {table_cell(values.get('applies_when'))} | {table_cell(values.get('read_before'))} |"
                  for path, values in sorted(self.metadata_rows)),
            ]
        updated =text.rstrip("\r\n") + newline + newline + newline.join(entry) + newline
        previous = self.pending.get(LOG_PATH)
        self.put(LOG_PATH, previous.current if previous else current, updated.encode("utf-8"), "log")

    def check_dirty(self) -> None:
        if not self.moves and not self.related:
            return
        if RESOLVER.git_root_files(self.root) is None:
            if self.moves:
                self.conflicts.append("지식 번들 이동은 Git 이력을 보존해야 하므로 중앙이 Git 저장소여야 합니다.")
            return
        status = MANAGED.git(self.root, "status", "--porcelain", "-z", "--untracked-files=all", check=False)
        if status.returncode != 0:
            self.conflicts.append("중앙 Git 상태를 확인할 수 없습니다.")
            return
        items = status.stdout.split(b"\0")
        dirty = []
        index = 0
        while index < len(items):
            item = items[index].decode("utf-8", errors="replace")
            index += 1
            if len(item) < 4:
                continue
            paths = [item[3:]]
            if item[0] in "RC" and index < len(items):
                paths.append(items[index].decode("utf-8", errors="replace"))
                index += 1
            for path in paths:
                if any(under(path.rstrip("/"), related) or under(related, path.rstrip("/")) for related in self.related):
                    dirty.append(f"{item[:2]} {path}")
        if dirty:
            self.conflicts.append("지식 이주와 관련된 경로에 커밋하지 않은 변경이 있습니다. 먼저 커밋하거나 정리하세요:\n  " + "\n  ".join(sorted(set(dirty))))

    def generated(self) -> None:
        """이주 후 예정 상태로 생성 색인을 만든다."""
        paths = set()
        for relative in RESOLVER.bundle_files(self.root) if (self.root / BUNDLE).is_dir() else []:
            if not any(under(relative, move.source) for move in self.moves):
                paths.add(relative)
        for move in self.moves:
            for relative in tree_files(self.root, move.source):
                paths.add(move.destination + relative[len(move.source):])
        for path, change in self.pending.items():
            if change.proposed is None:
                paths.discard(path)
            elif under(path, BUNDLE):
                paths.add(path)
        concepts, domains = [], []
        for relative in sorted(paths):
            if not under(relative, BUNDLE):
                continue
            parts = PurePosixPath(relative).relative_to(BUNDLE).parts
            data = self.current(relative)
            if data is None:
                continue
            try:
                if len(parts) == 3 and parts[0] == "domains" and parts[2] == "index.md":
                    domains.append((parts[1], RESOLVER.domain_title(text_of(data, relative), parts[1])))
                elif RESOLVER.is_common_path(relative) and RESOLVER.is_concept_path(relative):
                    concepts.append(RESOLVER.concept_entry(relative, text_of(data, relative)))
            except (UpdateError, RESOLVER.ResolveError) as error:
                self.conflicts.append(f"이주 후 OKF 문서를 읽을 수 없습니다: {error}")
        if self.conflicts:
            return
        for relative, text in RESOLVER.okf_generated(concepts, domains).items():
            current = self.disk(relative)
            proposed = text.encode("utf-8")
            if current is not None and current.replace(b"\r\n", b"\n") == proposed:
                continue
            self.put(relative, current, proposed, "generate")


# ---------------------------------------------------------------------------
# 기존 버전 원본 선택: 보관 baseline과 변형 원본(같은 버전으로 배포된 다른 관리 자산 상태)

BASELINE_LABEL = "baseline"
VARIANTS_DIR = "baseline-variants"


def role_dir(inRole: str) -> str:
    return "project" if inRole == "project" else "workspace"


def original_roots(inPluginRoot: Path, inRole: str, inVersion: str) -> list[tuple[str, Path]]:
    """기존 버전의 알려진 원본 [(라벨, 역할 루트)]. 보관 baseline(`baseline`)이 먼저, 변형 원본은 디렉터리 이름 순이다."""
    baseline = inPluginRoot / "assets" / "baselines" / inVersion
    role_root = baseline / role_dir(inRole)
    base_root = role_root if role_root.is_dir() else baseline
    if not base_root.is_dir():
        raise UpdateError(f"지원하지 않는 기존 버전입니다: {inVersion}")
    if inRole == "project" and not role_root.is_dir():
        raise UpdateError(f"지원하지 않는 프로젝트 기존 버전입니다: {inVersion}")
    roots = [(BASELINE_LABEL, base_root)]
    variants = inPluginRoot / "assets" / VARIANTS_DIR / inVersion
    if variants.is_dir():
        for entry in sorted(variants.iterdir(), key=lambda path: path.name):
            candidate = entry / role_dir(inRole)
            if entry.name != BASELINE_LABEL and entry.is_dir() and candidate.is_dir():
                roots.append((entry.name, candidate))
    return roots


def original_labels(inWorkspace: Path, inPluginRoot: Path) -> tuple[str, ...]:
    """작업공간 기존 버전에서 --baseline-variant로 고를 수 있는 라벨(같은 버전이면 baseline만)."""
    role = "project" if (inWorkspace / ".jal-harness/project.json").is_file() else "central"
    source_root = inPluginRoot / "assets" / role_dir(role)
    current_version = read_version(check_path(inWorkspace, VERSION_FILE))
    if current_version == read_version(source_root / VERSION_FILE):
        return (BASELINE_LABEL,)
    return tuple(label for label, _ in original_roots(inPluginRoot, role, current_version))


def without_crlf(inData: bytes) -> bytes:
    return inData.replace(b"\r\n", b"\n")


def inferred_original(inWorkspace: Path, inManaged, inRoots: list[tuple[str, Path]]) -> str | None:
    """원본마다 내용이 다른 관리 파일 중 현지 파일이 원본 하나와만 같은 파일들이 모두 같은 원본을 가리키면 그 라벨."""
    if len(inRoots) < 2:
        return None
    pointed = set()
    for relative in inManaged:
        try:
            local = read_optional_file(check_path(inWorkspace, relative))
        except UpdateError:
            continue
        if local is None:
            continue
        bases = {label: without_crlf((root / relative).read_bytes()) for label, root in inRoots if (root / relative).is_file()}
        if len(bases) < 2 or len(set(bases.values())) < 2:
            continue
        matches = [label for label, data in bases.items() if data == without_crlf(local)]
        if len(matches) == 1:
            pointed.add(matches[0])
    return next(iter(pointed)) if len(pointed) == 1 else None


def merge_with_originals(inRelative: str, inLocalPath: Path, inTargetPath: Path, inLocalBytes: bytes, inTargetBytes: bytes,
                         inBases: list[tuple[str, Path]], inVersion: str, inExplicit: str | None,
                         inInferred: str | None) -> tuple[bytes, str, str | None]:
    """알려진 원본 중 맞는 원본으로 병합한다. (예정 바이트, action, [확인] 안내 또는 None).

    순서: 현지 파일과 같은 원본(수정 없음) → --baseline-variant 명시 선택 → 다른 관리 파일이 유일하게 가리키는 원본
    (충돌해도 다른 후보로 넘어가지 않음) → 충돌 후보 제외 후 남은 병합 결과가 모두 같을 때만 진행.
    이 파일 내용이 같은 후보는 하나로 묶으며, 서로 다른 내용이 하나뿐이면 [확인] 없이 단일 원본으로 병합한다.
    """
    def merge(inLabel: str, inPath: Path) -> tuple[bytes, str]:
        return merge_content(inLocalPath, inPath, inTargetPath, inLocalBytes, read_file(inPath), inTargetBytes)

    # 이 파일 내용(줄바꿈 무시)이 같은 후보는 하나로 묶는다. 앞선 라벨(baseline 우선)을 대표로 쓴다.
    unique: list[tuple[str, Path]] = []
    representative: dict[str, tuple[str, Path]] = {}
    contents: dict[bytes, tuple[str, Path]] = {}
    for label, path in inBases:
        content = without_crlf(read_file(path))
        if content not in contents:
            contents[content] = (label, path)
            unique.append((label, path))
        representative[label] = contents[content]
    # 서로 다른 원본 내용이 하나뿐이면 선택이 결과에 영향이 없으므로 기존 단일 원본 병합으로 처리한다.
    if len(unique) == 1 or inLocalBytes == inTargetBytes:
        return (*merge(*unique[0]), None)
    for label, path in unique:
        if without_crlf(read_file(path)) == without_crlf(inLocalBytes):
            return (*merge(label, path), None)
    labels = ", ".join(label for label, _ in inBases)
    if inExplicit is not None:
        chosen = representative.get(inExplicit)
        if chosen is None:
            raise UpdateError(f"{inVersion} 원본 `{inExplicit}`에 이 파일이 없습니다(후보: {labels}).")
        return (*merge(*chosen), f"{inRelative}: {inVersion} 원본 중 `{inExplicit}`을 --baseline-variant 지정으로 병합 기준으로 썼습니다.")
    if inInferred is not None:
        chosen = representative.get(inInferred)
        if chosen is not None:
            proposed, action = merge(*chosen)
            return proposed, action, (f"{inRelative}: {inVersion} 원본 중 `{inInferred}`을 병합 기준으로 골랐습니다"
                                      "(근거: 다른 관리 파일이 이 원본과 일치). 결과를 확인하세요.")
    results, errors = [], []
    for label, path in unique:
        try:
            results.append((label, *merge(label, path)))
        except UpdateError as error:
            errors.append(error)
    if not results:
        raise errors[0]
    if len({proposed for _, proposed, _ in results}) > 1:
        raise UpdateError(
            f"{inVersion} 원본을 하나로 정할 수 없고 후보 원본별 병합 결과가 다릅니다(후보: {labels}; 충돌 없이 병합되는 후보: "
            f"{', '.join(label for label, _, _ in results)}). 아무것도 쓰지 않았습니다. 이 파일을 설치한 원본을 확인해 "
            f"`--baseline-variant <라벨>`로 지정한 뒤 다시 미리보기하세요(보관 baseline은 `{BASELINE_LABEL}`).")
    label, proposed, action = results[0]
    note = None
    if errors:
        note = (f"{inRelative}: {inVersion} 원본 중 `{label}`을 병합 기준으로 골랐습니다"
                "(근거: 다른 후보 원본 기준 병합은 충돌). 결과를 확인하세요.")
    return proposed, action, note


def build_plan(inWorkspace: Path, inPluginRoot: Path, inKnowledgeDomains: dict[str, str] | None = None,
               inBaselineVariant: str | None = None) -> UpdatePlan:
    if not inWorkspace.is_dir() or inWorkspace.is_symlink():
        raise UpdateError(f"작업공간 디렉터리를 확인할 수 없습니다: {inWorkspace}")
    role = "project" if (inWorkspace / ".jal-harness/project.json").is_file() else "central"
    source_root = inPluginRoot / "assets" / role_dir(role)
    target_version = read_version(source_root / VERSION_FILE)
    version_path = check_path(inWorkspace, VERSION_FILE)
    current_bytes = read_file(version_path)
    current_version = read_version(version_path)
    if current_version == target_version:
        roots = [(BASELINE_LABEL, source_root)]
    else:
        roots = original_roots(inPluginRoot, role, current_version)
    if inBaselineVariant is not None and inBaselineVariant not in {label for label, _ in roots}:
        raise UpdateError(f"--baseline-variant {inBaselineVariant}: 기존 버전 {current_version}의 원본 라벨이 아닙니다"
                          f"(가능: {', '.join(label for label, _ in roots)}).")
    if inKnowledgeDomains and role != "central":
        raise UpdateError("--knowledge-domain은 중앙 저장소에서만 사용할 수 있습니다.")

    changes = []
    conflicts = []
    variant_notes: list[str] = []
    managed = PROJECT_MANAGED_FILES if role == "project" else MANAGED_FILES
    inferred = inferred_original(inWorkspace, managed, roots)
    for relative in managed:
        if role == "project" and relative == ".gitignore":
            continue
        local_path = check_path(inWorkspace, relative)
        bases = [(label, root / relative) for label, root in roots if (root / relative).is_file()]
        target_path = source_root / relative
        try:
            target_bytes = read_file(target_path)
            local_bytes = read_optional_file(local_path)
            if relative in OPTIONAL_TEMPLATES and local_bytes is None:
                continue
            if bases:
                if local_bytes is None:
                    raise UpdateError(f"기존 관리 파일이 없습니다: {local_path}")
                proposed, action, note = merge_with_originals(
                    relative, local_path, target_path, local_bytes, target_bytes,
                    bases, current_version, inBaselineVariant, inferred,
                )
                if note is not None:
                    variant_notes.append(note)
            elif local_bytes is None:
                proposed, action = target_bytes, "create"
            elif local_bytes == target_bytes:
                proposed, action = local_bytes, "already-current"
            else:
                raise UpdateError(f"새 관리 파일과 기존 파일이 충돌합니다: {local_path}")
            changes.append(Change(relative, local_bytes, proposed, action))
        except UpdateError as error:
            conflicts.append(f"{relative}: {error}")
    # 관리 줄바꿈 속성 블록: 사용자 줄은 보존하고 빠진 규칙 줄만 덧붙인다(같은 버전에서도 보완).
    attribute_rules: list[str] = []
    try:
        attributes_current = ATTR.read_existing(inWorkspace)
        attributes_proposed, attribute_rules = ATTR.ensure_block(attributes_current, read_file(source_root / ATTRIBUTES_FILE))
        if attributes_proposed is not None:
            changes.append(Change(ATTRIBUTES_FILE, attributes_current, attributes_proposed, "attributes"))
    except (UpdateError, ATTR.AttributesError) as error:
        conflicts.append(f"{ATTRIBUTES_FILE}: {error}")
    if role == "project":
        try:
            before, after = IGNORE.change(inWorkspace)
            if after is not None:
                changes.append(Change(".gitignore", before, after, "ignore"))
        except (ValueError, OSError) as error:
            conflicts.append(f".gitignore: {error}")
    moves: tuple[Move, ...] = ()
    notes: tuple[str, ...] = ()
    if role == "central":
        for relative in CENTRAL_CREATE_ONLY:
            local_path = check_path(inWorkspace, relative)
            try:
                current = read_optional_file(local_path)
                if relative == ".jal-harness/central.json":
                    common = subprocess.run(
                        ["git", "-C", str(inWorkspace), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                        capture_output=True, text=True, check=False,
                    )
                    identity_path = common.stdout.strip() if common.returncode == 0 else str(inWorkspace)
                    central_id = str(uuid.uuid5(uuid.NAMESPACE_URL, identity_path))
                    target = (json.dumps({"schema_version": 1, "id": central_id}, indent=2) + "\n").encode("utf-8")
                else:
                    target = read_file(source_root / relative)
                if current is None:
                    changes.append(Change(relative, None, target, "create"))
                else:
                    changes.append(Change(relative, current, central_data(relative, current), "keep-local"))
            except UpdateError as error:
                conflicts.append(f"{relative}: {error}")
        if not conflicts:
            templates = {relative: (source_root / relative).read_bytes() for relative in MANAGED_FILES if (source_root / relative).is_file()}
            migration = Migration(inWorkspace, {change.path: change for change in changes}, inKnowledgeDomains or {}, templates)
            try:
                migration.plan()
                if not migration.conflicts:
                    migration.generated()
                    migration.prose_notes()
            except (UpdateError, RESOLVER.ResolveError, OSError) as error:
                migration.conflicts.append(str(error))
            conflicts.extend(migration.conflicts)
            order = [change.path for change in changes]
            changes = [migration.pending[path] for path in order] + [migration.pending[path] for path in sorted(migration.pending) if path not in order]
            moves = tuple(migration.moves)
            registry = inWorkspace / ".jal-harness/projects.json"
            projects = []
            if registry.is_file():
                try:
                    projects = sorted(json.loads(registry.read_text(encoding="utf-8")).get("projects", {}))
                except (ValueError, UnicodeError, AttributeError):
                    projects = []
            notes = tuple(migration.notes)
            if projects and (moves or any(change.action in ("delete", "rewrite", "frontmatter") for change in changes)):
                notes += (f"등록 프로젝트의 오프라인 사본은 자동으로 바뀌지 않습니다. 중앙 커밋 후 각 프로젝트에서 refresh하세요: {', '.join(projects)}",)
    if conflicts:
        raise UpdateError("전체 업데이트를 중단했습니다.\n" + "\n".join(conflicts))
    changes.append(Change(
        VERSION_FILE, current_bytes, read_file(source_root / VERSION_FILE), "version"
    ))
    complete = blob_line_endings(inWorkspace, tuple(changes), moves, attribute_rules)
    notes = tuple(variant_notes) + notes
    if attribute_rules:
        notes += recheckout_notes(inWorkspace, complete, moves, attribute_rules)
    return UpdatePlan(
        current_version, target_version, complete,
        plan_digest(current_version, target_version, complete, moves), moves, notes,
        tuple(attribute_rules),
    )


def origin_path(inMoves, inPath: str) -> str:
    """이동 대상 경로를 이동 전 경로로 되돌린다."""
    for move in inMoves:
        if under(inPath, move.destination):
            return move.source + inPath[len(move.destination):]
    return inPath


def blob_line_endings(inWorkspace: Path, inChanges: tuple[Change, ...], inMoves, inRules) -> tuple[Change, ...]:
    """쓰기 줄바꿈 기준을 저장소 blob으로 맞춘다.

    적용 후 `-text`에 덮이는 경로에 쓸 바이트는 작업 트리 줄바꿈(autocrlf checkout의 CRLF)을 따르지 않는다.
    기준 인덱스 blob(이동 파일은 이동 전 경로)에 CRLF가 없으면 예정 바이트를 LF로 바꾸고, CRLF blob·새 파일·
    `-text`가 아닌 경로·비Git 작업공간은 그대로 둔다. 3-way 판정(action)은 바꾸지 않으며 미리보기 해시는 이 최종
    바이트로 계산한다.
    """
    targets = {change.path: origin_path(inMoves, change.path) for change in inChanges
               if change.proposed is not None and change.current != change.proposed and b"\r\n" in change.proposed}
    if not targets:
        return inChanges
    try:
        lf = ATTR.lf_write_paths(inWorkspace, targets, inRules)
    except (ATTR.AttributesError, OSError) as error:
        raise UpdateError(f"쓰기 줄바꿈 기준(인덱스 blob)을 확인할 수 없습니다: {error}") from error
    return tuple(Change(change.path, change.current, ATTR.to_lf(change.proposed), change.action) if change.path in lf else change
                 for change in inChanges)


def written_paths(inChanges) -> set[str]:
    return {change.path for change in inChanges if change.current != change.proposed}


def recheckout_notes(inWorkspace: Path, inChanges, inMoves, inRules) -> tuple[str, ...]:
    """미리보기: 적용 후 재checkout으로 되돌릴 파일 수와 실제 변경이 있어 남길 경로를 안내한다."""
    try:
        restore, keep = ATTR.recheckout_candidates(inWorkspace, inRules, written_paths(inChanges))
    except (ATTR.AttributesError, OSError) as error:
        return (f"줄바꿈 재checkout 대상을 확인할 수 없습니다. 적용 후 git status로 확인하세요: {error}",)
    sources = [move.source for move in inMoves]
    restore = [path for path in restore if not any(under(path, source) for source in sources)]
    keep = [path for path in keep if not any(under(path, source) for source in sources)]
    notes = []
    if restore:
        notes.append(f"적용 후 새 -text 규칙이 덮는 추적 파일 중 줄바꿈만 다른 {len(restore)}개를 인덱스 내용으로 되돌립니다(재checkout).")
    if keep:
        notes.append(ATTR.keep_notice(keep))
    return tuple(notes)


def recheckout_after_apply(inWorkspace: Path, inPlan: UpdatePlan) -> None:
    """적용 후 새 규칙이 덮는 추적 파일 중 줄바꿈만 다른 파일만 인덱스 내용으로 되돌린다. 이번 적용이 쓴 파일은 제외한다."""
    try:
        restore, keep = ATTR.recheckout(inWorkspace, inPlan.attribute_rules, written_paths(inPlan.changes))
    except (ATTR.AttributesError, OSError) as error:
        print(f"[WARN] 줄바꿈 재checkout을 마치지 못했습니다. git status로 확인하세요: {inWorkspace}: {error}")
        return
    if restore:
        print(f"[OK] 줄바꿈만 다른 추적 파일 {len(restore)}개를 인덱스 내용으로 되돌렸습니다: {inWorkspace}")
    if keep:
        print(f"[확인] {ATTR.keep_notice(keep)}")


def cli_update(inWorkspace: Path, inPlan: UpdatePlan, inFilesOnly: bool) -> CliUpdate:
    state = MANAGED.GitState.read(inWorkspace)
    mode = "files-only" if state and inFilesOnly else "commit" if state else "non-git"
    paths = written_paths(inPlan.changes)
    for move in inPlan.moves:
        for source in tree_files(inWorkspace, move.source):
            paths.update((source, move.destination + source[len(move.source):]))
    recheckout = ()
    dirty = set()
    if state:
        dirty = MANAGED.dirty_paths(inWorkspace, MANAGED.managed_paths(inWorkspace) | paths)
        if inPlan.attribute_rules:
            restore, _ = ATTR.recheckout_candidates(inWorkspace, inPlan.attribute_rules, paths)
            staged = MANAGED.staged_paths(inWorkspace)
            recheckout = tuple(
                Change(path, read_file(check_path(inWorkspace, path)), data, "recheckout")
                for path, data in sorted(restore.items()) if path not in staged
            )
    binding = {
        "mode": mode, "workspace": str(inWorkspace.resolve()), "plan": inPlan.digest,
        "ref": state.ref if state else None, "head": state.head if state else None,
        "dirty": sorted(dirty) if mode == "commit" and paths else [],
        "recheckout": [(c.path, sha(c.current), sha(c.proposed)) for c in recheckout],
    }
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode("utf-8")).hexdigest()
    return CliUpdate(inWorkspace, replace(inPlan, digest=digest), state, mode, frozenset(paths),
                     recheckout, tuple(sorted(dirty)))


def show_cli_update(inUpdate: CliUpdate) -> None:
    print(f"대상: {inUpdate.workspace}")
    if inUpdate.commits:
        print(f"완료 모드: 로컬 관리 전용 커밋 ({inUpdate.git.ref or '분리된 HEAD'} "
              f"{inUpdate.git.head or '커밋 없음'}).")
    else:
        reason = "Git 저장소 없음" if inUpdate.git is None else "--files-only"
        print(f"완료 모드: 파일만 적용 ({reason}). 파일 변경은 작업 트리에 남습니다.")
    print("원격 반영 안 함. 원격 반영에는 관리 변경 범위와 대상 ref의 별도 승인이 필요합니다.")
    show_pending_changes(inUpdate)
    if inUpdate.git:
        diagnosis = MANAGED.tracking_diagnosis(inUpdate.workspace, inUpdate.git)
        if diagnosis:
            print(f"[확인] {MANAGED.diagnosis_text(diagnosis)} (로컬에 저장된 비교 ref 기준)")
    show_plan(inUpdate.plan)


def show_pending_changes(inUpdate: CliUpdate) -> None:
    if inUpdate.dirty:
        print(f"[확인] 기존 미커밋 관리 변경: {', '.join(inUpdate.dirty)}. "
              "제품 편집과 분리해 검토하고 관리 변경을 별도로 정리한 뒤 다시 미리보세요.")


def check_commit_scope(inUpdate: CliUpdate) -> None:
    if not inUpdate.commits or not inUpdate.paths:
        return
    state = inUpdate.git
    if not state.ref or not state.ref.startswith("refs/heads/") or not state.head:
        raise UpdateError(f"전용 커밋에는 기존 HEAD가 있는 로컬 브랜치가 필요합니다: {inUpdate.workspace}. "
                          "파일만 적용하려면 --files-only로 다시 미리보세요.")
    if inUpdate.dirty:
        raise UpdateError(f"기존 미커밋 관리 변경이 있습니다: {inUpdate.workspace}: {', '.join(inUpdate.dirty)}. "
                          "편집을 별도로 정리한 뒤 다시 미리보세요.")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        if (state.directory / marker).exists():
            raise UpdateError(f"진행 중인 Git 작업을 마친 뒤 다시 미리보세요: {inUpdate.workspace}: {marker}")


def show_plan(inPlan: UpdatePlan) -> None:
    print(f"JalHarness {inPlan.current_version} → {inPlan.target_version}")
    for move in inPlan.moves:
        print(f"[이동] {move.source} → {move.destination}: 파일 {move.count}개 (move)")
    for change in inPlan.changes:
        if change.proposed is None:
            print(f"[삭제] {change.path} (delete)")
            continue
        state = "추가" if change.current is None else "변경" if change.current != change.proposed else "유지"
        print(f"[{state}] {change.path} ({change.action})")
        if change.current == change.proposed:
            continue
        current = change.current or b""
        if b"\r\n" in current and b"\r\n" not in change.proposed:
            # 작업 트리 CRLF를 저장소 blob 기준 LF로 쓴다. 모든 줄의 줄바꿈 차이 대신 내용 차이만 보인다.
            print(f"[줄바꿈] {change.path}: 작업 트리 CRLF를 저장소 blob 기준 LF로 씁니다(아래 diff는 줄바꿈 정규화 후 내용 차이).")
            current = ATTR.to_lf(current)
        try:
            before = current.decode("utf-8").splitlines(keepends=True)
            after = change.proposed.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError as error:
            raise UpdateError(f"관리 문서는 UTF-8이어야 합니다: {change.path}") from error
        for line in difflib.unified_diff(before, after, fromfile="현재/" + change.path,
                                         tofile="예정/" + change.path):
            sys.stdout.write(line if line.endswith("\n") else line + "\n")
    for note in inPlan.notes:
        print(f"[확인] {note}")
    print(f"PLAN_SHA256={inPlan.digest}")


def apply_plan(inWorkspace: Path, inPlan: UpdatePlan) -> None:
    apply_plans(((inWorkspace, inPlan),))


def source_of(inPlan: UpdatePlan, inPath: str) -> str:
    """이동 대상 경로의 변경을 이동 전 경로로 되돌려 미리보기 내용과 대조한다."""
    return origin_path(inPlan.moves, inPath)


def git_move(inWorkspace: Path, inSource: str, inDestination: str) -> None:
    (inWorkspace / inDestination).parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(["git", "-C", str(inWorkspace), "mv", "--", inSource, inDestination], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise UpdateError(f"git mv에 실패했습니다: {inSource} → {inDestination}: {result.stderr.strip()}")


class FileApply:
    """적용한 파일만 되돌리며 중간에 생긴 사용자 변경은 보존한다."""

    def __init__(self, update: CliUpdate, temporary: Path, stage_moves: bool):
        self.update = update
        self.temporary = temporary
        self.root = update.workspace
        self.stage_moves = stage_moves
        self.written = []
        self.moved = []
        self.move_contents = {}
        self.created = []

    def make_parent(self, path: Path) -> None:
        missing = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir()
            self.created.append(directory)

    def check(self, relative: str, expected: bytes | None) -> Path:
        path = check_path(self.root, relative)
        if read_optional_file(path) != expected:
            raise UpdateError(f"미리보기 이후 파일이 바뀌었습니다: {path}")
        return path

    def validate(self) -> None:
        plan = self.update.plan
        for move in plan.moves:
            files = {path: read_file(self.root / path) for path in tree_files(self.root, move.source)}
            if check_path(self.root, move.destination).exists() or tree_digest(self.root, move.source)[0] != move.digest:
                raise UpdateError(f"미리보기 이후 이동 대상이 바뀌었습니다: {self.root / move.source}")
            self.move_contents.update((move.destination + path[len(move.source):], data) for path, data in files.items())
        for change in (*plan.changes, *self.update.recheckout):
            self.check(source_of(plan, change.path), change.current)

    def move(self, source: Path, destination: Path) -> None:
        if self.stage_moves:
            git_move(self.root, source.relative_to(self.root).as_posix(), destination.relative_to(self.root).as_posix())
        else:
            source.rename(destination)

    def write(self) -> None:
        plan = self.update.plan
        for move in plan.moves:
            source = check_path(self.root, move.source)
            destination = check_path(self.root, move.destination)
            self.make_parent(destination)
            if destination.exists() or tree_digest(self.root, move.source)[0] != move.digest:
                raise UpdateError(f"미리보기 이후 이동 대상이 바뀌었습니다: {source}")
            self.moved.append(move)
            self.move(source, destination)
        for change in (*plan.changes, *self.update.recheckout):
            if change.current == change.proposed:
                continue
            destination = self.check(change.path, change.current)
            backup = None
            mode = 0o644
            if change.current is not None:
                mode = stat.S_IMODE(destination.stat().st_mode)
                backup = self.temporary / f"backup-{len(self.written)}"
                shutil.copy2(destination, backup)
            if change.proposed is None:
                self.written.append((change, backup, None))
                self.check(change.path, change.current).unlink()
            else:
                candidate = self.temporary / "candidate"
                candidate.write_bytes(change.proposed)
                candidate.chmod(mode)
                mode_after = stat.S_IMODE(candidate.stat().st_mode)
                self.make_parent(destination)
                self.written.append((change, backup, mode_after))
                os.replace(candidate, self.check(change.path, change.current))

    def verify(self) -> None:
        changed = {change.path for change, _, _ in self.written}
        for path, data in self.move_contents.items():
            if path not in changed:
                self.check(path, data)
        for change, _, mode in self.written:
            destination = self.check(change.path, change.proposed)
            if mode is not None and stat.S_IMODE(destination.stat().st_mode) != mode:
                raise UpdateError(f"적용 중 파일 권한이 바뀌었습니다: {destination}")

    def rollback(self) -> list[str]:
        errors = []
        for change, backup, mode in reversed(self.written):
            try:
                path = check_path(self.root, change.path)
                if read_optional_file(path) == change.current:
                    continue
                destination = self.check(change.path, change.proposed)
                if mode is not None and stat.S_IMODE(destination.stat().st_mode) != mode:
                    raise UpdateError(f"동시에 변경된 파일 권한을 보존했습니다: {destination}")
                if backup is None:
                    destination.unlink()
                else:
                    os.replace(backup, destination)
            except (OSError, UpdateError) as error:
                errors.append(str(error))
        for move in reversed(self.moved):
            try:
                source = check_path(self.root, move.source)
                destination = check_path(self.root, move.destination)
                if source.exists() and not destination.exists():
                    continue
                if source.exists() or tree_digest(self.root, move.destination, move.source)[0] != move.digest:
                    raise UpdateError(f"동시에 변경된 이동 경로를 보존했습니다: {destination}")
                self.move(destination, source)
            except (OSError, UpdateError) as error:
                errors.append(str(error))
        for directory in reversed(self.created):
            try:
                if directory.is_dir() and not any(directory.iterdir()):
                    directory.rmdir()
            except OSError as error:
                errors.append(str(error))
        return errors


def apply_updates(inUpdates: tuple[CliUpdate, ...], *, inLegacy: bool = False) -> dict[Path, MANAGED.LocalUpdate]:
    files = []
    git_updates = {}
    preserve = set()

    def cleanup(path: Path) -> None:
        if path not in preserve:
            shutil.rmtree(path, ignore_errors=True)

    with ExitStack() as stack:
        try:
            for update in sorted(inUpdates, key=lambda item: str(item.workspace.resolve())):
                if not update.paths and not update.recheckout and not update.plan.moves:
                    continue
                root = update.workspace
                stack.enter_context(MANAGED.exclusive_lock(root / ".jal-harness-update.lock"))
                lock = None
                if update.git:
                    lock = stack.enter_context(MANAGED.exclusive_lock(update.git.index.with_name(update.git.index.name + ".lock")))
                temporary = Path(tempfile.mkdtemp(prefix=".jal-harness-update-", dir=root))
                stack.callback(cleanup, temporary)
                entry = FileApply(update, temporary, stage_moves=inLegacy)
                files.append(entry)
                if not inLegacy and MANAGED.GitState.read(root) != update.git:
                    raise UpdateError(f"미리보기 이후 대상 브랜치 또는 HEAD가 바뀌었습니다: {root}")
                if update.recheckout:
                    staged = MANAGED.staged_paths(root) & {change.path for change in update.recheckout}
                    if staged:
                        raise UpdateError(f"미리보기 이후 줄바꿈 처리 대상이 staging되었습니다: {', '.join(sorted(staged))}")
                if update.commits and update.paths:
                    dirty = MANAGED.dirty_paths(root, MANAGED.managed_paths(root) | update.paths)
                    check_commit_scope(replace(update, dirty=tuple(sorted(dirty))))
                if (update.commits and update.paths) or update.recheckout:
                    git_updates[root] = MANAGED.LocalUpdate(root, update.git, lock, temporary)
                entry.validate()
            for entry in files:
                entry.write()
            for entry in files:
                update = entry.update
                git_update = git_updates.get(entry.root)
                if git_update:
                    plan = update.plan
                    paths = update.paths if update.commits else frozenset()
                    git_update.prepare(paths, plan.current_version, plan.target_version, plan.digest,
                                       [change.path for change in update.recheckout])
            for entry in files:
                entry.verify()
                if not inLegacy and not entry.update.commits and MANAGED.GitState.read(entry.root) != entry.update.git:
                    raise UpdateError(f"적용 중 대상 브랜치 또는 HEAD가 바뀌었습니다: {entry.root}")
            for git_update in git_updates.values():
                git_update.advance()
            for git_update in git_updates.values():
                git_update.install_index()
        except (OSError, UpdateError, KeyboardInterrupt) as error:
            failures = []
            for entry in reversed(files):
                try:
                    git_update = git_updates.get(entry.root)
                    if git_update:
                        git_update.rollback()
                    problems = entry.rollback()
                except (OSError, UpdateError) as rollback_error:
                    problems = [str(rollback_error)]
                if problems:
                    preserve.add(entry.temporary)
                    failures.extend([f"복구 사본: {entry.temporary}", *problems])
            if failures:
                raise UpdateError("적용 실패 후 동시 변경 또는 복구 오류가 있어 관련 파일을 보존했습니다.\n"
                                  + "\n".join([str(error), *failures])) from error
            raise UpdateError(f"파일 적용에 실패해 기존 내용을 복원했습니다: {error}") from error
    return git_updates


def apply_cli_updates(inUpdates: tuple[CliUpdate, ...]) -> None:
    commits = apply_updates(inUpdates)
    for update in inUpdates:
        commit = commits.get(update.workspace)
        if not commit or not commit.commit:
            show_pending_changes(update)
        if commit and commit.commit:
            print(f"[OK] 로컬 관리 전용 커밋 {commit.commit} ({update.git.ref}): {update.workspace}. 원격 반영 안 함.")
        elif not update.paths and not update.recheckout:
            print(f"변경할 파일이 없습니다: {update.workspace}")
        elif update.commits:
            print(f"[OK] 파일 적용 완료. 커밋할 Git 내용 변경이 없습니다: {update.workspace}")
        else:
            print(f"[OK] 파일만 적용했습니다. 변경은 작업 트리에 남습니다: {update.workspace}")
        if update.recheckout:
            print(f"[OK] 줄바꿈만 다른 추적 파일 {len(update.recheckout)}개를 인덱스 내용으로 되돌렸습니다.")


def apply_plans(inPlans: tuple[tuple[Path, UpdatePlan], ...]) -> None:
    modified = sum(len(written_paths(plan.changes)) for _, plan in inPlans)
    moves = sum(len(plan.moves) for _, plan in inPlans)
    if not modified and not moves:
        print("변경할 파일이 없습니다.")
        return
    updates = tuple(CliUpdate(workspace, plan, None, "files-only", frozenset(written_paths(plan.changes)), (), ())
                    for workspace, plan in inPlans)
    apply_updates(updates, inLegacy=True)
    print(f"[OK] {modified}개 파일, 이동 {moves}건을 JalHarness {inPlans[0][1].target_version} 기준으로 갱신했습니다.")
    for workspace, plan in inPlans:
        if plan.attribute_rules:
            recheckout_after_apply(workspace, plan)
    if moves:
        print("[안내] 이동은 git mv로 staged 상태입니다. 다시 쓴 내용과 함께 검토한 뒤 커밋하세요.")


def build_registered_plans(inCentral: Path, inPluginRoot: Path, inKnowledgeDomains: dict[str, str] | None = None,
                           inBaselineVariant: str | None = None) -> tuple[tuple[Path, UpdatePlan], ...]:
    """중앙과 등록 프로젝트 계획. --baseline-variant는 그 라벨이 있는 작업공간에만 적용하고 어디에도 없으면 오류다."""
    if not (inCentral / ".jal-harness/central.json").is_file():
        raise UpdateError("--registered는 중앙 저장소에서만 사용할 수 있습니다.")
    used = []

    def plan_for(inWorkspace: Path, inDomains: dict[str, str] | None = None) -> UpdatePlan:
        label = inBaselineVariant
        if label is not None and label not in original_labels(inWorkspace, inPluginRoot):
            label = None
        if label is not None:
            used.append(inWorkspace)
        return build_plan(inWorkspace, inPluginRoot, inDomains, label)

    plans = [(inCentral, plan_for(inCentral, inKnowledgeDomains))]
    plans.extend((project, plan_for(project)) for project in registered_projects(inCentral))
    if inBaselineVariant is not None and not used:
        raise UpdateError(f"--baseline-variant {inBaselineVariant}: 중앙과 등록 프로젝트 어느 기존 버전에도 없는 원본 라벨입니다.")
    return tuple(plans)


def registered_projects(inCentral: Path) -> list[Path]:
    """중앙 등록부의 프로젝트 경로(식별자 일치 확인)."""
    registry_path = inCentral / ".jal-harness/projects.json"
    if not registry_path.is_file():
        return []
    try:
        registry = json.loads(read_file(registry_path).decode("utf-8"))
    except (ValueError, UnicodeError) as error:
        raise UpdateError("중앙 프로젝트 등록부를 읽을 수 없습니다.") from error
    if not isinstance(registry.get("projects"), dict):
        raise UpdateError("중앙 프로젝트 등록부 형식이 올바르지 않습니다.")
    try:
        central_id = json.loads(read_file(inCentral / ".jal-harness/central.json").decode("utf-8"))["id"]
    except (UpdateError, ValueError, UnicodeError, KeyError) as error:
        raise UpdateError("중앙 식별자를 읽을 수 없습니다.") from error
    seen = {inCentral.resolve()}
    projects = []
    for project_id, entry in sorted(registry["projects"].items()):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise UpdateError(f"프로젝트 경로가 올바르지 않습니다: {project_id}")
        project = (inCentral / entry["path"]).resolve()
        if project in seen:
            raise UpdateError(f"등록 프로젝트 경로가 중복됩니다: {project_id}")
        seen.add(project)
        marker = project / ".jal-harness/project.json"
        try:
            data = json.loads(read_file(marker).decode("utf-8"))
        except (UpdateError, ValueError, UnicodeError) as error:
            raise UpdateError(f"등록 프로젝트를 진단할 수 없습니다: {project_id}: {error}") from error
        if data.get("id") != project_id or data.get("central_id") != central_id or data.get("domains") != entry.get("domains"):
            raise UpdateError(f"등록 프로젝트 식별자가 다릅니다: {project_id}")
        projects.append(project)
    return projects


def group_digest(inPlans: tuple[tuple[Path, UpdatePlan], ...]) -> str:
    payload = [(str(workspace), plan.digest) for workspace, plan in inPlans]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def knowledge_domains(inValues: list[str] | None) -> dict[str, str]:
    """`--knowledge-domain DIR=DOMAIN` 값을 {번들 디렉터리: 도메인}으로 바꾼다."""
    result = {}
    for value in inValues or []:
        directory, separator, domain = value.partition("=")
        directory = PurePosixPath(directory.replace("\\", "/").strip().strip("/")).as_posix() if directory.strip().strip("/\\") else ""
        if not separator or not directory or directory == "." or ".." in directory.split("/") or not DOMAIN_NAME.fullmatch(domain.strip()):
            raise UpdateError(f"--knowledge-domain 형식은 <디렉터리>=<도메인>입니다: {value}")
        if directory in result and result[directory] != domain.strip():
            raise UpdateError(f"--knowledge-domain이 같은 디렉터리에 서로 다른 도메인을 지정합니다: {directory}")
        result[directory] = domain.strip()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="JalHarness 중앙 또는 프로젝트의 관리 자산 업데이트를 미리 보거나 적용합니다.")
    parser.add_argument("workspace", nargs="?", default=".", help="중앙 또는 프로젝트 저장소")
    parser.add_argument("--registered", action="store_true", help="중앙에 등록된 프로젝트도 함께 미리 보기")
    parser.add_argument("--knowledge-domain", action="append", metavar="DIR=DOMAIN", help="중앙 루트 OKF 번들을 이주할 도메인(반복 가능)")
    parser.add_argument("--baseline-variant", metavar="LABEL",
                        help="기존 버전 원본을 하나로 정할 수 없을 때 병합 기준 원본 라벨(변형 디렉터리 이름, 보관 baseline은 baseline)")
    parser.add_argument("--files-only", action="store_true",
                        help="파일만 적용하고 Git 브랜치와 staging 내용을 보존 (Git 기본값은 로컬 관리 전용 커밋)")
    parser.add_argument("--apply", action="store_true", help="검토한 계획을 적용")
    parser.add_argument("--expect-plan", help="미리보기의 PLAN_SHA256 값")
    args = parser.parse_args()
    if args.apply and not args.expect_plan:
        parser.error("--apply에는 --expect-plan이 필요합니다.")
    if args.expect_plan and not args.apply:
        parser.error("--expect-plan은 --apply와 함께 사용합니다.")
    workspace = Path(args.workspace).absolute()
    plugin_root = Path(__file__).resolve().parent.parent
    try:
        domains = knowledge_domains(args.knowledge_domain)
        variant = args.baseline_variant
        plans = (build_registered_plans(workspace, plugin_root, domains, variant) if args.registered
                 else ((workspace, build_plan(workspace, plugin_root, domains, variant)),))
        updates = tuple(cli_update(target, plan, args.files_only) for target, plan in plans)
        bound_plans = tuple((update.workspace, update.plan) for update in updates)
        if not args.apply:
            for update in updates:
                show_cli_update(update)
            if args.registered:
                print(f"GROUP_PLAN_SHA256={group_digest(bound_plans)}")
            for update in updates:
                check_commit_scope(update)
            return 0
        expected = group_digest(bound_plans) if args.registered else updates[0].plan.digest
        if args.expect_plan != expected:
            raise UpdateError("미리보기 이후 계획이 바뀌었습니다. 다시 미리보기를 실행하세요.")
        apply_cli_updates(updates)
        return 0
    except (UpdateError, ATTR.AttributesError, OSError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
