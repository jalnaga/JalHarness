"""기본 브랜치에 병합한 GitHub PR 묶음을 고정된 커밋에서 한 번 검사한다."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

from goal_runtime import changes, review_units
from goal_runtime.plan import GoalError


def pull(checkout, origin, number):
    run = subprocess.run(["gh", "pr", "view", str(number), "--repo", origin, "--json",
                          "number,state,baseRefName,mergeCommit"], cwd=checkout,
                         capture_output=True, timeout=60)
    if run.returncode:
        raise GoalError(f"pr_lookup_failed:{number}")
    return json.loads(run.stdout)


def verify_batch(checkout, target, numbers, commands):
    if (target not in ("main", "master") or not numbers or any(n < 1 for n in numbers)
            or len(set(numbers)) != len(numbers)):
        raise GoalError("invalid_pr_batch")
    if not commands or any(not isinstance(argv, list) or not argv or
                           not all(isinstance(v, str) for v in argv) or not argv[0] for argv in commands):
        raise GoalError("invalid_verification_command")
    ref = "refs/heads/" + target
    origin = changes.git(checkout, "remote", "get-url", "origin").decode().strip()
    # gh의 저장소 인수에는 SSH clone 주소 대신 호스트와 소유자/저장소를 전달한다.
    address = re.fullmatch(r"(?:https://|ssh://git@|git@)([\w.-]+)(?:/|:)([\w.-]+/[\w.-]+?)(?:\.git)?/?", origin)
    if not address:
        raise GoalError("github_origin_required")
    repository = "/".join(address.groups())
    def remote_head():
        lines = changes.git(checkout, "ls-remote", "--exit-code", "origin", ref).decode().splitlines()
        if len(lines) != 1 or lines[0].split()[1] != ref:
            raise GoalError("default_ref_unavailable")
        return lines[0].split()[0]
    head = remote_head()
    changes.git(checkout, "fetch", "--no-write-fetch-head", "--no-tags", "--refmap=", "origin", head)
    members = []
    for n in numbers:
        row = pull(checkout, repository, n)
        sha = (row.get("mergeCommit") or {}).get("oid")
        if (row.get("number") != n or row.get("state") != "MERGED" or row.get("baseRefName") != target
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
                or changes.git_result(checkout, "merge-base", "--is-ancestor", sha, head).returncode):
            raise GoalError(f"pr_not_merged_into_target:{n}")
        members.append(dict(number=n, merge_sha=sha))
    unique = list(dict.fromkeys(tuple(command) for command in commands))
    checks = review_units.verify(checkout, head, [list(command) for command in unique])
    if remote_head() != head:
        raise GoalError("target_changed_during_verification:" + head)
    return dict(repository=repository, target=target, head=head, members=members, checks=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--target", choices=("main", "master"), required=True)
    parser.add_argument("--pr", type=int, action="append", required=True)
    parser.add_argument("--verify-command", action="append", required=True, metavar="JSON_ARGV")
    args = parser.parse_args()
    try:
        result = verify_batch(args.checkout, args.target, args.pr,
                              [json.loads(v) for v in args.verify_command])
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
