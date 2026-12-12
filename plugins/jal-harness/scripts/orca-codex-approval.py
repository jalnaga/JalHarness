#!/usr/bin/env python3
"""Orca 데스크톱의 사용자 입력 영수증과 제공자 원본을 읽기 전용으로 대조한다."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from uuid import UUID

CLIENT_RECEIPTS = """
SELECT a.epoch, a.message_id, a.accepted_sequence, a.codex_thread_id, a.codex_turn_id,
       a.admission_body_json, a.payload_json, a.submitted_at, a.item_id, a.submitted_sequence,
       a.facts_json, r.method, r.result_json
FROM journal_submission_attempts AS a
JOIN agent_session_command_receipts AS r
  ON r.session_id = a.session_id AND r.operation_id = a.message_id
WHERE a.session_id = ? AND a.current = 1 AND a.admitted_personal = 1
  AND a.dispatch_state = 'accepted' AND r.status = 'accepted'
  AND r.caller_key = 'desktop-renderer' AND r.method IN ('agentSession.send', 'agentSession.queuedMessageSend')
ORDER BY a.accepted_sequence DESC
"""
VISIBLE_MESSAGES = """
SELECT item_id, sequence, payload_json FROM journal_items
WHERE session_id = ? AND epoch = ? AND kind = 'message' AND message_role = ?
  AND hidden = 0 AND root = 1 AND subagent_row = 0
