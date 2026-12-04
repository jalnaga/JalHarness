---
name: jal-harness-doctor
description: Diagnose a JalHarness central or project repository without changes. Use when the user asks to check its role, connection, guidance snapshot, version, or registered projects.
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
