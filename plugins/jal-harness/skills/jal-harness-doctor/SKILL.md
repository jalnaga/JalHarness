---
name: jal-harness-doctor
description: Diagnose a JalHarness central or project repository without changes. Use when the user asks to check its role, connection, guidance snapshot, version, registered projects, or goal review environment.
---

# JalHarness Doctor

1. Resolve the directory containing this `SKILL.md`; the plugin root is two directories above it.
2. Use the user-provided central or project directory, or the current working directory when none is provided.
3. Run `<plugin-root>/scripts/doctor.sh <directory>`. If the user asks to check every project in a central repository, add `--registered`.
4. Report the result for each requested repository, including whether a project uses current central guidance or a stale verified snapshot, its `central_remote`, cache path and ahead/behind status. For a central repository, report OKF bundle conformance failures (missing `type`, frontmatter on non-root `index.md`, stale generated index, leftover `reference-map.json`) and warnings. Missing JalHarness line-ending rules in the root `.gitattributes` are a warning, not a failure; suggest a reviewed `update-project.py` run. A central `.gitignore` without the exact `/repos/` line fails; a missing `repos/` is normal in a clone or home-cache copy (it is ignored by Git) and is reported as `[INFO]`, not created.

Doctor never clones a remote central or fetches; ahead/behind uses the local tracking refs only.

Keep this workflow read-only. Do not repair, initialize, update, commit, or install anything unless the user separately requests that action.

For candidate lifecycle diagnosis, `project-workflow.py submission-status <project>` reads local records without writes or network. Report submission, review, promotion, formal reflection and project application independently; unknown is not success. Do not add `--refresh` to a read-only diagnosis. An explicitly requested remote status refresh updates only submission records and never syncs central guidance or refreshes snapshots. Coordinator startup uses the nonblocking status check once at the base checkout; workers do not repeat it.

If the user asks to check a central knowledge curation change, `project-workflow.py knowledge-check <central> --base <default-branch>` is the read-only integrity precheck (no fetch or `gh`). Report its `CHECK_SHA256`, failures and warnings as document/data integrity only, never as fact verification or product test results.

For a goal review environment diagnosis, send `{"commands":[["C:/path/to/venv/Scripts/python.exe","-m","pytest","--collect-only","-q"]]}` as UTF-8 JSON on stdin to `goal-workflow.py <project> review.doctor`. Use the exact planned argv. The check uses the current commit in a disposable local clone and runs in the review sandbox with disposable temp, profile and Documents directories. Report the interpreter, venv configuration, direct launch of the Python interpreter under `pyvenv.cfg`'s `home`, and sandbox reads and observed ACL inheritance for pytest and `site-packages` `.pth` files. For non-Python commands on Windows, report the startup outcome separately from verification on the result commit.

Distinguish access denial, sandbox write denial, sandbox launch failure, sandbox unavailability and ordinary test failures. For an ACL denial, show the reported path, group and minimum RX with the inspection, grant and reversal commands. Use the file-level commands when the denial is confined to a file. ACL changes require the user's own action. After resolving the issue, resume with the original goal ID and request. A pending alternative-verification decision is available only after sandbox unavailability at a result commit. The current lead may resolve it with `goal.decide` using body JSON `{"approve":true,"head_sha":"<exact SHA>","command":["<executable>","<arg>"]}` and `evidence_ref`, then resume the same goal to execute the pinned command in the disposable checkout.
