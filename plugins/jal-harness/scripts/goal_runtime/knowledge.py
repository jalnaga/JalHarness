"""목표 안의 관찰과 공유 승인을 받은 후보를 연결한다."""
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from knowledge_submission import OUTBOX, Submission, sha
from . import workers, validation
from .plan import GoalError, fields, integer, scope, text


@lru_cache(maxsize=1)
def workflow():
    path = Path(__file__).resolve().parents[1] / "project-workflow.py"
    spec = importlib.util.spec_from_file_location("jal_goal_project_workflow", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OPERATIONS = {
    "knowledge.search": (("scope", "environment"), ("task_id", "include_history", "query")),
    "knowledge.observe": (("task_id", "affected_tasks", "environment", "summary", "reproduction",
                           "level", "target_sha", "evidence_ref"), ("restricted_evidence", "refutes")),
    "knowledge.candidate": (("observation_id", "summary", "evidence_refs", "decision"), ()),
    "knowledge.reindex": ((), ()),
}


def validate(op, req):
    required, optional = OPERATIONS[op]
    if op == "knowledge.search":
        fields(req, ("goal_id", *required), (*optional, *validation.CONTROL[1:]))
    else:
        fields(req, (*validation.CONTROL, *required), optional)
    for key, value in req.items():
        if key == "environment":
            validation.environment(value)
        elif key == "lead_generation":
            integer(value, 1)
        elif key in ("affected_tasks", "evidence_refs"):
            scope(value)
        elif key == "include_history":
            if type(value) is not bool:
                raise GoalError("invalid_request")
        elif key != "restricted_evidence":
            text(value)


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for entry in value.values() if isinstance(value, dict) else value:
            yield from strings(entry)


def candidate(checkout, state, observation, req):
    if req["decision"] == "defer":
        return dict(status="held")
    if req["decision"] == "policy" and requires_local_knowledge(checkout, state):
        return dict(status="held")
    if req["decision"] != "policy":
        raise GoalError("invalid_decision")
    api = workflow()
    try:
        sub = Submission(SimpleNamespace(project=checkout), api)
        policy = sub.load_policy()
        # 사용자가 선택한 공개 요약·근거만 직렬화한다. 로컬 재현 메모는 내보내지 않는다.
        item = dict(schema_version=2, project_id=sub.targets["project_id"], domain="common",
                    summary=req["summary"], applicability=json.dumps(observation["environment"], ensure_ascii=False),
                    sensitivity="reviewed", claim_state="hypothesis", evidence=dict(
                        references=[dict(type="file", value=ref) for ref in req["evidence_refs"]],
                        verification="프로젝트 관찰에서 선택한 근거. 중앙 검토 대기."))
        data = api.encoded(item)
        private = {s for s in strings(observation.get("restricted_evidence", [])) if s}
        if any(secret in field for field in strings(item) for secret in private):
            raise GoalError("restricted_evidence")
        relative = f"{OUTBOX}/{observation['observation_id']}-{sha(data)}.json"
        path = sub.scoped(relative, policy["candidate_paths"])
        sources = [sub.scoped(ref, policy["evidence_paths"]) for ref in req["evidence_refs"]]
        api.knowledge_evidence(sub.project, path, item, item["project_id"], sub.project_manifest["domains"])
        for source in sources:
            content = source.read_bytes()
            if any(secret.encode() in content for secret in private):
                raise GoalError("restricted_evidence")
        if path.exists() and path.read_bytes() != data:
            raise GoalError("candidate_conflict")
        if not path.exists():
            api.atomic_write(path, data)
        return dict(status="candidate", candidate_path=relative)
    except (api.WorkflowError, OSError):
        raise GoalError("approval_required") from None


def local_mode(checkout):
    manifest = Path(checkout) / ".jal-harness/project.json"
    return manifest.is_file() and workflow().read_json(manifest).get("knowledge_mode") == "local"


def project_observations(db):
    """프로젝트 목표들에서 반증되지 않은 공개 관찰을 모은다."""
    from . import store
    observations = []
    for state in store.project_states(db):
        rows = state.get("observations", [])
        refuted = {row.get("refutes") for row in rows}
        for row in rows:
            if row.get("restricted_evidence") or row["observation_id"] in refuted:
                continue
            observations.append({key: row[key] for key in
                                 ("observation_id", "environment", "summary", "level", "target_sha")})
    return observations


def goal_context(checkout, request):
    """새 목표가 읽을 지침의 출처와 본문을 함께 고정한다."""
    checkout = Path(checkout)
    context = dict(mode="local")
    if not (checkout / ".jal-harness/project.json").is_file() or local_mode(checkout):
        return context
    api = workflow()
    try:
        resolved = api.RESOLVER.resolve(checkout, allow_fetch=True)
        context.update(mode="central", source=resolved["source"], central_commit=resolved["central_commit"],
                       central_version=resolved["central_version"], refresh_detail=resolved["remote_error"])
        selected = [Path(resolved["startup_files"][-1])]
        words = request.casefold().split()
        for doc in resolved["documents"]:
            description = " ".join(str(doc.get(k) or "") for k in ("title", "applies_when", "read_before")).casefold()
            if any(len(word) > 1 and word in description for word in words):
                selected.append(Path(doc["path"]))
        context["guidance"] = {path.relative_to(selected[0].parent).as_posix(): path.read_text(encoding="utf8")
                               for path in selected}
        if resolved["source"] == "central":
            root = selected[0].parent
            paths = [Path(path).relative_to(root).as_posix() for path in resolved["verified_files"]]
            if api.RESOLVER.central_revision(root, paths) != resolved["central_commit"]:
                raise GoalError("knowledge_source_changed")
    except (OSError, api.RESOLVER.ResolveError) as exc:
        raise GoalError("knowledge_unavailable:" + str(exc)) from exc
    return context


def requires_local_knowledge(checkout, state):
    return state.get("knowledge_context", {}).get("mode") == "local" or local_mode(checkout)


def central_config(checkout, state):
    if requires_local_knowledge(checkout, state):
        raise GoalError("knowledge_access_denied")
    try:
        readers = json.loads(os.environ["JAL_GOAL_KNOWLEDGE_READERS"])
        if not isinstance(readers, list) or Path(checkout).resolve() not in [
                Path(p).resolve(strict=True) for p in readers if isinstance(p, str) and Path(p).exists()]:
            raise GoalError("knowledge_access_denied")
        return (Path(os.environ["JAL_GOAL_KNOWLEDGE_CENTRAL"]).resolve(strict=True),
                Path(os.environ["JAL_GOAL_KNOWLEDGE_INDEX"]).resolve())
    except (KeyError, OSError, ValueError):
        raise GoalError("knowledge_access_denied") from None


def execute(db, checkout, op, req):
    from . import store, knowledge_catalog
    state = store.current_state(db, req["goal_id"])
    observations = state.setdefault("observations", [])
    if op == "knowledge.search":
        if req["scope"] == "central":
            return knowledge_catalog.search(*central_config(checkout, state), checkout, req)
        if req["scope"] == "project":
            query = req.get("query", "").casefold()
            return dict(results=[row for row in project_observations(db)
                                 if validation.matches(row["environment"], req["environment"])
                                 and query in row["summary"].casefold()])
        if req["scope"] != "goal":
            raise GoalError("invalid_scope")
        task = req.get("task_id")
        query = req.get("query", "").casefold()
        return dict(results=[o for o in observations if validation.matches(o["environment"], req["environment"])
                             and (not task or task == o["task_id"] or task in o["affected_tasks"])
                             and query in (o["summary"] + " " + o["reproduction"]).casefold()])
    if op != "knowledge.observe":
        workers.require_lead(state, req)
    if op == "knowledge.reindex":
        return knowledge_catalog.rebuild(*central_config(checkout, state))
    prior = store.previous(db, op, req)
    if prior:
        return prior
    if op == "knowledge.observe":
        if req["actor"] == state["lead"]:
            workers.require_lead(state, req)
        workers.find(state["tasks"], "task_id", req["task_id"])
        for task in req["affected_tasks"]:
            workers.find(state["tasks"], "task_id", task)
        if req["actor"] != state["lead"] and not any(a["worker_id"] == req["actor"] and
                a["task_id"] == req["task_id"] and a["status"] == "assigned" for a in state["attempts"]):
            raise GoalError("not_assigned")
        validation.commit(checkout, req["target_sha"])
        if "refutes" in req:
            workers.find(observations, "observation_id", req["refutes"])
        row = {k: v for k, v in req.items() if k not in validation.CONTROL}
        row.update(observation_id=str(uuid4()), actor=req["actor"])
        observations.append(row)
        result = dict(observation_id=row["observation_id"])
    else:
        observation = workers.find(observations, "observation_id", req["observation_id"])
        result = candidate(checkout, state, observation, req)
    return store.append_event(db, op, req, state, result)
