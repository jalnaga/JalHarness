"""종료 시점에 대시보드가 공개할 재사용 검토 자료를 구성한다."""
import json
from pathlib import Path
import re


RESTRICTED = "근거 등록 · 열람 제한"
SENSITIVE = re.compile(
    r"password|secret|credential|token|api[_-]?key|private[_-]?key|gh[pousr]_|github_pat_|sk-|A(?:KIA|SIA)|Bearer\s|Authorization|eyJ[\w-]+\.|xox[baprs]-",
    re.I,
)


def configured_mode(checkout):
    try:
        manifest = json.loads((Path(checkout) / ".jal-harness/project.json").read_bytes())
    except FileNotFoundError:
        return "local"
    except (ValueError, OSError):
        return "unknown"
    if isinstance(manifest, dict):
        mode = manifest.get("knowledge_mode")
        if mode in ("local", "central"):
            return mode
        if mode is None and manifest.get("central_id"):
            return "central"
    return "unknown"


def public_reference(value):
    # 공개 가능한 상대 경로와 선택적인 행 번호만 허용한다. 경로를 열지 않는다.
    if not value:
        return None
    if SENSITIVE.search(value):
        return RESTRICTED
    for token in value.split(" "):
        if (not re.fullmatch(r"[\w-]+(?:[./-][\w-]+)*(?::[0-9]+(?:-[0-9]+)?)?", token)
                or re.search(r"(?:^|/)(?:private|restricted)(?:/|$)", token, re.I)):
            return RESTRICTED
    return value


def restricted_references(state):
    records = list(state.get("notes", []))
    records.extend(reply for note in state.get("notes", []) for reply in note.get("recipients", []))
    records.extend(state.get("observations", []))
    return {record["evidence_ref"] for record in records if record.get("evidence_ref") and
            (record.get("restricted_evidence") or public_reference(record["evidence_ref"]) == RESTRICTED)}


def public_text(body, restricted, placeholder="내용 열람 제한"):
    if any(ref in body for ref in restricted) or re.search(r"(?<![\w-])(?:private|restricted)/", body, re.I):
        return placeholder
    return body


def public_response(body, restricted):
    if SENSITIVE.search(body) or re.search(r"(?<![\w.-])/|\\|://|[A-Za-z]:/|(?:^|\s)~[/\\]", body):
        return "응답 등록 · 열람 제한"
    return public_text(body, restricted, "응답 등록 · 열람 제한")


def protect_sources(rows, restricted):
    # 동결한 후보도 공개 시 같은 규칙을 적용해 이전 버전의 응답을 보호한다.
    for row in rows:
        row["summary"] = public_text(row["summary"], restricted)
        row["conditions"] = [public_text(condition, restricted) for condition in row["conditions"]]
        for source in row["sources"]:
            source["body"] = public_text(source["body"], restricted)
            for reply in source.get("recipients", []):
                reply["response"] = public_response(reply["response"], restricted)
        for index, ref in enumerate(row["evidence"]):
            if any(private in ref for private in restricted):
                row["evidence"][index] = RESTRICTED
        row["evidence"] = list(dict.fromkeys(row["evidence"]))
        if row["evidence"] == [RESTRICTED] and "공개 근거 열람 제한" not in row["reasons"]:
            row["reasons"].append("공개 근거 열람 제한")
            row["status"] = "held"
    return rows


def mentions_conflict(body):
    clean = re.sub(r"(?:상충|반증|불일치)(?:[은는이가]?\s*)(?:없|아니)\w*|\b(?:no|without)\s+(?:known\s+)?conflicts?\b",
                   "", body, flags=re.I)
    return bool(re.search(r"반증|불일치|상충|보류|\b(?:conflicts?|conflicted|refuted|contradiction)\b", clean, re.I))


def summarize(state):
    mode = state.get("knowledge_context", {}).get("mode")
    groups = {}

    def add(body, conditions, source, refs, reasons):
        key = (" ".join(body.split()), tuple(conditions))
        row = groups.setdefault(key, dict(summary=body, conditions=conditions, sources=[],
                                          mode=mode if mode in ("central", "local") else "unknown",
                                          evidence=[], reasons=[]))
        row["sources"].append(source)
        evidence = list(filter(None, map(public_reference, refs)))
        for ref in evidence:
            if ref not in row["evidence"]:
                row["evidence"].append(ref)
        for reason in reasons:
            if reason not in row["reasons"]:
                row["reasons"].append(reason)

    def records(report, field):
        entries = report.get(field)
        return [item for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []

    ignored, applied, conflicts = set(), set(), set()
    for attempt in state.get("attempts", []):
        report = attempt.get("host_receipt", {})
        ignored.update(item["note_id"] for item in records(report, "ignored_notes")
                       if isinstance(item.get("note_id"), str))
        applied.update((item.get("note_id"), attempt.get("task_id")) for item in records(report, "applied_notes")
                       if isinstance(item.get("note_id"), str))
        for conflict in records(report, "conflicts"):
            linked_note = conflict.get("note_id")
            if isinstance(linked_note, str):
                conflicts.add(linked_note)
    for note in state.get("notes", []):
        key = note["note_id"]
        replies = note.get("recipients", [])
        reasons = []
        if key in ignored or any(r.get("status") == "ignored" for r in replies):
            reasons.append("수신 작업에서 미적용")
        responses = [r.get("body", "") for r in replies if (key, r["task_id"]) not in applied]
        for decision in state.get("decisions", []):
            body = decision.get("body", "")
            if decision.get("note_id") == key or re.search(r"(?<![\w-])" + re.escape(key) + r"(?![\w-])", body):
                responses.append(decision.get("response") or body)
        if key in conflicts or any(mentions_conflict(s) for s in responses):
            reasons.append("상충 근거 검토 필요")
        source = dict(id=key, body=note["body"], task=note.get("task_id"),
                      recipients=[dict(task=r["task_id"], response=r.get("body", "")) for r in replies])
        add(note["body"], [], source, [note.get("evidence_ref"), *(r.get("evidence_ref") for r in replies)], reasons)

    observations = state.get("observations", [])
    refuted = {o.get("refutes") for o in observations}
    for obs in observations:
        if obs.get("restricted_evidence"):
            continue
        conditions = [f"{k} = {v}" for k, v in sorted(obs.get("environment", {}).items())]
        if obs.get("target_sha"):
            conditions.append(obs["target_sha"])
        key = obs["observation_id"]
        add(obs["summary"], conditions, dict(id=key, body=obs["summary"], task=obs.get("task_id")),
            [obs.get("evidence_ref")], ["반증 관찰 등록"] if key in refuted else [])
    for row in groups.values():
        if not row["evidence"]:
            row["reasons"].append("근거 없음")
        elif row["evidence"] == [RESTRICTED]:
            row["reasons"].append("공개 근거 열람 제한")
        if row["mode"] == "unknown":
            row["reasons"].append("지식 모드 미확인")
        row["status"] = "held" if row["reasons"] else "candidate"
    return protect_sources(list(groups.values()), restricted_references(state))
