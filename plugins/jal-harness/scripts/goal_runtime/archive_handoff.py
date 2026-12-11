"""리드 확정 버전의 보존본과 작업별 제출 인계를 관리한다."""

import hashlib
from pathlib import Path
import re

from knowledge_check import bundle_evidence_relative
from knowledge_submission import OUTBOX

from . import delivery_notes, store
from .plan import GoalError


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def directory(base, note):
    if not re.fullmatch(r"[a-f0-9]{32}", note["note_id"]) or type(note["version"]) is not int or note["version"] < 1:
        raise GoalError("invalid_handoff_version")
    return store.common_directory(base) / "jal-harness-handoffs" / note["note_id"] / str(note["version"])


def read_file(api, root, relative, *, missing=False):
    if not bundle_evidence_relative(relative):
        raise GoalError("invalid_handoff_evidence:" + relative)
    target = Path(root) / relative
    api.no_symlink_path(target)
    if missing and not target.exists():
        return None
    if not target.is_file():
        raise GoalError("missing_handoff_evidence:" + relative)
    return target.read_bytes()


def freeze(api, checkout, product, note):
    body = note["knowledge"]
    paths = set(body.get("evidence_files", []))
    evidence_ref = body["evidence_ref"]
    if not delivery_notes.COMMIT.fullmatch(evidence_ref) and re.fullmatch(r"[\w./-]+", evidence_ref):
        if "/" in evidence_ref or "." in evidence_ref:
            paths.add(evidence_ref)
    restricted = delivery_notes.restricted_values(product["checkout"], product["task"])
    evidence = {path: read_file(api, checkout, path) for path in sorted(paths)}
    raw = delivery_notes.encoded(dict(schema_version=1, note_id=note["note_id"], version=note["version"],
                                      task_id=note["task"], project_id=note["project"], lead=note["lead"],
                                      target_sha=note["target_sha"], knowledge=body))
    if any(secret.encode() in value for secret in restricted for value in [raw, *evidence.values()]):
        raise GoalError("restricted_evidence")
    files = [{"path": path, "sha256": sha(content)} for path, content in evidence.items()]
    item = dict(note_id=note["note_id"], version=note["version"], task_id=note["task"],
                project_id=note["project"], body_sha256=sha(raw), evidence=files,
                candidate_path=f"{OUTBOX}/{note['task']}/{note['note_id']}.json",
                candidate_sha256=sha(raw), evidence_files=files, target_sha=note["target_sha"])
    if note.get("archive_material") and note["archive_material"] != item:
        raise GoalError("handoff_version_changed")
    root = directory(product["checkout"], note)
    for path, data in [(root / "body.json", raw), *((root / "files" / key, value) for key, value in evidence.items())]:
        api.no_symlink_path(path)
        if path.exists():
            if path.read_bytes() != data:
                raise GoalError("handoff_snapshot_changed")
        else:
            api.atomic_write(path, data)
    return item


def material(api, base, item):
    root = directory(base, item)
    api.no_symlink_path(root / "body.json")
    raw = (root / "body.json").read_bytes()
    evidence = {row["path"]: read_file(api, root / "files", row["path"]) for row in item["evidence"]}
    if sha(raw) != item["body_sha256"] or any(sha(evidence[row["path"]]) != row["sha256"] for row in item["evidence"]):
        raise GoalError("handoff_snapshot_changed")
    return raw, evidence


def observations(tasks, task, delivery_row, source):
    if not task.get("handoff_protocol") or not delivery_row or delivery_row.get("note_decision") != "confirmed":
        return []
    heads = delivery_row.get("archive_notes", {})
    if heads:
        selected = {(ref["note_id"], ref["version"]) for ref in heads.values()}
        notes = [row for row in delivery_notes.versions(tasks.base) if (row["note_id"], row["version"]) in selected]
        if len(notes) != len(selected):
            tasks.fail("확정 노트의 모든 판본을 찾을 수 없습니다.")
    else:
        notes = [delivery_row["note"]]
    items = []
    for note in notes:
        item = note.get("archive_material")
        if not item or note["lead"] != task["coordinator"] or note["task"] != task["task_id"]:
            tasks.fail("리드 확정 노트의 보존 자료를 확인하세요.")
        if not tasks.ancestor(item["target_sha"], source):
            tasks.fail("확정 노트가 인수한 작업 이력에 속하지 않습니다.")
        material(tasks.api, tasks.base, item)
        items.append(item)
    return sorted(items, key=lambda item: item["candidate_path"])


