#!/usr/bin/env python3

import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from urllib.parse import urlsplit


PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PROJECT_ASSETS = PLUGIN_ROOT / "assets/project"
RESOLVER_PATH = PROJECT_ASSETS / ".jal-harness/resolve.py"
SPEC = importlib.util.spec_from_file_location("jal_harness_resolver", RESOLVER_PATH)
RESOLVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RESOLVER)
ATTR_SPEC = importlib.util.spec_from_file_location("jal_harness_attributes", Path(__file__).resolve().parent / "attributes_block.py")
ATTR = importlib.util.module_from_spec(ATTR_SPEC)
ATTR_SPEC.loader.exec_module(ATTR)
IGNORE_SPEC = importlib.util.spec_from_file_location("jal_harness_ignore", Path(__file__).resolve().parent / "project_ignore.py")
IGNORE = importlib.util.module_from_spec(IGNORE_SPEC)
IGNORE_SPEC.loader.exec_module(IGNORE)
WORKSPACE_ATTRIBUTES = PLUGIN_ROOT / "assets/workspace" / ATTR.ATTRIBUTES
# Windows에서 260자를 넘는 중앙 작업 트리 경로를 fetch·merge할 수 있게 하는 명령 인자
LONGPATHS = ("-c", f"{RESOLVER.LONGPATHS_CONFIG}=true")
PROJECT_ATTRIBUTES = PROJECT_ASSETS / ATTR.ATTRIBUTES
VERSION =(PLUGIN_ROOT / "assets/workspace/.jal-harness-version").read_text(encoding="utf-8").strip()
PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]*$")


class WorkflowError(Exception):
    pass


def encoded(inValue):
    return (json.dumps(inValue, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def digest(inValue):
    return hashlib.sha256(encoded(inValue)).hexdigest()


def read_json(inPath):
    try:
        return RESOLVER.read_json(inPath)
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error


def atomic_write(inPath, inData):
    cursor = inPath.parent
    while cursor != cursor.parent:
        if cursor.is_symlink():
            raise WorkflowError(f"쓰기 경로에 심볼릭 링크가 있습니다: {cursor}")
        cursor = cursor.parent
    if inPath.is_symlink():
        raise WorkflowError(f"쓰기 파일이 심볼릭 링크입니다: {inPath}")
    mode = stat.S_IMODE(inPath.stat().st_mode) if inPath.exists() else 0o644
    inPath.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix=".jal-harness-", dir=inPath.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(inData)
    temporary.chmod(mode)
    try:
        os.replace(temporary, inPath)
    finally:
        temporary.unlink(missing_ok=True)


def same_git_root(inRoot):
    # Git 경로 구분자 표기 차이를 흡수하되 다른 저장소 루트는 거부한다.
    root = RESOLVER.git_output(inRoot, "rev-parse", "--show-toplevel")
    return bool(root) and Path(root).resolve() == Path(inRoot).resolve()


def central_state(inCentral):
    central = Path(inCentral).resolve()
    marker = read_json(central / ".jal-harness/central.json")
    registry_path = central / ".jal-harness/projects.json"
    registry = read_json(registry_path)
    if marker.get("schema_version") != 1 or not isinstance(marker.get("id"), str):
        raise WorkflowError("중앙 식별자 형식이 올바르지 않습니다.")
    if registry.get("schema_version") != 1 or not isinstance(registry.get("projects"), dict):
        raise WorkflowError("중앙 프로젝트 등록부 형식이 올바르지 않습니다.")
    for project_id, entry in registry["projects"].items():
        if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id) or not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not entry["path"] or not isinstance(entry.get("domains"), list):
            raise WorkflowError(f"중앙 프로젝트 등록 정보가 올바르지 않습니다: {project_id}")
    if not (central / "AGENTS.md").is_file():
        raise WorkflowError("중앙 AGENTS.md가 없습니다.")
    try:
        if not same_git_root(central):
            raise WorkflowError("중앙의 독립 Git 루트를 확인할 수 없습니다.")
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error
    return central, marker, registry_path, registry


def project_state(inProject):
    project = Path(inProject).resolve()
    manifest = read_json(project / ".jal-harness/project.json")
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("id"), str) or not PROJECT_ID.fullmatch(manifest["id"]) or not (isinstance(manifest.get("central_id"), str) or (manifest.get("knowledge_mode") == "local" and manifest.get("central_id") is None)) or not isinstance(manifest.get("domains"), list) or not all(isinstance(domain, str) and PROJECT_ID.fullmatch(domain) for domain in manifest["domains"]):
        raise WorkflowError("프로젝트 식별자 형식이 올바르지 않습니다.")
    return project, manifest


def blob_line_endings(inRoot, inFiles, inAddedRules=()):
    """쓰기 줄바꿈 기준을 저장소 blob으로 맞춘다. inFiles는 {저장소 상대 경로: 쓸 바이트}.

    적용 후 `-text`에 덮이고 인덱스 blob에 CRLF가 없는 경로는 CRLF를 LF로 바꾼다. CRLF blob·인덱스에 없는 새 파일·
    `-text`가 아닌 경로·Git 저장소 루트가 아닌 대상은 그대로 둔다.
    """
    targets = {relative: relative for relative, data in inFiles.items() if b"\r\n" in data}
    if not targets:
        return dict(inFiles)
    try:
        lf = ATTR.lf_write_paths(inRoot, targets, inAddedRules)
    except (ATTR.AttributesError, OSError) as error:
        raise WorkflowError(f"쓰기 줄바꿈 기준(인덱스 blob)을 확인할 수 없습니다: {error}") from error
    return {relative: ATTR.to_lf(data) if relative in lf else data for relative, data in inFiles.items()}


def snapshot_data(inCentral, inCentralId, inDomains, inProject=None):
    """중앙 지침 사본 (파일, 목록). inProject가 있으면 그 프로젝트에 실제로 쓸 바이트와 해시로 만든다."""
    try:
        paths = RESOLVER.reference_files(inCentral, inDomains)
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error
    files = {relative: (inCentral / relative).read_bytes() for relative in paths}
    if inProject is not None:
        # 중앙 작업 트리가 CRLF여도 프로젝트 사본의 LF blob은 LF로 쓴다(새 사본 파일은 중앙 바이트 그대로).
        prefix = ".jal-harness/snapshot/central/"
        written = blob_line_endings(inProject, {prefix + relative: data for relative, data in files.items()})
        files = {relative: written[prefix + relative] for relative in files}
    manifest = {
        "schema_version": 1,
        "central_id": inCentralId,
        "central_commit": RESOLVER.central_revision(inCentral, paths),
        "central_version": RESOLVER.central_version(inCentral),
        "files": {relative: hashlib.sha256(data).hexdigest() for relative, data in files.items()},
    }
    return files, manifest


def snapshot_current(inProject):
    saved = read_json(inProject / ".jal-harness/snapshot.json")
    entries = saved.get("files")
    if not isinstance(entries, dict):
        raise WorkflowError("프로젝트 지침 사본 목록이 올바르지 않습니다.")
    root = inProject / ".jal-harness/snapshot/central"
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file() or path.is_symlink()}
    if actual != set(entries):
        raise WorkflowError("프로젝트 지침 사본에 예상 밖의 파일 변경이 있습니다.")
    for relative, expected in entries.items():
        try:
            data = RESOLVER.safe_file(root, relative).read_bytes()
        except RESOLVER.ResolveError as error:
            raise WorkflowError(str(error)) from error
        if hashlib.sha256(data).hexdigest() != expected:
            raise WorkflowError(f"프로젝트 지침 사본이 현지에서 변경됐습니다: {relative}")
    return saved


def write_snapshot(inProject, inFiles, inManifest):
    root = inProject / ".jal-harness/snapshot/central"
    root.mkdir(parents=True, exist_ok=True)
    for relative, data in inFiles.items():
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    (inProject / ".jal-harness/snapshot.json").write_bytes(encoded(inManifest))


def attributes_change(inRoot, inTemplate):
    """관리 줄바꿈 속성 블록 보장 계획. (현재 바이트, 예정 바이트, 새 규칙, 미리보기 정보)이며 변경이 없으면 예정은 None."""
    try:
        current = ATTR.read_existing(inRoot)
        proposed, rules = ATTR.ensure_block(current, inTemplate.read_bytes())
    except ATTR.AttributesError as error:
        raise WorkflowError(str(error)) from error
    if proposed is None:
        return current, None, [], None
    detail = {
        "path": ATTR.ATTRIBUTES, "action": "create" if current is None else "append",
        "before": hashlib.sha256(current).hexdigest() if current is not None else None,
        "after": hashlib.sha256(proposed).hexdigest(), "added_rules": rules,
    }
    return current, proposed, rules, detail


def attributes_notice(inRoot, inRules, inWritten=()):
    """적용 전 미리보기용: 새 규칙이 덮는 경로 중 실제 내용 변경이 있어 재checkout하지 않을 경로를 안내한다."""
    try:
        _, keep = ATTR.recheckout_candidates(inRoot, inRules, inWritten)
    except (ATTR.AttributesError, OSError):
        return
    if keep:
        print(f"[확인] {ATTR.keep_notice(keep)}")


def recheckout(inRoot, inRules, inWritten=()):
    """적용 후 새 규칙이 덮는 추적 파일 중 줄바꿈만 다른 파일을 인덱스 내용으로 되돌린다."""
    try:
        restore, keep = ATTR.recheckout(inRoot, inRules, inWritten)
    except (ATTR.AttributesError, OSError) as error:
        print(f"[WARN] 줄바꿈 재checkout을 마치지 못했습니다. git status로 확인하세요: {error}")
        return
    if restore:
        print(f"[OK] 줄바꿈만 다른 추적 파일 {len(restore)}개를 인덱스 내용으로 되돌렸습니다.")
    if keep:
        print(f"[확인] {ATTR.keep_notice(keep)}")


