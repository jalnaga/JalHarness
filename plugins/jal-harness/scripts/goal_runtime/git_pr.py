"""격리 Git PR 호스트. 연결 worktree에서 호스트의 검토·권한 ref와 양쪽 tip을 원자적으로 검사한다.

운영자가 bare 저장소에서 refs/jal/pulls/<번호>/review를 UTF-8 JSON blob에 연결한다.
검토자는 host=git, repository, pr_id, head_ref, target_ref, head_sha, base_sha,
permission, mergeable, required_checks, checks를 기록한다. 서버 계정만 이 namespace와
대상 브랜치를 쓸 수 있게 한다. 승인 철회·검사 변경은 review ref를 갱신하거나 삭제한다.
JAL_GOAL_PR_GIT_DIR는 해당 bare 저장소의 절대 경로, JAL_GOAL_PR_REPOSITORY는 저장소 ID다.
병합 영수증은 같은 트랜잭션에서 refs/jal/pulls/<번호>/merged에 한 번만 생성된다.
"""
import getpass
import json
import os
from pathlib import Path
import subprocess

from . import changes
from .plan import GoalError


def observe(checkout, packet):
    try:
        repo = Path(os.environ["JAL_GOAL_PR_GIT_DIR"]).resolve(strict=True)
        identity = os.environ["JAL_GOAL_PR_REPOSITORY"]
        if packet["host"] != "git" or packet["repository"] != identity:
            raise GoalError("wrong_repository")
        if changes.git(repo, "rev-parse", "--is-bare-repository").strip() != b"true":
            raise GoalError("bare_host_required")
        common = changes.git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if Path(os.fsdecode(common.strip())).resolve() != repo:
            raise GoalError("unrelated_checkout")
        root = "refs/jal/pulls/" + str(packet["pr_id"])
        review, merged = root + "/review", root + "/merged"
        found = changes.git(repo, "for-each-ref", "--format=%(refname)", merged).decode().splitlines()
        if merged in found:
            return json.loads(changes.git(repo, "cat-file", "blob", merged))
        version = changes.git(repo, "show-ref", "--verify", "--hash", review).decode().strip()
        row = json.loads(changes.git(repo, "cat-file", "blob", version))
        if not all(row.get(k) == packet[k] for k in (*changes.IDENTITY, "target_ref")):
            raise GoalError("pr_identity_unconfirmed")
        base, head = row["target_ref"], row["head_ref"]
        if changes.tip(repo, head) != row["head_sha"] or changes.tip(repo, base) != row["base_sha"]:
            return dict(row, status="rejected", mutation_started=False, reason="stale_review")
        if base == head:
            raise GoalError("same_branch")
        row.update(status="open", atomic_pair=True, review_version=version)
        if packet["action"] == "lookup":
            return row
        if (row["permission"] is not True or row["mergeable"] is not True or
                any(packet[k] != row[k] for k in ("head_sha", "base_sha"))):
            return dict(row, status="rejected", mutation_started=False, reason="not_approved")
        # 조회와 병합 사이에 검사·권한이 교체된 경우 최초 검토 객체와 일치해야 한다.
        if packet.get("review_version") != version:
            return dict(row, status="rejected", mutation_started=False, reason="review_changed")
        occupied = changes.git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
        if b"branch " + base.encode() in occupied:
            return dict(row, status="rejected", mutation_started=False, reason="target_checked_out")
        result = subprocess.run(["git", "--no-replace-objects", "-C", repo, "merge-tree", "--write-tree",
                                 row["base_sha"], row["head_sha"]], env=changes.git_env(),
                                capture_output=True, timeout=30)
        if result.returncode == 1:
            return dict(row, status="rejected", mutation_started=False, reason="merge_conflict",
                        merge_tree_exit=1)
        if result.returncode:
            raise GoalError("git_observation_failed")
        tree = result.stdout.decode().strip()
        if "before_merge" in packet:
            packet["before_merge"]()
        sha = changes.git(repo, "commit-tree", tree, "-p", row["base_sha"], "-p", row["head_sha"],
                          "-m", "Merge PR #" + str(packet["pr_id"])).decode().strip()
        receipt = dict(row, status="merged", merge_sha=sha, merged_head=row["head_sha"],
                       merged_base=row["base_sha"], merged_by=getpass.getuser(), review_version=version)
        blob = git_input(repo, ["hash-object", "-w", "--stdin"], json.dumps(receipt).encode()).decode().strip()
        commands = (f"start\nverify {review} {version}\nverify {head} {row['head_sha']}\n"
                    f"update {base} {sha} {row['base_sha']}\ncreate {merged} {blob}\nprepare\ncommit\n")
        git_input(repo, ["update-ref", "--no-deref", "--stdin"], commands.encode())
        return receipt
    except (KeyError, TypeError, AttributeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {"status": "unknown", "reason": str(error)}


def git_input(repo, args, data):
    return subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], input=data,
                          capture_output=True, timeout=30, check=True,
                          env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")}).stdout
