"""프로젝트 발견과 터미널 리드 합류. 컴퓨터별 연결과 원격 관측을 분리한다."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4

REGISTRY = ".jal-harness/projects.json"
MANIFEST = ".jal-harness/project.json"
MARKER = ".jal-harness/central.json"
RELATIONS = ".jal-harness/project-relations.json"


class LeadRefused(ValueError):
    """리드가 인수를 거절했거나 첫 턴의 도구 사용이 확인됐다."""


def lead_permission_options(handoff):
    from goal_runtime import native_permissions

    profile = handoff.get("permission_profile")
    if profile is None:
        return []
    scope = dict(checkout=handoff["checkout"], worktree=handoff["worktree"], task=handoff["task_id"])
    if handoff["host"] == "codex":
        return native_permissions.codex_options(profile, **scope)
    native_permissions.check_scope(profile, **scope, host="claude")
    native_permissions.require_claude_trust(scope["checkout"], scope["worktree"])
    return []


def lead_bootstrap_command(host, executable, selected, permission_options):
    if host == "codex":
        argv = [executable, "exec", "--json"]
        if selected.get("effort"):
            argv += ["-c", "model_reasoning_effort=" + json.dumps(selected["effort"])]
    else:
        argv = [executable, "-p", "--output-format", "json", "--tools", "", "--permission-prompts", "none",
                "--strict-mcp-config", "--disable-slash-commands"]
        if selected.get("effort"):
            argv += ["--effort", selected["effort"]]
    if selected.get("model"):
        argv += ["--model", selected["model"]]
    return argv + permission_options + (["-"] if host == "codex" else [])


def lead_resume_command(handoff, executable, session, permission_options, prompt=None):
    if handoff["host"] == "codex":
        argv = [executable, "resume", "--cd", handoff["worktree"], *permission_options, session]
        return argv + ([prompt] if prompt else [])
    argv = [executable, "--resume", session]
    if handoff.get("permission_profile"):
        argv += ["--tools", "", "--strict-mcp-config", "--disable-slash-commands"]
    return argv + (["--", prompt] if prompt else [])


def decode_lead_bootstrap(host, data):
    from goal_runtime import native_host

    if host == "claude" and json.loads(data).get("permission_denials"):
        raise LeadRefused("claude_lead_permission_denied")
    if host == "codex":
        events = [json.loads(line) for line in data.splitlines()]
        if any(event.get("item", {}).get("type") in ("command_execution", "mcp_tool_call", "file_change",
                                                   "web_search", "collab_tool_call") for event in events):
            raise LeadRefused("codex_lead_tool_call")
        if not any(event.get("type") == "turn.completed" for event in events):
            raise ValueError("lead_turn_unconfirmed")
        if len([event for event in events if event.get("type") == "thread.started"]) != 1:
            raise ValueError("lead_session_mismatch")
    session, body = native_host.decode(host, data)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", session):
        raise ValueError("lead_session_mismatch")
    return session, body


def arguments(sub):
    for name in ("projects", "lead", "join", "project-register"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--central")
        if name != "projects":
            cmd.add_argument("--project", required=name != "join")
        if name in ("lead", "join"):
            cmd.add_argument("--task", required=True)
            cmd.add_argument("--host", required=name == "lead", choices=("codex", "claude"))
        if name in ("projects", "join"):
            cmd.add_argument("--json", action="store_true")
        if name == "projects":
            cmd.add_argument("--local-only", action="store_true", help="로컬 등록·캐시만 조회")
        if name == "lead":
            cmd.add_argument("--permission-profile", type=Path,
                             help="사전 배정한 합성 작업의 승인된 영속 세션 권한 선언")
            cmd.add_argument("--request-file", type=Path)
            cmd.add_argument("--scope", action="append")
            cmd.add_argument("--lead-id", help="조합 계획에서 승인한 프로젝트 리드 ID (--request-file 필요)")
            cmd.add_argument("--checkout", type=Path)
            cmd.add_argument("--publish-product", action="store_true",
                             help="승인된 개발 계획을 적용할 때 제품 초안 PR 게시 (--request-file 필요)")
            cmd.add_argument("--workflow", choices=("single-repo",),
                             help="공통 작업 브랜치에서 리드 검토와 프로젝트 검증 수행 (--request-file 필요)")
        if name == "join":
            cmd.add_argument("--start", action="store_true", help="리드 대화를 준비하거나 승인된 개발 실행을 재개")
        if name in ("lead", "project-register"):
            cmd.add_argument("--apply", action="store_true")
            cmd.add_argument("--expect-plan")


def connection_lock(path):
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("jal_discovery_tasks", Path(__file__).with_name("task_workflow.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    key = hashlib.sha256(os.fsencode(os.path.normcase(path.resolve()))).hexdigest()
    return module.locked(Path(tempfile.gettempdir()) / "jal-harness-connection-locks" / key)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def git(path, *args):
    try:
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                                text=True, encoding="utf8", errors="replace", timeout=15,
                                env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never"))
        return result.stdout.strip() if not result.returncode else None
    except subprocess.TimeoutExpired:
        return None


def default_sha(root, remote):
    output = git(root, "ls-remote", "--symref", "--", remote, "HEAD")
    if output and re.search(r"^ref: refs/heads/[^\s]+\s+HEAD$", output, re.M):
        match = re.search(r"^([a-f0-9]{40,64})\s+HEAD$", output, re.M)
        if match:
            return match[1]


@contextmanager
def database(path, write=False):
    if path.resolve() != path.absolute():
        raise ValueError("연결된 저장 경로를 거부합니다.")
    if not write and not path.is_file():
        yield None
        return
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"),
                                 uri=True, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def policy_file(resolver, path):
    return resolver.git_common_dir(path) / "jal-harness-discovery.sqlite3"


def identity(root):
    try:
        manifest = read(root / MANIFEST)
        return manifest["central_id"], manifest["id"], manifest.get("central_remote") or ""
    except (KeyError, FileNotFoundError, ValueError):
        return None, None, ""


def note_policy(resolver, checkout, central_id, project_id):
    root = Path(checkout)
    current = identity(root)
    if current[:2] != (central_id, project_id):
        return "defer"
    with database(policy_file(resolver, root)) as db:
        row = db and db.execute("SELECT policy FROM consent WHERE central=? AND project=? AND remote=?", current).fetchone()
        return row[0] if row else "defer"


def home_db(resolver):
    return resolver.harness_home().resolve() / "discovery.sqlite3"


def remember(resolver, connection, project, policy):
    central, pid, remote = identity(project)
    if central != connection.marker["id"] or not pid or connection.remote and remote != connection.remote:
        raise ValueError("확인한 중앙 연결과 프로젝트 식별자가 다릅니다.")
    with database(policy_file(resolver, project), True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS consent(central, project, remote, policy, PRIMARY KEY(central,project,remote))")
        db.execute("DELETE FROM consent WHERE central!=? OR project!=? OR remote!=?", (central, pid, remote))
        db.execute("INSERT OR " + ("REPLACE" if policy else "IGNORE") + " INTO consent VALUES(?,?,?,?)",
                   (central, pid, remote, policy or "defer"))
    with database(home_db(resolver), True) as db:
        save_location(db, central, connection.destination, connection.remote)
        db.execute("INSERT OR REPLACE INTO checkout VALUES(?,?,?)", (central, pid, str(project)))
        observe(db, central, connection.destination, connection.remote)


def save_location(db, central, path, remote):
    db.execute("CREATE TABLE IF NOT EXISTS centrals(id PRIMARY KEY, path, remote, entries, checked, stale)")
    db.execute("CREATE TABLE IF NOT EXISTS checkout(central,project,path, PRIMARY KEY(central,project))")
    db.execute("CREATE TABLE IF NOT EXISTS preferences(key PRIMARY KEY,value)")
    db.execute("""INSERT INTO centrals VALUES(?,?,?,NULL,NULL,1) ON CONFLICT(id) DO UPDATE SET
               path=excluded.path, remote=excluded.remote,
               entries=CASE WHEN remote IS excluded.remote AND path IS excluded.path THEN entries END,
               checked=CASE WHEN remote IS excluded.remote AND path IS excluded.path THEN checked END""", (central, str(path), remote))
    db.execute("INSERT OR IGNORE INTO preferences VALUES('central',?)", (central,))


def registry_entries(data):
    try:
        entries = json.loads(data)["projects"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(entries, dict):
        return None
    for key, entry in entries.items():
        if (not re.fullmatch(r"[a-z][a-z0-9-]*", key) or not isinstance(entry, dict)
                or not isinstance(entry.get("path"), str) or not isinstance(entry.get("domains"), list)
                or not isinstance(entry.get("aliases", []), list)):
            return None
    return entries


def observe(db, central, path, remote):
    sha, relations = None, None
    if remote:
        sha = default_sha(path, remote)
        data = sha and git(path, "show", f"{sha}:{REGISTRY}")
        marker = sha and git(path, "show", f"{sha}:{MARKER}")
        relations = sha and git(path, "show", f"{sha}:{RELATIONS}") if data else None
        if sha and not data:
            # 지정된 사용자 checkout의 ref, 인덱스와 객체 저장소를 조회 중 바꾸지 않는다.
            with tempfile.TemporaryDirectory() as scratch:
                if (git(scratch, "init", "--bare", "-q") is not None and
                        git(scratch, "fetch", "--depth=1", "--no-tags", "--", remote, sha) is not None):
                    data = git(scratch, "show", f"{sha}:{REGISTRY}")
                    marker = git(scratch, "show", f"{sha}:{MARKER}")
                    relations = git(scratch, "show", f"{sha}:{RELATIONS}")
        try:
            observed_id = json.loads(marker)["id"]
        except (KeyError, TypeError, ValueError):
            observed_id = None
        entries = registry_entries(data) if observed_id == central else None
    else:
        entries = None
        if (path / MARKER).is_file() and read(path / MARKER)["id"] == central:
            for branch in ("main", "master"):
                sha = git(path, "rev-parse", "--verify", f"refs/heads/{branch}")
                data = sha and git(path, "show", f"{sha}:{REGISTRY}")
                if data:
                    entries = registry_entries(data)
                    relations = git(path, "show", f"{sha}:{RELATIONS}")
                    break
    checked = datetime.now(timezone.utc).isoformat() if entries is not None else None
    if db:
        db.execute("UPDATE centrals SET entries=coalesce(?,entries),checked=coalesce(?,checked),stale=? WHERE id=?",
                   (json.dumps(entries) if entries is not None else None, checked, int(entries is None), central))
        if entries is not None:
            db.execute("""CREATE TABLE IF NOT EXISTS catalog_source
                          (central TEXT PRIMARY KEY, sha TEXT NOT NULL, relations TEXT)""")
            db.execute("INSERT OR REPLACE INTO catalog_source VALUES (?,?,?)", (central, sha, relations or None))
    return entries, checked


def catalog(resolver, requested, refresh, *, checkout=None, include_policies=True):
    start = Path(checkout) if checkout is not None else Path.cwd()
    root_name = git(start, "rev-parse", "--show-toplevel")
    current = Path(root_name) if root_name else start
    cid, pid, remote = identity(current)
    locations = {}
    locals_ = {}
    if cid:
        common = resolver.git_common_dir(current)
        base = common.parent
        pointer = common / "jal-harness-central"
        if pointer.is_file():
            locations[cid] = (Path(pointer.read_text(encoding="utf8").strip()), remote)
        else:
            if base.parent.name == "repos":
                locations[cid] = (base.parent.parent, remote)
        locals_[cid, pid] = base if identity(base)[:2] == (cid, pid) else current
    if (current / MARKER).is_file():
        locations[read(current / MARKER)["id"]] = (current, git(current, "remote", "get-url", "origin"))
    cache = resolver.harness_home() / "central"
    for directory, children, _ in os.walk(cache):
        path = Path(directory)
        if resolver.is_central(path):
            children.clear()
            locations.setdefault(read(path / MARKER)["id"], (path, git(path, "remote", "get-url", "origin")))
        else:
            children[:] = [child for child in children if not child.startswith(".")]
    saved = {}
    selected = requested or cid or (read(current / MARKER)["id"] if (current / MARKER).is_file() else None)
    explicit = None
    remote_selector = requested and ("://" in requested or resolver.SCP_REMOTE.match(requested))
    if remote_selector:
        explicit = resolver.remote_cache_path(requested)
    elif requested and (Path(requested) / MARKER).is_file():
        explicit = Path(requested).resolve()

    with database(home_db(resolver)) as db:
        if db:
            for row in db.execute("SELECT * FROM centrals"):
                locations[row["id"]] = Path(row["path"]), row["remote"]
                saved[row["id"]] = row
            for row in db.execute("SELECT * FROM checkout"):
                locals_.setdefault((row["central"], row["project"]), Path(row["path"]))
            selected = selected or db.execute("SELECT value FROM preferences WHERE key='central'").fetchone()[0]
    if explicit is not None:
        if not (explicit / MARKER).is_file():
            known = [cid for cid, (_, url) in locations.items() if url == requested]
            if not remote_selector or len(known) != 1:
                raise ValueError("선택한 중앙의 로컬 사본을 연결하세요.")
            selected = known[0]
        else:
            selected = read(explicit / MARKER)["id"]
            locations[selected] = (explicit, requested if remote_selector
                                   else git(explicit, "remote", "get-url", "origin"))
    if selected is None and len(locations) == 1:
        selected = next(iter(locations))
    if selected not in locations:
        raise ValueError("연결된 중앙을 --central ID로 선택하세요.")
    path, remote = locations[selected]
    if remote:
        remote = resolver.checked_remote(remote)
    previous = saved.get(selected)
    if previous and (Path(previous["path"]) != path or (previous["remote"] or "") != (remote or "")):
        previous = None
    def source(db):
        if db and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_source'").fetchone():
            row = db.execute("""SELECT source.sha, source.relations FROM catalog_source source JOIN centrals
                              ON source.central=centrals.id WHERE source.central=? AND centrals.entries IS NOT NULL""",
                             (selected,)).fetchone()
            if row:
                return tuple(row)
        return None, None

    entries = checked = None
    sha, relationship_data = None, None
    if refresh:
        with database(home_db(resolver), write=True) as db:
            save_location(db, selected, path, remote)
            if cid == selected:
                db.execute("INSERT OR REPLACE INTO checkout VALUES(?,?,?)", (cid, pid, str(locals_[cid, pid])))
            entries, checked = observe(db, selected, path, remote)
            if entries is not None or previous:
                sha, relationship_data = source(db)
    elif previous:
        with database(home_db(resolver)) as db:
            sha, relationship_data = source(db)
    stale = checked is None
    if entries is None:
        if previous and previous["entries"]:
            entries = json.loads(previous["entries"])
            checked = previous["checked"]
        else:
            sha = git(path, "rev-parse", "--verify", "origin/HEAD") if remote else None
            data = sha and git(path, "show", sha + ":" + REGISTRY)
            entries = registry_entries(data) or {}
            if entries:
                relationship_data = git(path, "show", f"{sha}:{RELATIONS}")
    if not remote and (path / REGISTRY).is_file():
        for key, entry in read(path / REGISTRY)["projects"].items():
            if (selected, key) in locals_:
                continue
            candidate = (path / entry["path"]).resolve()
            if identity(candidate)[:2] != (selected, key):
                continue
            actual = git(candidate, "rev-parse", "--show-toplevel")
            if not actual or Path(actual).resolve() != candidate:
                continue
            pointer = resolver.git_common_dir(candidate) / "jal-harness-central"
            if pointer.is_file():
                connected = Path(pointer.read_text(encoding="utf8").strip()).resolve() == path.resolve()
            else:
                connected = candidate.parent == path.resolve() / "repos"
            if connected:
                locals_.setdefault((selected, key), candidate)
    rows = []
    for key in sorted(set(entries) | {p for c, p in locals_ if c == selected}):
        entry = entries.get(key, {})
        local = locals_.get((selected, key))
        if local and identity(local)[:2] != (selected, key):
            local = None
        rows.append(dict(id=key, aliases=entry.get("aliases", []), name=entry.get("name", key), domains=entry.get("domains", []),
                         remote=entry.get("remote"), team_registered=key in entries,
                         local_path=str(local) if local else None,
                         note_policy=note_policy(resolver, local, selected, key) if local and include_policies else "defer"))
    try:
        relationships = json.loads(relationship_data) if relationship_data else []
        if not isinstance(relationships, list):
            raise ValueError("invalid_project_relationships")
        relationship_error = None
    except ValueError:
        relationships, relationship_error = [], "invalid_project_relationships"
    return path, remote, dict(central_id=selected, last_checked_at=checked, stale=stale, projects=rows,
                              central_sha=sha, relationships=relationships, relationship_error=relationship_error)


def shareable_origin(project, resolver):
    urls = (git(project, "config", "--get-all", "remote.origin.url") or "").splitlines()
    if len(urls) != 1:
        return None
    try:
        if resolver.remote_parts(urls[0])[0] != "file":
            return resolver.checked_remote(urls[0])
    except resolver.ResolveError:
        return None


def registration_status(project_id, remote, existing):
    action = ["project-register", "--project", project_id]
    if remote is None:
        return dict(state="deferred", reason="공유 가능한 origin 원격 URL이 없어 중앙 등록을 보류합니다.",
                    resume_condition="공유 가능한 origin 원격을 설정한 뒤 같은 프로젝트 ID로 등록을 재개하세요.",
                    resume=action)
    previous_remote = existing.get("remote") if existing else None
    if previous_remote and previous_remote != remote:
        return dict(state="conflict", reason=f"중앙 프로젝트 ID {project_id!r} 충돌입니다. 다른 원격에 이미 등록되어 있습니다.")
    return dict(state="registered" if previous_remote else "ready", resume=action)


def register(args, api, cache, project, row, central, central_remote):
    registry_path = cache / REGISTRY
    def prepare():
        pid = row["id"]
        manifest = read(project / MANIFEST)
        if (read(cache / MARKER)["id"] != central or
                (manifest.get("central_id"), manifest.get("id"), manifest.get("central_remote") or None)
                != (central, pid, central_remote)):
            raise ValueError("프로젝트와 중앙 연결이 다릅니다.")
        registry = read(registry_path)
        resolver = api["RESOLVER"]
        remote = shareable_origin(project, resolver)
        if remote is None:
            print(json.dumps(registration_status(pid, remote, None), ensure_ascii=False))
            return
        entry = dict(path="repos/" + pid, domains=sorted(manifest["domains"]), remote=remote)
        projects = registry["projects"]
        existing = projects.get(pid)
        if pid in projects:
            if (not isinstance(existing, dict) or not isinstance(existing.get("domains"), list)
                    or sorted(existing["domains"]) != entry["domains"]
                    or not existing.get("remote") or resolver.checked_remote(existing["remote"]) != remote):
                raise ValueError(f"중앙 프로젝트 ID {pid!r}의 기존 팀 등록과 충돌합니다. 등록된 원격·도메인을 확인하거나 다른 --id로 연결된 프로젝트를 지정하세요.")
        # 같은 등록을 다시 적용해도 해시를 유지하며 기존 항목의 선택 필드를 보존한다.
        before = dict(registry, projects={key: value for key, value in projects.items() if key != pid})
        details = dict(project=pid, central=central, file=REGISTRY, checkout=str(cache),
                       branch=git(cache, "branch", "--show-current"), head=git(cache, "rev-parse", "HEAD"),
                       before=api["digest"](before), entry=entry)
        if api["require_apply"](args, api["preview"]("project-register", details)) and existing is None:
            projects[pid] = entry
            api["atomic_write"](registry_path, api["encoded"](registry))
    if args.apply:
        with connection_lock(cache):
            prepare()
    else:
        prepare()


def saved_permissions(db, key):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_permissions'").fetchone():
        row = db.execute("SELECT profile FROM discovery_permissions WHERE central=? AND project=? AND task=?", key).fetchone()
        if row:
            return json.loads(row[0])


def reserve_lead(db, key, coordinator, host, profile=None):
    db.execute("""CREATE TABLE IF NOT EXISTS discovery_leads(central,project,task,lead_id,host,session,
               PRIMARY KEY(central,project,task))""")
    added = db.execute("INSERT OR IGNORE INTO discovery_leads VALUES(?,?,?,?,?,NULL)",
                       (*key, coordinator or str(uuid4()), host)).rowcount
    if added and profile is not None:
        db.execute("""CREATE TABLE IF NOT EXISTS discovery_permissions(central,project,task,profile,
                   PRIMARY KEY(central,project,task))""")
        db.execute("INSERT INTO discovery_permissions VALUES(?,?,?,?)", (*key, json.dumps(profile)))
    if not added and profile != saved_permissions(db, key):
        raise ValueError("기존 리드에 기록된 권한 프로필과 다릅니다.")
    return db.execute("SELECT lead_id,host,session FROM discovery_leads WHERE central=? AND project=? AND task=?",
                      key).fetchone()


def assigned_lead(row, central, task):
    from goal_runtime import store
    path = store.database_path(row["local_path"])
    if path.is_file():
        with store.transaction(path, False) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_leads'").fetchone():
                return db.execute("SELECT 1 FROM discovery_leads WHERE central=? AND project=? AND task=?",
                                  (central, row["id"], task)).fetchone()


def run(args, api):
    resolver = api["RESOLVER"]
    development = args.command == "lead" and args.request_file is not None
    if args.command == "lead" and args.permission_profile and args.publish_product:
        raise ValueError("합성 작업 권한 프로필은 실제 제품 PR 게시에 사용할 수 없습니다.")
    if args.command == "lead" and (args.scope or args.checkout or args.publish_product or args.lead_id
                                  or args.workflow) and not development:
        raise ValueError("--request-file이 필요합니다.")
    refresh = development or (args.command == "projects" and not args.local_only)
    cache, central_remote, data = catalog(resolver, args.central, refresh)
    if args.command == "projects":
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    matches = [row for row in data["projects"] if args.project == row["id"] or args.project in row["aliases"]]
    if args.command == "join" and not args.project:
        matches = [row for row in data["projects"] if row["local_path"] and
                   assigned_lead(row, data["central_id"], args.task)]
    if development and len(matches) == 1:
        from project_lead import start
        return start(args, api, cache, data, matches[0])
    if args.command == "join" and not args.project and len(matches) > 1:
        raise ValueError("같은 작업 ID가 여러 프로젝트에 있습니다. --project ID를 지정하세요.")
    if len(matches) != 1 or not matches[0]["local_path"]:
        raise ValueError("프로젝트 ID·별칭과 이 PC에서 연결된 checkout을 확인하세요. 기존 checkout에서 link할 수 있습니다.")
    row = matches[0]
    project = Path(row["local_path"])
    central = data["central_id"]
    if args.command == "project-register":
        register(args, api, cache, project, row, central, central_remote)
        return 0
    from goal_runtime import native_permissions, store
    from task_workflow import Tasks
    from types import SimpleNamespace
    ownership = Tasks(SimpleNamespace(target=project, command="task-status"), SimpleNamespace(**api))
    project = ownership.base
    task = ownership.identifier(args.task)
    assigned = next((item for item in ownership.read()["tasks"] if item["task_id"] == task), {})
    work = Path(assigned.get("worktree", project))
    if not work.exists() and assigned.get("archive", {}).get("state") in ("submission_pending", "cleanup_pending"):
        work = project
    if (resolver.git_common_dir(work) != resolver.git_common_dir(project)
            or work != project and git(work, "branch", "--show-current") != assigned["branch"]):
        raise ValueError("배정된 작업 경로 또는 브랜치가 변경되었습니다.")
    remote = git(project, "remote", "get-url", "origin")
    sha = default_sha(project, "origin") if remote else None
    details = dict(central_id=central, project_id=row["id"], task_id=task, worktree=str(work),
                   checkout=str(project), remote_default_sha=sha, note_policy=row["note_policy"])
    key = (central, row["id"], task)
    details["note_policy"] = note_policy(resolver, work, central, row["id"])
    details["worktree_id"] = Path(git(work, "rev-parse", "--absolute-git-dir")).resolve().relative_to(ownership.common).as_posix()
    if args.command == "lead":
        profile = native_permissions.preview_profile(args.permission_profile, checkout=project, worktree=work,
                                                     task=task, host=args.host, central=cache, remote=remote)
        if profile is not None:
            details["permission_profile"] = profile
        if not api["require_apply"](args, api["preview"]("lead", dict(details, host=args.host))):
            return 0
        with store.transaction(store.database_path(project, create=True), True) as db:
            reserve_lead(db, key, assigned.get("coordinator"), args.host, profile)
    database_path = store.database_path(project)
    if not database_path.exists():
        raise ValueError("lead 배정을 먼저 적용하세요.")
    with store.transaction(database_path, False) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_leads'").fetchone()
        lead = exists and db.execute("SELECT * FROM discovery_leads WHERE central=? AND project=? AND task=?", key).fetchone()
        profile = saved_permissions(db, key)
    if not lead:
        raise ValueError("이 작업의 lead 배정을 먼저 적용하세요.")
    if assigned and assigned["coordinator"] != lead["lead_id"]:
        raise ValueError("리드와 공유 작업의 소유자가 다릅니다.")
    host = lead["host"]
    join = [sys.executable, str(Path(__file__).with_name("project-workflow.py")), "join",
            "--central", central, "--project", row["id"], "--task", task, "--host", host]
    result = dict(details, lead_id=lead["lead_id"], host=host, session_id=lead["session"],
                  state="assigned" if sha else "awaiting_remote_default", join_argv=join, start_argv=join + ["--start"])
    if profile is not None:
        result["permission_profile"] = profile
    with store.transaction(database_path, False) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_requests'").fetchone():
            saved = db.execute("SELECT payload FROM discovery_requests WHERE central=? AND project=? AND task=?", key).fetchone()
            if saved:
                result["development"] = json.loads(saved[0])
    if result.get("development"):
        from project_lead import report_execution
        report_execution(result, database_path, key)
    if args.command == "lead" or args.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    return launch(args, result, project, database_path, key, resolver)


def launch(args, handoff, project, database_path, key, resolver):
    from goal_runtime import native_host, store
    import worker_config
    from task_workflow import locked
    if handoff.get("development"):
        from project_lead import launch_development
        return launch_development(args, handoff, database_path, key)
    host = handoff["host"]
    executable = shutil.which(host)
    if not executable:
        raise ValueError(f"{host} CLI를 찾을 수 없습니다.")
    common = resolver.git_common_dir(project)
    permission_options = lead_permission_options(handoff)
    briefing = {k: v for k, v in handoff.items() if k not in ("development", "permission_profile")}
    environment = dict(os.environ, JAL_GOAL_HOST=host, JAL_LEAD_HANDOFF=json.dumps(briefing, ensure_ascii=False))
    lead_key = hashlib.sha256(handoff["lead_id"].encode("utf8")).hexdigest()
    with locked(common / ("jal-lead-" + lead_key + ".lock")):
        with store.transaction(database_path, False) as db:
            session = db.execute("SELECT session FROM discovery_leads WHERE central=? AND project=? AND task=?", key).fetchone()[0]
        if not session:
            personal = Path(os.environ.get("XDG_CONFIG_HOME") or os.environ.get("APPDATA") or Path.home() / ".config")
            policy = (worker_config.read(common / "jal-harness-worker-policy.json") or
                      worker_config.read(personal / "jal-harness/worker-policy.json") or worker_config.DEFAULT)
            selected = worker_config.resolve(policy, {}, "medium")["requested"]
            argv = lead_bootstrap_command(host, executable, selected, permission_options)
            prompt = ("이 작업의 리드 세션을 준비하세요. 도구를 호출하지 말고 파일 변경이나 게시 없이 "
                      'JSON {"ready": true}로 답하세요. 작업 인계 자료\n' + json.dumps(briefing, ensure_ascii=False))
            receipt = common / ("jal-lead-" + lead_key + ".jsonl")
            failure = receipt.with_suffix(".exit.json")
            if receipt.is_symlink() or failure.is_symlink():
                raise ValueError("리드 세션 영수증 경로가 변경되었습니다.")
            if failure.exists():
                raise ValueError(f"{host} 첫 요청이 중단되었습니다. 기존 영수증을 확인하세요: {receipt}")
            if not receipt.exists():
                with receipt.open("xb") as stream:
                    try:
                        completed = subprocess.run(argv, cwd=handoff["worktree"], input=prompt.encode("utf8"),
                                                   stdout=stream, env=environment)
                    except OSError:
                        stream.close()
                        receipt.unlink()
                        raise
                if completed.returncode:
                    if receipt.stat().st_size:
                        native_host.save(failure, completed.returncode)
                    else:
                        receipt.unlink()
                    raise ValueError(f"{host} 세션 시작 실패 (종료 코드 {completed.returncode})")
            # 호스트가 응답한 뒤 프로세스가 중단돼도 기존 세션 ID를 먼저 복구한다.
            session, ready = decode_lead_bootstrap(host, receipt.read_bytes())
            if ready.get("ready") is not True:
                raise LeadRefused("lead_readiness_unconfirmed")
            with store.transaction(database_path, True) as db:
                db.execute("UPDATE discovery_leads SET session=? WHERE central=? AND project=? AND task=?", (session, *key))
            receipt.unlink(missing_ok=True)
    if args.start:
        print(json.dumps(dict(handoff, session_id=session), ensure_ascii=False))
        return 0
    argv = lead_resume_command(handoff, executable, session, permission_options)
    return subprocess.run(argv, cwd=handoff["worktree"], env=environment).returncode