"""
SCOPE_MARKER = re.compile(r"^JalHarness final [0-9a-f-]{36} [0-9a-f]{64}$", re.MULTILINE)


def uuid(value):
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def runtime_reply(executable, *args):
    output = subprocess.run([executable, *args, "--json"], check=True, capture_output=True, timeout=12)
    reply = json.loads(output.stdout)
    if reply.get("ok") is not True:
        raise ValueError("Orca 런타임 응답을 확인할 수 없습니다.")
    return reply


def runtime(executable, *args):
    return runtime_reply(executable, *args)["result"]


def message_text(body, role):
    if body.get("kind") != "message" or body.get("role") != role:
        return None
    blocks = body.get("blocks", [])
    if len(blocks) == 1 and blocks[0].get("type") == "text" and isinstance(blocks[0].get("text"), str):
        return blocks[0]["text"]
    return None


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def shown_scope(db, session, row, packet, keyword):
    # 입력이 접수되기 전에 같은 대화에 표시된 마지막 확인 범위를 대조한다.
    if type(row["submitted_sequence"]) is not int:
        return False
    prior = db.execute(VISIBLE_MESSAGES + " AND sequence < ? ORDER BY sequence DESC LIMIT 1",
                       (session, row["epoch"], "user", row["submitted_sequence"])).fetchone()
    visible = db.execute(VISIBLE_MESSAGES + " AND sequence > ? AND sequence < ? ORDER BY sequence DESC",
                         (session, row["epoch"], "assistant", prior["sequence"] if prior else -1,
                          row["submitted_sequence"]))
    confirmed = False
    for _, _, payload in visible:
        body = json.loads(payload).get("body", {})
        blocks = body.get("blocks", [])
        text = "\n".join(block["text"] for block in blocks if block.get("type") == "text")
        if not text.strip():
            continue
        markers = SCOPE_MARKER.findall(text)
        if not markers and confirmed:
            continue
        if markers != [keyword] or body.get("kind") != "message" or body.get("role") != "assistant":
            return False
        raw = text.partition(keyword)[2].strip()
        if raw.startswith("```json\n"):
            raw, separator, remaining = raw.removeprefix("```json\n").partition("\n```")
            if not separator or remaining.strip():
                return False
        try:
            visible_scope = json.loads(raw)
        except ValueError:
            return False
        expected = {key: packet[key] for key in ("scope", "selection", "decision")}
        if encoded(visible_scope) == encoded(expected):
            confirmed = True
            continue
        # 조합의 각 저장소 범위에 선택과 결정이 이미 들어 있는 표시 형식이다.
        projects = packet["scope"].get("projects")
        if (encoded(visible_scope) != encoded(packet["scope"]) or not isinstance(projects, dict)
                or packet["decision"] is not None or encoded(packet["selection"]) != encoded({
                    key: value["selection"] for key, value in projects.items()})):
            return False
        confirmed = True
    return confirmed


def client_events(session, family, allowed, packet, keyword):
    journal = Path(os.environ["APPDATA"]) / "Orca" / "agent-session-domain.db"
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        thread = None
        if family == "claude":
            records = db.execute("SELECT record_json FROM agent_session_records WHERE session_id = ?",
                                 (session,)).fetchall()
            if len(records) != 1:
                return
            record = json.loads(records[0][0])
            handles = record.get("providerHandleChain", [])
            handle = handles[-1].get("handle", {}) if handles else {}
            thread = handle.get("sessionId")
            if record.get("provider") != family or handle.get("provider") != family or not uuid(thread):
                return
        for row in db.execute(CLIENT_RECEIPTS, (session,)):
            body = json.loads(row["admission_body_json"])
            text = message_text(body, "user")
            if text not in allowed:
                continue
            payload, receipt = json.loads(row["payload_json"]), json.loads(row["result_json"])
            # 진행 중인 턴에 추가한 사용자 입력은 source를 생략할 수 있다.
            source = payload.get("source", {"kind": "user"})
            if (payload.get("origin") != "client" or not isinstance(source, dict) or source.get("kind") != "user"
                    or receipt != dict(kind="journal-row", epoch=row["epoch"], sequence=row["accepted_sequence"])):
                continue
            natural = not text.startswith(keyword + " ")
            if family == "codex":
                if body.get("typedBy") != {"by": "host"} or not (row["codex_thread_id"] and row["codex_turn_id"]):
                    continue
            if family == "claude" or natural:
                items = db.execute(VISIBLE_MESSAGES + " AND item_id = ?",
                                   (session, row["epoch"], "user", row["item_id"])).fetchall()
                if (len(items) != 1 or type(row["submitted_sequence"]) is not int
                        or items[0]["sequence"] <= row["submitted_sequence"]
                        or json.loads(items[0]["payload_json"]).get("body") != body):
                    continue
            if natural and not shown_scope(db, session, row, packet, keyword):
                continue
            provider_event = None
            if family == "claude":
                provider_id = payload.get("providerItemId", "").split(":")
                facts = json.loads(row["facts_json"])
                admission = facts.get("admission", {})
                submitted_handle = admission.get("providerHandle") or {}
                admitted = (admission.get("sourceKind") == "user" if row["method"] == "agentSession.send" else
                            admission.get("sourceKind") in (None, "user")
                            and facts.get("presentationMember") is True and facts.get("normalizedHandOff") is True)
                if (body.get("typedBy") not in (None, {"by": "host"}) or provider_id[:2] != [family, thread]
                        or len(provider_id) != 3 or not uuid(provider_id[-1])
                        or admission.get("origin") != "client" or not admitted
                        or (submitted_handle.get("kind") == family and submitted_handle.get("sessionId") != thread)):
                    continue
                provider_event = provider_id[-1]
            yield dict(row, resolved_at=payload.get("resolvedAt"), claude_thread=thread,
                       claude_event=provider_event), text


def response_echo(data, row, text):
    # 일반 전송과 대기열 전송 모두 Codex client_id 없이 기록될 수 있다.
    # 데스크톱 영수증이 가리키는 턴과 인계 시간 안에서 일치한 원본만 사용한다.
    if (row["method"] not in ("agentSession.send", "agentSession.queuedMessageSend") or data.get("type") != "message"
            or data.get("role") != "user"
            or data.get("content") != [{"type": "input_text", "text": text}]):
        return False
    metadata = data.get("internal_chat_message_metadata_passthrough") or {}
    created = metadata.get("create_time")
    return (metadata.get("turn_id") == row["codex_turn_id"]
            and metadata.get("content_item_kinds") == ["user.text"]
            and metadata.get("content_item_metadata") == [{"provenance": {"type": "user"}}]
            and type(created) in (int, float) and type(row["resolved_at"]) is int
            and row["submitted_at"] <= created * 1000 <= row["resolved_at"])


def transcript_sources(executable, session, identifier, family, threads, directory):
    hits = runtime(executable, "search", identifier, "--scope", "conversation", "--agent", family,
                   "--fresh", "--limit", "30", "--environment", "local")["hits"]
    sources = {
        (hit["sessionId"], hit["source"]["filePath"], hit.get("accountHome"))
        for hit in hits if hit.get("agent") == family and hit.get("sessionId") in threads
        and (hit.get("structuredSession") or {}).get("sessionId") == session
        and (hit.get("source") or {}).get("presence") == "present"
        and not hit.get("accountWslDistro")
    }
    for thread, filename, account_home in sources:
        path = Path(filename)
        home = Path(account_home) if account_home else Path.home() / ("." + family)
        if path.is_absolute() and path.resolve().is_relative_to((home / directory).resolve()) and path.suffix == ".jsonl":
            yield thread, path.resolve()


def codex_events(executable, session, identifier, matches):
    threads = {r["codex_thread_id"] for r, _ in matches}
    events, echoes = {}, {}
    for thread, path in set(transcript_sources(executable, session, identifier, "codex", threads, "sessions")):
        matching = {row["message_id"]: (row, text) for row, text in matches if row["codex_thread_id"] == thread}
        with path.open("rb") as stream:
            meta = json.loads(stream.readline())
            if meta.get("type") != "session_meta" or meta.get("payload", {}).get("id") != thread:
                continue
            for raw in stream:
                # 실행 중인 Codex가 아직 쓰는 마지막 줄은 다음 조회에서 확인한다.
                if not raw.endswith(b"\n"):
                    break
                event = json.loads(raw)
                data = event.get("payload", {})
                if event.get("type") == "response_item" and str(data.get("id", "")).startswith("msg_"):
                    if uuid(data["id"].removeprefix("msg_")):
                        for row, text in matching.values():
                            if response_echo(data, row, text):
                                echoes.setdefault(row["message_id"], []).append(dict(
                                    event_id=data["id"], host_message_id=row["message_id"], thread_id=thread,
                                    turn_id=row["codex_turn_id"], text=text))
                    continue
                if event.get("type") != "event_msg" or data.get("type") != "item_completed":
                    continue
                item = data.get("item", {})
                if item.get("type") != "userMessage" or item.get("client_id") not in matching or not uuid(item.get("id")):
                    continue
                row, text = matching[item["client_id"]]
                content = item.get("content", [])
                if (len(content) == 1 and content[0].get("type") == "text" and content[0].get("text") == text
                        and data.get("thread_id") == thread and data.get("turn_id") == row["codex_turn_id"]):
                    events.setdefault(row["message_id"], []).append(dict(
                        event_id=item["id"], host_message_id=row["message_id"], thread_id=thread,
                        turn_id=data["turn_id"], text=text))
    for message, records in echoes.items():
        events.setdefault(message, records)
    return [record for records in events.values() for record in records]


def claude_events(executable, session, identifier, matches):
    threads = {row["claude_thread"] for row, _ in matches}
    for thread, path in set(transcript_sources(executable, session, identifier, "claude", threads, "projects")):
        if path.name != thread + ".jsonl":
            continue
        matching = {}
        for row, text in matches:
            if row["claude_thread"] == thread:
                matching.setdefault(row["claude_event"], []).append((row, text))
        with path.open("rb") as stream:
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                event = json.loads(raw)
                if (event.get("type") != "user" or event.get("sessionId") != thread
                        or event.get("isSidechain") is not False or event.get("isMeta")):
                    continue
                body = event.get("message", {})
                for row, text in matching.get(event.get("uuid"), []):
                    if (body.get("role") == "user" and body.get("content") in (
                            text, [{"type": "text", "text": text}])):
                        yield dict(event_id=event["uuid"], host_message_id=row["message_id"], thread_id=thread, text=text)


def local_agent(executable, session):
    identifier = session.removeprefix("orca_session_id:")
    if not uuid(identifier):
        return None, []
    agent = runtime(executable, "agent", "show", "orca_session_id:" + identifier, "--environment", "local")
    if agent.get("orcaSessionId") != identifier:
        return identifier, []
    return identifier, [place for place in agent.get("places", [])
                        if place.get("kind") == "chat" and place.get("hostId") == "local"
                        and place.get("agent") in ("codex", "claude")]


def working_session(executable, session, paths):
    identifier = session.removeprefix("orca_session_id:")
    if (identifier != os.environ.get("ORCA_AGENT_SESSION_ID", "").removeprefix("orca_session_id:")
            or not all(os.environ.get(name) for name in ("ORCA_STRUCTURED_SESSION", "ORCA_AGENT_SESSION_SPAWN_TOKEN"))):
        return False
    _, places = local_agent(executable, session)
    expected = {Path(path).resolve() for path in paths}
    return any(place.get("state") == "working" and "::" in place.get("worktreeId", "")
               and Path(place["worktreeId"].split("::", 1)[1]).resolve() in expected for place in places)


def approval_instructions(packet):
    scope = packet.get("scope")
    if not isinstance(scope, dict) or not uuid(packet["request_id"]):
        return {}
    shown = {key: packet[key] for key in ("scope", "selection", "decision")}
    if hashlib.sha256(encoded(shown)).hexdigest() != packet["scope_sha256"]:
        return {}
    replies = {"전부 진행해": "approve", "전부 진행해줘": "approve", "전부 진행해 주세요": "approve"}
    scopes = [entry["scope"] for entry in scope["projects"].values()] if "projects" in scope else [scope]
    if scopes and all({"integrate", "publish"} <= set(item["stages"])
                      and item.get("push_ref") == item["target_ref"] == "refs/heads/master" for item in scopes):
        directive = "마스터에 병합하고 원격 푸시하고 아카이빙 해줘"
        for prefix in ("", "작동하네. 서밋했어. "):
            for ending in ("", "."):
                replies[prefix + directive + ending] = "approve"
    return replies


def cleanup_location(packet, base):
    cleanup = packet["cleanup"]
    if (cleanup["retain"] is not False or cleanup["remote_delete"] is not False
            or cleanup["auxiliary"] != [] or cleanup["subordinate_branches"] != []):
        return None
    approved = cleanup["worktree"]
    current = packet.get("current_worktree", approved)
    original, path = Path(approved["path"]), Path(current["path"])
    branch, head = cleanup["local_branch"], approved["local_tip"]
    if (approved["exists"] is not True or current["exists"] is not True or current["local_tip"] != head
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head or "")
            or not branch.startswith("refs/heads/")
            or not original.is_absolute() or not path.is_absolute()
            or path != path.resolve(strict=True) or not path.is_dir()
            or base.is_relative_to(path)):
        return None
    if path != original and (path.parent != original.parent or original.exists() or original.is_symlink()
                             or not re.fullmatch(r"\.jal-clean-[a-f0-9]{32}", path.name)):
        return None
    for receipt, expected in ((approved, original), (current, path)):
        rows = receipt["checkouts"]
        if (len(rows) != 1 or set(rows[0]) != {"worktree", "branch", "HEAD"}
                or Path(rows[0]["worktree"]) != expected or rows[0]["branch"] != branch or rows[0]["HEAD"] != head):
            return None
    result = subprocess.run(["git", "-C", base, "worktree", "list", "--porcelain", "-z"],
                            check=True, capture_output=True, timeout=5)
    rows = [dict(part.partition(" ")[::2] for part in block.split("\0") if part)
            for block in result.stdout.decode("utf-8").split("\0\0") if block]
    related = [row for row in rows if row.get("branch") == branch
               or Path(row["worktree"]).resolve().is_relative_to(path)]
    if (len(related) != 1 or set(related[0]) != {"worktree", "branch", "HEAD"}
            or Path(related[0]["worktree"]) != path or related[0]["branch"] != branch or related[0]["HEAD"] != head):
        return None
    return path, branch, head


def idle_worktree(executable, packet):
    from goal_runtime.windows_cleanup import tree_is_idle

    base = Path.cwd().resolve()
    location = cleanup_location(packet, base)
    if location is None:
        return False
    path, branch, head = location

    def local(*args):
        return runtime_reply(executable, *args, "--environment", "local")

    work = local("worktree", "show", "--worktree", "path:" + path.as_posix())
    anchor = local("worktree", "show", "--worktree", "path:" + base.as_posix())
    target, project = work["result"]["worktree"], anchor["result"]["worktree"]
    runtime_id = work["_meta"]["runtimeId"]
    identity = target["identity"]
    selector = "identity:" + identity["key"]
    if (not uuid(runtime_id) or anchor["_meta"]["runtimeId"] != runtime_id
            or target["hostId"] != "local" or project["hostId"] != "local"
            or identity["executionHostId"] != "local" or target["repoId"] != project["repoId"]
            or Path(target["path"]) != path or Path(project["path"]) != base
            or target["branch"] != branch or target["head"] != head
            or target["isMainWorktree"] is not False or project["isMainWorktree"] is not True
            or target["isBare"] is not False or target["childWorktreeIds"] != []
            or target["address"]["worktree"] != selector or target["address"]["environment"] != "local"
            or not tree_is_idle(path)):
        return False

    for command, records in (("agent", "agents"), ("terminal", "terminals")):
        reply = local(command, "list", "--worktree", selector)
        observed = reply["result"]
        if (reply["_meta"]["runtimeId"] != runtime_id or observed["truncated"] is not False
                or observed["hostScope"] != {"hostIds": ["local"], "omittedHostIds": []}
                or observed[records] != [] or (command == "terminal" and observed["totalCount"] != 0)):
            return False
    return True


def observe(executable, packet):
    action = packet["action"]
    if action == "cleanup_observe":
        if uuid(packet["request_id"]) and idle_worktree(executable, packet):
            return dict(status="confirmed", request_id=packet["request_id"], cleanup=packet["cleanup"], idle=True)
        return {}
    if action == "lead_execution":
        session = packet["lead"]
        identifier = session.removeprefix("orca_session_id:")
        if (identifier == (packet["execution_session"] or "").removeprefix("orca_session_id:")
                and working_session(executable, session, (packet["worktree"], Path.cwd()))):
            return dict(status="confirmed", session=session, generation=packet["generation"], request_id=packet["request_id"])
        return {}
    if action == "stage_execution":
        paths = (packet["worktree"],) if packet["role"] == "accept" else (packet["worktree"], packet["checkout"])
        if working_session(executable, packet["session"], paths):
            return dict(status="confirmed", **{key: packet[key] for key in (
                "session", "role", "task", "checkout", "worktree", "head")})
        return {}
    if action not in ("final_approval", "uat_observe"):
        return {}
    session = packet["session"]
    _, places = local_agent(executable, session)
    families = {place["agent"] for place in places}
    if len(families) != 1:
        return {}
    family = families.pop()
    if action == "final_approval":
        identifier = packet["request_id"]
        keyword = f"JalHarness final {identifier} {packet['scope_sha256']}"
        allowed = approval_instructions(packet) | {f"{keyword} {decision}": decision
                                                   for decision in ("approve", "defer", "reject")}
    else:
        identifier = packet["run_id"]
        keyword = f"JalHarness uat {identifier} {packet['source_sha']}"
        allowed = {f"{keyword} {packet['outcome']}": packet["outcome"]}
    journal_session = session.removeprefix("orca_session_id:")
    matches = list(client_events(journal_session, family, allowed, packet, keyword))
    if not matches or len({row["message_id"] for row, _ in matches}) != len(matches):
        return {}
    events = (codex_events(executable, journal_session, identifier, matches) if family == "codex"
              else list(claude_events(executable, journal_session, identifier, matches)))
    if len(events) != 1 or (packet.get("event_id") and packet["event_id"] != events[0]["event_id"]):
        return {}
    event = dict(events[0], source="human", session=session)
    if action == "final_approval":
        return dict(event, decision=allowed[event["text"]], **{k: packet[k] for k in (
            "request_id", "scope_sha256", "selection")})
    return dict(event, **{k: packet[k] for k in ("goal_id", "criterion_id", "source_sha", "outcome")})


def main():
    try:
        if (sys.argv[2:] not in ([], ["--current-orca"]) or len(sys.argv) < 2
                or not Path(sys.argv[1]).is_absolute() or Path(sys.argv[1]).suffix.lower() != ".exe"):
            raise ValueError("신뢰하는 Orca 실행 파일의 절대 경로가 필요합니다.")
        packet = json.loads(sys.stdin.buffer.read())
        if sys.argv[2:] and packet["action"] in ("final_approval", "uat_observe"):
            current = os.environ.get("ORCA_AGENT_SESSION_ID", "").removeprefix("orca_session_id:")
            if not uuid(current) or packet["session"].removeprefix("orca_session_id:") != current:
                raise ValueError("등록된 사용자 대화에서 같은 요청을 조회하세요.")
        result = observe(sys.argv[1], packet)
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError):
        print("Orca 호스트 요청의 관측 결과를 확인할 수 없습니다.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
