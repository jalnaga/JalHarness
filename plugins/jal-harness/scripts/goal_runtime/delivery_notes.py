"""리드 확정 노트와 승인한 근거의 버전별 제출을 관리한다."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import uuid4

from knowledge_submission import Submission
from . import delivery_pr, host, store, workers
from .knowledge import strings, workflow
from .delivery import git, read, save
from .knowledge_review import configured_mode
from .plan import GoalError, fields, integer, text


COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
SHARED = "jal-harness/submissions"


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def record(product, note, *, current=True):
    note["updated_at"] = workers.now()
    path = store.database_path(product["checkout"])
    with store.transaction(path, True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_notes
                      (note_id TEXT,version INTEGER,document TEXT NOT NULL,PRIMARY KEY(note_id,version))""")
        db.execute("INSERT OR REPLACE INTO delivery_notes VALUES(?,?,?)",
                   (note["note_id"], note["version"], json.dumps(note)))
        if current:
            product["note"] = note
            latest = read(db, product["task"])
            latest["note"] = note
            if "candidate_key" in note:
                latest.setdefault("archive_notes", {})[note["candidate_key"]] = {
                    key: note[key] for key in ("note_id", "version")}
            if "note_decision" in product:
                latest["note_decision"] = product["note_decision"]
            db.execute("UPDATE deliveries SET document=? WHERE task=?", (json.dumps(latest), product["task"]))


def versions(checkout, note_id=None):
    path = store.database_path(checkout)
    if not path.exists():
        return []
    with store.transaction(path, False) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_notes'").fetchone():
            return []
        query = "SELECT document FROM delivery_notes"
        rows = (db.execute(query + " WHERE note_id=? ORDER BY version", (note_id,)) if note_id else
                db.execute(query + " ORDER BY note_id,version"))
        return [json.loads(row[0]) for row in rows]


def connection(product, note, api):
    try:
        service = Submission(SimpleNamespace(project=product["checkout"]), api)
    except (ValueError, api.WorkflowError) as exc:
        raise GoalError("note_destination_changed:" + str(exc)) from exc
    if (service.project_repo != product["repository"] or service.targets["project_id"] != product["project"]
            or service.targets["central_id"] != product["central_id"] or service.central_url != product.get("central_remote")
            or ("targets" in note and note["targets"] != service.targets)):
        raise GoalError("note_destination_changed")
    return service


def restricted_values(base, task):
    with store.transaction(store.database_path(base), False) as db:
        state = store.current_state(db, task)
    return {value for row in state.get("observations", []) for value in strings(row.get("restricted_evidence", [])) if value}


def raw_evidence(service, note, paths, approval, restricted):
    evidence = {}
    for item in paths:
        relative = service.relative(item)
        if relative.startswith((".jal-harness/", ".jal-goal-state/", ".ai_planning/knowledge/notes/")):
            raise GoalError("reserved_evidence_path")
        path = service.project / relative
        if not path.is_file():
            note["required_evidence"] = {"targets": service.targets, "files": [{"path": relative, "sha256": None}]}
            raise GoalError("evidence_file_missing:" + relative)
        evidence[relative] = path.read_bytes()
    if any(value.encode() in raw for raw in evidence.values() for value in restricted):
        raise GoalError("restricted_evidence")
    files = [{"path": path, "sha256": sha256(raw).hexdigest()} for path, raw in sorted(evidence.items())]
    if not files:
        return evidence
    required = dict(targets=service.targets, files=files)
    note["required_evidence"] = required
    if approval is not None:
        if approval != dict(required, decision="once"):
            raise GoalError("evidence_approval_mismatch")
        note["evidence_approval"] = dict(required, decision="once")
    else:
        try:
            policy = service.load_policy()
            for path in evidence:
                service.scoped(path, policy["evidence_paths"])
        except (OSError, ValueError, service.api.WorkflowError) as exc:
            raise GoalError("evidence_approval_required") from exc
        note["evidence_approval"] = dict(required, decision="policy",
                                         policy_sha256=service.file_hash(".jal-harness/submission-policy.json"))
    note.pop("required_evidence", None)
    return evidence


