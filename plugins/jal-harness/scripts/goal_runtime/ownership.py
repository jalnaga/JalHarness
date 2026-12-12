"""기존 잠금 아래 소유권 정본을 SQL로 옮기고 호환 CLI에 같은 상태를 제공한다."""
import hashlib
import json
import sys
from pathlib import Path

from . import store, workers
from .plan import GoalError


REGISTRY = "jal-harness-task-ownership.json"
DATABASE = "jal-harness-goals.sqlite3"


def migrated(document):
    return document.get("schema_version") == 2 and document.get("authority") == "goal_sql"


def advise_migration(common):
    path = common / REGISTRY
    if path.is_file() and json.loads(path.read_bytes()).get("schema_version") == 1:
        print("ownership_migration_required: 편집 작업을 시작하려면 기준 checkout에서 "
              "project-workflow.py ownership-migrate <base> 미리보기를 확인하고 적용하세요.",
              file=sys.stderr, flush=True)


def active_claims(common):
    database = store.authority(common)
    if not database.exists():
        return []
    with store.transaction(database, False) as db:
        claims = [{key: attempt[key] for key in ("attempt_id", "generation", "task_id", "scope")}
                  for attempt in store.project_attempts(db) if workers.holds_resources(attempt)]
        return sorted(claims, key=lambda claim: (claim["attempt_id"], claim["generation"]))


def check_legacy_start(common, scope):
    claims = active_claims(common)
    for claim in claims:
        if workers.overlaps(scope, claim["scope"]):
            raise GoalError(f"ownership_conflict: 목표 작업 {claim['task_id']}의 편집 범위와 겹칩니다. 범위를 조정한 뒤 task-start를 다시 미리보기 하세요.")
    return claims


def verify_database(db, marker):
    project = db.execute("SELECT project_id FROM project").fetchone()
    if project is None or marker.get("project_id") != project[0] or db.execute("PRAGMA user_version").fetchone()[0] != 2:
        raise GoalError("ownership_recovery_required: SQL 정본과 전환 표식이 일치하지 않습니다. 현재 장부와 백업을 보존하고 같은 프로젝트의 SQL 정본을 복구하세요.")


def compat_read(common, marker):
    with store.transaction(store.authority(common), False) as db:
        verify_database(db, marker)
        row = db.execute("SELECT document FROM compatibility WHERE id=1").fetchone()
        if not row:
            raise GoalError("ownership_recovery_required: SQL 등록 목록이 없습니다. 기존 백업과 SQL 정본을 보존하고 전환 기록을 확인하세요.")
        return json.loads(row[0])


def compat_save(common, data, marker):
    with store.transaction(store.authority(common), True) as db:
        verify_database(db, marker)
        validate_claims(db, data)
        updated = db.execute("UPDATE compatibility SET document=?, writes=writes+1 WHERE id=1",
                             (json.dumps(data),))
        if updated.rowcount != 1:
            raise GoalError("ownership_recovery_required")


def validate_claims(db, document):
    for attempt in store.project_attempts(db):
        if workers.holds_resources(attempt) and any(
            not row.get("editing_released") and workers.overlaps(row["scopes"], attempt["scope"])
            for row in document["tasks"]
        ):
            raise GoalError("ownership_conflict")


def guard_claim(db, common, checkout, request):
    path = common / REGISTRY
    if not path.exists():
        if request["scope"] and (Path(checkout) / ".jal-harness/project.json").is_file():
            raise GoalError("ownership_migration_required")
        return
    registry = json.loads(path.read_bytes())
    if migrated(registry):
        verify_database(db, registry)
        row = db.execute("SELECT document FROM compatibility WHERE id=1").fetchone()
        if not row:
            raise GoalError("ownership_recovery_required")
        registry = json.loads(row[0])
    elif registry.get("schema_version") != 1:
        raise GoalError("unknown_ownership")
    active = [task for task in registry["tasks"] if not task.get("editing_released")]
    if request["scope"]:
        from .delivery import read, ensure_work
        delivery = read(db, request["goal_id"])
        if delivery and Path(checkout).resolve() == Path(delivery["worktree"]):
            ensure_work(delivery)
            owner = next((t for t in active if t["task_id"] == delivery["task"]), None)
            if (owner and owner["coordinator"] == delivery["lead"] and owner["worktree"] == delivery["worktree"]
                    and owner["branch"] == delivery["feature_branch"] and workers.within(request["scope"], owner["scopes"])
                    and not any(workers.overlaps(t["scopes"], request["scope"]) for t in active if t != owner)):
                return
        if not migrated(json.loads(path.read_bytes())):
            raise GoalError("ownership_migration_required")
    if any(workers.overlaps(task["scopes"], request["scope"]) for task in active):
        raise GoalError("ownership_conflict")


