"""목표 요청의 필드와 계획 그래프를 검증한다."""

from graphlib import CycleError, TopologicalSorter
import json


class GoalError(ValueError):
    """CLI 응답으로 전달할 도메인 오류 코드."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.details = details


DELIVERY_TEST_ROLES = ("tester", "test")
DELIVERY_PLAN_HOSTS = ("claude", "codex", "orca")


def validate_delivery_plan(tasks, edges):
    from .workers import overlaps

    active = [task for task in tasks if task["status"] != "cancelled"]
    parents = {task["task_id"]: set() for task in active}
    for edge in edges:
        before, after = edge["predecessor"], edge["successor"]
        if before in parents and after in parents:
            parents[after].add(before)

    def precedes(before, after):
        return before in parents[after] or any(precedes(before, parent) for parent in parents[after])

    for task in active:
        role, scope = task.get("role"), task["scope"]
        if (role not in ("research", "implement", "accept", *DELIVERY_TEST_ROLES)
                or (role in ("research", "accept") and scope) or (role == "implement" and not scope)):
            raise GoalError("invalid_delivery_role")
        if role != "implement":
            continue
        key = task["task_id"]
        testers = [row for row in active if row.get("role") in DELIVERY_TEST_ROLES and precedes(row["task_id"], key)]
        if any(overlaps(row["scope"], scope) for row in testers):
            raise GoalError("overlapping_protected_tests")


def fields(value, required, optional=(), *, location=None):
    if not isinstance(value, dict):
        if location is None:
            raise GoalError("invalid_request", expected="필드 이름과 값이 있는 JSON 객체",
                            correction="요청을 연산의 필드에 맞는 JSON 객체로 전달하세요.")
        raise GoalError(f"expected_object:{location}")
    if not set(required) <= value.keys() <= set(required).union(optional):
        extra = sorted(value.keys() - set(required) - set(optional))
        missing = sorted(set(required) - value.keys())
        if location is None:
            raise GoalError("invalid_request", missing_fields=missing, unexpected_fields=extra,
                            expected="연산에 필요한 필수 필드와 지원하는 선택 필드",
                            correction="연산의 --help에서 필수 필드와 타입을 확인하세요.")
        raise GoalError(f"invalid_plan_fields:{location}:unexpected={json.dumps(extra)[:240]}, missing={json.dumps(missing)}")


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise GoalError("invalid_request")
    # JSON 이스케이프로 들어온 고립 서로게이트도 저장 전에 거부한다.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise GoalError("invalid_request") from None


def integer(value, minimum=0):
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise GoalError("invalid_request")


def array(value):
    if not isinstance(value, list):
        raise GoalError("invalid_request")
    return value


def verification_argv(value):
    if not isinstance(value, list) or not value:
        raise GoalError("invalid_verification_argv")
    for argument in value:
        if not isinstance(argument, str) or "\0" in argument:
            raise GoalError("invalid_verification_argv")
        try:
            argument.encode("utf-8")
        except UnicodeEncodeError:
            raise GoalError("invalid_verification_argv") from None
    if not value[0].strip():
        raise GoalError("invalid_verification_argv")
    return value


def scope(paths):
    for path in array(paths):
        text(path)


def unique(seen, key):
    if key in seen:
        raise GoalError("invalid_request")
    seen.add(key)


def criteria(records):
    seen = set()
    for row in array(records):
        fields(row, ("criterion_id", "method", "required", "evidence_ref"))
        for key in ("criterion_id", "method", "evidence_ref"):
            text(row[key])
        if type(row["required"]) is not bool:
            raise GoalError("invalid_request")
        unique(seen, row["criterion_id"])


def plan_graph(tasks, dependencies):
    seen = set()
    cancelled = set()
    graph = TopologicalSorter()
    for index, row in enumerate(array(tasks)):
        location = f"tasks[{index}]"
        details = ("name", "deliverable", "verification", "role", "complexity", "pr_unit", "model", "effort")
        fields(row, ("task_id", "scope", "priority", "status"),
               (*details, "verification_argv", "workspace", "project_checks", "notice_task"), location=location)
        task_id = row["task_id"]
        text(task_id)
        if "effort" in row and "model" not in row:
            raise GoalError(f"model_required:{task_id}")
        if "verification_argv" in row:
            try:
                verification_argv(row["verification_argv"])
            except GoalError as exc:
                raise GoalError(f"{exc}:{location}.verification_argv") from exc
        if row.get("workspace", "shared") not in ("shared", "separate"):
            raise GoalError("invalid_workspace_mode")
        if "notice_task" in row:
            text(row["notice_task"])
            if row["scope"] or row.get("role") != "accept":
                raise GoalError("invalid_notice_recheck")
        if "project_checks" in row:
            checks = array(row["project_checks"])
            if not checks:
                raise GoalError("missing_project_checks")
            ids = set()
            for index, check in enumerate(checks):
                check_path = f"{location}.project_checks[{index}]"
                fields(check, ("criterion_id", "method"), ("argv", "github"), location=check_path)
                text(check["criterion_id"])
                unique(ids, check["criterion_id"])
                text(check["method"])
                if "argv" not in check and "github" not in check:
                    raise GoalError("missing_project_check_source")
                if "argv" in check:
                    try:
                        verification_argv(check["argv"])
                    except GoalError as exc:
                        raise GoalError(f"{exc}:{check_path}.argv") from exc
                if "github" in check:
                    fields(check["github"], ("name", "app_id"), location=check_path + ".github")
                    text(check["github"]["name"])
                    integer(check["github"]["app_id"], 1)
        for key in details:
            if key in row and (key != "pr_unit" or row[key] is not None):
                text(row[key])
        unique(seen, task_id)
        scope(row["scope"])
        integer(row["priority"], -(2**63))
        if row["status"] not in ("planned", "cancelled"):
            raise GoalError("invalid_request")
        if row["status"] == "cancelled":
            cancelled.add(task_id)
        graph.add(task_id)

    edges = set()
    unresolved = []
    for edge in array(dependencies):
        fields(edge, ("predecessor", "successor"), ("required_ref",))
        if "required_ref" in edge:
            text(edge["required_ref"])
        before, after = edge["predecessor"], edge["successor"]
        text(before)
        text(after)
        if before not in seen or after not in seen:
            raise GoalError("unknown_task")
        unique(edges, (before, after))
        graph.add(after, before)
        if before in cancelled and after not in cancelled:
            unresolved.append(edge)
    try:
        graph.prepare()
    except CycleError:
        raise GoalError("dependency_cycle") from None
    return unresolved


WRITE_FIELDS = ("goal_id", "operation_id", "actor", "criteria")


def validate(operation, request):
    if operation == "goal.open":
        fields(request, (*WRITE_FIELDS, "title", "scope", "target_ref"), ("final_ref",))
        if "final_ref" in request:
            text(request["final_ref"])
        text(request["title"])
        text(request["target_ref"])
        scope(request["scope"])
    elif operation == "plan.revise":
        fields(request, (*WRITE_FIELDS, "expected_revision", "tasks", "dependencies", "reason"),
               ("evidence_ref", "lead_generation"))
        if "lead_generation" in request:
            integer(request["lead_generation"], 1)
        integer(request["expected_revision"], 1)
        text(request["reason"])
        if "evidence_ref" in request:
            text(request["evidence_ref"])
    elif operation == "goal.snapshot":
        fields(request, ("goal_id",), ("cursor",))
        if "cursor" in request:
            integer(request["cursor"])
    elif operation in ("goal.events", "goal.resume"):
        fields(request, ("goal_id",), ("after", "limit"))
        integer(request.get("after", 0))
        integer(request.get("limit", 100), 1)
    else:
        raise GoalError("unknown_operation")
    text(request["goal_id"])
    if operation in ("goal.open", "plan.revise"):
        text(request["operation_id"])
        text(request["actor"])
        criteria(request["criteria"])