def sharing_scope(tasks, details):
    knowledge = details["knowledge"]
    items = details.get("handoff_items")
    if not items:
        return knowledge
    original = knowledge["original_policy"]
    matches = not original or all(original.get(key) == value for key, value in knowledge["targets"].items())
    policy = original if matches else None
    notes_approved = matches and ((policy or {}).get("note_candidates") is True
                                  or details.get("note_policy") == "approved")
    approved, outside = [], {}
    for item in items:
        missing = tasks.missing_directories(item, policy)
        missing["candidate_paths"] = []
        if not notes_approved:
            missing["note_candidates"] = True
        path = item["candidate_path"]
        if any(missing.values()):
            outside[path] = missing
        else:
            approved.append(path)
    return dict(knowledge, candidates=items, policy_approved=approved, outside_policy=outside)


def candidates(handoff):
    if "candidates" not in handoff and "item" in handoff:
        fields = ("item", "status", "authorization", "coordinator", "bundle_id", "pr", "member")
        return {handoff["item"]["note_id"]: {key: handoff[key] for key in fields if key in handoff}}
    return handoff.get("candidates", {})


def summarize(task, handoff, rows):
    handoff["candidates"] = rows
    statuses = {entry["status"] for entry in rows.values()}
    if len(statuses) == 1:
        handoff["status"], = statuses
    else:
        handoff["status"] = "partial"
    if all(entry["status"] in ("received", "submitted", "deferred") and entry.get("bundle_id")
           for entry in rows.values()):
        task["editing_released"] = True
    if len(rows) == 1:
        entry, = rows.values()
        for key in ("item", "bundle_id", "pr"):
            if key in entry:
                handoff[key] = entry[key]


def publish(tasks, task, state, details, grant, checkpoint):
    items = details.get("handoff_items")
    if not items:
        return True
    handoff = state.get("handoff")
    decision = grant["decision"] if grant else None
    choice = (decision or {}).get("choice")
    authorized = {entry["note_id"] for entry in (decision or {}).get("candidates", [])}
    if not handoff:
        scoped = sharing_scope(tasks, details)
        enabled = bool(details["central_enabled"] and details["origin"])
        if enabled and scoped["outside_policy"] and choice not in ("once", "persist", "defer"):
            tasks.fail("확정 노트의 공유 승인 범위를 확인하세요.")
        coordinator = (grant or {}).get("selection", {}).get("bundle_coordinator", task["coordinator"])
        rows = {}
        for item in items:
            _, evidence = material(tasks.api, tasks.base, item)
            for path, expected in evidence.items():
                actual = read_file(tasks.api, tasks.base, path, missing=True)
                if actual is not None and actual != expected:
                    tasks.fail("지식 근거 보존 충돌: " + path)
            approval = choice if item["note_id"] in authorized else "policy"
            status = "local" if not enabled else "deferred" if approval == "defer" else "preserved"
            rows[item["note_id"]] = dict(item=item, status=status, authorization=approval if enabled else None,
                                         coordinator=coordinator)
        handoff = dict(targets=scoped["targets"], integrated=state["integrated"], coordinator=coordinator)
        summarize(task, handoff, rows)
        state["handoff"] = handoff
        if choice == "persist":
            state["knowledge"]["decision"] = decision
        checkpoint("submission_pending")
    rows = candidates(handoff)
    if {item["note_id"]: item for item in items} != {key: row["item"] for key, row in rows.items()}:
        tasks.fail("인계할 확정 노트 버전이 변경되었습니다.")
    renewed = [rows[key] for key in authorized if key in rows and rows[key]["status"] == "deferred"]
    if renewed and choice in ("once", "persist"):
        for entry in renewed:
            entry.update(status="preserved", authorization=choice)
        summarize(task, handoff, rows)
        if choice == "persist":
            state["knowledge"]["decision"] = decision
        checkpoint("submission_pending")
    if any(entry["authorization"] == "persist" for entry in rows.values()) and not handoff.get("policy_applied"):
        target = tasks.base / ".jal-harness/submission-policy.json"
        policy = tasks.api.encoded(state["knowledge"]["decision"]["policy"])
        if not target.is_file() or target.read_bytes() != policy:
            tasks.api.atomic_write(target, policy)
        handoff["policy_applied"] = True
        checkpoint("submission_pending")
    if handoff["status"] not in ("submitted", "local"):
        return False
    state["knowledge"]["status"] = "submitted" if handoff["status"] == "submitted" else "preserved_offline"
    return True
