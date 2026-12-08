"""같은 리드가 소유한 제품 PR을 개별 승인으로 병합하고 최종 커밋을 함께 검증한다."""
from goal_runtime import delivery


def members(tasks, data, task, action, argv, default, origin):
    requested = getattr(tasks.args, "with_task", None) or []
    saved = task.get("archive", {}).get("pr_group")
    if not requested and (not saved or action not in ("verify", "integrate")):
        return None
    if requested and action != "integrate":
        tasks.fail("--with-task는 제품 PR의 integrate 단계에서 지정하세요.")
    ids = sorted([task["task_id"], *requested]) if requested else [m["task"] for m in saved]
    if len(ids) < 2 or len(ids) != len(set(ids)):
        tasks.fail("서로 다른 제품 PR 작업을 지정하세요.")
    rows = {r["task_id"]: r for r in data["tasks"]}
    group = []
    for name in ids:
        row = rows.get(name) or {}
        state = row.get("archive", {})
        product = delivery.status(tasks.base, name) if row.get("product_delivery") else None
        if (not product or not origin or product["lead"] != row["coordinator"] or row["coordinator"] != task["coordinator"]
                or product["feature_branch"] != row["branch"] or product["worktree"] != row["worktree"]
                or product.get("repository") != delivery.repository(origin) or product["target_branch"] != default
                or product.get("accepted_sha") != state.get("source") or not state.get("source")
                or product.get("head_sha") != state["source"] or not product.get("number")
                or product.get("ready_intent") or product.get("note_decision") not in ("none", "confirmed")
                or state.get("verify_command") != argv or state.get("origin") != origin or state.get("default") != default
                or state.get("batch") or state.get("state") not in ("accepted", "push_pending")):
            tasks.fail(f"{name}: 같은 리드·대상·검증 명령의 인수된 제품 PR이 필요합니다.")
        group.append(dict(task=name, coordinator=row["coordinator"], repository=product["repository"],
                          target=default, number=product["number"], source=state["source"]))
    for entry in group:
        state = rows[entry["task"]]["archive"]
        if state.get("pr_group", group) != group or (state["state"] == "push_pending" and not state.get("pr_group")):
            tasks.fail("이미 다른 범위로 통합된 PR입니다.")
    return group


def prepare_verify(tasks, data, group, base_head, default, policy):
    rows = {r["task_id"]: r for r in data["tasks"]}
    merges = []
    for entry in group:
        row = rows[entry["task"]]
        state = row["archive"]
        merge = state.get("integrated")
        if (not merge or state["state"] != "push_pending" or state.get("pr_group") != group
                or tasks.stage_actor(row, "verify", policy) != tasks.args.actor
                or delivery.status(tasks.base, entry["task"]).get("merge_sha") != merge
                or not tasks.ancestor(entry["source"], merge) or not tasks.ancestor(merge, base_head)):
            tasks.fail(f"{entry['task']}: 묶음의 모든 PR 병합과 같은 검증 실행자 배정이 필요합니다.")
        merges.append(merge)
    if base_head not in merges or tasks.remote_tip("refs/heads/" + default) != base_head:
        tasks.fail("최종 PR 병합 SHA와 로컬·원격 기본 브랜치가 일치해야 합니다.")
    return merges


def verify(tasks, data, group, argv, head, default):
    rows = {r["task_id"]: r for r in data["tasks"]}
    if not tasks.args.reverify and all(
            rows[m["task"]]["archive"].get("verified_head") == head
            and rows[m["task"]]["archive"].get("verification", {}).get("members") == group for m in group):
        return
    # 검증을 다시 요청하면 이전 성공 기록은 검사 시작 전에 무효화한다.
    for member in group:
        rows[member["task"]]["archive"].pop("verified_head", None)
    tasks.save(data)
    tasks.verify(tasks.base, argv, head)
    if tasks.remote_tip("refs/heads/" + default) != head:
        tasks.fail("묶음 검증 중 원격 기본 브랜치가 변경되었습니다.")
    for member in group:
        name = member["task"]
        product = delivery.status(tasks.base, name)
        proof = dict(owner=name, command=argv, worktree=str(tasks.base), sha=head,
                     exit_code=0, members=group, merge_sha=product["merge_sha"])
        product.update(verified_sha=head, verified_by=tasks.args.actor, verification_evidence=proof)
        delivery.save(product)
        rows[name]["archive"].update(verified_head=head, verification=proof)
    tasks.save(data)