def attributes_warning(inRoot, inTemplate):
    """doctor: 관리 줄바꿈 규칙 줄이 빠졌으면 실패 없이 경고한다."""
    try:
        missing = ATTR.missing_rules(ATTR.read_existing(inRoot), inTemplate.read_bytes())
    except ATTR.AttributesError as error:
        print(f"[WARN] {error} (update-project.py로 보완)")
        return
    if missing:
        print(f"[WARN] .gitattributes에 JalHarness 줄바꿈 규칙이 없습니다: {', '.join(missing)} (update-project.py로 보완)")


def preview(inOperation, inDetails, *, inIdentity=None):
    plan = {"operation": inOperation, "details": inDetails}
    identity = plan if inIdentity is None else {"operation": inOperation, "details": inIdentity}
    token = digest(identity)
    print(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True))
    print(f"PLAN_SHA256={token}")
    return token


def require_apply(inArgs, inDigest):
    if not inArgs.apply:
        return False
    if inArgs.expect_plan != inDigest:
        raise WorkflowError("미리보기 이후 계획이 바뀌었습니다. 다시 미리보기를 실행하세요.")
    return True


def infer_central(inTarget, inGiven):
    if inGiven:
        return Path(inGiven).resolve()
    target = Path(inTarget).resolve()
    if target.parent.name != "repos":
        raise WorkflowError("중앙 경로를 명시하세요. 자동 발견은 중앙 repos/ 안에서만 허용합니다.")
    return target.parent.parent


def is_remote_spec(inValue):
    """--central 값이 경로가 아닌 원격 URL 형식인지 판별한다."""
    return isinstance(inValue, str) and ("://" in inValue or bool(RESOLVER.SCP_REMOTE.match(inValue)))


def checked_remote(inUrl):
    try:
        return RESOLVER.checked_remote(inUrl)
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error