def validate(tasks, data):
    if (not isinstance(data, dict) or not isinstance(data.get("tasks"), list)
            or Path(data["base_checkout"]).resolve() != tasks.base):
        tasks.fail("기준 checkout 또는 소유권 문서가 올바르지 않습니다.")
    rows = data["tasks"]
    by_id = {tasks.identifier(row["task_id"]): row for row in rows}
    if (data.get("schema_version") != 1 or len(rows) != len(by_id)
            or len({Path(row["worktree"]).resolve() for row in rows}) != len(rows)
            or len({row["branch"] for row in rows}) != len(rows)):
        tasks.fail("중복 소유자 또는 잘못된 소유권 판본입니다.")
    families = {}
    for row in rows:
        if not isinstance(row["coordinator"], str) or not row["coordinator"].strip() or not isinstance(row["scopes"], list) or not row["scopes"]:
            tasks.fail("소유자와 범위를 확인하세요.")
        for area in row["scopes"]:
            if not isinstance(area, str):
                tasks.fail(f"잘못된 편집 범위가 있습니다: {row['task_id']}")
            tasks.scope(area)
        ancestors = set()
        parent = row.get("parent_task")
        while parent:
            if parent not in by_id or parent == row["task_id"] or parent in ancestors:
                tasks.fail("부모 배정이 일치하지 않습니다.")
            ancestors.add(parent)
            if not workers.within(row["scopes"], by_id[parent]["scopes"]):
                tasks.fail("부모의 범위를 벗어난 배정입니다.")
            parent = by_id[parent].get("parent_task")
        families[row["task_id"]] = ancestors
    for index, row in enumerate(rows):
        for other in rows[:index]:
            if (row["task_id"] not in families[other["task_id"]]
                    and other["task_id"] not in families[row["task_id"]]
                    and not row.get("editing_released") and not other.get("editing_released")
                    and workers.overlaps(row["scopes"], other["scopes"])):
                tasks.fail("겹치는 소유 범위입니다.")


def migrate(tasks):
    exists = tasks.registry.exists()
    document = tasks.api.read_json(tasks.registry) if exists else tasks.read()
    switched = migrated(document)
    original_exists = document.get("original_exists", True) if switched else exists
    if not exists and not (tasks.base / ".jal-harness/project.json").is_file():
        tasks.fail("기존 프로젝트의 소유권 정본을 확인하세요.")
    raw = tasks.registry.read_bytes() if exists else tasks.api.encoded(document)
    if switched:
        digest = document["source_sha256"]
    else:
        digest = hashlib.sha256(raw).hexdigest()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        tasks.fail("소유권 백업 해시를 확인하세요.")
    backup = tasks.common / ("jal-harness-ownership-" + digest + ".bak")
    tasks.api.no_symlink_path(backup)
    source = backup.read_bytes() if switched else raw
    if hashlib.sha256(source).hexdigest() != digest:
        tasks.fail("원본 바이트가 미리보기와 다릅니다.")
    try:
        data = json.loads(source)
        validate(tasks, data)
    except (tasks.api.WorkflowError, ValueError, TypeError, KeyError) as error:
        tasks.fail(f"소유권 장부를 전환할 수 없습니다: {error}. {tasks.registry} 원본을 보존하고 정상 백업의 작업 ID·소유자·범위를 대조한 뒤 다시 미리보기 하세요.")
    rollback = tasks.args.rollback
    print("BACKUP_PATH=" + str(backup))
    plan = tasks.api.preview("ownership-migrate", dict(source=digest, base=str(tasks.base),
                                                       backup=str(backup), original_exists=original_exists, rollback=rollback))
    if not tasks.api.require_apply(tasks.args, plan):
        return
    if rollback and not switched and not backup.is_file():
        tasks.fail("복귀할 SQL 소유권이 없습니다.")
    database = store.authority(tasks.common)
    if switched and not database.is_file():
        tasks.fail("SQL 정본이 없어 백업만으로는 복구할 수 없습니다.")
    if not backup.exists():
        tasks.api.atomic_write(backup, source)
    if backup.read_bytes() != source:
        tasks.fail("기존 백업이 원본과 다릅니다.")
    marker = dict(schema_version=2, authority="goal_sql", base_checkout=str(tasks.base),
                  source_sha256=digest, original_exists=original_exists)
    database = store.authority(tasks.common, create=True)
    with store.transaction(database, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS compatibility
                      (id INTEGER PRIMARY KEY CHECK(id=1), source TEXT, document TEXT,
                       writes INTEGER, initial_events INTEGER)""")
        current = db.execute("SELECT * FROM compatibility WHERE id=1").fetchone()
        count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        marker["project_id"] = db.execute("SELECT project_id FROM project").fetchone()[0]
        if switched:
            verify_database(db, document)
            if not current or current["source"] != digest:
                tasks.fail("SQL 정본과 승인한 백업이 다릅니다.")
        if rollback:
            if current and (current["writes"] or current["initial_events"] != count):
                tasks.fail("새 SQL 쓰기가 있어 순방향 복구가 필요합니다.")
            if switched:
                if original_exists:
                    tasks.api.atomic_write(tasks.registry, source)
                else:
                    tasks.registry.unlink()
            db.execute("DELETE FROM compatibility")
            db.execute("PRAGMA user_version=1")
        elif not switched:
            validate_claims(db, data)
            db.execute("INSERT OR REPLACE INTO compatibility VALUES(1,?,?,0,?)",
                       (digest, source.decode("utf-8"), count))
            db.execute("PRAGMA user_version=2")
    # SQL 준비·구버전 목표 CLI 차단 후 JSON을 원자 교체한다. 그 전에는 기존 파일이 정본이다.
    if not rollback and not switched:
        tasks.api.atomic_write(tasks.registry, tasks.api.encoded(marker))
