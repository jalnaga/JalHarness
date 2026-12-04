"""GitHub REST의 PR·검사·실제 병합 주체를 조회한다. 기본 REST는 대상 SHA 조건부 병합을 제공하지 않는다."""
import json
import os
import re
import shutil
import subprocess
from urllib.parse import urlsplit

from .changes import git
from .plan import GoalError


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