def origin_remote(inCentral):
    """중앙 origin이 허용 형식 URL이면 정규화해 돌려준다. 없거나 형식이 다르면 None."""
    result = subprocess.run(["git", "-C", str(inCentral), "remote", "get-url", "origin"], capture_output=True, text=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return RESOLVER.checked_remote(result.stdout.strip())
    except RESOLVER.ResolveError:
        return None


class CentralConnection:
    """검토용 중앙 자료와 실제 연결 목적지를 구분하고 승인 후 캐시를 설치한다."""

    def __init__(self, inSource, inDestination, inRemote, inCreateCache):
        self.source, self.marker, _, self.registry = central_state(inSource)
        self.destination = inDestination
        self.remote = inRemote
        self.create_cache = inCreateCache
        self.details = {
            "central_marker_sha256": hashlib.sha256((self.source / ".jal-harness/central.json").read_bytes()).hexdigest(),
            "registry_before": hashlib.sha256((self.source / ".jal-harness/projects.json").read_bytes()).hexdigest(),
            "create_cache": inCreateCache,
        }
        if inCreateCache:
            # 임시 clone 경로와 Git 내부 시각 정보는 승인 해시에 넣지 않는다.
            self.details["cache_commit"] = RESOLVER.git_output(self.source, "rev-parse", "HEAD")
            self.details["cache_files"] = {
                path.relative_to(self.source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.source.rglob("*"))
                if ".git" not in path.relative_to(self.source).parts and path.is_file()
            }

    def apply_cache(self):
        if not self.create_cache:
            return
        cache = self.destination
        if cache.exists() or cache.is_symlink():
            raise WorkflowError(f"승인 이후 중앙 캐시 위치가 바뀌었습니다: {cache}")
        cache.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{cache.name}.approved-", dir=cache.parent))
        try:
            # 다른 드라이브의 임시 사본도 검토한 바이트 그대로 설치한다. 다시 fetch하지 않는다.
            shutil.copytree(self.source, staging / "repo", symlinks=True)
            os.replace(staging / "repo", cache)
        finally:
            RESOLVER.remove_tree(staging)


@contextmanager
def central_location(inGiven, inOverride, inTarget=None, inRequireRemote=False):
    """원격 검토는 임시 사본에서 수행하고 종료 시 정리한다. 목적지는 승인 전 바꾸지 않는다."""
    override = checked_remote(inOverride) if inOverride is not None else None
    url = checked_remote(inGiven) if is_remote_spec(inGiven) else None
    if inRequireRemote and not (url or override):
        raise WorkflowError("새 프로젝트에는 중앙 원격 URL이 필요합니다. --central <원격-URL> 또는 --central <로컬-중앙> --central-remote <원격-URL>을 지정하세요.")
    with ExitStack() as cleanup:
        copies = {}

        def remote_copy(inUrl):
            if inUrl not in copies:
                temporary = Path(tempfile.mkdtemp(prefix="jal-harness-review-"))
                cleanup.callback(RESOLVER.remove_tree, temporary)
                copies[inUrl] = RESOLVER.clone_remote(inUrl, temporary / "central")
            return copies[inUrl]

        if url:
            destination = RESOLVER.remote_cache_path(url).absolute()
            if destination.exists() or destination.is_symlink():
                if not RESOLVER.is_central(destination):
                    raise WorkflowError(f"원격 중앙 캐시 위치에 중앙이 아닌 항목이 있어 사용하지 않습니다: {destination}")
                source, create_cache = destination.resolve(), False
            else:
                source, create_cache = remote_copy(url), True
            remote = override or url
        else:
            destination = infer_central(inTarget, inGiven) if inTarget is not None else Path(inGiven).resolve()
            source, create_cache = destination, False
            remote = override or origin_remote(source)
        connection = CentralConnection(source, destination, remote, create_cache)
        for remote_url in dict.fromkeys(value for value in (url, remote) if value):
            _, remote_marker, _, _ = central_state(remote_copy(remote_url))
            if remote_marker["id"] != connection.marker["id"]:
                raise WorkflowError("지정 중앙 사본과 원격 중앙의 식별자가 다릅니다.")
        yield connection


def registration_path(inProject, inCentral):
    try:
        return os.path.relpath(inProject, inCentral)
    except ValueError as error:
        raise WorkflowError("로컬 등록 상대 경로를 만들 수 없습니다. --central <원격-URL> 또는 --central <로컬-중앙> --central-remote <원격-URL>로 원격 연결하세요.") from error


def discovery_module():
    spec = importlib.util.spec_from_file_location("jal_discovery", PLUGIN_ROOT / "scripts/project_discovery.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def task_workflow_module():
    spec = importlib.util.spec_from_file_location("jal_harness_task_workflow", PLUGIN_ROOT / "scripts/task_workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def connection_command(inArgs):
    if inArgs.command == "init" and inArgs.knowledge_mode == "local":
        if inArgs.central or inArgs.central_remote:
            raise WorkflowError("local 모드와 중앙 연결 옵션을 함께 사용할 수 없습니다.")
        return init_project(inArgs, None)
    target = inArgs.target if inArgs.command == "init" else None
    with ExitStack() as stack:
        if inArgs.apply:
            # 같은 중앙의 등록부와 캐시 설치를 승인 해시 재계산 전에 직렬화한다.
            location = (RESOLVER.remote_cache_path(inArgs.central) if is_remote_spec(inArgs.central)
                        else infer_central(target, inArgs.central))
            stack.enter_context(discovery_module().connection_lock(location))
        connection = stack.enter_context(central_location(inArgs.central, inArgs.central_remote, target, inArgs.command == "init"))
        if inArgs.command == "init":
            init_project(inArgs, connection)
        else:
            link_project(inArgs, connection)
        if inArgs.apply:
            project = Path(target or inArgs.project).resolve()
            discovery_module().remember(RESOLVER, connection, project, inArgs.note_policy)


def push_notice(inCentral):
    if origin_remote(inCentral) is not None:
        print(f"[안내] 중앙 projects.json이 바뀌었습니다. 원격 중앙에 반영하려면 별도 승인 후 {inCentral}에서 commit·push하세요.")


def default_project_id(inName, inExplicit):
    if inExplicit is not None:
        if PROJECT_ID.fullmatch(inExplicit):
            return inExplicit
        raise WorkflowError("--id는 소문자로 시작하고 소문자·숫자·하이픈만 사용해야 합니다.")
    if PROJECT_ID.fullmatch(inName):
        return inName
    result = re.sub(r"[^a-z0-9]+", "-", inName.casefold()).strip("-")
    if result:
        return result if result[0].isalpha() else "project-" + result
    raise WorkflowError(f"저장소 이름 {inName!r}에서 프로젝트 ID를 만들 수 없습니다. --id <소문자-ID>를 지정하세요.")


def init_project(inArgs, inConnection):
    requested = Path(inArgs.target).expanduser().absolute()
    target = requested.parent.resolve() / requested.name
    if target.exists() or target.is_symlink():
        raise WorkflowError(f"새 프로젝트 경로가 이미 있습니다: {target}")
    project_id = default_project_id(target.name, inArgs.id)
    domains = sorted(set(inArgs.domain or []))
    if any(not PROJECT_ID.fullmatch(domain) for domain in domains):
        raise WorkflowError("프로젝트 도메인 식별자가 올바르지 않습니다.")
    central = remote = registry_path = snapshot = None
    files = {}
    marker = {"id": None}
    if inConnection:
        central, remote = inConnection.destination, inConnection.remote
        marker, registry = inConnection.marker, inConnection.registry
        registry_path = central / ".jal-harness/projects.json"
        if target.parent.name == "repos" and (target.parent.parent / ".jal-harness/central.json").is_file() and target.parent.parent.resolve() != central:
            raise WorkflowError("프로젝트 경로의 중앙과 지정한 중앙이 다릅니다.")
        entry = registry["projects"].get(project_id)
        if entry and entry.get("remote") and inArgs.id is None:
            raise WorkflowError(f"중앙 프로젝트 ID {project_id!r} 충돌입니다. 새 프로젝트에 다른 --id를 지정하세요.")
        if entry and entry["domains"] != domains:
            raise WorkflowError("중앙 등록부와 요청한 프로젝트 도메인이 다릅니다.")
        files, snapshot = snapshot_data(inConnection.source, marker["id"], domains)
    asset_paths = sorted(path.relative_to(PROJECT_ASSETS).as_posix() for path in PROJECT_ASSETS.rglob("*") if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc")
    assets = {relative: (PROJECT_ASSETS / relative).read_bytes() for relative in asset_paths}
    project_manifest = {"schema_version": 1, "id": project_id, "central_id": marker["id"], "domains": domains, "central_remote": remote}
    if not inConnection:
        project_manifest["knowledge_mode"] = "local"
    writes = {
        **assets, ".jal-harness/project.json": encoded(project_manifest),
        **({".jal-harness/snapshot.json": encoded(snapshot)} if inConnection else {}),
        **{".jal-harness/snapshot/central/" + relative: data for relative, data in files.items()},
        ".ai_planning/active/.gitkeep": b"", ".ai_planning/archive/.gitkeep": b"",
    }
    details = {
        "central": str(central) if central else None, "central_id": marker["id"], "project": str(target),
        "project_id": project_id, "registry_path": str(registry_path) if registry_path else None,
        "register": False, "domains": domains, **(inConnection.details if inConnection else {}),
        "assets": asset_paths, "snapshot": snapshot, "central_remote": remote,
        "writes": {relative: hashlib.sha256(data).hexdigest() for relative, data in writes.items()},
        "connection": str(target / ".git/jal-harness-central") if inConnection else None,
    }
    details["requested_note_policy"] = getattr(inArgs, "note_policy", None)
    if remote:
        details["registration"] = discovery_module().registration_status(project_id, None, entry)
    plan = preview("init-project", details)
    if not require_apply(inArgs, plan):
        return
    if inConnection:
        inConnection.apply_cache()
    target.mkdir(parents=True, exist_ok=False)
    try:
        for relative, data in writes.items():
            atomic_write(target / relative, data)
        subprocess.run(["git", "-C", str(target), "init", "-q", "-b", "main"], check=True)
        common = RESOLVER.git_common_dir(target)
        if inConnection:
            atomic_write(common / "jal-harness-central", (str(central) + "\n").encode("utf-8"))
    except Exception:
        if target.exists():
            shutil.rmtree(target)
        raise
    if not inConnection:
        print(f"[OK] 프로젝트 {project_id}를 local 모드로 만들었습니다: {target}")
        return
    print(f"[OK] 프로젝트 {project_id}를 만들고 원격 중앙에 연결했습니다: {target} (중앙 등록부 유지)")


def link_project(inArgs, inConnection):
    if not (Path(inArgs.project).resolve() / ".jal-harness/project.json").exists():
        adopt_project(inArgs, inConnection)
        return
    project, manifest = project_state(inArgs.project)
    central, remote = inConnection.destination, inConnection.remote
    marker, registry = inConnection.marker, inConnection.registry
    registry_path = central / ".jal-harness/projects.json"
    expected_central = manifest.get("central_id") or manifest.get("previous_central_id")
    if expected_central and marker["id"] != expected_central:
        raise WorkflowError("프로젝트와 중앙 식별자가 다릅니다.")
    common = RESOLVER.git_common_dir(project)
    connection = common / "jal-harness-central"
    if connection.is_symlink() or (connection.exists() and not connection.is_file()):
        raise WorkflowError("기존 중앙 연결 파일과 충돌합니다.")
    previous = connection.read_text(encoding="utf-8").strip() if connection.exists() else None
    entry = registry["projects"].get(manifest["id"])
    if entry and entry.get("domains") != manifest["domains"]:
        raise WorkflowError("중앙 등록부와 프로젝트 도메인이 다릅니다.")
    registered = (central / entry["path"]).resolve() if entry else None
    register = remote is None and entry is None
    relocate = remote is None and entry is not None and registered != project and (inArgs.relocate or not registered.is_dir())
    updated = json.loads(json.dumps(registry))
    if register or relocate:
        for other_id, other in registry["projects"].items():
            if other_id != manifest["id"] and (central / other["path"]).resolve() == project:
                raise WorkflowError(f"같은 경로가 다른 프로젝트로 등록되어 있습니다: {other_id}")
        updated["projects"][manifest["id"]] = {
            "path": registration_path(project, central), "domains": manifest["domains"],
        }
    manifest_path = project / ".jal-harness/project.json"
    manifest_before = manifest_path.read_bytes()
    record_remote = remote is not None and manifest.get("central_remote") != remote
    if manifest.get("knowledge_mode") == "local":
        record_remote = True
    updated_manifest = dict(manifest, central_id=marker["id"], central_remote=remote)
    if "knowledge_mode" in manifest:
        updated_manifest["knowledge_mode"] = "central"
        updated_manifest.pop("previous_central_id", None)
    manifest_after = encoded(updated_manifest) if record_remote else manifest_before
    ignore_before, ignore_after = IGNORE.change(project)
    attributes_path = project / ATTR.ATTRIBUTES
    attributes_before, attributes_after, attribute_rules, attributes_detail = attributes_change(project, PROJECT_ATTRIBUTES)
    written = {".jal-harness/project.json"} if record_remote else set()
    first_snapshot = None
    snapshot_path = project / ".jal-harness/snapshot.json"
    if manifest.get("knowledge_mode") == "local" and not snapshot_path.exists():
        if (project / ".jal-harness/snapshot").exists():
            raise WorkflowError("기존 지침 사본 경로와 충돌합니다.")
        first_snapshot = snapshot_data(inConnection.source, marker["id"], manifest["domains"], project)
    details = {
        "snapshot": first_snapshot[1] if first_snapshot else None,
        "project": str(project), "project_id": manifest["id"], "central": str(central), "connection": str(connection),
        "previous_connection": previous, "registry_path": str(registry_path),
        "register": register, "relocate": relocate, "central_id": marker["id"],
        "registered_before": str(registered) if registered else None,
        "registered_after": str(project) if register or relocate else str(registered) if registered else None,
        **inConnection.details,
        "central_remote": remote, "record_central_remote": record_remote,
        "manifest_before": hashlib.sha256(manifest_before).hexdigest(),
        "manifest_path": manifest_path.as_posix(),
        "manifest_after": hashlib.sha256(manifest_after).hexdigest(),
        "attributes": attributes_detail,
        "ignore": {"before": hashlib.sha256(ignore_before).hexdigest() if ignore_before is not None else None, "after": hashlib.sha256(ignore_after).hexdigest() if ignore_after is not None else None},
    }
    if not inArgs.apply:
        attributes_notice(project, attribute_rules, written)
    details["requested_note_policy"] = getattr(inArgs, "note_policy", None)
    if remote:
        discovery = discovery_module()
        address = discovery.shareable_origin(project, RESOLVER)
        details["registration"] = discovery.registration_status(manifest["id"], address, entry)
    plan = preview("link-project", details)
    if not require_apply(inArgs, plan):
        return
    inConnection.apply_cache()
    try:
        if ignore_after is not None:
            atomic_write(project / ".gitignore", ignore_after)
        atomic_write(connection, (str(central) + "\n").encode("utf-8"))
        if first_snapshot:
            write_snapshot(project, *first_snapshot)
        if record_remote:
            atomic_write(manifest_path, manifest_after)
        if attributes_after is not None:
            atomic_write(attributes_path, attributes_after)
        if register or relocate:
            atomic_write(registry_path, encoded(updated))
    except Exception:
        if first_snapshot:
            snapshot_path.unlink(missing_ok=True)
            snapshot_dir = project / ".jal-harness/snapshot"
            if snapshot_dir.is_dir():
                shutil.rmtree(snapshot_dir)
        if ignore_after is not None:
            if ignore_before is None:
                (project / ".gitignore").unlink(missing_ok=True)
            else:
                atomic_write(project / ".gitignore", ignore_before)
        if previous is None:
            connection.unlink(missing_ok=True)
        else:
            atomic_write(connection, (previous + "\n").encode("utf-8"))
        atomic_write(manifest_path, manifest_before)
        if attributes_after is not None:
            if attributes_before is None:
                attributes_path.unlink(missing_ok=True)
            else:
                atomic_write(attributes_path, attributes_before)
        raise
    print(f"[OK] 프로젝트 {manifest['id']}를 중앙에 연결했습니다.")
    if attribute_rules:
        recheckout(project, attribute_rules, written)
    if register or relocate:
        push_notice(central)


def adopt_project(inArgs, inConnection):
    project = Path(inArgs.project).resolve()
    if not project.is_dir() or not same_git_root(project):
        raise WorkflowError("기존 프로젝트의 독립 Git 루트를 지정하세요.")
    project_id = default_project_id(project.name, inArgs.id)
    central, remote = inConnection.destination, inConnection.remote
    marker, registry = inConnection.marker, inConnection.registry
    registry_path = central / ".jal-harness/projects.json"
    domains = sorted(set(inArgs.domain or []))
    entry = registry["projects"].get(project_id)
    registration = None
    if remote:
        discovery = discovery_module()
        address = discovery.shareable_origin(project, RESOLVER)
        registration = discovery.registration_status(project_id, address, entry)
        if registration["state"] == "conflict":
            raise WorkflowError(registration["reason"] + " 다른 --id를 지정해 link를 다시 미리보기 하세요.")
    if entry and entry.get("domains") != domains:
        raise WorkflowError(f"중앙 프로젝트 ID {project_id!r}의 등록 도메인과 충돌합니다. 다른 --id를 지정하거나 등록 도메인을 확인하세요.")
    if remote is None and entry and (central / entry["path"]).resolve() != project:
        raise WorkflowError(f"중앙 프로젝트 ID {project_id!r}가 다른 위치에 등록되어 있습니다. 다른 --id를 지정하세요.")
    files, snapshot = snapshot_data(inConnection.source, marker["id"], domains, project)
    agent_path = project / "AGENTS.md"
    claude_path = project / "CLAUDE.md"
    if agent_path.is_symlink() or claude_path.is_symlink() or (agent_path.exists() and not agent_path.is_file()) or (claude_path.exists() and not claude_path.is_file()):
        raise WorkflowError("기존 에이전트 지침 경로와 충돌해 병합할 수 없습니다.")
    existing_agent = agent_path.read_bytes() if agent_path.is_file() else None
    if existing_agent:
        try:
            existing_agent.decode("utf-8")
        except UnicodeDecodeError as error:
            raise WorkflowError("기존 AGENTS.md가 UTF-8이 아니어서 병합할 수 없습니다.") from error
    if existing_agent and b"JalHarness Project Instructions" in existing_agent:
        raise WorkflowError("기존 AGENTS.md에 JalHarness 어댑터가 있어 수동 병합 확인이 필요합니다.")
    adapter = (PROJECT_ASSETS / "AGENTS.md").read_bytes()
    proposed_agent = (existing_agent.rstrip(b"\n") + b"\n\n" + adapter) if existing_agent else adapter
    existing_claude = claude_path.read_bytes() if claude_path.is_file() else None
    if existing_claude and b"@AGENTS.md" not in existing_claude:
        raise WorkflowError("기존 CLAUDE.md가 AGENTS.md를 읽지 않습니다. 필요한 병합: @AGENTS.md 추가")
    additions = {}
    for relative in (".jal-harness/resolve.py", ".jal-harness-version", ".ai_planning/templates/prd.md", ".ai_planning/templates/tasklist.md", ".ai_planning/knowledge/outbox/.gitkeep"):
        destination = project / relative
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or not destination.is_file() or destination.read_bytes() != (PROJECT_ASSETS / relative).read_bytes():
                raise WorkflowError(f"기존 파일과 충돌합니다: {destination}")
        else:
            additions[relative] = (PROJECT_ASSETS / relative).read_bytes()
    for relative in (".jal-harness/project.json", ".jal-harness/snapshot.json"):
        destination = project / relative
        if destination.exists() or destination.is_symlink():
            raise WorkflowError(f"기존 파일과 충돌합니다: {destination}")
    snapshot_root = project / ".jal-harness/snapshot"
    if snapshot_root.exists() or snapshot_root.is_symlink():
        raise WorkflowError(f"기존 지침 사본과 충돌합니다: {snapshot_root}")
    common = RESOLVER.git_common_dir(project)
    connection = common / "jal-harness-central"
    if connection.exists() or connection.is_symlink():
        raise WorkflowError(f"기존 중앙 연결과 충돌합니다: {connection}")
    manifest = {"schema_version": 1, "id": project_id, "central_id": marker["id"], "domains": domains}
    if remote is not None:
        manifest["central_remote"] = remote
    updated = json.loads(json.dumps(registry))
    register = remote is None and entry is None
    if register:
        updated["projects"][project_id] = {"path": registration_path(project, central), "domains": domains}
    ignore_before, ignore_after = IGNORE.change(project)
    attributes_path = project / ATTR.ATTRIBUTES
    attributes_before, attributes_after, attribute_rules, attributes_detail = attributes_change(project, PROJECT_ATTRIBUTES)
    # 기존 AGENTS.md가 CRLF로 checkout됐어도 LF blob이면 병합 결과를 LF로 쓴다.
    proposed_agent = blob_line_endings(project, {"AGENTS.md": proposed_agent}, attribute_rules)["AGENTS.md"]
    # 이번 적용이 쓰는 추적 가능 경로는 재checkout 대상에서 뺀다.
    written = {"AGENTS.md", *([] if existing_claude is not None else ["CLAUDE.md"])}
    details = {
        "project": str(project), "central": str(central), "project_id": project_id,
        "agent_before": existing_agent.decode("utf-8") if existing_agent else None,
        "agent_after": proposed_agent.decode("utf-8"),
        "claude_action": "create" if existing_claude is None else "keep-local",
        "new_files": sorted(additions), "snapshot": snapshot,
        "register": register, **inConnection.details,
        "central_id": marker["id"], "connection": str(connection), "registry_path": str(registry_path),
        "writes": {
            **{relative: hashlib.sha256(data).hexdigest() for relative, data in additions.items()},
            ".jal-harness/project.json": digest(manifest), ".jal-harness/snapshot.json": digest(snapshot),
            **{".jal-harness/snapshot/central/" + relative: value for relative, value in snapshot["files"].items()},
        },
        "claude_before": hashlib.sha256(existing_claude).hexdigest() if existing_claude is not None else None,
        "claude_after": hashlib.sha256(existing_claude if existing_claude is not None else (PROJECT_ASSETS / "CLAUDE.md").read_bytes()).hexdigest(),
        "central_remote": remote, "attributes": attributes_detail,
        "ignore": {"before": hashlib.sha256(ignore_before).hexdigest() if ignore_before is not None else None, "after": hashlib.sha256(ignore_after).hexdigest() if ignore_after is not None else None},
    }
    if not inArgs.apply:
        attributes_notice(project, attribute_rules, written)
    details["requested_note_policy"] = getattr(inArgs, "note_policy", None)
    if registration:
        details["registration"] = registration
    plan = preview("adopt-project", details)
    if not require_apply(inArgs, plan):
        return
    inConnection.apply_cache()
    changed = []
    try:
        if ignore_after is not None:
            atomic_write(project / ".gitignore", ignore_after)
            changed.append((project / ".gitignore", ignore_before))
        if attributes_after is not None:
            atomic_write(attributes_path, attributes_after)
            changed.append((attributes_path, attributes_before))
        atomic_write(agent_path, proposed_agent)
        changed.append((agent_path, existing_agent))
        if existing_claude is None:
            atomic_write(claude_path, (PROJECT_ASSETS / "CLAUDE.md").read_bytes())
            changed.append((claude_path, None))
        for relative, data in additions.items():
            destination = project / relative
            atomic_write(destination, data)
            changed.append((destination, None))
        atomic_write(project / ".jal-harness/project.json", encoded(manifest))
        changed.append((project / ".jal-harness/project.json", None))
        write_snapshot(project, files, snapshot)
        changed.append((project / ".jal-harness/snapshot.json", None))
        for relative in files:
            changed.append((project / ".jal-harness/snapshot/central" / relative, None))
        atomic_write(connection, (str(central) + "\n").encode("utf-8"))
        changed.append((connection, None))
        if register:
            atomic_write(registry_path, encoded(updated))
    except Exception:
        for destination, original in reversed(changed):
            if original is None:
                destination.unlink(missing_ok=True)
            else:
                atomic_write(destination, original)
        if snapshot_root.exists():
            shutil.rmtree(snapshot_root)
        raise
    print(f"[OK] 기존 프로젝트 {project_id}를 중앙에 연결했습니다.")
    if attribute_rules:
        recheckout(project, attribute_rules, written)
    if register:
        push_notice(central)


def refresh_project(inArgs):
    project, manifest = project_state(inArgs.project)
    if manifest.get("knowledge_mode") == "local":
        raise WorkflowError("프로젝트 전용 모드입니다.")
    saved = snapshot_current(project)
    resolved = RESOLVER.resolve(project)
    if resolved["source"] != "central":
        raise WorkflowError("중앙에 연결한 뒤 지침 사본을 갱신하세요.")
    central = Path(resolved["central_root"])
    files, snapshot = snapshot_data(central, manifest["central_id"], manifest["domains"], project)
    details = {"project": str(project), "central": str(central), "before": saved, "after": snapshot}
    plan = preview("refresh-project", details)
    if not require_apply(inArgs, plan):
        return
    snapshot_root = project / ".jal-harness/snapshot/central"
    parent = snapshot_root.parent
    with tempfile.TemporaryDirectory(prefix=".jal-harness-refresh-", dir=parent) as temporary:
        staged = Path(temporary) / "new"
        backup = Path(temporary) / "old"
        staged.mkdir()
        for relative, data in files.items():
            destination = staged / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        os.replace(snapshot_root, backup)
        try:
            os.replace(staged, snapshot_root)
            atomic_write(project / ".jal-harness/snapshot.json", encoded(snapshot))
        except Exception:
            if snapshot_root.exists():
                shutil.rmtree(snapshot_root)
            os.replace(backup, snapshot_root)
            raise
    print(f"[OK] 프로젝트 지침 사본을 중앙 {snapshot['central_commit']} 기준으로 갱신했습니다.")


def no_symlink_path(inPath):
    cursor = inPath
    while cursor != cursor.parent:
        if cursor.is_symlink() or getattr(cursor, "is_junction", lambda: False)():
            raise WorkflowError(f"지식 수집 경로에 심볼릭 링크가 있습니다: {cursor}")
        cursor = cursor.parent


def nonempty_text(inValue):
    return isinstance(inValue, str) and bool(inValue.strip())


def knowledge_evidence(inProject, inCandidate, inItem, inProjectId, inDomains):
    evidence = inItem.get("evidence")
    version = inItem.get("schema_version")
    if version not in (1, 2) or isinstance(version, bool) or inItem.get("project_id") != inProjectId or inItem.get("domain") not in ["common", *inDomains] or not nonempty_text(inItem.get("summary")) or not nonempty_text(inItem.get("applicability")) or inItem.get("sensitivity") != "reviewed" or not isinstance(evidence, dict):
        raise WorkflowError(f"근거·민감 정보 검토가 부족한 지식 후보입니다: {inCandidate}")
    try:
        if version == 1:
            if not isinstance(evidence.get("archive"), str) or not isinstance(evidence.get("commit"), str):
                raise WorkflowError(f"기존 지식 후보 근거 형식이 올바르지 않습니다: {inCandidate}")
            RESOLVER.safe_file(inProject, evidence["archive"])
            RESOLVER.git_output(inProject, "cat-file", "-e", f"{evidence['commit']}^{{commit}}")
            relative_candidate = inCandidate.relative_to(inProject).as_posix()
            RESOLVER.git_output(inProject, "ls-files", "--error-unmatch", "--", relative_candidate)
            if RESOLVER.git_output(inProject, "status", "--porcelain", "--", relative_candidate):
                raise RESOLVER.ResolveError("지식 후보에 미커밋 변경이 있습니다.")
            return []
        references = evidence.get("references")
        if inItem.get("claim_state") not in ("verified", "hypothesis") or not nonempty_text(evidence.get("verification")) or not isinstance(references, list) or not references:
            raise WorkflowError(f"지식 후보 검증 기록과 근거 목록이 부족합니다: {inCandidate}")
        hashes = []
        for reference in references:
            if not isinstance(reference, dict) or not nonempty_text(reference.get("value")):
                raise WorkflowError(f"지식 후보 근거 형식이 올바르지 않습니다: {inCandidate}")
            kind, value = reference.get("type"), reference["value"]
            if kind == "git_commit":
                if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value):
                    raise WorkflowError(f"근거 커밋은 전체 해시여야 합니다: {inCandidate}")
                RESOLVER.git_output(inProject, "cat-file", "-e", f"{value}^{{commit}}")
            elif kind == "file":
                if ".git" in Path(value).parts:
                    raise WorkflowError(f"Git 내부 파일은 지식 근거로 사용할 수 없습니다: {inCandidate}")
                path = RESOLVER.safe_file(inProject, value)
                hashes.append({"path": value, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            elif kind == "url":
                try:
                    parsed = urlsplit(value)
                    valid = parsed.scheme in ("http", "https") and bool(parsed.netloc) and bool(parsed.hostname) and parsed.username is None and parsed.password is None and not any(character.isspace() for character in value) and "\\" not in value
                    parsed.port
                except ValueError:
                    valid = False
                if not valid:
                    raise WorkflowError(f"지식 근거 URL이 올바르지 않습니다: {inCandidate}")
            else:
                raise WorkflowError(f"지원하지 않는 지식 근거 유형입니다: {inCandidate}")
        return hashes
    except RESOLVER.ResolveError as error:
        raise WorkflowError(f"지식 후보 근거를 확인할 수 없습니다: {inCandidate}: {error}") from error


def unchecked_project(inCentral, inProjectId, inEntry):
    """등록 경로의 접근 가능 여부를 확인하고 미검사 항목과 경고를 돌려준다."""
    project = (inCentral / inEntry["path"]).resolve()
    if project.is_dir():
        return None
    detail = {"project_id": inProjectId, "registered_path": inEntry["path"], "resolved_path": str(project)}
    print(f"[WARN] 프로젝트 {inProjectId} 미검사: 등록 경로={inEntry['path']}, 해석된 경로={project} (디렉터리를 찾을 수 없음)")
    return detail


def collect_knowledge(inArgs):
    central, marker, registry_path, registry = central_state(inArgs.central)
    additions = []
    unchecked = []
    identical = []
    inbox = central / ".ai_planning/knowledge/inbox"
    no_symlink_path(inbox)
    for project_id, entry in sorted(registry["projects"].items()):
        if not PROJECT_ID.fullmatch(project_id) or not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise WorkflowError(f"중앙 프로젝트 등록 정보가 올바르지 않습니다: {project_id}")
        registered = central / entry["path"]
        no_symlink_path(registered)
        project = registered.resolve()
        missing = unchecked_project(central, project_id, entry)
        if missing is not None:
            unchecked.append(missing)
            continue
        _, project_manifest = project_state(project)
        if project_manifest.get("knowledge_mode") == "local":
            continue
        if project_manifest["id"] != project_id or project_manifest["central_id"] != marker["id"]:
            raise WorkflowError(f"중앙과 프로젝트 식별자가 다릅니다: {project_id}")
        outbox = project / ".ai_planning/knowledge/outbox"
        no_symlink_path(outbox)
        if not outbox.is_dir():
            continue
        for candidate in sorted(outbox.glob("*.json")):
            no_symlink_path(candidate)
            destination = inbox / project_id / candidate.name
            no_symlink_path(destination)
            if not candidate.is_file():
                raise WorkflowError(f"지식 후보가 일반 파일이 아닙니다: {candidate}")
            data = candidate.read_bytes()
            if destination.exists():
                if destination.is_file() and destination.read_bytes() == data:
                    identical.append({"source": str(candidate), "destination": str(destination), "sha256": hashlib.sha256(data).hexdigest()})
                    continue
                raise WorkflowError(f"중앙 지식 후보와 충돌합니다: {destination}")
            item = read_json(candidate)
            hashes = knowledge_evidence(project, candidate, item, project_id, project_manifest["domains"])
            additions.append((candidate, destination, data, item, hashes))
    details = {
        "central": str(central), "central_id": marker["id"], "registry_before": digest(registry),
        "unchecked_projects": unchecked, "identical_candidates": identical,
        "candidates": [{"source": str(source), "destination": str(destination), "sha256": hashlib.sha256(data).hexdigest(), "content": item, "evidence_files": hashes} for source, destination, data, item, hashes in additions],
    }
    plan = preview("collect-knowledge", details)
    if not require_apply(inArgs, plan):
        return
    created = []
    try:
        for source, destination, data, item, hashes in additions:
            atomic_write(destination, data)
            created.append(destination)
    except Exception:
        for destination in created:
            destination.unlink(missing_ok=True)
        raise
    print(f"[OK] {len(additions)}개 지식 후보를 중앙 inbox에 수집했습니다.")
    if unchecked:
        print(f"[WARN] {len(unchecked)}개 등록 프로젝트는 미검사 상태입니다. 위 등록 경로를 확인하세요.")


def generated_changes(inCentral):
    """생성 색인(루트 index.md, host-adapters/index.md)의 (경로, 현재, 예정) 변경 목록."""
    try:
        concepts, domains = RESOLVER.okf_bundle_state(inCentral)
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error
    changes = []
    for relative, text in RESOLVER.okf_generated(concepts, domains).items():
        path = inCentral / relative
        no_symlink_path(path)
        current = path.read_bytes() if path.exists() else None
        proposed = text.encode("utf-8")
        if current is not None and current.replace(b"\r\n", b"\n") == proposed:
            continue
        changes.append((relative, current, proposed))
    return changes


def index_central(inArgs):
    central, marker, _, _ = central_state(inArgs.central)
    if (central / RESOLVER.INDEX_PATH).exists():
        raise WorkflowError("reference-map.json이 남아 있습니다. 먼저 update-project.py로 0.5.0 지식 이주를 적용하세요.")
    changes = generated_changes(central)
    if not changes:
        print("[OK] 생성 색인이 최신입니다. 변경 없음")
        return
    details = {
        "central": str(central), "central_id": marker["id"],
        "files": [{
            "path": relative,
            "before": hashlib.sha256(current).hexdigest() if current is not None else None,
            "after": hashlib.sha256(proposed).hexdigest(),
            "content": proposed.decode("utf-8"),
        } for relative, current, proposed in changes],
    }
    plan = preview("okf-index", details)
    if not require_apply(inArgs, plan):
        return
    for relative, _, proposed in changes:
        atomic_write(central / relative, proposed)
    print(f"[OK] 생성 색인 {len(changes)}개를 갱신했습니다.")


def central_checkout(inArgs):
    url = checked_remote(inArgs.url)
    cache = RESOLVER.remote_cache_path(url)
    if cache.exists() or cache.is_symlink():
        if not RESOLVER.is_central(cache):
            raise WorkflowError(f"원격 중앙 캐시 위치에 중앙이 아닌 항목이 있어 보존합니다: {cache}")
        print(f"[OK] 원격 중앙 캐시가 이미 있습니다. 변경 없음: {cache.resolve()}")
        return
    plan = preview("central-checkout", {"url": url, "cache": str(cache)})
    if not require_apply(inArgs, plan):
        return
    try:
        cloned = RESOLVER.clone_remote(url, cache)
    except RESOLVER.ResolveError as error:
        raise WorkflowError(str(error)) from error
    print(f"[OK] 원격 중앙을 홈 캐시에 받았습니다: {cloned}")


def sync_state(inCentral):
    """잠금 안에서 fetch한 뒤 sync 가능 여부를 확인한다. 반영할 것이 없으면 None.

    fetch·분류는 resolver의 관리 홈 캐시 자동 최신화와 같은 코드를 쓴다.
    """
    # 명시적 sync는 자동 최신화의 짧은 제한 시간과 분리한다(기본 900초, JAL_HARNESS_SYNC_FETCH_TIMEOUT).
    timeout = RESOLVER.env_seconds("JAL_HARNESS_SYNC_FETCH_TIMEOUT", RESOLVER.SYNC_FETCH_TIMEOUT_DEFAULT)
    code, detail = RESOLVER.fetch_origin(inCentral, timeout)
    if code:
        raise WorkflowError(f"중앙 origin을 fetch할 수 없습니다: {detail}")
    code, state = RESOLVER.upstream_state(inCentral)
    if code == "no_upstream":
        raise WorkflowError("중앙 브랜치에 tracking 브랜치가 없어 sync하지 않습니다.")
    if code == "dirty":
        raise WorkflowError("중앙 작업 트리에 커밋하지 않은 변경이 있어 sync하지 않습니다:\n" + state["dirty"])
    if code == "diverged":
        raise WorkflowError(f"중앙이 원격과 갈라졌습니다(ahead={state['ahead']}, behind={state['behind']}). 직접 병합 방식을 결정하세요.")
    details = {"central": str(inCentral), **state}
    # 0.5.3 이하 캐시나 사용자 중앙 checkout에 로컬 core.longpaths가 없으면 적용 시 추가할 설정을 계획에 드러낸다.
    longpaths = RESOLVER.git_output(inCentral, "config", "--local", "--type=bool", "--default", "false", "--get", RESOLVER.LONGPATHS_CONFIG)
    if longpaths != "true":
        details["local_config"] = {RESOLVER.LONGPATHS_CONFIG: "true"}
    return details if state["behind"] else None


def sync_lock(inCentral):
    """resolver 자동 최신화와 같은 잠금을 잡는다. 다른 프로세스가 잡고 있으면 기다리지 않고 오류다."""
    lock = RESOLVER.RefreshLock(RESOLVER.refresh_lock_path(inCentral))
    if not lock.acquire():
        raise WorkflowError(f"다른 프로세스({lock.holder_text()})가 중앙을 최신화하고 있어 sync하지 않습니다. 끝난 뒤 다시 실행하세요: {lock.path}")
    if lock.reclaimed:
        print(f"[안내] 오래되었거나 종료된 프로세스의 최신화 잠금을 회수했습니다: {lock.path}")
    return lock


def sync_central(inArgs):
    root = Path(inArgs.target).resolve()
    if RESOLVER.is_central(root):
        central = root
    elif (root / ".jal-harness/project.json").is_file():
        project_state(root)
        resolved = RESOLVER.resolve(root, allow_clone=False)
        if resolved["source"] != "central":
            raise WorkflowError("프로젝트에 연결된 중앙이 없어 sync할 수 없습니다.")
        central = Path(resolved["central_root"])
    else:
        raise WorkflowError("JalHarness 중앙 또는 프로젝트를 지정하세요.")
    central_state(central)
    lock = sync_lock(central)
    try:
        details = sync_state(central)
        if details is None:
            print(f"[OK] 중앙이 원격보다 뒤처지지 않았습니다. 변경 없음: {central}")
            state = RESOLVER.remote_status(central)
            if state and state["ahead"]:
                print(f"[안내] 중앙에 원격에 없는 커밋 {state['ahead']}개가 있습니다. push는 별도 승인 후 수행하세요.")
            return
        for key, value in details.get("local_config", {}).items():
            print(f"[설정] 중앙 로컬 git 설정에 {key}={value}를 추가합니다: {central}")
        plan = preview("sync-central", details)
        if not require_apply(inArgs, plan):
            return
        # 계획에 있을 때만 로컬 core.longpaths를 남겨 이후 status·doctor가 긴 경로 파일을 삭제로 보지 않게 한다.
        for key, value in details.get("local_config", {}).items():
            RESOLVER.git_output(central, "config", "--local", key, value)
        lock.set_phase("merge")
        RESOLVER.git_output(central, *LONGPATHS, "merge", "--ff-only", "-q", details["target"])
        print(f"[OK] 중앙을 {details['target']}로 fast-forward했습니다: {central}")
    finally:
        lock.release()


def okf_conformance(inCentral):
    """번들 전체의 OKF 적합성을 검사해 (실패 목록, 경고 목록)을 돌려준다."""
    failures, warnings = [], []
    if not RESOLVER.is_okf_root(inCentral):
        failures.append(f"{RESOLVER.OKF_INDEX_PATH}에 okf_version frontmatter가 없습니다.")
    if (inCentral / RESOLVER.INDEX_PATH).exists():
        failures.append("reference-map.json이 남아 있습니다. update-project.py로 0.5.0 지식 이주를 적용하세요.")
    try:
        files = RESOLVER.bundle_files(inCentral)
    except RESOLVER.ResolveError as error:
        return [*failures, str(error)], warnings
    for relative in files:
        path = PurePosixPath(relative)
        if path.suffix != ".md" or path.name == "log.md":
            continue
        try:
            text = (inCentral / relative).read_text(encoding="utf-8")
            if path.name == "index.md":
                if relative != RESOLVER.OKF_INDEX_PATH and RESOLVER.parse_frontmatter(text)[0] is not None:
                    failures.append(f"하위 index.md에는 frontmatter를 두지 않습니다: {relative}")
                continue
            entry = RESOLVER.concept_entry(relative, text)
        except (OSError, UnicodeError, RESOLVER.ResolveError) as error:
            failures.append(f"{relative}: {error}")
            continue
        if RESOLVER.is_common_path(relative) and (not entry["applies_when"] or not entry["read_before"]):
            warnings.append(f"공통 concept에 applies_when/read_before가 없습니다: {relative}")
    domains_root = PurePosixPath(RESOLVER.BUNDLE) / "domains"
    folders = sorted({PurePosixPath(relative).relative_to(domains_root).parts[0] for relative in files if PurePosixPath(relative).is_relative_to(domains_root) and len(PurePosixPath(relative).relative_to(domains_root).parts) > 1})
    for folder in folders:
        if not RESOLVER.DOMAIN_NAME.fullmatch(folder):
            failures.append(f"도메인 폴더 이름이 올바르지 않습니다: {folder}")
        elif f"{domains_root}/{folder}/index.md" not in files:
            warnings.append(f"index.md가 없어 도메인으로 등록되지 않은 폴더입니다: {domains_root}/{folder}")
    if not failures:
        try:
            for relative, _, _ in generated_changes(inCentral):
                failures.append(f"생성 색인이 최신이 아닙니다: {relative} (project-workflow.py index로 갱신)")
        except WorkflowError as error:
            failures.append(str(error))
    for bundle in RESOLVER.external_bundles(inCentral):
        warnings.append(f"중앙 루트에 별도 OKF 번들이 남아 있습니다: {bundle} (update-project.py로 domains/ 아래로 이주)")
    return failures, warnings


def remote_line(inCentral):
    origin = subprocess.run(["git", "-C", str(inCentral), "remote", "get-url", "origin"], capture_output=True, text=True, check=False)
    url = origin.stdout.strip() if origin.returncode == 0 and origin.stdout.strip() else "없음"
    return f"[INFO] 중앙 원격: origin={url}, status={RESOLVER.remote_status(inCentral)} (fetch 없이 로컬 tracking ref 기준)"


def central_repos_state(inCentral):
    """중앙 `/repos/` 제외 규칙과 repos 항목 종류를 검사하고 repos/ 부재 여부를 돌려준다.

    repos/는 .gitignore 대상이라 clone 사본에는 없을 수 있으므로 부재는 실패가 아니다.
    진단이므로 repos/나 .gitignore를 만들거나 바꾸지 않는다.
    """
    try:
        # read_text의 범용 줄바꿈 처리로 CRLF checkout도 같은 줄로 비교한다.
        rules = (inCentral / ".gitignore").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        rules = []
    if "/repos/" not in rules:
        raise WorkflowError("중앙 .gitignore에 하위 저장소 위치 `/repos/` 제외 규칙이 없습니다.")
    repos = inCentral / "repos"
    # Windows junction도 심볼릭 링크와 같이 실제 디렉터리가 아니다.
    is_junction = getattr(repos, "is_junction", lambda: False)()
    if repos.is_symlink() or is_junction or (repos.exists() and not repos.is_dir()):
        raise WorkflowError("중앙 repos가 실제 디렉터리가 아닙니다(일반 파일 또는 심볼릭 링크).")
    return not repos.exists()


def doctor(inArgs):
    root = Path(inArgs.target).resolve()
    if (root / ".jal-harness/central.json").is_file():
        central, marker, registry_path, registry = central_state(root)
        required = [
            "AGENTS.md", "CLAUDE.md", ".agents/references/workflow.md",
            ".agents/references/design-principles.md", ".agents/references/knowledge-system.md",
            ".agents/references/agent-collaboration.md", RESOLVER.OKF_INDEX_PATH,
            ".ai_planning/knowledge/inbox.md", ".jal-harness-version",
        ]
        for relative in required:
            RESOLVER.safe_file(central, relative)
        failures, warnings = okf_conformance(central)
        for warning in warnings:
            print(f"[WARN] {warning}")
        attributes_warning(central, WORKSPACE_ATTRIBUTES)
        if failures:
            for failure in failures:
                print(f"[FAIL] {failure}")
            raise WorkflowError(f"중앙 OKF 지식 번들에 {len(failures)}개 문제가 있습니다.")
        _, domains = RESOLVER.okf_bundle_state(central)
        RESOLVER.reference_files(central, [domain for domain, _ in domains])
        repos_missing = central_repos_state(central)
        if not same_git_root(central):
            raise WorkflowError("중앙 Git 루트가 다릅니다.")
        if (central / ".jal-harness-version").read_text(encoding="utf-8").strip() != VERSION:
            raise WorkflowError("중앙 버전이 현재 플러그인과 다릅니다.")
        print(f"[PASS] 중앙 저장소 {marker['id']}: {central}")
        print(f"[INFO] 도메인: {', '.join(domain for domain, _ in domains) or '없음'}")
        print(remote_line(central))
        if repos_missing:
            print("[INFO] repos/ 없음: 이 사본에는 아직 하위 저장소 위치가 없습니다. .gitignore 제외 대상이라 clone에 따라오지 않으며 정상입니다.")
        for project_id, entry in sorted(registry["projects"].items()):
            unchecked_project(central, project_id, entry)
        if inArgs.registered:
            failed = []
            for project_id, entry in sorted(registry["projects"].items()):
                project = (central / entry["path"]).resolve()
                try:
                    _, project_manifest = project_state(project)
                    if project_manifest.get("knowledge_mode") == "local":
                        print(f"[INFO] 프로젝트 전용 모드: {project_id}")
                        continue
                    if project_manifest["id"] != project_id or project_manifest["central_id"] != marker["id"] or project_manifest["domains"] != entry["domains"]:
                        raise WorkflowError("프로젝트 등록 정보가 다릅니다.")
                    if not same_git_root(project):
                        raise WorkflowError("프로젝트 Git 루트가 다릅니다.")
                    if (project / ".jal-harness-version").read_text(encoding="utf-8").strip() != VERSION:
                        raise WorkflowError("프로젝트 버전이 현재 플러그인과 다릅니다.")
                    snapshot_current(project)
                    resolved = RESOLVER.resolve(project, allow_clone=False)
                    print(f"[PASS] 프로젝트 {project_id}: {project} ({resolved['source']})")
                except (WorkflowError, RESOLVER.ResolveError, OSError) as error:
                    failed.append(project_id)
                    print(f"[FAIL] 프로젝트 {project_id}: {error}")
            if failed:
                raise WorkflowError(f"{len(failed)}개 등록 프로젝트에 문제가 있습니다.")
        return
    if (root / ".jal-harness/project.json").is_file():
        project, manifest = project_state(root)
        for relative in ("AGENTS.md", "CLAUDE.md", ".jal-harness/resolve.py"):
            RESOLVER.safe_file(project, relative)
        if not same_git_root(project):
            raise WorkflowError("프로젝트 Git 루트가 다릅니다.")
        if (project / ".jal-harness-version").read_text(encoding="utf-8").strip() != VERSION:
            raise WorkflowError("프로젝트 버전이 현재 플러그인과 다릅니다.")
        if manifest.get("knowledge_mode") == "local":
            print(f"[PASS] 프로젝트 {manifest['id']}: {project} (local)")
            return
        snapshot_current(project)
        try:
            # 진단은 원격 중앙을 clone하지 않는다.
            resolved = RESOLVER.resolve(project, allow_clone=False)
        except RESOLVER.ResolveError as error:
            raise WorkflowError(str(error)) from error
        attributes_warning(project, PROJECT_ATTRIBUTES)
        print(f"[PASS] 프로젝트 {manifest['id']}: {project}")
        print(f"[INFO] 중앙 지침: {resolved['source']} {resolved['central_commit']}, version={resolved['central_version']}, stale={resolved['stale']}, origin={resolved['central_origin']}")
        remote = resolved["central_remote"]
        cache = RESOLVER.remote_cache_path(remote) if remote else None
        print(f"[INFO] 원격 중앙: central_remote={remote or '없음'}, cache={cache or '없음'}, status={resolved['remote_status']} (fetch 없이 로컬 tracking ref 기준)")
        if resolved["remote_error"]:
            print(f"[WARN] 원격 중앙: {resolved['remote_error']}")
        print(f"[INFO] 선택적 읽기 색인: {len(resolved['documents'])}개 공통 문서, 도메인 index {len(resolved['domain_indexes'])}개 (본문 읽기와 검증은 별개)")
        return
    raise WorkflowError("JalHarness 중앙 또는 프로젝트 표시 파일을 찾을 수 없습니다.")


def parse_args():
    parser = argparse.ArgumentParser(description="JalHarness 프로젝트 생성·연결·지식 흐름")
    sub = parser.add_subparsers(dest="command", required=True)
    configure = sub.add_parser("configure", help="워커 모델 정책 설정과 위임")
    configure.add_argument("project", type=Path)
    configure.add_argument("action", choices=("show", "set", "reset", "resolve", "wizard", "delegate", "knowledge", "archive"))
    configure.add_argument("knowledge_action", nargs="?", choices=("show", "set"))
    configure.add_argument("--independent-sessions", choices=("always", "judgment_only", "never"))
    configure.add_argument("--mode", choices=("local", "central"))
    configure.add_argument("--central")
    configure.add_argument("--central-remote")
    configure.add_argument("--apply", action="store_true")
    configure.add_argument("--expect-plan")
    configure.add_argument("--scope", choices=("personal", "project"))
    configure.add_argument("--complexity", choices=("low", "medium", "high"))
    configure.add_argument("--catalog-file", type=Path, help="터미널 마법사용 현재 호스트 목록 JSON")
    configure.add_argument("--host-argv", help="호스트 생성 명령의 JSON 인자 배열")
    configure.add_argument("--self-argv", help="자체 생성 명령의 JSON 인자 배열")
    configure.add_argument("--json", action="store_true")
    ownership = sub.add_parser("ownership-migrate", help="기존 작업 소유권을 SQL로 전환")
    ownership.add_argument("target")
    ownership.add_argument("--rollback", action="store_true")
    task_start = sub.add_parser("task-start", help="명시 코디네이터와 작업별 지침·편집 범위 배정")
    task_start.add_argument("target")
    task_start.add_argument("--task", required=True)
    task_start.add_argument("--worktree", required=True)
    task_start.add_argument("--coordinator", required=True)
    task_start.add_argument("--scope", action="append", required=True)
    task_start.add_argument("--parent-task")
    task_start.add_argument("--mode", choices=("autonomous", "interactive"), default="autonomous")
    task_start.add_argument("--checkpoint", action="append", default=[])
    resource = sub.add_parser("task-resource", help="아카이빙 시 정리할 작업 보조 자원을 등록")
    resource.add_argument("action", choices=("add",))
    resource.add_argument("target")
    resource.add_argument("--task", required=True)
    resource.add_argument("--actor", required=True)
    resource.add_argument("--path", required=True, type=Path)
    resource.add_argument("--kind", choices=("junction", "dir"), required=True)
    task_release = sub.add_parser("task-release", help="해당 작업 소유권만 종료")
    task_release.add_argument("target")
    task_release.add_argument("--task", required=True)
    task_release.add_argument("--coordinator", required=True)
    task_status = sub.add_parser("task-status", help="공유 작업 소유권 읽기 전용 조회")
    task_status.add_argument("target")
    task_status.add_argument("--json", action="store_true")
    active_work = sub.add_parser("active-work", help="기준 checkout의 작업 안내를 미리 보고 재생성")
    active_work.add_argument("target")
    roles = ("accept", "integrate", "verify", "publish")
    assign = sub.add_parser("task-assign", help="코디네이터가 독립 작업 세션을 역할에 배정")
    assign.add_argument("target")
    assign.add_argument("--task", required=True)
    assign.add_argument("--actor", required=True)
    assign.add_argument("--worker", required=True)
    assignment = assign.add_mutually_exclusive_group(required=True)
    assignment.add_argument("--role", choices=(*roles, "implement"))
    assignment.add_argument("--roles", help="같은 세션에 배정할 역할 목록(쉼표 구분)")
    archive = sub.add_parser("archive", help="승인된 작업 검증·기본 통합·push·제출·정리")
    archive.add_argument("target")
    archive.add_argument("--actor", required=True)
    archive.add_argument("--stage", choices=(*roles, "all"), required=True)
    archive.add_argument("--task", required=True)
    archive.add_argument("--verify-command", required=True)
    archive.add_argument("--uat", choices=("passed", "not-required"), help="코디네이터가 확인한 사용자 인수 상태")
    archive.add_argument("--uat-run", action="append", default=[], help="호스트에서 사용자 판정을 확인한 검사 실행 ID")
    archive.add_argument("--artifact", action="append", default=[], help="인수 범위에 포함할 산출물 상대 경로")
    archive.add_argument("--with-task", action="append", help="같이 병합·검증할 다른 제품 PR 작업 ID")
    archive.add_argument("--reverify", action="store_true", help="동일 트리 검증도 다시 실행")
    output = archive.add_mutually_exclusive_group()
    output.add_argument("--summary", action="store_true")
    output.add_argument("--plan-hash-only", action="store_true")
    archive.add_argument("--candidate", action="append", help="이번 작업의 후보 경로만 명시 선택(반복 가능)")
    archive.add_argument("--knowledge-decision", choices=("once", "persist", "defer"),
                         help="제품 게시 후 대기 중인 정확한 후보를 이번만 공유하거나 경로를 지속 승인하거나 보류")
    archive.add_argument("--retain-resources", action="store_true", help="호스트 관리 도구에서 안전한 이동·종료 후 정리하도록 자원 보존")
    final = sub.add_parser("final-approval", help="등록 작업의 최종 반영 범위 준비 및 호스트 사용자 응답 확인")
    final.add_argument("target")
    final.add_argument("--task", required=True)
    final.add_argument("--actor", required=True)
    final.add_argument("--knowledge-decision", choices=("once", "persist", "defer"))
    final.add_argument("--persist-candidate-path", action="append", default=[])
    final.add_argument("--persist-evidence-path", action="append", default=[])
    final.add_argument("--persist-note-candidates", action="store_true", help="리드 확정 노트 종류의 지속 공유 승인")
    final.add_argument("--bundle-coordinator", help="확정 노트를 인수할 묶음 코디네이터 세션")
    final.add_argument("--candidate", action="append")
    final.add_argument("--retain-resources", action="store_true")
    final.add_argument("--reopen", action="store_true", help="보류·거절한 범위의 사용자 확인을 다시 준비")
    transfer = sub.add_parser("task-lead-transfer", help="종료가 확인된 통합 담당 리드의 역할 인계")
    transfer.add_argument("target")
    transfer.add_argument("--task", required=True)
    transfer.add_argument("--actor", required=True)
    transfer.add_argument("--expected-generation", type=int, required=True)
    transfer.add_argument("--successor", required=True)
    batch = sub.add_parser("archive-batch", help="여러 인수 작업의 누적 통합·게시 복구·정리")
    batch.add_argument("target")
    batch.add_argument("--task", required=True, action="append")
    batch.add_argument("--integration-branch", required=True)
    batch.add_argument("--stage", required=True, choices=("integrate", "verify", "recover", "publish"))
    batch.add_argument("--actor", required=True)
    batch.add_argument("--verify-command", required=True)
    batch.add_argument("--reverify", action="store_true", help="묶음 통합 HEAD의 검증을 다시 실행")
    batch.add_argument("--uat-evidence", type=Path)
    batch.add_argument("--verification-evidence", type=Path)
    batch.add_argument("--retain-resources", action="store_true")
    batch.add_argument("--knowledge-decision", choices=("once", "persist", "defer"))
    batch.add_argument("--decision-task", help="이번 공유 결정을 적용할 작업 ID")
    cleanup = sub.add_parser("knowledge-cleanup", help="검증·병합된 중앙 임시 ref만 정리")
    cleanup.add_argument("central")
    cleanup.add_argument("--project-remote-alias", action="append", default=[], metavar="OLD=NEW",
                         help="원래 프로젝트 원격에서 출처 커밋을 확보할 수 없을 때 검증할 GitHub 주소 (반복 가능)")
    init = sub.add_parser("init", help="새 프로젝트 저장소를 만들고 원격 중앙에 연결")
    init.add_argument("target")
    init.add_argument("--knowledge-mode", choices=("local", "central"), default="central")
    init.add_argument("--central", help="중앙 원격 URL 또는 --central-remote와 함께 쓸 로컬 사본")
    init.add_argument("--central-remote", help="지정 중앙 사본의 식별자를 확인하고 project.json에 기록할 원격 URL")
    init.add_argument("--id")
    init.add_argument("--domain", action="append")
    link = sub.add_parser("link", help="기존 프로젝트 클론을 중앙에 연결")
    link.add_argument("project")
    link.add_argument("--central", required=True, help="중앙 경로 또는 원격 URL")
    link.add_argument("--central-remote", help="project.json에 기록할 원격 중앙 URL")
    link.add_argument("--id")
    link.add_argument("--domain", action="append")
    link.add_argument("--relocate", action="store_true")
    refresh = sub.add_parser("refresh", help="프로젝트의 오프라인 지침 사본을 갱신")
    refresh.add_argument("project")
    collect = sub.add_parser("collect", help="등록 프로젝트의 지식 후보를 중앙에 수집")
    collect.add_argument("central")
    policy = sub.add_parser("submission-policy", help="원격 후보 제출 대상과 공유 경로의 지속 승인 기록")
    policy.add_argument("project")
    policy.add_argument("--candidate", help="일회 후보 선택")
    policy.add_argument("--candidate-path", action="append", default=[],
                        help="공유할 후보의 프로젝트 상대 디렉터리. 확정 노트만 승인하는 경우를 제외하고 하나 이상 필요")
    policy.add_argument("--note-candidates", action="store_true", help="리드 확정 노트 종류의 지속 승인")
    policy.add_argument("--evidence-path", action="append", default=[],
                        help="파일 근거의 프로젝트 상대 디렉터리. 후보가 파일을 참조하는 경우 필요")
    bundle = sub.add_parser("submission-bundle", help="인수한 여러 프로젝트 후보를 단일 중앙 PR로 제출")
    bundle.add_argument("central")
    bundle.add_argument("operation", choices=("draft", "receive", "finalize", "submit", "status"))
    bundle.add_argument("--request", required=True, type=Path)
    bundle.add_argument("--json", action="store_true")
    submit = sub.add_parser("submit", help="승인된 후보와 근거를 원격 중앙 PR로 제출")
    submit.add_argument("project")
    submit.add_argument("--candidate", help="프로젝트 상대 후보 JSON 경로")
    source_migrate = sub.add_parser("submission-ref-migrate", help="기존 후보별 프로젝트 출처 ref를 공동 이력에 보존·조건부 정리")
    source_migrate.add_argument("project")
    migrate = sub.add_parser("submission-migrate", help="구기록과 혼재 근거 탐색 이관")
    migrate.add_argument("project")
    status = sub.add_parser("submission-status", help="제출·검토·승격·프로젝트 적용과 로컬 탐색 상태 조회")
    status.add_argument("project")
    status.add_argument("--refresh", action="store_true")
    status.add_argument("--startup", action="store_true")
    status.add_argument("--role", choices=("coordinator", "worker"), default="coordinator")
    index = sub.add_parser("index", help="중앙 OKF 생성 색인을 갱신")
    index.add_argument("central")
    check = sub.add_parser("knowledge-check", help="중앙 지식 정리의 자료·문서 무결성을 읽기 전용으로 사전 검증(사실 검증·제품 테스트 아님)")
    check.add_argument("central")
    check.add_argument("--base", help="비교 기준 Git ref. merge-base(<base>, HEAD) 대비 변경분만 판정한다. 없으면 전체 감사")
    check.add_argument("--candidate", action="append", help="검사에 포함할 안정 후보 ID jal-harness:<project_id>:<sha256> (반복 가능)")
    check.add_argument("--json", action="store_true", help="결과를 JSON 객체 하나로 출력")
    checkout = sub.add_parser("central-checkout", help="원격 중앙을 홈 캐시로 clone")
    checkout.add_argument("url")
    sync = sub.add_parser("sync", help="중앙을 원격 tracking 브랜치로 fast-forward")
    sync.add_argument("target")
    diagnose = sub.add_parser("doctor", help="중앙 또는 프로젝트를 읽기 전용으로 진단")
    diagnose.add_argument("target")
    diagnose.add_argument("--registered", action="store_true")
    resolve = sub.add_parser("resolve", help="프로젝트의 현재 지침 위치를 확인")
    resolve.add_argument("project")
    resolve.add_argument("--no-clone", action="store_true", help="원격 중앙 캐시가 없어도 clone하지 않음")
    for command in (init, link, refresh, collect, policy, submit, migrate, source_migrate, index, checkout, sync, ownership, task_start, resource, task_release, assign, archive, batch, cleanup, active_work):
        command.add_argument("--apply", action="store_true")
        command.add_argument("--expect-plan")
    for command in (init, link):
        command.add_argument("--note-policy", choices=("approved", "defer"))
    discovery_module().arguments(sub)
    args = parser.parse_args()
    if args.command == "configure" and args.action not in ("knowledge", "archive") and (args.knowledge_action or args.mode or args.central or args.central_remote or args.apply):
        parser.error("지식 모드 옵션은 configure <project> knowledge에 지정하세요.")
    if hasattr(args, "apply") and args.apply != bool(args.expect_plan):
        parser.error("--apply와 --expect-plan을 함께 사용하세요.")
    return args


def main():
    args = parse_args()
    try:
        if args.command in ("projects", "lead", "join", "project-register"):
            return discovery_module().run(args, globals())
        if args.command == "configure":
            if args.action == "archive":
                from task_workflow import archive_policy
                common = RESOLVER.git_common_dir(args.project)
                mode = archive_policy(common)
                if args.knowledge_action == "set" and args.independent_sessions:
                    selected = {"independent_sessions": args.independent_sessions}
                    plan = preview("archive-policy", {"project": str(common), "before": mode, "archive": selected})
                    if require_apply(args, plan):
                        atomic_write(common / "jal-harness-archive-policy.json", encoded(selected))
                elif args.knowledge_action in (None, "show") and not args.independent_sessions:
                    print(json.dumps({"archive": {"independent_sessions": mode}}))
                else:
                    raise WorkflowError("archive show 또는 archive set --independent-sessions를 지정하세요.")
                return 0
            if args.action == "knowledge":
                project, manifest = project_state(args.project)
                if args.knowledge_action == "show":
                    print(json.dumps({"mode": manifest.get("knowledge_mode", "central")}))
                elif args.knowledge_action == "set" and args.mode == "central" and args.central:
                    args.relocate = False
                    with central_location(args.central, args.central_remote) as connection:
                        link_project(args, connection)
                elif args.knowledge_action == "set" and args.mode == "local" and not (args.central or args.central_remote):
                    plan = preview("knowledge-local", {"project": str(project), "manifest": manifest})
                    if require_apply(args, plan):
                        previous = manifest.get("central_id") or manifest.get("previous_central_id")
                        local = dict(manifest, knowledge_mode="local", central_id=None, previous_central_id=previous)
                        atomic_write(project / ".jal-harness/project.json", encoded(local))
                else:
                    raise WorkflowError("knowledge show 또는 set --mode local|central을 지정하세요. central에는 --central이 필요합니다.")
                return 0
            spec = importlib.util.spec_from_file_location("jal_worker_config", PLUGIN_ROOT / "scripts/worker_config.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.run(args, RESOLVER.git_common_dir(args.project))
        if args.command in ("ownership-migrate", "task-start", "task-assign", "task-resource", "task-release",
                            "task-status", "active-work", "archive", "final-approval", "task-lead-transfer",
                            "archive-batch", "knowledge-cleanup"):
            if args.command != "knowledge-cleanup":
                return task_workflow_module().run(args, globals()) or 0
            spec = importlib.util.spec_from_file_location("jal_harness_central_cleanup", PLUGIN_ROOT / "scripts/central_cleanup.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module.run(args, globals()) or 0
        elif args.command in ("init", "link"):
            connection_command(args)
        elif args.command == "refresh":
            refresh_project(args)
        elif args.command == "collect":
            collect_knowledge(args)
        elif args.command == "submission-bundle":
            from submission_bundle import Bundle
            Bundle(args, SimpleNamespace(**globals())).run(args.operation)
        elif args.command in ("submission-policy", "submit", "submission-status", "submission-migrate", "submission-ref-migrate"):
            spec = importlib.util.spec_from_file_location("jal_harness_submission", PLUGIN_ROOT / "scripts/knowledge_submission.py")
            submission = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(submission)
            submission.run(args, globals())
        elif args.command == "index":
            index_central(args)
        elif args.command == "knowledge-check":
            spec = importlib.util.spec_from_file_location("jal_harness_knowledge_check", PLUGIN_ROOT / "scripts/knowledge_check.py")
            check = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(check)
            return check.run(args, globals())
        elif args.command == "central-checkout":
            central_checkout(args)
        elif args.command == "sync":
            sync_central(args)
        elif args.command == "doctor":
            doctor(args)
        elif args.command == "resolve":
            print(json.dumps(RESOLVER.resolve(args.project, allow_clone=not args.no_clone), ensure_ascii=False, indent=2))
        return 0
    except (WorkflowError, RESOLVER.ResolveError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