def source_material(service, product, note, project, approval):
    body = note["knowledge"]
    evidence = body["evidence_ref"]
    reproduction = body.get("public_reproduction")
    paths = list(body.get("evidence_files", []))
    if not COMMIT.fullmatch(evidence):
        if re.fullmatch(r"[\w./-]+", evidence) and ("/" in evidence or "." in evidence):
            paths.append(evidence)
        else:
            reproduction = reproduction or evidence
    restricted = restricted_values(service.project, product["task"])
    public = [body[key] for key in ("observation", "conditions", "limitations", "validation", "evidence_ref")]
    public.extend([*paths, reproduction or ""])
    if any(secret in value for secret in restricted for value in public):
        raise GoalError("restricted_evidence")
    raw = raw_evidence(service, note, paths, approval, restricted)
    source_sha = evidence if COMMIT.fullmatch(evidence) else None
    reachable = False
    if source_sha:
        within_task = not service.git(service.project, "merge-base", "--is-ancestor", source_sha,
                                      note.get("target_sha", product["base_sha"]), check=False).returncode
        refs = [service.ref(project, branch) for branch in (product["target_branch"], product["feature_branch"])]
        reachable = within_task and any(
            tip and not service.git(project, "merge-base", "--is-ancestor", source_sha, tip, check=False).returncode
            for tip in refs)
        if not reachable and not (reproduction or raw):
            raise GoalError("evidence_source_unreachable")
    note["evidence_commit"] = source_sha if reachable else None
    note["public_reproduction"] = reproduction
    root = f".ai_planning/knowledge/notes/{note['note_id']}"
    md_path, candidate_path = root + "/note.md", root + "/candidate.json"
    mapping = [f"- {path} · SHA-256 {sha256(content).hexdigest()}" for path, content in sorted(raw.items())]
    md = ("# " + body["observation"] + "\n\n" + "\n\n".join(
        f"{label} · {value}" for label, value in (
            ("노트", note["note_id"]), ("프로젝트", note["project"]), ("작업", note["task"]),
            ("리드", note["lead"]), ("버전", note["version"]), ("확정", note["confirmed_at"]),
            ("조건", body["conditions"]), ("한계", body["limitations"]), ("검증", body["validation"]),
            ("근거", evidence), ("후보 출처", candidate_path), ("노트 출처", md_path),
        )) + "\n")
    if source_sha:
        md += "\n출처 커밋 · " + ("확정 시 프로젝트 원격에서 확인" if reachable else "로컬 SHA, 공개 근거로 재현") + "\n"
    if reproduction:
        md += "\n공개 재현 근거\n\n" + reproduction + "\n"
    if mapping:
        md += "\n원본 첨부 출처\n\n" + "\n".join(mapping) + "\n"
    raw[md_path] = md.encode()
    refs = [dict(type="file", value=path) for path in raw]
    if reachable:
        refs.insert(0, dict(type="git_commit", value=source_sha))
    payload = encoded(dict(schema_version=2, project_id=product["project"], domain="common",
                           summary=body["observation"], applicability=body["conditions"], limitations=body["limitations"],
                           sensitivity="reviewed", note_id=note["note_id"], version=note["version"], lead=note["lead"],
                           task=note["task"], confirmed_at=note["confirmed_at"],
                           claim_state="verified" if body["validation"] == "fact" else "hypothesis",
                           evidence=dict(verification=body["validation"], references=refs)))
    digest = sha256(payload).hexdigest()
    note.update(candidate_id=service.identity(digest), candidate_sha256=digest, source_path=candidate_path,
                markdown_path=md_path, targets=service.targets,
                evidence_files=[{"path": path, "sha256": sha256(content).hexdigest()} for path, content in sorted(raw.items())])
    return dict(raw, **{candidate_path: payload})


def anchor(note, kind):
    return f"refs/jal-harness/delivery/{note['note_id']}/{note['version']}/{kind}"


def preserve(service, repo, note, kind, oid):
    ref = anchor(note, kind)
    service.git(repo, "update-ref", ref, oid)
    service.git(service.project, "fetch", "--no-tags", "--no-write-fetch-head", str(repo), f"{ref}:{ref}")


