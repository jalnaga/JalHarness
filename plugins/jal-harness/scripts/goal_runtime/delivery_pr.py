"""원격의 실제 브랜치 쌍과 PR을 확인한 뒤 전달 단계를 진행한다."""
import json
import os
import subprocess

from . import host
from .delivery import git
from .plan import GoalError


class InactivePR(GoalError):
    def __init__(self, observation):
        super().__init__("pr_already_" + observation["state"])
        self.observation = observation


class ReadyHeadChanged(GoalError):
    def __init__(self, expected, observation, recovery, action="ready"):
        self.observation = observation
        self.recovery = recovery
        super().__init__(f"pr_{action}_head_changed:expected={expected},observed={observation['head_sha']},draft_recovery={recovery}")


class ReadyUnconfirmed(GoalError):
    def __init__(self, error):
        super().__init__("원격 ready 상태 확인 필요: " + str(error))


REMOTE_ERRORS = (GoalError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


def gh(work, *args):
    response = subprocess.run(["gh", *args], cwd=work, capture_output=True, timeout=60)
    if response.returncode:
        raise GoalError("github_request_failed:" + response.stderr.decode(errors="replace"))
    return response.stdout


def call(work, action, repository, base, head, **options):
    packet = dict(action=action, repository=repository, base=base, head=head, **options)
    if "JAL_GOAL_PR_HOST_ARGV" in os.environ:
        result = host.call(work, packet, "JAL_GOAL_PR_HOST_ARGV")
        if result.get("status") in ("unknown", "failed"):
            raise GoalError("pr_host_unconfirmed:" + str(result))
        return result
    repo = ["--repo", "github.com/" + repository]
    detail = ["--json", "number,url,baseRefName,baseRefOid,headRefName,headRefOid,isDraft,state,mergeCommit,headRepositoryOwner,isCrossRepository,title,body,reviewDecision"]
    def normalize(r):
        if r["isCrossRepository"] or r["headRepositoryOwner"]["login"].casefold() != repository.split("/")[0].casefold():
            raise GoalError("wrong_head_repository")
        return dict(repository=repository, number=r["number"], url=r["url"], base=r["baseRefName"],
                    head=r["headRefName"], head_sha=r["headRefOid"], draft=r["isDraft"],
                    state=r["state"].lower(), merge_sha=(r["mergeCommit"] or {}).get("oid"),
                    base_sha=r.get("baseRefOid"), title=r.get("title"), body=r.get("body"),
                    review_decision=r.get("reviewDecision"))
    if action == "list":
        rows = json.loads(gh(work, "pr", "list", *repo, "--state", "all", "--head", head, "--base", base, *detail))
        return {"prs": [normalize(r) for r in rows]}
    if action == "create":
        args = ["--draft"] if options["draft"] else []
        number = gh(work, "pr", "create", *repo, "--head", head, "--base", base,
                    "--title", options.get("marker", head), "--body", options.get("marker", head), *args).decode().strip().rsplit("/", 1)[-1]
    else:
        number = str(options["number"])
        if action == "remark":
            gh(work, "pr", "edit", number, *repo, "--title", options["marker"], "--body", options["marker"])
        elif action == "ready":
            gh(work, "pr", "ready", number, *repo)
        elif action == "draft":
            gh(work, "pr", "ready", number, *repo, "--undo")
        elif action == "merge":
            gh(work, "pr", "merge", number, *repo, "--merge", "--match-head-commit", options["head_sha"])
    observed = normalize(json.loads(gh(work, "pr", "view", number, *repo, *detail)))
    if action == "final_observe" and observed["state"] == "open":
        # GitHub의 기본 API에서 head 조건은 제공하지만 base와 함께 잠그지는 않는다.
        observed.update(atomic_pair=False, required_reviews_satisfied=observed["review_decision"] == "APPROVED")
        try:
            checks = json.loads(gh(work, "pr", "checks", number, *repo, "--required", "--json", "bucket,name"))
            latest = normalize(json.loads(gh(work, "pr", "view", number, *repo, *detail)))
            unchanged = all(latest[key] == observed[key] for key in ("base_sha", "head_sha", "state", "draft"))
            observed["required_checks_satisfied"] = bool(checks) and unchanged and all(c["bucket"] == "pass" for c in checks)
        except (GoalError, ValueError, KeyError, TypeError):
            observed["required_checks_satisfied"] = False
    return observed


def check(pr, repository, base, head, number=None, sha=None):
    actual = [pr.get(k) for k in ("repository", "base", "head")]
    if (actual != [repository, base, head] or type(pr.get("number")) != int or
            pr.get("url") != f"https://github.com/{repository}/pull/{pr['number']}" or
            (number and pr["number"] != number) or (sha and pr.get("head_sha") != sha)):
        raise GoalError("pr_identity_mismatch")
    return pr


def locate(work, repository, base, head, number=None):
    args = (repository, base, head)
    rows = call(work, "list", *args).get("prs")
    if not isinstance(rows, list) or len(rows) > 1 or (number and not rows):
        raise GoalError("pr_identity_mismatch")
    if not rows:
        return None
    observed = check(rows[0], *args, number)
    current = check(call(work, "view", *args, number=observed["number"]), *args, observed["number"])
    if any(current.get(key) != observed.get(key) for key in ("state", "head_sha")):
        raise GoalError("pr_state_changed")
    return current


def confirm_push_target(work):
    # 별도 pushurl로 승인과 다른 저장소에 전달되는 것을 막는다.
    if git(work, "remote", "get-url", "--all", "origin") != git(work, "remote", "get-url", "--push", "--all", "origin"):
        raise GoalError("wrong_push_repository")


def publish(work, repository, base, head, sha, number=None, *, marker=None):
    args = (repository, base, head)
    previous = locate(work, *args, number)
    ref = "refs/heads/" + head
    confirm_push_target(work)
    if previous:
        if previous["state"] != "open":
            raise InactivePR(previous)
        git(work, "push", "origin", sha + ":" + ref)
    else:
        remote = git(work, "ls-remote", "origin", ref)
        if remote and remote.split()[0] != sha:
            raise GoalError("remote_feature_conflict")
        git(work, "push", "origin", sha + ":" + ref)
    pr = (call(work, "view", *args, number=previous["number"]) if previous
          else call(work, "create", *args, draft=not bool(marker), **({"marker": marker} if marker else {})))
    if marker and previous and "JAL_GOAL_PR_HOST_ARGV" not in os.environ:
        pr = call(work, "remark", *args, number=pr["number"], marker=marker)
    return check(pr, *args, number, sha)


def ready_observation(work, args, source, pr):
    confirm_push_target(work)
    ref = git(work, "ls-remote", "origin", "refs/heads/" + args[-1]).split()
    return dict(pr, head_sha=ref[0] if ref else None) if pr["head_sha"] == source else pr


def ready(work, args, number, source, current, *, pending, begin, record_draft):
    def view():
        return check(call(work, "view", *args, number=number), *args, number)

    def changed(observation, latest):
        recovery = "not_attempted"
        if pending and latest["state"] == "open":
            recovery = "already_draft"
            if not latest["draft"]:
                if record_draft:
                    record_draft(latest)
                try:
                    call(work, "draft", *args, number=number, head_sha=latest["head_sha"])
                except REMOTE_ERRORS as exc:
                    recovery = "unconfirmed:" + str(exc)
                try:
                    recovered = view()
                    if recovered["state"] == "open" and recovered["draft"]:
                        recovery = "confirmed"
                    elif recovered["state"] != "open":
                        recovery = "pr_not_open"
                    elif recovery == "already_draft":
                        recovery = "unconfirmed"
                except REMOTE_ERRORS as exc:
                    recovery = "unconfirmed:" + str(exc)
        elif pending:
            recovery = "pr_not_open"
        raise ReadyHeadChanged(source, observation, recovery)

    current = ready_observation(work, args, source, current)
    if current["head_sha"] != source:
        changed(current, current)
    if current["state"] != "open":
        raise InactivePR(current)
    if not current["draft"]:
        return current
    if begin is None:
        return current
    begin(current)
    pending = True
    error = None
    after_request = None
    try:
        after_request = check(call(work, "ready", *args, number=number, head_sha=source), *args, number)
    except REMOTE_ERRORS as exc:
        error = exc
    # gh ready에는 head 조건이 없다. 요청이 실패해도 원격에서 전환됐을 수 있다.
    try:
        result = ready_observation(work, args, source, view())
    except REMOTE_ERRORS as exc:
        raise ReadyUnconfirmed(exc) from exc
    if result["head_sha"] != source:
        changed(result, result)
    if after_request and after_request["head_sha"] != source:
        changed(after_request, result)
    if result["state"] != "open":
        raise InactivePR(result)
    if result["draft"]:
        if error:
            raise error
        raise GoalError("pr_stage_unconfirmed")
    return result


def stage(row, action, source, *, begin_ready=None, record_draft=None):
    work = row["worktree"]
    args = (row["repository"], row["target_branch"], row["feature_branch"])
    number = row.get("number")
    if not number or row.get("head_sha") != source:
        raise GoalError("published_product_required")
    def checked(verb):
        return check(call(work, verb, *args, number=number, head_sha=source), *args, number, source)
    if action == "ready":
        intent = row.get("ready_intent")
        if intent and (intent["repository"], intent["base"], intent["head"], intent["number"], intent["sha"]) != (*args, number, source):
            raise GoalError("ready_intent_mismatch")
        try:
            current = check(call(work, "view", *args, number=number), *args, number)
            return ready(work, args, number, source, current, pending=bool(intent), begin=begin_ready,
                         record_draft=record_draft)
        except (ReadyHeadChanged, ReadyUnconfirmed, InactivePR):
            raise
        except REMOTE_ERRORS as exc:
            if intent or row.get("ready_intent"):
                raise ReadyUnconfirmed(exc) from exc
            raise
    current = check(call(work, "view", *args, number=number), *args, number)
    if action == "merge" and current["state"] == "open" and current["head_sha"] != source:
        raise ReadyHeadChanged(source, current, "not_attempted", action="merge")
    check(current, *args, number, source)
    if current["state"] == "merged" and action == "merge":
        return current
    if current["state"] != "open":
        raise GoalError("pr_closed")
    result = checked(action)
    if result["state"] != "merged":
        raise GoalError("pr_stage_unconfirmed")
    return result
