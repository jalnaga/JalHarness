---
name: jal-harness-init-central
description: Initialize a new JalHarness central guidance repository. Use when the user explicitly asks to create a central JalHarness workspace, not for project creation or ordinary coding.
---

# JalHarness Init Central

1. Resolve the directory containing this `SKILL.md`; the plugin root is two directories above it.
2. Use the user-provided target directory, or the current working directory when none is provided.
3. Inspect the target path read-only and state the exact destination.
4. Run `<plugin-root>/scripts/init-central.sh <target-directory>`. If the user gives a remote URL for the central (for example a GitHub repository), add `--remote <url>`; it is validated before any write and only sets `origin` when none exists. URLs with credentials, query or fragment are rejected.
   An existing regular `.gitattributes` is not a conflict: the script keeps every user line and appends only the missing JalHarness line-ending rules. A symlinked or directory `.gitattributes` is a conflict.
5. If the script reports a conflict, do not overwrite or manually merge files. Report the conflicting paths and stop.
6. On success, run `<plugin-root>/scripts/doctor.sh <target-directory>` and report its result. The central `repos/` directory is a default location for independent project repositories.

The explicit skill invocation authorizes the bootstrap files described by the script. It does not authorize deleting existing files, creating remote repositories, pushing, or installing dependencies. Pushing the new central requires separate approval.
