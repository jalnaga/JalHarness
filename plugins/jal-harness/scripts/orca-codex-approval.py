#!/usr/bin/env python3
"""Orca 데스크톱의 사용자 입력 영수증과 Codex 원본을 읽기 전용으로 대조한다."""

from contextlib import closing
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
       a.admission_body_json, a.payload_json, a.submitted_at, r.method, r.result_json
FROM journal_submission_attempts AS a
JOIN agent_session_command_receipts AS r
  ON r.session_id = a.session_id AND r.operation_id = a.message_id
WHERE a.session_id = ? AND a.current = 1 AND a.admitted_personal = 1
  AND a.dispatch_state = 'accepted' AND r.status = 'accepted'
  AND r.caller_key = 'desktop-renderer' AND r.method IN ('agentSession.send', 'agentSession.queuedMessageSend')
ORDER BY a.accepted_sequence DESC
"""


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


def client_events(session, allowed):
    journal = Path(os.environ["APPDATA"]) / "Orca" / "agent-session-domain.db"
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        for row in db.execute(CLIENT_RECEIPTS, (session,)):
            body = json.loads(row["admission_body_json"])
            blocks = body.get("blocks", [])
            if len(blocks) != 1 or blocks[0].get("type") != "text" or blocks[0].get("text") not in allowed:
                continue
            text = blocks[0]["text"]
            payload, receipt = json.loads(row["payload_json"]), json.loads(row["result_json"])
            # 진행 중인 턴에 추가한 사용자 입력은 source를 생략할 수 있다.
            # 데스크톱 호출 영수증과 호스트가 표시한 본문은 두 경로에서 모두 필요하다.
            source = payload.get("source", {"kind": "user"})
            if (body.get("typedBy") == {"by": "host"} and body.get("kind") == "message" and body.get("role") == "user"
                    and payload.get("origin") == "client" and isinstance(source, dict) and source.get("kind") == "user"
                    and receipt == dict(kind="journal-row", epoch=row["epoch"], sequence=row["accepted_sequence"])
                    and row["codex_thread_id"] and row["codex_turn_id"]):
                yield dict(row, resolved_at=payload.get("resolvedAt")), text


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


def codex_events(executable, session, identifier, matches):
    hits = runtime(executable, "search", identifier, "--scope", "conversation", "--agent", "codex",
                   "--fresh", "--limit", "30")["hits"]
    threads = {r["codex_thread_id"] for r, _ in matches}
    sources = {
        (hit["sessionId"], hit["source"]["filePath"], hit.get("accountHome"))
        for hit in hits if hit.get("agent") == "codex" and hit.get("sessionId") in threads
        and (hit.get("structuredSession") or {}).get("sessionId") == session
        and (hit.get("source") or {}).get("presence") == "present"
        and not hit.get("accountWslDistro")
    }
    events, echoes = {}, {}
    for thread, filename, account_home in sources:
        path = Path(filename)
        home = Path(account_home) if account_home else Path.home() / ".codex"
        if not path.resolve().is_relative_to((home / "sessions").resolve()) or path.suffix != ".jsonl":
            continue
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
        if not (uuid(session) and session == packet["execution_session"] == os.environ.get("ORCA_AGENT_SESSION_ID")
                and os.environ.get("ORCA_STRUCTURED_SESSION") and os.environ.get("ORCA_AGENT_SESSION_SPAWN_TOKEN")):
            return {}
        agent = runtime(executable, "agent", "show", "orca_session_id:" + session)
        expected = {Path(packet["worktree"]).resolve(), Path.cwd().resolve()}
        if agent.get("orcaSessionId") == session and any(
                p.get("agent") == "codex" and p.get("kind") == "chat" and p.get("hostId") == "local"
                and p.get("state") == "working" and "::" in p["worktreeId"]
                and Path(p["worktreeId"].split("::", 1)[1]).resolve() in expected for p in agent.get("places", [])):
            return dict(status="confirmed", session=session, generation=packet["generation"], request_id=packet["request_id"])
        return {}
    if action not in ("final_approval", "uat_observe"):
        return {}
    session = packet["session"]
    if not uuid(session):
        return {}
    if action == "final_approval":
        identifier = packet["request_id"]
        keyword = f"JalHarness final {identifier} {packet['scope_sha256']}"
        allowed = {f"{keyword} {decision}": decision for decision in ("approve", "defer", "reject")}
    else:
        identifier = packet["run_id"]
        allowed = {f"JalHarness uat {identifier} {packet['source_sha']} {packet['outcome']}": packet["outcome"]}
    matches = list(client_events(session, allowed))
    if not matches:
        return {}
    events = codex_events(executable, session, identifier, matches)
    if len(events) != 1 or (packet.get("event_id") and packet["event_id"] != events[0]["event_id"]):
        return {}
    event = dict(events[0], source="human", session=session)
    if action == "final_approval":
        return dict(event, decision=allowed[event["text"]], **{k: packet[k] for k in (
            "request_id", "scope_sha256", "selection")})
    return dict(event, **{k: packet[k] for k in ("goal_id", "criterion_id", "source_sha", "outcome")})


def main():
    try:
        if len(sys.argv) != 2 or not Path(sys.argv[1]).is_absolute() or Path(sys.argv[1]).suffix.lower() != ".exe":
            raise ValueError("신뢰하는 Orca 실행 파일의 절대 경로가 필요합니다.")
        result = observe(sys.argv[1], json.load(sys.stdin))
    except (KeyError, OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError):
        print("Orca 호스트 요청의 관측 결과를 확인할 수 없습니다.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