def restore(service, repo, note, kind, oid):
    if not service.git(repo, "cat-file", "-e", oid + "^{commit}", check=False).returncode:
        preserve(service, repo, note, kind, oid)
        return
    ref = anchor(note, kind)
    actual = service.git(service.project, "rev-parse", "--verify", ref, check=False).stdout.strip()
    if actual != oid:
        raise GoalError("note_" + kind + "_unconfirmed")
    service.git(repo, "fetch", "--no-tags", str(service.project), ref)


def push_checked(repo, service, branch, old, head):
    if old == head:
        return
    if old and service.git(repo, "merge-base", "--is-ancestor", old, head, check=False).returncode:
        raise GoalError("note_branch_conflict")
    delivery_pr.confirm_push_target(repo)
    ref = "refs/heads/" + branch
    # 기존 head와 fast-forward를 모두 확인한다. 다른 작업이 사이에 쓴 ref는 갱신하지 않는다.
    service.git(repo, "push", f"--force-with-lease={ref}:{old or ''}", "origin", f"{head}:{ref}")


def central_location(central, service, product, note):
    default = git(central, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/")
    tip = service.ref(central, default)
    if json.loads(service.regular_blob(central, tip, ".jal-harness/central.json"))["id"] != product["central_id"]:
        raise GoalError("central_identity_changed")
    branch = f"jal-harness/notes/{product['project']}/{note['note_id']}"
    return (service.central_repo, default, branch), tip


def compare_pull_head(service, central, pr):
    try:
        return service.exact_head(central, {"number": pr["number"], "headRefOid": pr["head_sha"]})
    except service.api.WorkflowError:
        if "JAL_GOAL_PR_HOST_ARGV" not in os.environ:
            raise
        # 기존 테스트 호스트는 pull ref 대신 브랜치에서 직접 PR head를 읽는다.
        if remote_heads(service, central, pr["head"])[pr["head"]] != pr["head_sha"]:
            raise GoalError("note_pr_head_unconfirmed")
        return pr["head_sha"]


def remote_heads(service, repo, *branches):
    refs = {"refs/heads/" + name: name for name in branches}
    output = service.git(repo, "ls-remote", "--refs", "origin", *refs).stdout
    found = dict.fromkeys(branches)
    for line in output.splitlines():
        oid, ref = line.split()
        if ref not in refs or not COMMIT.fullmatch(oid):
            raise GoalError("note_remote_ref_unconfirmed")
        found[refs[ref]] = oid
    return found


def pending_note(note):
    note.update(status="submission_pending", resume=dict(
        operation="delivery.resume", note_id=note["note_id"], version=note["version"],
        guidance=("기존 PR의 종료 상태와 전송된 ref를 다시 확인합니다. 공유 source ref에 전송된 커밋은 유지됩니다."
                  if note.get("pr_state") in ("closed", "merged") else
                  "같은 버전의 원격 PR과 refs를 대조한 뒤 미확인 단계부터 재개합니다.")))


class Reconciliation:
    def __init__(self, service, product, note, project, central, route):
        self.service, self.product, self.note = service, product, note
        self.project, self.central, self.route = project, central, route
        self.branch = route[-1]
        self.backup = f"jal-harness/note-sources/{note['note_id']}/{note['version']}"
        self.journal = note.setdefault("reconciliation", {"effects": {}})
        self.errors = (ValueError, OSError, subprocess.SubprocessError, service.api.WorkflowError, KeyError, TypeError)

    def save(self):
        record(self.product, self.note)

    def inspect(self):
        # 원격마다 조회 결과를 따로 남겨 일부 통신 실패에도 관측한 사실을 보존한다.
        observed = {}
        self.journal["observed"] = observed
        failures = []
        checks = (
            ("source", lambda: remote_heads(self.service, self.project, SHARED, self.backup)),
            ("candidate", lambda: remote_heads(self.service, self.central, self.branch)[self.branch]),
            ("pr", self.pull_request),
        )
        for name, check in checks:
            try:
                observed[name] = check()
            except self.errors as exc:
                observed[name + "_error"] = str(exc)
                failures.append(exc)
        pr = observed.get("pr")
        if pr and not self.note.get("submission_commit"):
            self.note.update(pr_state=pr["state"], pr_head_sha=pr["head_sha"])
        elif "pr_error" in observed and not self.note.get("submission_commit"):
            self.note.update(pr_state="unconfirmed", pr_head_sha=None)
        source = self.note.get("source_commit")
        if source and "source" in observed:
            tips = [tip for tip in observed["source"].values() if tip]
            state = "not_advertised"
            if source in tips:
                state = "transferred"
            else:
                for tip in tips:
                    ancestry = self.service.git(self.project, "merge-base", "--is-ancestor", source, tip, check=False)
                    if ancestry.returncode == 0:
                        state = "transferred"
                        break
                    if ancestry.returncode not in (0, 1):
                        state = "unconfirmed"
            observed["source_status"] = state
        head = self.note.get("central_head")
        if head and "candidate" in observed:
            observed["candidate_status"] = "transferred" if observed["candidate"] == head else "not_advertised"
        if head and "pr" in observed:
            observed["pr_status"] = ("advertises_head" if pr and pr["head_sha"] == head else "not_applied")
        self.save()
        if failures:
            raise failures[0]
        return observed

    def pull_request(self):
        pr = delivery_pr.locate(self.central, *self.route, self.note.get("number"))
        if pr:
            compare_pull_head(self.service, self.central, pr)
            marker = self.note.get("candidate_id")
            title, body = pr.pop("title", None), pr.pop("body", None)
            pr.update(marker_in_title=bool(marker and title == marker),
                      marker_confirmed=bool(marker and marker in (title, body)))
        return pr

    def ensure_open(self, observed, *, head=None):
        pr, tip = observed["pr"], observed["candidate"]
        allowed = {self.note.get("previous_commit"), self.note.get("central_head")} - {None}
        if pr:
            if pr["state"] != "open":
                raise delivery_pr.InactivePR(pr)
            if pr["head_sha"] not in allowed or tip not in (None, pr["head_sha"]):
                raise GoalError("note_pr_head_changed")
        elif tip is not None and tip not in allowed:
            raise GoalError("note_branch_conflict")
        if head and (tip != head or (pr and pr["head_sha"] != head)):
            raise GoalError("note_pr_head_unconfirmed")
        return pr

    def effect(self, name, intent, perform, guard):
        # Git lease와 PR 상태는 별개다. 양쪽 관측을 변경 전후에 남긴다.
        intent["status"] = "prepared"
        self.journal["effects"][name] = intent
        if not self.note.get("submission_commit"):
            pending_note(self.note)
        self.save()
        guard(self.inspect())
        intent["status"] = "intent"
        self.save()
        try:
            perform()
        except self.errors as exc:
            intent["error"] = str(exc)
            self.note["last_error"] = str(exc)
            self.save()
        try:
            observed = self.inspect()
        except self.errors as exc:
            intent.update(status="unconfirmed", observed=self.journal["observed"])
            self.note["last_error"] = str(exc)
            self.save()
            raise
        intent.update(status="observed", observed=observed)
        self.save()
        return observed

    def push(self, name, repo, branch, old, head, observed):
        if old == head:
            return observed
        destination = self.service.central_url if name == "candidate" else self.service.project_url
        def guard(observed):
            self.ensure_open(observed)
            actual = observed["candidate"] if name == "candidate" else observed["source"][branch]
            if actual != old:
                raise GoalError("note_branch_conflict")
        branch_ref = "refs/heads/" + branch
        observed = self.effect(name, dict(destination=destination, ref=branch_ref, old=old, new=head),
                               lambda: push_checked(repo, self.service, branch, old, head), guard)
        self.ensure_open(observed)
        actual = observed["candidate"] if name == "candidate" else observed["source"][branch]
        if actual != head:
            raise GoalError(self.journal["effects"][name].get("error") or "note_remote_ref_unconfirmed")
        return observed

    def recover_closed(self):
        observed = self.inspect()
        pr = observed["pr"]
        effect = self.journal["effects"].get("candidate")

        def recoverable(snapshot):
            current = snapshot["pr"]
            return (effect and current and current["state"] == "closed"
                    and effect["status"] != "prepared"
                    and effect["ref"] == "refs/heads/" + self.branch
                    and effect["destination"] == self.service.central_url
                    and effect["old"] == current["head_sha"] == self.note.get("previous_commit")
                    and effect["new"] == self.note.get("central_head") == snapshot["candidate"]
                    and effect["old"] and effect["new"] != effect["old"])
        if recoverable(observed):
            effect.update(status="observed", observed=observed)

            def guard(snapshot):
                if not recoverable(snapshot):
                    raise GoalError("note_candidate_restore_conflict")
            ref, previous, head = effect["ref"], effect["old"], effect["new"]
            delivery_pr.confirm_push_target(self.central)
            result = self.effect("candidate_restore", dict(destination=self.service.central_url, ref=ref, old=head, new=previous),
                                 lambda: self.service.git(self.central, "push", f"--force-with-lease={ref}:{head}",
                                                          "origin", f"{previous}:{ref}"), guard)
            if result["candidate"] != previous or result["pr"] != pr:
                raise GoalError(self.journal["effects"]["candidate_restore"].get("error") or "note_candidate_restore_unconfirmed")
        if pr and pr["state"] != "open":
            raise delivery_pr.InactivePR(pr)
        raise GoalError("note_pr_state_changed")


def stage_source(service, product, note, project, approval):
    source = note.get("source_commit")
    shared = service.ref(project, SHARED)
    if source and "evidence_files" in note:
        restore(service, project, note, "source", source)
    elif source:
        raise GoalError("note_source_unconfirmed")
    else:
        blobs = source_material(service, product, note, project, approval)
        parent = shared or service.ref(project, product["target_branch"])
        source = service.commit(project, parent, blobs, note["candidate_id"])
        preserve(service, project, note, "source", source)
        note["source_commit"] = source
        record(product, note)
    return source


def publish_source(service, product, note, project, source, reconciliation, observed):
    shared = observed["source"][SHARED]
    evidence = note.get("evidence_commit")
    public_tips = (service.ref(project, product["target_branch"]), service.ref(project, product["feature_branch"]))
    if (evidence and not (note.get("public_reproduction") or note.get("evidence_approval"))
            and not any(tip and not service.git(project, "merge-base", "--is-ancestor", evidence, tip, check=False).returncode
                        for tip in public_tips)):
        raise GoalError("evidence_source_unreachable")
    def ancestor(older, newer):
        result = service.git(project, "merge-base", "--is-ancestor", older, newer, check=False)
        if result.returncode not in (0, 1):
            raise GoalError("note_source_ancestry_unconfirmed")
        return result.returncode == 0

    if not shared or ancestor(shared, source):
        return reconciliation.push("source", project, SHARED, shared, source, observed)
    if not ancestor(source, shared):
        # 공유 ref가 별도 이력으로 다시 생긴 경우 승인한 출처만 별도 ref에서 복구한다.
        backup = reconciliation.backup
        previous = observed["source"][backup]
        if previous and previous != source:
            raise GoalError("note_source_ref_conflict")
        return reconciliation.push("source_version", project, backup, previous, source, observed)
    return observed


def repair_source(product, note, service):
    source = note.get("source_commit")
    if not (source and note.get("submission_commit") and note.get("evidence_files")):
        return
    with service.scratch() as scratch:
        project = service.clone(service.project_url, scratch / "project")
        if service.note_source_advertised(project, source, note["note_id"], note["version"]):
            return
        central = service.clone(service.central_url, scratch / "central")
        route, _ = central_location(central, service, product, note)
        reconciliation = Reconciliation(service, product, note, project, central, route)
        observed = reconciliation.inspect()
        pr = observed["pr"]
        if pr["state"] != "open" or pr["head_sha"] != note["submission_commit"]:
            return
        if "JAL_GOAL_PR_HOST_ARGV" not in os.environ and not pr["marker_confirmed"]:
            raise GoalError("note_pr_marker_unconfirmed")
        restore(service, project, note, "source", source)
        publish_source(service, product, note, project, source, reconciliation, observed)


def submit(product, note, service, approval):
    with service.scratch() as scratch:
        central = service.clone(service.central_url, scratch / "central")
        route, target = central_location(central, service, product, note)
        if note.get("central_default", route[1]) != route[1]:
            raise GoalError("note_central_default_changed")
        project = service.clone(service.project_url, scratch / "project")
        reconciliation = Reconciliation(service, product, note, project, central, route)
        try:
            submit_version(product, note, service, approval, reconciliation, target)
        except delivery_pr.InactivePR:
            if reconciliation.journal["effects"].get("candidate"):
                reconciliation.recover_closed()
            raise


def submit_version(product, note, service, approval, reconciliation, target):
    central, project, route = reconciliation.central, reconciliation.project, reconciliation.route
    reconciliation.ensure_open(reconciliation.inspect())
    source = stage_source(service, product, note, project, approval)
    payload = service.regular_blob(project, source, note["source_path"])
    digest = note["candidate_sha256"]
    if sha256(payload).hexdigest() != digest:
        raise GoalError("note_candidate_hash_changed")
    prefix = f".ai_planning/knowledge/inbox/{product['project']}/{digest}"
    files = {prefix + "/candidate.json": payload}
    entries = []
    for item in note["evidence_files"]:
        path = item["path"]
        bundled = prefix + "/evidence/" + path
        raw = service.regular_blob(project, source, path)
        if sha256(raw).hexdigest() != item["sha256"]:
            raise GoalError("note_evidence_hash_changed")
        files[bundled] = raw
        entries.append(dict(source_path=path, source_commit=source, bundle_path=bundled, sha256=item["sha256"]))
    manifest = dict(service.targets, candidate_path=note["source_path"], candidate_sha256=digest,
                    source_commit=source, evidence_files=entries)
    files[prefix + "/manifest.json"] = encoded(manifest)
    head = note.get("central_head")
    if head:
        restore(service, central, note, "central", head)
    else:
        old = note.get("previous_commit")
        head = service.commit(central, target, files, note["candidate_id"], [old] if old else [])
        preserve(service, central, note, "central", head)
        note.update(central_head=head, central_base=target, central_branch=route[-1], central_default=route[1],
                    candidate_path=prefix + "/evidence/" + note["markdown_path"])
        record(product, note)
    changed = service.git(central, "diff", "--no-renames", "--name-only", "-z", note["central_base"], head, binary=True).stdout
    if ({path.decode() for path in changed.split(b"\0") if path} != files.keys()
            or any(service.regular_blob(central, head, path) != raw for path, raw in files.items())):
        raise GoalError("unexpected_note_diff")
    ancestor = service.git(central, "merge-base", "--all", target, head).stdout.splitlines()
    if len(ancestor) != 1 or ancestor[0] == head:
        raise GoalError("note_central_base_unconfirmed")
    visible = service.git(central, "diff", "--no-renames", "--name-only", "-z", ancestor[0], head, binary=True).stdout
    if any(path.decode() not in files for path in visible.split(b"\0") if path):
        raise GoalError("unexpected_note_diff")
    observed = reconciliation.inspect()
    reconciliation.ensure_open(observed)
    observed = publish_source(service, product, note, project, source, reconciliation, observed)
    observed = reconciliation.push("candidate", central, route[-1], observed["candidate"], head, observed)
    current = reconciliation.ensure_open(observed, head=head)
    marker = note["candidate_id"]

    def update_pr(action, number):
        def guard(snapshot):
            previous = reconciliation.ensure_open(snapshot, head=head)
            if (previous["number"] if previous else None) != number:
                raise GoalError("note_pr_state_changed")
        intent = dict(destination=service.central_repo, base=route[1], ref=route[2], number=number,
                      old=head if current else None, new=head, marker=marker)
        options = dict(number=number) if number else dict(draft=False)
        return reconciliation.effect(action, intent, lambda: delivery_pr.call(central, action, *route,
                                                                              marker=marker, **options), guard)

    if current:
        if "JAL_GOAL_PR_HOST_ARGV" not in os.environ and not current["marker_in_title"]:
            observed = update_pr("remark", current["number"])
    else:
        observed = update_pr("create", None)
    receipt = reconciliation.ensure_open(observed, head=head)
    if not receipt or ("JAL_GOAL_PR_HOST_ARGV" not in os.environ and not receipt["marker_in_title"]):
        effect = reconciliation.journal["effects"].get("remark" if current else "create", {})
        raise GoalError(effect.get("error") or "note_pr_receipt_unconfirmed")
    if observed.get("source_status") != "transferred":
        raise GoalError("note_source_unconfirmed")
    note.update(status="submitted", central=service.central_repo, number=receipt["number"], url=receipt["url"],
                submission_commit=head, pr_head_sha=head, pr_state=receipt["state"], review_status="awaiting_review")
    note.pop("last_error", None)
    note.pop("resume", None)


def refresh_review(note, service):
    if not note.get("submission_commit"):
        raise GoalError("note_not_submitted")
    row = status_record(service, note)
    try:
        if note.get("bundle_id"):
            from submission_bundle import refresh_status
            refresh_status(service, row, note)
        else:
            service.refresh_note_status(row, note)
    finally:
        if row.get("remote_state"):
            note.update(pr_state=row["remote_state"].lower(), pr_head_sha=row["pr_head_sha"])
    note.update(review_status=row.get("review_status", row["review"]["decision"]), review=row["review"],
                promotions=row.get("promotions", []), reflection=row.get("reflection", {"state": "unknown"}),
                application=row.get("application", {"state": "unknown"}), status=row["status"],
                review_checked_sha=row.get("review_checked_sha", row["pr_head_sha"]))
    note.pop("last_error", None)


def status_record(service, note):
    result = dict(note.get("targets", service.targets), note_id=note["note_id"], version=note["version"],
                  task=note["task"], lead=note["lead"], status=note["status"], submission_status=note["status"],
                  last_error=note.get("last_error"), source_commit=note.get("source_commit"),
                  review_status=note.get("review_status"), remote_state=(note.get("pr_state") or "").upper() or None)
    if note.get("candidate_id"):
        result.update(candidate_id=note["candidate_id"], candidate_sha256=note["candidate_id"].rsplit(":", 1)[-1],
                      candidate_path=note.get("source_path") or f".ai_planning/knowledge/notes/{note['note_id']}/candidate.json")
    result.update(pr_url=note.get("url"), pr_number=note.get("number"), head_sha=note.get("submission_commit"),
                  pr_head_sha=note.get("pr_head_sha"))
    for key in ("review", "promotions", "reflection", "application", "review_checked_sha", "reconciliation", "resume",
                "bundle_id", "bundle_member"):
        if key in note:
            result[key] = note[key]
    return result


def archive_controls_publication(product):
    from . import final_approval, ownership

    common = store.common_directory(product["checkout"])
    registry = common / ownership.REGISTRY
    if not registry.is_file():
        return False
    data = json.loads(registry.read_bytes())
    if ownership.migrated(data):
        data = ownership.compat_read(common, data)
    task = next((entry for entry in data["tasks"] if entry["task_id"] == product["task"]), None)
    if task:
        return final_approval.required(task)
    return bool(data.get("archive_receipts", {}).get(product["task"], {}).get("final_approval"))


def execute(product, operation, req):
    base = Path(product["checkout"])
    note = product.get("note")
    current = True
    approval = req.get("evidence_approval")
    if operation == "delivery.complete":
        fields(req, ("goal_id", "actor", "knowledge"), ("evidence_approval", "candidate_key"))
        controlled = archive_controls_publication(product)
        versioned = controlled and product.get("handoff_protocol")
        candidate_key = req.get("candidate_key", "default")
        if not isinstance(candidate_key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", candidate_key):
            raise GoalError("invalid_candidate_key")
        if "candidate_key" in req and (not versioned or req["knowledge"] is None):
            raise GoalError("candidate_key_requires_archive_note")
        if versioned:
            heads = product.get("archive_notes", {})
            selected = heads.get(candidate_key)
            if selected:
                note = next((version for version in versions(base, selected["note_id"])
                             if version["version"] == selected["version"]), None)
                if note is None:
                    raise GoalError("note_version_not_found")
            elif heads or candidate_key != "default":
                note = None
        body = req["knowledge"]
        if body is None:
            save(product, note_decision="none")
            return {"status": "no_knowledge"}
        required = ("observation", "conditions", "limitations", "validation", "evidence_ref")
        fields(body, required, ("public_reproduction", "evidence_files"))
        for key in body.keys() - {"evidence_files"}:
            text(body[key])
        paths = body.get("evidence_files", [])
        if not isinstance(paths, list) or any(not isinstance(path, str) or not path.strip() for path in paths):
            raise GoalError("invalid_request")
        if body["validation"] not in ("fact", "hypothesis"):
            raise GoalError("invalid_note_validation")
        if not note or body != note["knowledge"]:
            previous = note or {}
            if (previous.get("central_head") or previous.get("source_commit")) and not previous.get("submission_commit"):
                raise GoalError("resume_pending_note_version")
            note = dict(note_id=previous.get("note_id") or uuid4().hex, version=previous.get("version", 0) + 1,
                        knowledge=body, project=product["project"], lead=product["lead"], task=product["task"],
                        central=product["central_id"], central_remote=product.get("central_remote"),
                        status="confirmed", confirmed_at=workers.now(), validation_status=body["validation"],
                        target_sha=product.get("head_sha", product["base_sha"]),
                        previous_commit=previous.get("submission_commit") or previous.get("previous_commit"))
            if previous.get("number"):
                note.update(number=previous["number"], url=previous["url"])
        if versioned:
            from . import archive_handoff
            from .delivery import ensure_work
            api, work = workflow(), ensure_work(product)
            note["candidate_key"] = candidate_key
            try:
                note["archive_material"] = archive_handoff.freeze(api, work, product, note)
            except GoalError as exc:
                if str(exc) != "handoff_version_changed":
                    raise
                note.pop("archive_material")
                note.update(version=note["version"] + 1, confirmed_at=workers.now())
                note["archive_material"] = archive_handoff.freeze(api, work, product, note)
        product["note_decision"] = "confirmed"
        record(product, note)
    elif operation == "delivery.review_refresh":
        fields(req, ("goal_id", "actor"), ("version",))
        if "version" in req and note:
            integer(req["version"], 1)
            selected = [row for row in versions(base, note["note_id"]) if row["version"] == req["version"]]
            if not selected:
                raise GoalError("note_version_not_found")
            current = note["version"] == req["version"]
            note = selected[0]
    else:
        fields(req, ("goal_id", "actor"), ("evidence_approval",))
    if not note or (product.get("note_decision") == "none" and operation != "delivery.review_refresh"):
        return {"status": "no_knowledge"}
    reviewing = operation == "delivery.review_refresh" or bool(note.get("submission_commit"))
    if not reviewing and archive_controls_publication(product):
        note.update(status="deferred", publication_scope="archive_candidate_required")
        record(product, note)
        return note
    api = workflow()
    try:
        from project_discovery import note_policy
    except ImportError:
        note_policy = None
    try:
        if not reviewing and (configured_mode(base) != "central" or not note_policy or
                              note_policy(api.RESOLVER, base, product["central_id"], product["project"]) != "approved"):
            note.update(status="deferred")
        else:
            service = connection(product, note, api)
            if reviewing:
                try:
                    refresh_review(note, service)
                except (api.WorkflowError, GoalError):
                    if (operation != "delivery.resume" or not note_policy or
                            note_policy(api.RESOLVER, base, product["central_id"], product["project"]) != "approved"):
                        raise
                    with host.attempt_lock(store.database_path(base), "delivery-note-source", wait=True):
                        repair_source(product, note, service)
                    refresh_review(note, service)
            else:
                with host.attempt_lock(store.database_path(base), "delivery-note-source", wait=True):
                    submit(product, note, service, approval)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError, api.WorkflowError, api.RESOLVER.ResolveError) as exc:
        if isinstance(exc, delivery_pr.InactivePR):
            seen = exc.observation
            note.update(pr_state=seen["state"], pr_head_sha=seen["head_sha"], review_status=seen["state"],
                        number=seen["number"], url=seen["url"])
        elif reviewing:
            note["review_status"] = "unconfirmed"
        if not reviewing:
            pending_note(note)
        note["last_error"] = str(exc)
        record(product, note, current=current)
        return dict(note, error=str(exc))
    record(product, note, current=current)
    return note
