"""GitHub REST의 PR·검사·실제 병합 주체를 조회한다. 기본 REST는 대상 SHA 조건부 병합을 제공하지 않는다."""
import json
import os
import re
import shutil
import subprocess
from urllib.parse import urlsplit

from .changes import git
from .plan import GoalError


def verification_job(checkout, repository, head, job_id, expected):
    from .delivery import remote_identity
    if remote_identity(checkout, True) != repository:
        raise GoalError("wrong_repository")
    executable = shutil.which("gh.exe" if os.name == "nt" else "gh")
    if not executable:
        raise GoalError("github_cli_missing")
    endpoint = f"repos/{repository}/check-runs/{job_id}"
    output = subprocess.run([executable, "api", "--hostname", "github.com", endpoint], cwd=checkout,
                            capture_output=True, timeout=30, check=False)
    if output.returncode:
        raise GoalError("github_job_unconfirmed")
    job = json.loads(output.stdout)
    if (job.get("id") != job_id or job.get("head_sha") != head or job.get("name") != expected["name"] or
            (job.get("app") or {}).get("id") != expected["app_id"] or job.get("status") != "completed" or
            not job.get("completed_at") or not job.get("conclusion")):
        raise GoalError("github_job_mismatch")
    evidence = "https://api.github.com/" + endpoint
    return dict(source="github_ci", status="completed", conclusion=job["conclusion"], job_id=job_id,
                executor="github-app:" + str(expected["app_id"]), finished_at=job["completed_at"],
                job=job["name"], evidence_ref=evidence)


def observe(checkout, req):
    try:
        if req["host"] not in ("github", "github.com"):
            raise GoalError("unsupported_host")
        repository = req["repository"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
            raise GoalError("invalid_repository")
        remote = git(checkout, "remote", "get-url", "origin").decode().strip()
        if remote.startswith("git@github.com:"):
            path = remote.removeprefix("git@github.com:")
        else:
            url = urlsplit(remote)
            if url.hostname != "github.com" or url.scheme not in ("https", "ssh"):
                raise GoalError("wrong_repository")
            path = url.path.lstrip("/")
        if path.removesuffix(".git").casefold() != repository.casefold():
            raise GoalError("wrong_repository")
        executable = shutil.which("gh.exe" if os.name == "nt" else "gh")
        if not executable:
            raise GoalError("github_cli_missing")

        def api(endpoint):
            response = subprocess.run([executable, "api", "--hostname", "github.com",
                                       "repos/" + repository + "/" + endpoint],
                                      cwd=checkout, capture_output=True, check=True, timeout=30)
            return json.loads(response.stdout)

        pr = api("pulls/" + str(req["pr_id"]))
        if pr["base"]["repo"]["full_name"].casefold() != repository.casefold():
            raise GoalError("wrong_repository")
        head, base = pr["head"], pr["base"]
        row = dict(host=req["host"], repository=repository, pr_id=pr["number"], atomic_pair=False,
                   head_ref="refs/heads/" + head["ref"], head_sha=head["sha"], base_sha=base["sha"],
                   target_ref="refs/heads/" + base["ref"], mergeable=pr["mergeable"], url=pr["html_url"],
                   status="merged" if pr["merged"] else pr["state"])
        if pr["merged"]:
            commit = api("commits/" + pr["merge_commit_sha"])
            parents = commit["parents"]
            if len(parents) == 2:
                row.update(merge_sha=commit["sha"], merged_base=parents[0]["sha"],
                           merged_head=parents[1]["sha"], merged_by=(pr["merged_by"] or {}).get("login"))
        else:
            runs = api("commits/" + head["sha"] + "/check-runs")
            row["check_runs"] = [dict(name=r["name"], head_sha=r["head_sha"], conclusion=r["conclusion"],
                                      evidence_ref=r["html_url"]) for r in runs["check_runs"]]
        return row
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return dict(status="unknown", reason=str(exc))
