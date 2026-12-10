"""제품별 실행 DB와 Git 관측값으로 조합 검증의 입력을 고정한다."""
from graphlib import TopologicalSorter
import hashlib
import json
from pathlib import Path
import re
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
    local_product = member.get("local_product") is True
    changes.validate("change.merge", request, local_product=local_product)
    delivery = portfolio_delivery.status(checkout, member["goal_id"])
    with store.transaction(store.database_path(checkout), False) as db:
        identity = db.execute("SELECT project_id FROM project").fetchone()[0]
        if delivery.get("error"):
            if local_product:
                raise GoalError("local_delivery_required")
            state = store.current_state(db, member["goal_id"])
            tasks = {task["task_id"] for task in state["tasks"]}
            if member["task_id"] not in tasks or state["lead_generation"] != request["lead_generation"]:
                raise GoalError("project_assignment_changed")
        else:
            pr = delivery.get("product_pr") or {}
            if (member["task_id"] != delivery.get("task", member["goal_id"])
                    or (local_product and (delivery.get("publish_product") is not False or request['pr_id'] is not None))
                    or request["repository"] != delivery["repository"] or request["pr_id"] != pr.get("number")
                    or request["base_sha"] != delivery["base_sha"] or request["head_sha"] != delivery["head_sha"]
                    or ("scope" in member and sorted(member["scope"]) != sorted(delivery["scope"]))):
                raise GoalError("delivery_identity_mismatch")
            generation = delivery.get("lead_generation")
            if store.latest_cursor(db, member["goal_id"]) is not None:
                goal = store.current_state(db, member["goal_id"])
                if goal["lead"] != delivery["lead"] or goal["lead_generation"] != request["lead_generation"]:
                    raise GoalError("project_assignment_changed")
                generation = goal["lead_generation"]
            state = dict(goal_id=member["goal_id"], lead=delivery["lead"], lead_generation=generation,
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


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def intact(row):
    try:
        if "load_path" not in row:
            return True
        path = Path(row["load_path"])
        if "artifact_sha256" in row:
            return digest(path) == row["artifact_sha256"]
        directory = path if path.is_dir() else path.parent
        if changes.git(directory, "rev-parse", "HEAD").decode().strip() != row["source_sha"]:
            return False
        if path.is_file() and changes.git(directory, "ls-files", "--error-unmatch", "--", path.name):
            return not changes.git(directory, "status", "--porcelain", "--", path.name)
        return path.is_dir() and not changes.git(directory, "status", "--porcelain", "--", ".")
    except (OSError, GoalError):
        return False


def sha(value, lengths):
    return isinstance(value, str) and len(value) in lengths and re.fullmatch("[a-f0-9]+", value)


def input_record(row):
    producer, consumer, source = (row.get(k) for k in ("producer", "consumer", "source_sha"))
    if not all(isinstance(key, str) and key for key in (producer, consumer)) or not sha(source, (40, 64)):
        raise GoalError("invalid_dependency_input")
    path = row.get("load_path")
    artifact = row.get("artifact_id")
    checksum = row.get("artifact_sha256")
    if path is not None and (not isinstance(path, str) or not Path(path).is_absolute()):
        raise GoalError("dependency_load_path_must_be_absolute")
    if artifact is not None and (not isinstance(artifact, str) or not artifact):
        raise GoalError("invalid_dependency_artifact")
    if (path is None and artifact is None) or ((artifact is not None or checksum is not None) and not sha(checksum, (64,))):
        raise GoalError("dependency_artifact_hash_required")
    result = dict(producer=producer, consumer=consumer, source_sha=source)
    if path is not None:
        result["load_path"] = str(Path(path).resolve())
    if artifact is not None:
        result["artifact_id"] = artifact
    if checksum is not None:
        result["artifact_sha256"] = checksum
    return result


def dependency_inputs(rows, edges, members):
    if not isinstance(rows, list):
        raise GoalError("invalid_dependency_inputs")
    allowed = {tuple(edge) for edge in edges}
    heads = {m["project_id"]: m["head_sha"] for m in members}
    result = {}
    for raw in rows:
        row = input_record(raw)
        key = (row["producer"], row["consumer"])
        if key not in allowed or key in result or heads[key[0]] != row["source_sha"]:
            raise GoalError("dependency_input_not_bound_to_plan")
        policy = raw.get("reuse")
        if policy is not None:
            if (not isinstance(policy, dict) or policy.get("sha_independent") is not True
                    or policy.get("merge_method") not in ("merge", "fast-forward")
                    or not isinstance(policy.get("external_inputs"), dict) or not policy.get("environment")
                    or not isinstance(policy.get("probe_argv"), list) or not policy["probe_argv"]
                    or not all(isinstance(v, str) and v for v in policy["probe_argv"])
                    or "artifact_sha256" not in row or policy.get("exact_sha_ci")):
                raise GoalError("invalid_dependency_reuse_policy")
            row["reuse"] = policy
        result[key] = row
    return list(result.values())


def observe_inputs(output, expected, *, refreshed=()):
    data = json.loads(output)
    rows = data.get("dependency_observations") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise GoalError("dependency_observations_missing")
    actual = [input_record(raw) for raw in rows]
    by_edge = {(row["producer"], row["consumer"]): row for row in actual}
    if len(by_edge) != len(actual):
        raise GoalError("duplicate_dependency_observation")
    for row in expected:
        key = (row["producer"], row["consumer"])
        observed = by_edge.get(key)
        expected_row = {k: v for k, v in row.items() if k != "reuse"}
        if key[0] in refreshed and "artifact_sha256" in expected_row and observed:
            if "artifact_sha256" not in observed:
                raise GoalError("dependency_artifact_hash_required")
            expected_row["artifact_sha256"] = observed["artifact_sha256"]
        if observed != expected_row:
            raise GoalError("dependency_input_mismatch:" + "->".join(key))
        if not intact(observed):
            raise GoalError("dependency_observation_unconfirmed:" + "->".join(key))
    return actual, data


def verify(members, paths, command, actor, inputs=(), integrated=None, consumer=None):
    if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
        raise GoalError("invalid_verification_command")
    result = dict(actor=actor, command=command, started_at=now(), status="failed", observations={})
    integrated = integrated or {}
    try:
        for member in members:
            key = member["project_id"]
            if key in integrated:
                continue
            record = observe(member, paths[key])
            if record["base_sha"] != member["change"]["base_sha"]:
                raise GoalError("base_changed")
            result["observations"][key] = record
        consumers = {row["consumer"] for row in inputs if row["consumer"] not in integrated}
        selected = consumer or next((m["project_id"] for m in members if m["project_id"] in consumers),
                                    next(iter(result["observations"]), members[0]["project_id"]))
        checkout = result["observations"].get(selected, {}).get("checkout", paths[selected])
        completed = subprocess.run(command, cwd=checkout, capture_output=True,
                                   timeout=900, env=changes.git_env())
        result.update(exit_code=completed.returncode, stdout=completed.stdout[-65536:].decode("utf8", "replace"),
                      stderr=completed.stderr[-65536:].decode("utf8", "replace"))
        if completed.returncode == 0:
            if inputs:
                observations, metadata = observe_inputs(completed.stdout, inputs, refreshed=integrated)
                result["dependency_observations"] = observations
                for field in ("environment", "external_inputs"):
                    if field in metadata:
                        result[field] = metadata[field]
            for member in members:
                key = member["project_id"]
                if key not in integrated and observe(member, paths[key]) != result["observations"][key]:
                    raise GoalError("verification_inputs_changed")
            result["status"] = "passed"
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        result["error"] = str(exc)
    result["finished_at"] = now()
    return result


def approved_merge(path, method, base, source, merged):
    if method == "fast-forward":
        return source == merged
    parents = changes.git(path, "rev-list", "--parents", "-n", "1", merged).decode().split()
    return parents == [merged, base, source]


def equivalent(row, member, merged, paths, proof):
    policy = row.get("reuse")
    if not policy:
        return None
    source, producer, consumer = row["source_sha"], row["producer"], row["consumer"]
    path = paths[producer]
    change = member["change"]
    if not approved_merge(path, policy["merge_method"], change["base_sha"], source, merged):
        return None
    if changes.git(path, "rev-parse", source + "^{tree}") != changes.git(path, "rev-parse", merged + "^{tree}"):
        return None
    if (proof.get("environment") != policy["environment"] or
            proof.get("external_inputs") != policy["external_inputs"]):
        return None
    checkout = proof["observations"][consumer]["checkout"]
    probe = subprocess.run(policy["probe_argv"], cwd=checkout, capture_output=True, timeout=900, env=changes.git_env())
    if probe.returncode:
        return None
    observed, context = observe_inputs(probe.stdout, [dict(row, source_sha=merged)])
    if (context.get("verify_command") != proof["command"] or context.get("environment") != proof["environment"]
            or context.get("external_inputs") != proof["external_inputs"]):
        return None
    return dict(status="reused", source_sha=source, merge_sha=merged,
                reason="approved_merge_tree_and_artifact_match", probe_argv=policy["probe_argv"],
                observation=observed[0], verify_command=proof["command"], environment=context["environment"],
                external_inputs=context["external_inputs"], checked_at=now())
