"""기준 checkout의 로컬 작업 안내를 정본에서 재생성한다."""
from hashlib import sha256
from html import escape
from pathlib import Path
import re

from goal_runtime import portfolio_delivery


HEADER = re.compile(rb"<!-- JalHarness ACTIVE_WORK v1 ([0-9a-f]{64}) (manual|empty) -->\n")
END = b"<!-- /JalHarness ACTIVE_WORK -->\n"
MD_PUNCTUATION = str.maketrans({char: f"&#{ord(char)};" for char in "`[]()|*~\\"})


def checksum(data):
    return sha256(data).hexdigest()


def read_file(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def manual_source(raw):
    if raw is None:
        return None
    header = HEADER.match(raw)
    if header:
        body, end, manual = raw[header.end():].partition(END)
        if end and checksum(body).encode() == header[1]:
            return manual if manual or header[2] == b"manual" else None
    return raw


def value(raw):
    # 등록된 제목이나 경로를 Markdown 명령·링크로 해석하지 않습니다.
    return escape(str(raw or "미확인").replace("\n", " ").replace("\r", " ")).translate(MD_PUNCTUATION)


def projection(rows, manual, backup):
    local = next(row for row in rows if row["project"] == "current")
    project = local.get("registry_id", "current")
    lines = ["# 활성 작업 안내", "", f"- 기준 프로젝트 {value(local['name'])}"]
    if backup:
        lines.extend([f"- 수동 안내 원문 `{value(backup)}`",
                      f"- SHA-256 `{backup.stem}`"])
    if local.get("error") not in (None, "database_missing") or local.get("archive_error"):
        lines.append("- 로컬 상태 조회 오류 · " + value(local.get("archive_error") or local["error"]))
    if local.get("portfolio_error"):
        lines.append("- 포트폴리오 조회 오류 · " + value(local["portfolio_error"]))
    registered = {}
    for item in local.get("work", []):
        branch = item.get("branch") or item.get("delivery", {}).get("feature_branch")
        if branch and item.get("assignment"):
            registered[branch] = item
        lines.extend(["", "## " + value(item["goal_id"]),
                      "- 브랜치 " + value(branch) + " · 담당 " + value(item.get("archive_coordinator") or item.get("lead"))])
        assignment = item.get("assignment", {})
        if assignment.get("conflicts"):
            lines.append("- 배정 확인 필요 · 작업 경로 " + value(item.get("worktree")) +
                         " · 등록 ref " + value(assignment["recorded_ref"]) +
                         " · 관측 ref " + value(assignment["observed_ref"]) +
                         " · " + value(", ".join(assignment["conflicts"])))
        result = item.get("archive") or item.get("last_result") or {}
        if result:
            lines.append("- 마지막 확인 · " + " · ".join(value(result[k]) for k in
                         ("state", "kind", "occurred_at", "integrated", "verified_head", "target_sha", "merge_sha")
                         if result.get(k)))
        for action in item["actions"]:
            lines.append("- " + " · ".join(value(action[k]) for k in ("action", "owner", "reason") if action.get(k)))
        for candidate in item.get("archive", {}).get("pending_candidates", []):
            lines.append("- 지식 제출 대기 · " + value(candidate["candidate_path"]) + " · " + value(candidate["candidate_sha256"]))
    for row in rows:
        for feature in row.get("portfolios", []):
            if project not in (feature["owner_project_id"], feature["storage_project_id"],
                               *(member["project_id"] for member in feature["members"])):
                continue
            lines.extend(["", "## " + value(feature["feature_id"]),
                          "- 포트폴리오 · " + value(feature["merge_status"]) +
                          " · 정본 " + value(feature["storage_project_id"])])
            for member in feature["members"]:
                key = member["project_id"]
                result = feature["merges"][key]
                action = member["next"]
                lines.append("- " + " · ".join(value(part) for part in
                    (key, member["goal_id"], result["merge_sha"] or result["status"],
                     action["action"], action["owner"], action["reason"]) if part))
    if manual is not None:
        lines.extend(["", "## 수동 안내 원문", "",
                      "수동 배정은 실제 작업 경로·Git ref·등록 담당자와 대조해 확인하세요."])
        active = re.split(r"(?m)^#{1,6}\s+종료 기록", manual.decode("utf-8", "replace"), maxsplit=1)[0]
        mentions = set(re.findall(r"(?:refs/heads/)?(feature/[^\s`|·)]+)", active))
        for branch in sorted(mentions):
            item = registered.get(branch)
            if item is None or item["assignment"]["status"] != "matched":
                lines.append("- 수동 안내의 ref 확인 필요 · " + value(branch) + " · 실제 작업 경로와 등록 담당자 확인")
            else:
                lines.append("- 수동 배정의 대조 기준 · " + " · ".join(value(part) for part in
                             (branch, item["archive_coordinator"], item["worktree"])))
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


def rebuild(tasks):
    api, args = tasks.api, tasks.args
    if Path(args.target).resolve() != tasks.base:
        tasks.fail("기준 checkout의 실제 경로를 확인하세요.")
    path = tasks.base / "ACTIVE_WORK.md"
    api.no_symlink_path(path)
    if tasks.git(tasks.base, "ls-files", "--", path.name).stdout:
        tasks.fail("Git이 추적하는 ACTIVE_WORK.md는 로컬 안내로 재생성할 수 없습니다.")
    raw = read_file(path)
    manual = manual_source(raw)
    backup = None
    if manual is not None:
        backup = tasks.common / "jal-harness-active-work" / (checksum(manual) + ".md")
        api.no_symlink_path(backup)
        if read_file(backup) not in (None, manual):
            tasks.fail("수동 작업 안내 백업의 SHA-256이 일치하지 않습니다.")
    rows = portfolio_delivery.dashboard_status(tasks.base)
    body = projection(rows, manual, backup)
    origin = "manual" if manual is not None else "empty"
    output = f"<!-- JalHarness ACTIVE_WORK v1 {checksum(body)} {origin} -->\n".encode() + body + END + (manual or b"")
    plan = api.preview("active-work", dict(checkout=str(tasks.base), path=str(path),
                       before_sha256=None if raw is None else checksum(raw), output_sha256=checksum(output),
                       original_sha256=None if backup is None else backup.stem,
                       original_backup=None if backup is None else str(backup)))
    if not api.require_apply(args, plan):
        return
    if read_file(path) != raw:
        tasks.fail("재생성 중 수동 안내가 바뀌었습니다. 미리보기를 다시 실행하세요.")
    if backup and not backup.is_file():
        api.atomic_write(backup, manual)
    if backup and read_file(backup) != manual:
        tasks.fail("수동 안내를 원본과 대조할 수 없습니다.")
    if output != raw:
        api.atomic_write(path, output)
