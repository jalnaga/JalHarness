#!/usr/bin/env python3
"""JalHarness 관리 줄바꿈 속성(.gitattributes) 블록 도우미.

- 블록 보장: 대상 저장소 루트 `.gitattributes`가 없으면 템플릿으로 만들고, 있으면 사용자 줄은 그대로 두고
  빠진 필수 규칙 줄만(필요하면 주석 줄과 함께) 파일 끝에 기존 줄바꿈 형식으로 덧붙인다.
- 재checkout: 새로 덧붙인 규칙이 덮는 추적 파일 중 작업 트리의 CRLF를 LF로 바꾸면 인덱스 blob과 같은 파일만
  인덱스 내용으로 되돌린다. 실제 내용 변경이 있는 파일은 건드리지 않고 확인 대상으로 돌려준다.
- 쓰기 줄바꿈: `-text` 경로를 다시 쓸 때 줄바꿈 기준은 작업 트리가 아니라 인덱스 blob이다(lf_write_paths).

update-project.py·project-workflow.py는 경로로 불러 쓰고, init-project.sh는 명령으로 실행한다.
표준 라이브러리만 사용한다.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


ATTRIBUTES = ".gitattributes"
COMMENT_PREFIX = "# JalHarness"


class AttributesError(Exception):
    pass


def template_rules(inTemplate: bytes) -> tuple[str | None, list[str]]:
    """템플릿의 (주석 줄, 필수 규칙 줄 목록)."""
    lines = inTemplate.decode("utf-8").replace("\r\n", "\n").split("\n")
    comment = next((line for line in lines if line.startswith(COMMENT_PREFIX)), None)
    rules = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return comment, rules


def read_existing(inRoot: Path) -> bytes | None:
    """대상 루트의 `.gitattributes` 바이트. 없으면 None, 심볼릭 링크·파일이 아니면 오류."""
    path = Path(inRoot) / ATTRIBUTES
    if path.is_symlink():
        raise AttributesError(f".gitattributes가 심볼릭 링크라 줄바꿈 규칙을 보장할 수 없습니다: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise AttributesError(f".gitattributes가 일반 파일이 아니라 줄바꿈 규칙을 보장할 수 없습니다: {path}")
    return path.read_bytes()


def present_lines(inCurrent: bytes) -> set[str]:
    try:
        text = inCurrent.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AttributesError(".gitattributes가 UTF-8이 아니어서 줄바꿈 규칙을 덧붙일 수 없습니다.") from error
    return {line.strip() for line in text.lstrip("﻿").replace("\r\n", "\n").split("\n")}


def missing_rules(inCurrent: bytes | None, inTemplate: bytes) -> list[str]:
    _, rules = template_rules(inTemplate)
    if inCurrent is None:
        return rules
    present = present_lines(inCurrent)
    return [rule for rule in rules if rule not in present]


def ensure_block(inCurrent: bytes | None, inTemplate: bytes) -> tuple[bytes | None, list[str]]:
    """(예정 내용, 새로 더할 규칙). 이미 모든 규칙이 있으면 (None, [])."""
    comment, rules = template_rules(inTemplate)
    if inCurrent is None:
        return inTemplate, rules
    present = present_lines(inCurrent)
    missing = [rule for rule in rules if rule not in present]
    if not missing:
        return None, []
    text = inCurrent.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    block = ([comment] if comment and comment.strip() not in present else []) + missing
    prefix = text
    if prefix.strip("﻿") and not prefix.endswith("\n"):
        prefix += newline
    if prefix.strip("﻿\r\n") and len(block) > len(missing) and not prefix.endswith(newline + newline):
        # 새 주석 블록은 빈 줄로 사용자 줄과 구분한다.
        prefix += newline
    return (prefix + newline.join(block) + newline).encode("utf-8"), missing


def covered(inRelative: str, inRules: list[str] | tuple[str, ...]) -> bool:
    """템플릿 규칙 형식(`/경로/**`, `/파일`)이 저장소 상대 경로를 덮는지 확인한다."""
    for rule in inRules:
        pattern = rule.split()[0].lstrip("/")
        if pattern.endswith("/**"):
            if inRelative.startswith(pattern[:-2]):
                return True
        elif inRelative == pattern:
            return True
    return False


def git(inRoot: Path, *inArgs: str, inInput: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(inRoot), *inArgs], input=inInput, capture_output=True, check=False)


def is_git_root(inRoot: Path) -> bool:
    result = git(inRoot, "rev-parse", "--show-toplevel")
    if result.returncode != 0 or not result.stdout.strip():
        return False
    return Path(result.stdout.decode("utf-8", errors="replace").strip()).resolve() == Path(inRoot).resolve()


def index_blobs(inRoot: Path, inPaths: list[tuple[str, str]]) -> dict[str, bytes]:
    if not inPaths:
        return {}
    result = git(inRoot, "cat-file", "--batch", inInput="".join(sha + "\n" for _, sha in inPaths).encode("ascii"))
    if result.returncode != 0:
        raise AttributesError("인덱스 내용을 읽을 수 없습니다: " + result.stderr.decode("utf-8", errors="replace").strip())
    output, position, blobs = result.stdout, 0, {}
    for path, _ in inPaths:
        end = output.index(b"\n", position)
        header = output[position:end].split()
        if len(header) < 3 or header[1] != b"blob":
            raise AttributesError(f"인덱스 blob을 읽을 수 없습니다: {path}")
        size = int(header[2])
        blobs[path] = output[end + 1:end + 1 + size]
        position = end + 1 + size + 1
    return blobs


def text_unset_paths(inRoot: Path, inPaths) -> set[str]:
    """현재 속성 파일 기준 `git check-attr text`가 unset(`-text`)인 경로 집합(일괄 조회)."""
    paths = sorted(set(inPaths))
    if not paths:
        return set()
    result = git(Path(inRoot), "check-attr", "-z", "--stdin", "text",
                 inInput=b"".join(path.encode("utf-8", errors="surrogateescape") + b"\0" for path in paths))
    if result.returncode != 0:
        raise AttributesError("경로 속성을 확인할 수 없습니다: " + result.stderr.decode("utf-8", errors="replace").strip())
    fields = result.stdout.split(b"\0")
    unset = set()
    for index in range(0, len(fields) - 2, 3):
        if fields[index + 2] == b"unset":
            unset.add(fields[index].decode("utf-8", errors="surrogateescape"))
    return unset


def staged_blobs(inRoot: Path, inPaths) -> dict[str, bytes]:
    """인덱스 stage 0 blob 바이트를 `git cat-file --batch`(`:경로`) 한 번으로 읽는다. 없는 경로는 빠진다."""
    paths = sorted(set(inPaths))
    if not paths:
        return {}
    result = git(Path(inRoot), "cat-file", "--batch",
                 inInput=b"".join(b":" + path.encode("utf-8", errors="surrogateescape") + b"\n" for path in paths))
    if result.returncode != 0:
        raise AttributesError("인덱스 내용을 읽을 수 없습니다: " + result.stderr.decode("utf-8", errors="replace").strip())
    output, position, blobs = result.stdout, 0, {}
    for path in paths:
        end = output.index(b"\n", position)
        header = output[position:end].split()
        position = end + 1
        if len(header) != 3 or header[-1] in (b"missing", b"ambiguous"):
            continue
        size = int(header[2])
        if header[1] == b"blob":
            blobs[path] = output[position:position + size]
        position += size + 1
    return blobs


def lf_write_paths(inRoot: Path, inPaths, inAddedRules=()) -> set[str]:
    """저장소 blob 기준 쓰기 줄바꿈 판정: 최종 바이트의 CRLF를 LF로 바꿔 써야 하는 경로 집합.

    inPaths는 {쓸 경로: 기준 인덱스 경로}다(`git mv` 이동 파일은 이동 전 경로가 기준). 적용 후 `-text`에 덮이고
    (현재 속성의 text=unset 또는 이번 적용이 더할 inAddedRules), 기준 경로의 인덱스 blob이 있고 그 blob에 CRLF가
    없는 경로만 고른다. CRLF blob(의도적 CRLF)·인덱스에 없는 새 파일·`-text`가 아닌 경로·Git 저장소 루트가 아닌
    작업공간은 고르지 않아 기존 바이트 형식을 유지한다.
    """
    items = {path: base for path, base in dict(inPaths).items()
             if not any(character in value for value in (path, base) for character in "\n\r\0")}
    if not items or not is_git_root(Path(inRoot)):
        return set()
    unset = text_unset_paths(inRoot, items)
    candidates = {path: base for path, base in items.items() if path in unset or covered(path, list(inAddedRules))}
    blobs = staged_blobs(inRoot, candidates.values())
    return {path for path, base in candidates.items() if base in blobs and b"\r\n" not in blobs[base]}


def to_lf(inData: bytes) -> bytes:
    return inData.replace(b"\r\n", b"\n")


def recheckout_candidates(inRoot: Path, inRules, inExclude=()) -> tuple[dict[str, bytes], list[str]]:
    """({되돌릴 경로: 인덱스 blob}, [실제 내용 변경이 있어 남길 경로]).

    Git 저장소 루트가 아니거나 규칙이 없으면 빈 결과다. inExclude는 이번 적용이 쓴 경로라 건드리지 않는다.
    """
    restore, keep, _ = scan(inRoot, inRules, inExclude)
    return restore, keep


def scan(inRoot: Path, inRules, inExclude=()) -> tuple[dict[str, bytes], list[str], list[str]]:
    """recheckout_candidates에 더해, 제외 경로 중 작업 트리가 인덱스 blob과 같은 경로 목록도 돌려준다."""
    root = Path(inRoot)
    if not inRules or not is_git_root(root):
        return {}, [], []
    listing = git(root, "ls-files", "-s", "-z")
    if listing.returncode != 0:
        raise AttributesError("Git 추적 파일 목록을 읽을 수 없습니다.")
    excluded = set(inExclude)
    entries = []
    for item in listing.stdout.split(b"\0"):
        if not item:
            continue
        meta, raw_path = item.split(b"\t", 1)
        mode, sha, stage = meta.decode("ascii").split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if stage != "0" or mode not in ("100644", "100755") or not covered(path, inRules):
            continue
        local = root / path
        if local.is_symlink() or not local.is_file():
            continue
        entries.append((path, sha))
    blobs = index_blobs(root, entries)
    restore, keep, same = {}, [], []
    for path, _ in entries:
        data = (root / path).read_bytes()
        blob = blobs[path]
        if path in excluded:
            if data == blob:
                same.append(path)
            continue
        if data == blob:
            continue
        if data.replace(b"\r\n", b"\n") == blob:
            restore[path] = blob
        else:
            keep.append(path)
    return restore, sorted(keep), sorted(same)


def refresh_entries(inRoot: Path, inPaths) -> None:
    """작업 트리가 인덱스 blob과 같은 경로의 인덱스 stat을 갱신한다.

    CRLF로 checkout된 크기가 인덱스에 남아 있으면 Git은 내용 비교 없이 변경으로 보므로 경로별로 다시 기록한다.
    내용이 blob과 같으므로 staged 내용은 바뀌지 않는다.
    """
    paths = sorted(set(inPaths))
    if not paths:
        return
    result = git(Path(inRoot), "update-index", "-z", "--stdin", inInput=b"".join(path.encode("utf-8", errors="surrogateescape") + b"\0" for path in paths))
    if result.returncode != 0:
        raise AttributesError("인덱스 상태를 갱신할 수 없습니다: " + result.stderr.decode("utf-8", errors="replace").strip())


def recheckout(inRoot: Path, inRules, inWritten=()) -> tuple[list[str], list[str]]:
    """적용 후 재checkout을 수행한다. (되돌린 경로, 실제 변경이 있어 남긴 경로)."""
    restore, keep, same = scan(inRoot, inRules, inWritten)
    restore_files(inRoot, restore)
    refresh_entries(inRoot, [*restore, *same])
    return sorted(restore), keep


def restore_files(inRoot: Path, inBlobs: dict[str, bytes]) -> None:
    """인덱스 blob 바이트로 작업 트리 파일을 원자적으로 되돌린다."""
    root = Path(inRoot)
    for relative, data in sorted(inBlobs.items()):
        destination = root / relative
        mode = stat.S_IMODE(destination.stat().st_mode)
        with tempfile.NamedTemporaryFile(prefix=".jal-harness-", dir=destination.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        try:
            temporary.chmod(mode)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)


def keep_notice(inKeep: list[str]) -> str:
    shown = ", ".join(inKeep[:20]) + (f" 외 {len(inKeep) - 20}개" if len(inKeep) > 20 else "")
    return f"줄바꿈 외 내용 변경이 있어 재checkout하지 않은 경로입니다. 새 -text 규칙에서 변경으로 보이니 확인하세요: {shown}"


def write_atomic(inPath: Path, inData: bytes) -> None:
    mode = stat.S_IMODE(inPath.stat().st_mode) if inPath.exists() else 0o644
    with tempfile.NamedTemporaryFile(prefix=".jal-harness-", dir=inPath.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(inData)
    try:
        temporary.chmod(mode)
        os.replace(temporary, inPath)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="JalHarness 관리 줄바꿈 속성 블록을 확인하거나 보장합니다.")
    parser.add_argument("command", choices=("check", "ensure"))
    parser.add_argument("root")
    parser.add_argument("template")
    args = parser.parse_args()
    root = Path(args.root)
    try:
        template = Path(args.template).read_bytes()
        proposed, rules = ensure_block(read_existing(root), template)
        if args.command == "check" or proposed is None:
            return 0
        write_atomic(root / ATTRIBUTES, proposed)
        print(f"[안내] .gitattributes에 JalHarness 줄바꿈 규칙 {len(rules)}개를 보장했습니다.")
        return 0
    except (AttributesError, OSError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
