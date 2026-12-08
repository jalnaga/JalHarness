"""제품별 실행 DB와 Git 관측값으로 조합 검증의 입력을 고정한다."""
from graphlib import TopologicalSorter
import subprocess

from . import changes, store, portfolio_delivery
from .plan import GoalError
from .workers import now


def ordered_members(members, dependencies):
    by_id = {m["project_id"]: m for m in members}
    if not members or len(by_id) != len(members):
        raise GoalError("invalid_members")
    graph = TopologicalSorter({key: set() for key in sorted(by_id)})
    for before, after in dependencies:
        if before not in by_id or after not in by_id:
            raise GoalError("unknown_dependency")
        graph.add(after, before)
    return [by_id[key] for key in graph.static_order()]


def observe(member, checkout):
    request = member["change"]
    changes.validate("change.merge", request)
    delivery = portfolio_delivery.status(checkout, member["goal_id"])
    with store.transaction(store.database_path(checkout), False) as db:
        identity = db.execute("SELECT project_id FROM project").fetchone()[0]
        if delivery.get("error"):
            state = store.current_state(db, member["goal_id"])
            tasks = {task["task_id"] for task in state["tasks"]}
            if member["task_id"] not in tasks or state["lead_generation"] != request["lead_generation"]:
                raise GoalError("project_assignment_changed")
        else:
            pr = delivery.get("product_pr") or {}
            if (member["task_id"] != delivery.get("task", member["goal_id"])
                    or request["repository"] != delivery["repository"] or request["pr_id"] != pr.get("number")
                    or request["base_sha"] != delivery["base_sha"] or request["head_sha"] != delivery["head_sha"]):
                raise GoalError("delivery_identity_mismatch")
            state = dict(goal_id=member["goal_id"], lead=delivery["lead"], lead_generation=delivery.get("lead_generation"),
                         target_ref="refs/heads/" + delivery["target_branch"])
    if (request["goal_id"] != state["goal_id"] or request["task_id"] != member["task_id"]
            or request["actor"] != member["lead"] or state["lead"] != member["lead"]
            or request["target_ref"] != state["target_ref"]):
        raise GoalError("project_assignment_changed")
    checkout = portfolio_delivery.worktree(member, checkout, delivery)
    head = changes.tip(checkout, member["head_ref"])
    if head != request["head_sha"] or head != member["head_sha"]:
        raise GoalError("head_changed")
    if changes.git(checkout, "symbolic-ref", "HEAD").decode().strip() != member["head_ref"]:
        raise GoalError("checkout_branch_changed")
    if changes.git(checkout, "rev-parse", "HEAD").decode().strip() != head:
        raise GoalError("checkout_changed")
    if changes.git(checkout, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"):
        raise GoalError("checkout_dirty")
    return dict(project_id=identity, checkout=str(checkout.resolve()), repository=request["repository"],
                goal_id=state["goal_id"], task_id=member["task_id"], head_ref=member["head_ref"],
                base_ref=state["target_ref"], head_sha=head, base_sha=changes.tip(checkout, state["target_ref"]),
                lead=state["lead"], lead_generation=state["lead_generation"], version=member.get("version"))


def verify(members, paths, command, actor):
    if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
        raise GoalError("invalid_verification_command")
    result = dict(actor=actor, command=command, started_at=now(), status="failed", observations={})
    try:
        for member in members:
            key = member["project_id"]
            record = observe(member, paths[key])
            if record["base_sha"] != member["change"]["base_sha"]:
                raise GoalError("base_changed")
            result["observations"][key] = record
        completed = subprocess.run(command, cwd=result["observations"][members[0]["project_id"]]["checkout"], capture_output=True,
                                   timeout=900, env=changes.git_env())
        result.update(exit_code=completed.returncode, stdout=completed.stdout[-65536:].decode("utf8", "replace"),
                      stderr=completed.stderr[-65536:].decode("utf8", "replace"))
        if completed.returncode == 0:
            for member in members:
                key = member["project_id"]
                if observe(member, paths[key]) != result["observations"][key]:
                    raise GoalError("verification_inputs_changed")
            result["status"] = "passed"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result["error"] = str(exc)
    result["finished_at"] = now()
    return result
