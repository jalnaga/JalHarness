"""프로젝트의 인계본을 하나의 중앙 제출 PR로 게시한다."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from uuid import uuid4

from goal_runtime import archive_handoff, delivery, delivery_notes, host, store
from knowledge_check import (
    BUNDLE_ATTRIBUTION as ATTRIBUTION, BUNDLE_ID as IDENTIFIER, bundle_body_path as body_path,
    bundle_evidence_path as evidence_path, bundle_paths as central_paths, bundle_prefix as prefix,
    validate_submission_bundle as validate_manifest,
)
from knowledge_submission import Submission, sha
from task_workflow import Tasks, locked

REFERENCE = ("project", "task_id", "note_id", "version")


def member_key(row):
    return tuple(row[key] for key in REFERENCE)


def attribution(member):
    return {key: member[key] for key in ATTRIBUTION}


def project_body(member):
    return ".ai_planning/knowledge/notes/" + member["note_id"] + "/bundle-candidate.json"


class Bundle:
    def __init__(self, args, api):
        self.api = api
        self.central, marker, _, _ = api.central_state(args.central)
        self.central_id = marker["id"]
        remotes = api.RESOLVER.git_output(self.central, "config", "--local", "--get-all", "remote.origin.url").splitlines()
        if len(remotes) != 1:
            self.fail("중앙 origin 원격을 유일하게 지정하세요.")
        self.remote = api.checked_remote(remotes[0])
        self.root = api.RESOLVER.harness_home().resolve() / "submission-bundles" / api.digest(
            dict(central=self.central_id, remote=self.remote))
        self.request = api.read_json(args.request)
        if not isinstance(self.request, dict):
            self.fail("묶음 요청은 JSON 객체여야 합니다.")
        self.identifier = self.request.get("bundle_id") if args.operation != "draft" else uuid4().hex
        if not isinstance(self.identifier, str) or not IDENTIFIER.fullmatch(self.identifier):
            self.fail("묶음 ID를 확인하세요.")
        self.directory = self.root / self.identifier
        self.file = self.directory / "bundle.json"
        api.no_symlink_path(self.file)
        self.data = None

    def fail(self, reason):
        raise self.api.WorkflowError(reason)

    def save(self):
        self.api.atomic_write(self.file, self.api.encoded(self.data))

    def service(self, project):
        service = Submission(SimpleNamespace(project=project), self.api)
        if service.targets["central_id"] != self.central_id or service.central_url != self.remote:
            self.fail("프로젝트 승인 대상과 묶음 중앙이 다릅니다.")
        return service

    def project(self, ref):
        if (not all(isinstance(ref.get(k), str) and ref[k] for k in REFERENCE[:3])
                or not IDENTIFIER.fullmatch(ref["note_id"]) or type(ref.get("version")) is not int
                or ref["version"] < 1):
            self.fail("프로젝트·작업·노트 버전을 확인하세요.")
        base = Path(ref["project"]).resolve()
        service = self.service(base)
        tasks = Tasks(SimpleNamespace(target=base, task=ref["task_id"], command="task-status"), self.api)
        if base != tasks.base:
            self.fail("출처 프로젝트의 기준 checkout이 필요합니다.")
        return base, service, tasks

    def unpublished(self, service):
        if self.data.get("pr") or (self.data.get("head") and self.remote_tip(
                service, self.remote, "refs/heads/jal-harness/submission-bundle/" + self.identifier)):
            self.fail("게시한 중앙 묶음은 기존 PR로 재개하세요.")

    def receive(self):
        base, service, tasks = self.project(self.request)
        changed = self.data.get("manifest")
        if changed:
            self.unpublished(service)
        with host.attempt_lock(store.database_path(base), "delivery:" + self.request["task_id"], wait=True), locked(tasks.lock):
            registry = tasks.read()
            task = tasks.task(registry)
            archive = task.get("archive", {})
            group = archive.get("handoff", {})
            entries = archive_handoff.candidates(group)
            handoff = entries.get(self.request["note_id"], {})
            item = handoff.get("item", {})
            claimed = handoff.get("bundle_id")
            if claimed and claimed != self.identifier:
                if not IDENTIFIER.fullmatch(claimed):
                    self.fail("기존 묶음 ID를 확인하세요.")
                previous = self.api.read_json(self.root / claimed / "bundle.json")
                if not previous.get("manifest") or list(member_key(dict(self.request, project=str(base)))) in previous["selection"]:
                    self.fail("기존 묶음이 아직 이 후보를 소유합니다.")
            if (archive.get("state") != "submission_pending" or handoff.get("status") not in ("preserved", "received", "deferred")
                    or handoff.get("coordinator", task["coordinator"]) != self.data["coordinator"]
                    or group["targets"] != service.targets
                    or (handoff["authorization"] == "persist" and not group.get("policy_applied"))
                    or any(item.get(key) != self.request[key] for key in REFERENCE[1:])
                    or archive.get("verified_head") != group["integrated"]
                    or any(row.get("parent_task") == task["task_id"] for row in registry["tasks"])):
                self.fail("검증·공유 승인·보존 기록과 인계 요청이 일치하지 않습니다.")
            archive_handoff.material(self.api, base, item)
            member = dict(project=str(base), task_id=item["task_id"], note_id=item["note_id"],
                          version=item["version"], item=item, targets=service.targets, integrated=group["integrated"],
                          target_branch=archive["default"], deferred=handoff["status"] == "deferred")
            known = next((row for row in self.data["members"] if member_key(row) == member_key(member)), None)
            if known and dict(known, deferred=member["deferred"]) != member:
                self.fail("초안에 저장한 출처 버전이 변경되었습니다.")
            if known is None:
                self.data["members"].append(member)
                if changed:
                    self.data["needs_reconfirm"] = True
                self.save()
            elif known["deferred"] != member["deferred"]:
                known.update(deferred=member["deferred"])
                if changed:
                    self.data["needs_reconfirm"] = True
                self.save()
            handoff.update(status="deferred" if member["deferred"] else "received", bundle_id=self.identifier,
                           coordinator=self.data["coordinator"])
            archive_handoff.summarize(task, group, entries)
            tasks.save(registry)

    def clone(self, service, remote, name):
        repo = self.directory / name
        self.api.no_symlink_path(repo)
        if not repo.exists():
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="clone-") as scratch:
                temporary = Path(scratch) / "repo"
                service.clone(remote, temporary)
                temporary.rename(repo)
        actual = service.git(repo, "config", "--local", "--get", "remote.origin.url").stdout.strip()
        if actual != remote:
            self.fail("묶음 Git 저장소의 원격이 변경되었습니다.")
        return repo

    def remote_tip(self, service, remote, ref):
        result = service.execute(["git", "ls-remote", remote, ref]).stdout.splitlines()
        if not result:
            return None
        fields = result[0].split()
        if len(result) != 1 or len(fields) != 2 or fields[1] != ref:
            self.fail("게시 대상 ref를 유일하게 확인할 수 없습니다.")
        return service.full_sha(fields[0])

    def finalize(self):
        supplied = self.request.get("members")
        if not isinstance(supplied, list) or not supplied:
            self.fail("확정할 묶음 구성원을 지정하세요.")
        references = []
        for row in supplied:
            if (not isinstance(row, dict) or set(row) != set(REFERENCE)
                    or not all(isinstance(row[key], str) and row[key] for key in REFERENCE[:3])
                    or type(row["version"]) is not int or row["version"] < 1):
                self.fail("확정할 프로젝트·작업·노트·버전을 확인하세요.")
            references.append(member_key(dict(row, project=str(Path(row["project"]).resolve()))))
        received = {member_key(row): row for row in self.data["members"]}
        if len(set(references)) != len(references) or any(key not in received for key in references):
            self.fail("묶음 인수를 마친 버전만 중복 없이 지정하세요.")
        ordered = [received[key] for key in references]
        _, service, _ = self.project(ordered[0])
        previous = self.data.get("manifest") or {}
        main = service.preflight()[service.central_repo]
        central = self.remote_tip(service, self.remote, "refs/heads/" + main)
        if not central:
            self.fail("승인할 중앙 기본 브랜치 SHA를 확인할 수 없습니다.")
        if previous:
            unchanged = (references == list(map(tuple, self.data["selection"]))
                         and previous["central_branch"] == main and previous["central_base"] == central)
            if unchanged and not self.data.get("needs_reconfirm"):
                return
            self.unpublished(service)
        sources = dict(self.data.get("source_members") or {item["note_id"]: item for item in previous.get("members", [])})
        members = []
        for row in ordered:
            if row["deferred"]:
                self.fail("공유를 보류한 후보는 제출 목록에서 제외하세요.")
            base, service, tasks = self.project(row)
            task = tasks.task(tasks.read())
            group = task.get("archive", {}).get("handoff", {})
            handoff = archive_handoff.candidates(group).get(row["note_id"], {})
            if (handoff.get("bundle_id") != self.identifier or handoff.get("status") != "received"
                    or handoff.get("item") != row["item"]):
                self.fail("프로젝트 후보의 인수 기록이 일치하지 않습니다.")
            raw, evidence = archive_handoff.material(self.api, base, row["item"])
            item = row["item"]
            member = {k: item[k] for k in ("project_id", "task_id", "note_id", "version", "body_sha256", "evidence")}
            member["project_remote"] = service.project_url
            member["source_ref"] = f"refs/heads/jal-harness/bundle-sources/{self.identifier}/{item['note_id']}"
            repo = self.clone(service, service.project_url, "source-" + item["note_id"])
            pinned = sources.get(item["note_id"])
            files = dict(evidence, **{project_body(member): raw})
            if pinned:
                if member != {key: pinned[key] for key in member}:
                    self.fail("이 묶음의 기존 출처와 노트 판본이 다릅니다.")
                member["source_sha"] = pinned["source_sha"]
                for path, content in files.items():
                    if service.regular_blob(repo, member["source_sha"], path) != content:
                        self.fail("확정한 출처 바이트가 달라졌습니다.")
            else:
                target_ref = "refs/heads/" + row["target_branch"]
                target = self.remote_tip(service, service.project_url, target_ref)
                if not target:
                    self.fail("검증한 제품 이력을 프로젝트 원격에서 찾을 수 없습니다.")
                service.git(repo, "fetch", service.project_url, target_ref)
                service.git(repo, "merge-base", "--is-ancestor", row["integrated"], target)
                member["source_sha"] = service.commit(repo, row["integrated"], files,
                                                        "JalHarness 제출 출처 " + self.identifier)
                service.git(repo, "update-ref", "refs/jal-harness/bundle", member["source_sha"])
                sources[item["note_id"]] = member
            members.append(member)
        manifest = dict(schema_version=1, bundle_id=self.identifier, central_id=self.central_id, central_remote=self.remote,
                        central_branch=main, central_base=central, members=members)
        plan = dict(manifest=manifest, expected_diff=central_paths(manifest),
                    plan_revision=self.data.get("plan_revision", 0) + 1)
        self.data.update(**plan, selection=references, plan_sha256=self.api.digest(plan), source_members=sources)
        self.data.pop("needs_reconfirm", None)
        self.data.pop("head", None)
        self.save()

    def record_member(self, row, member, receipt):
        base, service, tasks = self.project(row)
        with host.attempt_lock(store.database_path(base), "delivery:" + row["task_id"], wait=True), locked(tasks.lock):
            registry = tasks.read()
            task = next((item for item in registry["tasks"] if item["task_id"] == row["task_id"]), None)
            if task is None:
                archive = registry.get("archive_receipts", {}).get(row["task_id"], {})
            else:
                archive = task["archive"]
            group = archive.get("handoff", {})
            entries = archive_handoff.candidates(group)
            handoff = entries.get(row["note_id"], {})
            if handoff.get("bundle_id") != self.identifier or handoff.get("item") != row["item"]:
                self.fail("프로젝트의 제출 인수 기록이 변경되었습니다.")
            note, = [version for version in delivery_notes.versions(base, row["note_id"])
                     if version["version"] == row["version"]]
            if handoff.get("status") == "submitted":
                if handoff.get("pr") != receipt or note.get("submission_commit") != receipt["head"]:
                    self.fail("저장된 프로젝트 제출 영수증이 원격 PR과 다릅니다.")
                return
            product = delivery.status(base, row["task_id"])
            if not product or not task or handoff.get("status") != "received":
                self.fail("프로젝트 제출 대기 기록을 확인할 수 없습니다.")
            receipt_keys = ("bundle_id", "bundle_member", "submission_commit", "url")
            stored = {key: note.get(key) for key in receipt_keys} if note.get("submission_commit") else None
            note.update(status="submitted", url=receipt["url"], number=receipt["number"],
                        submission_commit=receipt["head"], pr_head_sha=receipt["head"], source_commit=member["source_sha"],
                        candidate_id=service.identity(member["body_sha256"]), source_path=project_body(member),
                        bundle_id=self.identifier, bundle_member=attribution(member),
                        bundle_origins={r["note_id"]: {key: r[key] for key in ("project_id", "project_remote", "task_id")}
                                        for r in self.data["manifest"]["members"]})
            if stored:
                if stored != {key: note[key] for key in receipt_keys}:
                    self.fail("기존 노트 제출 영수증과 원격 PR이 다릅니다.")
            else:
                current = product.get("note", {})
                delivery_notes.record(product, note, current=(current.get("note_id"), current.get("version")) ==
                                      (row["note_id"], row["version"]))
            handoff.update(status="submitted", pr=receipt, member=attribution(member))
            archive_handoff.summarize(task, group, entries)
            archive["knowledge"]["submitted"][row["item"]["candidate_path"]] = receipt
            tasks.save(registry)

    def submit(self):
        manifest = self.data.get("manifest")
        if not manifest or self.data.get("needs_reconfirm") or self.request.get("expect_plan") != self.data.get("plan_sha256"):
            self.fail("확정한 묶음 계획 해시를 확인하세요.")
        plan = {key: self.data[key] for key in ("manifest", "expected_diff", "plan_revision") if key in self.data}
        if self.api.digest(plan) != self.data["plan_sha256"]:
            self.fail("확정한 묶음 계획이 변경되었습니다.")
        received = {member_key(row): row for row in self.data["members"]}
        selected = [received[tuple(key)] for key in self.data["selection"]]
        files = {prefix(self.identifier) + "/manifest.json": self.api.encoded(manifest)}
        for row, member in zip(selected, manifest["members"], strict=True):
            base, service, _ = self.project(row)
            if service.targets != row["targets"]:
                self.fail("프로젝트 공유 목적지가 변경되었습니다.")
            service.preflight()
            raw, evidence = archive_handoff.material(self.api, base, row["item"])
            repo = self.clone(service, service.project_url, "source-" + member["note_id"])
            ref, wanted = member["source_ref"], member["source_sha"]
            for relative, content in dict(evidence, **{project_body(member): raw}).items():
                if service.regular_blob(repo, wanted, relative) != content:
                    self.fail("확정 출처와 보존 바이트가 다릅니다.")
            seen = self.remote_tip(service, service.project_url, ref)
            if seen is None:
                service.git(repo, "push", service.project_url, f"{wanted}:{ref}")
                seen = self.remote_tip(service, service.project_url, ref)
            if seen != wanted:
                self.fail("프로젝트 출처의 원격 SHA가 확정한 값과 다릅니다.")
            self.data.setdefault("sources", {})[member["note_id"]] = seen
            self.save()
            files[body_path(self.identifier, member)] = raw
            files.update({evidence_path(self.identifier, member, path): content for path, content in evidence.items()})
        central = self.clone(service, self.remote, "central")
        branch = "jal-harness/submission-bundle/" + self.identifier
        ref = "refs/heads/" + branch
        marker = "jal-harness:bundle:" + self.identifier
        pr = service.find_pr(marker, branch)
        target_ref = "refs/heads/" + manifest["central_branch"]
        if not pr and self.remote_tip(service, self.remote, target_ref) != manifest["central_base"]:
            self.fail("중앙 기본 SHA가 바뀌었습니다. 변경된 묶음 범위를 다시 확인하세요.")
        head = self.data.get("head")
        if head is None:
            if pr or self.remote_tip(service, self.remote, ref):
                self.fail("기록되지 않은 묶음 브랜치 또는 PR이 있습니다.")
            service.git(central, "fetch", self.remote, target_ref)
            head = service.commit(central, manifest["central_base"], files, marker)
            service.git(central, "update-ref", "refs/jal-harness/bundle", head)
            self.data["head"] = head
            self.save()
        if not pr:
            advertised = self.remote_tip(service, self.remote, ref)
            if advertised is None:
                service.git(central, "push", self.remote, f"{head}:{ref}")
                advertised = self.remote_tip(service, self.remote, ref)
            if advertised != head:
                self.fail("중앙 묶음 브랜치의 원격 SHA가 다릅니다.")
            pr = service.find_pr(marker, branch)
            if not pr:
                body = self.directory / "pr-body.md"
                self.api.atomic_write(body, (marker + "\n\n" + prefix(self.identifier) + "/manifest.json\n").encode())
                service.execute(["gh", "pr", "create", "--repo", service.central_repo, "--head", branch,
                                 "--base", manifest["central_branch"], "--title", marker, "--body-file", body])
                pr = service.find_pr(marker, branch)
        if not pr or pr["state"] not in ("OPEN", "MERGED") or pr["baseRefName"] != manifest["central_branch"]:
            self.fail("묶음 PR의 상태 또는 기본 브랜치를 확인할 수 없습니다.")
        if service.exact_head(central, pr) != head:
            self.fail("묶음 PR의 실제 head가 확정한 자료와 다릅니다.")
        diff = service.git(central, "diff", "--name-only", "-z", manifest["central_base"], head).stdout
        if sorted(diff.strip("\0").split("\0")) != self.data["expected_diff"]:
            self.fail("묶음 PR의 실제 diff가 확정 경로와 다릅니다.")
        for path, expected in files.items():
            if service.regular_blob(central, head, path) != expected:
                self.fail("묶음 PR의 실제 manifest·자료가 다릅니다.")
        receipt = dict(number=pr["number"], url=pr["url"], head=head)
        if self.data.get("pr", receipt) != receipt:
            self.fail("기존 묶음 영수증과 원격 PR이 다릅니다.")
        self.data["pr"] = receipt
        self.save()
        for row, member in zip(selected, manifest["members"], strict=True):
            self.record_member(row, member, receipt)
            completed = self.data.setdefault("recorded", [])
            if row["note_id"] not in completed:
                completed.append(row["note_id"])
                self.save()

    def run(self, operation):
        if operation == "status":
            print(json.dumps(self.api.read_json(self.file), ensure_ascii=False, indent=2))
            return
        with locked(self.directory / "bundle.lock"):
            if operation == "draft":
                actor = self.request.get("actor")
                if not isinstance(actor, str) or not actor.strip():
                    self.fail("묶음 담당 코디네이터를 지정하세요.")
                self.data = dict(bundle_id=self.identifier, coordinator=actor, members=[],
                                 central_id=self.central_id, central_remote=self.remote)
                self.save()
            else:
                self.data = self.api.read_json(self.file)
                if self.request.get("actor") != self.data["coordinator"]:
                    self.fail("등록된 묶음 코디네이터만 변경할 수 있습니다.")
                {"receive": self.receive, "finalize": self.finalize, "submit": self.submit}[operation]()
            print(json.dumps(self.data, ensure_ascii=False, indent=2))


def refresh_status(service, record, note):
    identifier = note["bundle_id"]
    branch = "jal-harness/submission-bundle/" + identifier
    pr = service.view_pr(note["url"])
    service.pr_identity(pr, branch=branch, marker="jal-harness:bundle:" + identifier)
    with service.scratch() as scratch:
        central = service.clone(service.central_url, scratch / "central")
        head = service.exact_head(central, pr)
        read = lambda path: service.regular_blob(central, head, path)
        manifest = service.object(read(prefix(identifier) + "/manifest.json"), "묶음 manifest")
        if any(manifest.get(field) != value for field, value in (
                ("central_id", service.targets["central_id"]), ("central_remote", service.central_url),
                ("central_branch", pr.get("baseRefName")))):
            service.fail("묶음 중앙 식별자와 PR 대상이 다릅니다.")
        observed = validate_manifest(identifier, manifest, read)
        origins = {row["note_id"]: {key: row[key] for key in ("project_id", "project_remote", "task_id")}
                   for row in observed.values()}
        if note.get("bundle_origins", origins) != origins:
            service.fail("묶음의 프로젝트·출처 저장소·작업 목록이 바뀌었습니다.")
        diff = service.git(central, "diff", "--name-only", "-z", manifest["central_base"], head).stdout
        if sorted(diff.strip("\0").split("\0")) != central_paths(manifest):
            service.fail("묶음 PR 범위가 manifest와 다릅니다.")
        for row in observed.values():
            remote = service.api.checked_remote(row["project_remote"])
            service.github_repo(remote)
            repo = service.clone(remote, scratch / ("source-" + row["note_id"]))
            source = row["source_sha"]
            ref = "refs/remotes/origin/" + row["source_ref"].removeprefix("refs/heads/")
            service.git(repo, "merge-base", "--is-ancestor", source, ref)
            if sha(service.regular_blob(repo, source, project_body(row))) != row["body_sha256"]:
                service.fail("묶음 본문과 원격 출처가 일치하지 않습니다.")
            for entry in row["evidence"]:
                if sha(service.regular_blob(repo, source, entry["path"])) != entry["sha256"]:
                    service.fail("묶음 근거와 원격 출처가 일치하지 않습니다.")
        member = next((row for row in observed.values() if row["note_id"] == note["note_id"]
                       and row["project_id"] == service.targets["project_id"] and row["project_remote"] == service.project_url), None)
        record.update(pr_head_sha=head, remote_state=pr["state"])
        if member != note["bundle_member"]:
            record.update(review=dict(decision="unknown", reason="후보 버전 또는 출처가 변경되었습니다.", remaining=[]))
            return
        service.review_projection(central, record)
