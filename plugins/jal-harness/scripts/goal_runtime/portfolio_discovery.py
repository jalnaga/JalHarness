"""중앙 등록 목록과 로컬 checkout의 연결 식별자를 대조한다."""
import json
import os
from pathlib import Path
import subprocess
import sys

from . import store
from .plan import GoalError

WORKFLOW = Path(__file__).resolve().parents[1] / "project-workflow.py"


def central_id(value):
    path = Path(value)
    if path.is_dir():
        return json.loads((path / ".jal-harness/central.json").read_text("utf8"))["id"]
    return value


def projects(central):
    command = [sys.executable, "-B", str(WORKFLOW), "projects", "--central", central, "--json"]
    response = subprocess.run(command, capture_output=True, timeout=20,
                              env={**os.environ, "PYTHONIOENCODING": "utf8"})
    if response.returncode:
        raise GoalError("registry_unavailable")
    data = json.loads(response.stdout)
    if data.get("central_id") != central:
        raise GoalError("central_identity_mismatch")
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
