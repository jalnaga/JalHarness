"""요청자가 지정한 원격 브랜치 쌍의 커밋을 확인하고 draft PR을 재사용하거나 생성한다."""
import json
import os
import re
import subprocess
from urllib.parse import quote

from . import changes, host
from .plan import GoalError, fields, text


def validate(approval):
    fields(approval, ("pr_unit", "repository", "base_ref", "head_ref", "base_sha", "head_sha"))
    for value in approval.values():
        text(value)
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", approval["repository"], re.ASCII):
        raise GoalError("invalid_repository")
    for name in ("base", "head"):
        if not approval[name + "_ref"].startswith("refs/heads/") or not re.fullmatch(
                r"[a-f0-9]{40}(?:[a-f0-9]{24})?", approval[name + "_sha"]):
            raise GoalError("invalid_publication_target")


def publish(checkout, material, approval):
    repository = approval["repository"]
    if any(approval[k] != material[k] for k in ("pr_unit", "base_sha", "head_sha")):
        raise GoalError("draft_approval_mismatch")
    if "JAL_GOAL_PR_HOST_ARGV" in os.environ:
        observed = host.call(checkout, dict(action="publish_draft", draft=True, **approval,
                                            body=material["body"]), "JAL_GOAL_PR_HOST_ARGV")
        if observed.get("draft") is not True or any(observed.get(k) != v for k, v in approval.items()):
            raise GoalError("draft_receipt_mismatch")
        url = observed.get("url")
    else:
        remote = changes.git(checkout, "remote", "get-url", "origin").decode().strip().removesuffix(".git")
        if remote not in ("https://github.com/" + repository, "git@github.com:" + repository,
                          "ssh://git@github.com/" + repository):
            raise GoalError("wrong_repository")

        def api(endpoint, payload=None):
            argv = ["gh", "api", "--hostname", "github.com", "repos/" + repository + "/" + endpoint]
            if payload is not None:
                argv.extend(["--method", "POST", "--input", "-"])
            proc = subprocess.run(argv, cwd=checkout, input=json.dumps(payload).encode() if payload else None,
                                  capture_output=True, timeout=30)
            if proc.returncode:
                raise GoalError("draft_host_unconfirmed")
            return json.loads(proc.stdout)

        base, head = [approval[k + "_ref"].removeprefix("refs/heads/") for k in ("base", "head")]
        for branch, sha in ((base, approval["base_sha"]), (head, approval["head_sha"])):
            if api("git/ref/heads/" + quote(branch, safe=""))["object"]["sha"] != sha:
                raise GoalError("draft_approval_mismatch")
        existing = api("pulls?state=open&base=" + quote(base, safe="") + "&head=" +
                       quote(repository.split("/")[0] + ":" + head, safe=""))
        pr = existing[0] if existing else api("pulls", dict(base=base, head=head, title=material["pr_unit"],
                                                            body=material["body"], draft=True))
        if not pr["draft"] or any(pr[k]["sha"] != approval[k + "_sha"] or
                                  pr[k]["repo"]["full_name"] != repository for k in ("base", "head")):
            raise GoalError("draft_receipt_mismatch")
        url = pr["html_url"]
    if not isinstance(url, str) or not re.fullmatch("https://github.com/" + re.escape(repository) + r"/pull/[1-9]\d*", url):
        raise GoalError("draft_receipt_mismatch")
    return url
