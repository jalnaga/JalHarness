"""중앙 관계, 프로젝트 후보와 읽기 전용 조사 자료를 확인한다."""
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from project_discovery import MANIFEST, RELATIONS

from . import changes, store, workers
from .plan import GoalError

WORKFLOW = Path(__file__).resolve().parents[1] / "project-workflow.py"


@lru_cache(maxsize=1)
def workflow_api():
    spec = importlib.util.spec_from_file_location("jal_portfolio_project_workflow", WORKFLOW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def central_id(value):
    path = Path(value)
    if path.is_dir():
        return json.loads((path / ".jal-harness/central.json").read_text("utf8"))["id"]
    return value


def catalog(central, *, local_only=False, checkout=None):
    if local_only:
        from project_discovery import catalog as local_catalog
        _, _, data = local_catalog(workflow_api().RESOLVER, central, False, checkout=checkout, include_policies=False)
    else:
        command = [sys.executable, "-B", str(WORKFLOW), "projects", "--central", central, "--json"]
        response = subprocess.run(command, capture_output=True, timeout=20, cwd=checkout,
                                  env={**os.environ, "PYTHONIOENCODING": "utf8"})
        if response.returncode:
            raise GoalError("registry_unavailable")
        data = json.loads(response.stdout)
    if data.get("central_id") != central:
        raise GoalError("central_identity_mismatch")
    return data


def projects(central, *, local_only=False, checkout=None):
    data = catalog(central, local_only=local_only, checkout=checkout)
    return [dict({"last_checked_at": data.get("last_checked_at"), "stale": data.get("stale")}, **entry)
            for entry in data["projects"]]


def checkout(central, entry):
    if not entry.get("local_path"):
        raise GoalError("checkout_missing")
    path = Path(entry["local_path"])
    manifest = json.loads((path / ".jal-harness/project.json").read_text("utf8"))
    if manifest["id"] != entry["id"] or manifest["central_id"] != central:
        raise GoalError("project_identity_mismatch")
    return path


def session_project(paths):
    try:
        common = store.common_directory(Path.cwd())
        root = Path(os.fsdecode(changes.git(Path.cwd(), "rev-parse", "--show-toplevel").strip()))
        key = json.loads((root / MANIFEST).read_text("utf-8"))["id"]
        if key in paths and store.common_directory(paths[key]) == common:
            return key
    except (OSError, ValueError):
        return None
    return None


def blob(path, sha, name):
    workers.path_parts(name)
    spec = f"{sha}:{name}"
    if int(changes.git(path, "cat-file", "-s", spec)) > 1024 * 1024:
        raise GoalError("research_document_too_large")
    return changes.git(path, "cat-file", "blob", spec)


def declared_dependencies(name, content):
    if name == "package.json":
        data = json.loads(content)
        return {key for group in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
                for key in data.get(group, {})}
    from tomllib import loads

    data = loads(content.decode("utf-8"))
    project = data.get("project", {})
    values = [*project.get("dependencies", []),
              *(item for group in project.get("optional-dependencies", {}).values() for item in group)]
    names = {m[0] for value in values if (m := re.match(r"[A-Za-z0-9_.-]+", value))}
    return names | set(data.get("tool", {}).get("poetry", {}).get("dependencies", {}))


def dependency_candidates(rows, changed, known):
    def name(value):
        return re.sub(r"[-_.]+", "-", value.lower())

    owners = {}
    for key, row in rows.items():
        for label in [key, *row["aliases"], row["name"]]:
            if isinstance(label, str):
                owners.setdefault(name(label), set()).add(key)
    for consumer, row in rows.items():
        if not row["local_path"]:
            continue
        path = Path(row["local_path"])
        try:
            head = changes.git(path, "rev-parse", "HEAD").decode().strip()
        except GoalError:
            continue
        for file in ("pyproject.toml", "package.json"):
            try:
                dependencies = declared_dependencies(file, blob(path, head, file))
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            for dependency in sorted(dependencies):
                producers = owners.get(name(dependency), set())
                for producer in sorted((producers & changed) - {consumer}):
                    if (producer, consumer) in known:
                        continue
                    yield dict(producer=producer, consumer=consumer, kind="dependency", source="candidate",
                               evidence=dict(project_id=consumer, sha=head, path=file, declaration=dependency,
                                             domains=rows[producer]["domains"]),
                               uncertainty="ambiguous_package_name" if len(producers) > 1 else "package_identity_unconfirmed")


def document_candidates(rows, changed, evidence):
    for item in evidence:
        producer, consumer = item["producer"], item["consumer"]
        row = rows[consumer]
        if producer not in changed or consumer == producer or not row["local_path"]:
            raise GoalError("relationship_document_unconfirmed")
        path, name, match = Path(row["local_path"]), item["path"], item["match"]
        if not isinstance(match, str) or not match.strip():
            raise GoalError("relationship_document_match_required")
        head = changes.git(path, "rev-parse", "HEAD").decode().strip()
        content = blob(path, head, name).decode("utf-8")
        line = next((i for i, text in enumerate(content.splitlines(), 1) if match in text), None)
        if line is None:
            raise GoalError("relationship_document_unconfirmed")
        yield dict(producer=producer, consumer=consumer, kind="dependency", source="candidate",
                   evidence=dict(project_id=consumer, sha=head, path=name, line=line,
                                 domains=rows[producer]["domains"]),
                   uncertainty="document_relationship_requires_review")


def plan(data, req, owner):
    rows = {row["id"]: row for row in data["projects"]}
    requested = req.get("change", [owner])
    included = req.get("include_candidates", [])
    research = set(req.get("research", []))
    if (not requested or not isinstance(requested, list) or not isinstance(included, list)
            or (set(requested) | set(included) | research) - rows.keys()):
        raise GoalError("unknown_coordination_project")
    limitations = ["central_catalog_offline"] if data["stale"] else []
    if data.get("relationship_error"):
        limitations.append(data["relationship_error"])
    relations = []
    for idx, row in enumerate(data["relationships"]):
        if (not isinstance(row, dict) or row.get("producer") not in rows or row.get("consumer") not in rows
                or row.get("kind") not in ("dependency", "research") or row["producer"] == row["consumer"]):
            if "invalid_central_relationship" not in limitations:
                limitations.append("invalid_central_relationship")
            continue
        relations.append(dict(row, source="cache" if data["stale"] else "central",
                              evidence=dict(sha=data["central_sha"], path=RELATIONS, entry=idx + 1)))
    changed = set(requested) | set(included)
    while True:
        related = {r["consumer"] for r in relations if r["kind"] == "dependency" and r["producer"] in changed}
        if related <= changed:
            break
        changed.update(related)
    relevant = [r for r in relations if r["producer"] in changed]
    edges = {(r["producer"], r["consumer"]) for r in relevant if r["kind"] == "dependency"}
    candidates = list(dependency_candidates(rows, changed, edges))
    candidates.extend(r for r in document_candidates(rows, changed, req.get("project_evidence", []))
                      if (r["producer"], r["consumer"]) not in edges)
    observed = {(r["producer"], r["consumer"]) for r in candidates} | edges
    for producer in sorted(changed):
        for consumer, row in rows.items():
            domains = set(rows[producer]["domains"]) & set(row["domains"])
            if consumer != producer and domains and (producer, consumer) not in observed:
                candidates.append(dict(producer=producer, consumer=consumer, kind="dependency", source="candidate",
                                       evidence=dict(domains=sorted(domains), sha=data["central_sha"]),
                                       uncertainty="common_domain_only"))
    edges.update((r["producer"], r["consumer"]) for r in candidates if r["consumer"] in included
                 and r["uncertainty"] != "common_domain_only")
    research.update(r["consumer"] for r in relevant if r["kind"] == "research")
    unresolved = {edge for edge in edges if limitations and edge[1] not in included}
    for edge in req.get("required_relationships", []):
        edge = tuple(edge)
        if edge not in edges or (limitations and edge[1] not in included):
            unresolved.add(edge)
    return dict(owner_project_id=owner, central_id=data["central_id"], central_sha=data["central_sha"],
                limitations=limitations, blocked_relationships=[list(edge) for edge in sorted(unresolved)],
                relationships=relevant, candidates=candidates,
                dependencies=[list(edge) for edge in sorted(edges)],
                change=[rows[key] for key in sorted(changed)],
                research=[rows[key] for key in sorted(research - changed)])


def inspect(data, row, files, actor, own_clone):
    def read_from(root, borrowed):
        head = changes.git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        manifest = json.loads(blob(root, head, MANIFEST))
        if (manifest["central_id"], manifest["id"]) != (data["central_id"], row["id"]):
            raise GoalError("research_project_identity_mismatch")
        documents = {}
        for name in files:
            content = blob(root, head, name)
            documents[name] = dict(text=content.decode("utf-8"), sha256=hashlib.sha256(content).hexdigest())
        return dict(path=str(root), source_sha=head, documents=documents, borrowed=borrowed,
                    project_id=row["id"], coordinator=actor)

    if row["local_path"]:
        return read_from(Path(row["local_path"]), True)
    home = Path(os.environ.get("JAL_HARNESS_HOME") or Path.home() / ".jal-harness").resolve()
    remote = row["remote"]
    cached = home / "checkouts" / hashlib.sha256(data["central_id"].encode()).hexdigest()[:20] / row["id"]
    if cached.is_dir():
        return read_from(cached, True)
    if not remote or data["limitations"]:
        raise GoalError("research_remote_unconfirmed")
    if not re.fullmatch(r"(?:https://|ssh://|file://|git@)[^\r\n]+", remote):
        raise GoalError("research_remote_not_supported")
    scratch = home / "portfolio-research"
    scratch.mkdir(exist_ok=True, parents=True)
    if scratch.resolve() != scratch:
        raise GoalError("research_storage_redirected")
    result = None
    with tempfile.TemporaryDirectory(prefix=row["id"] + "-", dir=scratch) as temporary:
        root = Path(temporary) / "objects.git"
        own_clone(root)
        changes.git(temporary, "-c", "protocol.ext.allow=never", "-c", "protocol.allow=never",
                    "-c", "protocol.https.allow=always", "-c", "protocol.ssh.allow=always",
                    "-c", "protocol.file.allow=always", "clone", "--bare", "--depth=1", "--", remote, root)
        result = read_from(root, False)
    return dict(result, cleanup="removed")


def local_lead(root, central, member):
    from . import portfolio_delivery as delivery

    project, task = member["project_id"], member["goal_id"]
    with store.transaction(store.database_path(root), False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_leads'").fetchone():
            raise GoalError("project_archive_lead_unconfirmed")
        lead = db.execute("SELECT lead_id,host,session FROM discovery_leads WHERE central=? AND project=? AND task=?",
                          (central, project, task)).fetchone()
        profile = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_permissions'").fetchone():
            saved = db.execute("SELECT profile FROM discovery_permissions WHERE central=? AND project=? AND task=?",
                               (central, project, task)).fetchone()
            if saved:
                profile = json.loads(saved[0])
    if not lead or lead["lead_id"] != member["lead"] or lead["host"] not in ("codex", "claude"):
        raise GoalError("project_archive_lead_unconfirmed")
    row = delivery.status(root, task)
    if row.get("error") or row["lead"] != lead["lead_id"]:
        raise GoalError("project_archive_lead_unconfirmed")
    return dict(host=lead["host"], session_id=lead["session"], checkout=row["checkout"], worktree=row["worktree"],
                permission_profile=profile)
