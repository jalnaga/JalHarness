"""기존 조합 기록을 세션 프로젝트의 SQLite 정본으로 옮긴다."""
from pathlib import Path
import json
import sqlite3

from . import portfolio, portfolio_archive, portfolio_discovery, store
from .plan import GoalError, text


def database_identity(path):
    if not path.is_file() or not path.stat().st_size:
        return None
    with store.transaction(path, False) as db:
        return db.execute("SELECT project_id FROM project").fetchone()[0]


def archive_running(state):
    if portfolio.lease_active(state):
        return True
    pending = state.get("native_archive_pending")
    if not pending:
        return False
    directory = Path(pending)
    if (directory / "exit.json").exists():
        return False
    for name, roles in (("process.json", (None,)), ("applying.json", ("caller", "workflow"))):
        path = directory / name
        if not path.is_file():
            continue
        data = portfolio_archive.read(path)
        for role in roles:
            process = data.get(role, {}) if role else data
            if process.get("start") and portfolio_archive.process_identity(process["pid"]) == process["start"]:
                return True
    return False


def transfer(source, destination, state, plan, expected_identity):
    central, feature = state["central_id"], state["feature_id"]
    with store.transaction(source, True) as db:
        db.execute("ATTACH DATABASE ? AS destination", (destination.as_uri() + "?mode=rw",))
        # 파일 두 개의 커밋에는 SQLite의 rollback super-journal이 필요합니다.
        for schema in ("main", "destination"):
            mode = db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
            sync = db.execute(f"PRAGMA {schema}.synchronous").fetchone()[0]
            if mode not in ("delete", "truncate", "persist") or sync < 2:
                raise GoalError("portfolio_atomic_journal_required")
        version = db.execute("PRAGMA destination.user_version").fetchone()[0]
        identity = db.execute("SELECT project_id FROM destination.project").fetchone()[0] if version else None
        if identity != expected_identity:
            raise GoalError("portfolio_destination_changed")
        original = db.execute("SELECT body FROM main.lead_portfolio WHERE central=? AND feature=?", (central, feature)).fetchone()
        if not original or json.loads(original[0]) != state:
            raise GoalError("portfolio_plan_changed")
        store.check_schema(db, True, "destination")
        portfolio.prepare_table(db, "destination")
        target = plan["destination_project"]
        moved = dict(state, storage_project_id=target, previous_storage_project_id=state["owner_project_id"])
        db.execute("INSERT INTO destination.lead_portfolio VALUES (?,?,?)", (central, feature, json.dumps(moved)))
        copied = db.execute("SELECT body FROM destination.lead_portfolio WHERE central=? AND feature=?", (central, feature)).fetchone()
        if json.loads(copied[0]) != moved:
            raise GoalError("portfolio_copy_unconfirmed")
        destination_uuid = db.execute("SELECT project_id FROM destination.project").fetchone()[0]
        db.execute("""CREATE TABLE IF NOT EXISTS main.lead_portfolio_moves (
                       central TEXT, feature TEXT, destination_project TEXT NOT NULL, destination_uuid TEXT NOT NULL,
                       plan TEXT NOT NULL, PRIMARY KEY(central, feature))""")
        # 이전 설치의 INSERT OR REPLACE로 원래 DB에 쓰기 정본이 다시 생기는 것을 막습니다.
        db.execute("""CREATE TRIGGER IF NOT EXISTS main.lead_portfolio_moved
                       BEFORE INSERT ON lead_portfolio WHEN EXISTS (
                         SELECT 1 FROM lead_portfolio_moves WHERE central=NEW.central AND feature=NEW.feature
                       ) BEGIN SELECT RAISE(ABORT, 'portfolio_moved'); END""")
        db.execute("""INSERT INTO main.lead_portfolio_moves VALUES (?,?,?,?,?)""",
                   (central, feature, target, destination_uuid, portfolio_archive.json_digest(plan)))
        db.execute("DELETE FROM main.lead_portfolio WHERE central=? AND feature=?", (central, feature))


def move(central, feature, actor, checkout, *, apply=False, expect_plan=None):
    text(feature)
    text(actor)
    central = portfolio_discovery.central_id(central)
    checkout = Path(checkout).resolve()
    rows = portfolio_discovery.projects(central, local_only=True, checkout=checkout)
    # 같은 잠금으로 기존 portfolio 명령의 계획·검증·게시와 전환을 직렬화합니다.
    with portfolio.portfolio_lock(central, feature):
        paths, features, errors = portfolio.index(central, rows)
        if errors:
            raise GoalError("project_lookup_incomplete")
        if feature not in features:
            raise GoalError("feature_not_found")
        source, state = features[feature]
        if actor != state["actor"]:
            raise GoalError("feature_owner_required")
        target = next((key for key, path in paths.items() if path.resolve() == checkout), None)
        if target is None:
            raise GoalError("session_project_unavailable")
        previous = state.get("previous_storage_project_id")
        if previous:
            if state["storage_project_id"] != target:
                raise GoalError("portfolio_already_moved")
            with store.transaction(store.database_path(paths[previous]), False) as db:
                marker = next((r for r in portfolio.moved_records(db, central) if r["feature"] == feature), None)
            if not marker or apply and marker["plan"] != expect_plan:
                raise GoalError("portfolio_plan_changed")
            return dict(status="already_moved", feature_id=feature, destination_project=target, plan_sha256=marker["plan"])
        destination = store.database_path(checkout)
        if source == destination:
            if apply:
                raise GoalError("portfolio_already_in_session_project")
            return dict(status="already_local", feature_id=feature, destination_project=target)
        if store.database_path(paths[state["owner_project_id"]]) != source:
            raise GoalError("portfolio_source_changed")
        if archive_running(state):
            raise GoalError("archive_stage_running")
        identity = database_identity(destination)
        plan = dict(central_id=central, feature_id=feature, actor=actor, source_database=str(source),
                    source_uuid=database_identity(source), destination_database=str(destination),
                    destination_uuid=identity, destination_project=target,
                    owner_project_id=state["owner_project_id"], owner_goal_id=state["owner_goal_id"],
                    member_goals={m["project_id"]: m["goal_id"] for m in state["members"]},
                    revision=state.get("revision"), state_sha256=portfolio_archive.json_digest(state))
        digest = portfolio_archive.json_digest(plan)
        if apply:
            if digest != expect_plan:
                raise GoalError("portfolio_plan_changed")
            if store.database_path(checkout, create=True) != destination:
                raise GoalError("portfolio_destination_changed")
            transfer(source, destination, state, plan, identity)
        return dict(status="moved" if apply else "preview", plan=plan, plan_sha256=digest)
