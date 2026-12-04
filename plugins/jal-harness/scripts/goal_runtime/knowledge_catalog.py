"""중앙 기본 이력에서 검토한 문서 버전만 로컬 검색 색인으로 투영한다."""
from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
from types import SimpleNamespace

import knowledge_check as integrity
from knowledge_submission import select_review
from .changes import git, tip
from .knowledge import workflow
from .validation import matches
from .plan import GoalError


def source(central):
    # 조회 대상 브랜치의 전환이나 미커밋 수정 중에는 이전 색인을 제공하지 않는다.
    ref = os.environ.get("JAL_GOAL_KNOWLEDGE_REF")
    if not ref:
        try:
            ref = git(central, "symbolic-ref", "refs/remotes/origin/HEAD").decode().strip().replace(
                "refs/remotes/origin/", "refs/heads/", 1)
        except GoalError:
            ref = "refs/heads/main"
            try:
                tip(central, ref)
            except GoalError:
                ref = "refs/heads/master"
    head = tip(central, ref)
    if (git(central, "rev-parse", "HEAD").decode().strip() != head or
            git(central, "status", "--porcelain", "--", integrity.BUNDLE, integrity.INBOX, integrity.INBOX_ROOT,
                ".jal-harness/projects.json", ".jal-harness/central.json")):
        raise GoalError("central_dirty")
    return head


def blob(central, revision, path):
    entry = git(central, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path)
    if not entry:
        return None
    mode, kind, oid = entry.partition(b"\t")[0].split()
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        raise GoalError("invalid_central_blob")
    return git(central, "cat-file", "blob", oid.decode())


def invalid(_reason):
    raise GoalError("invalid_review_chain")


def history(reviews, identity, submission):
    leaf = select_review(reviews, identity, submission, invalid)
    if not leaf:
        return []
    if "review_id" not in leaf:
        return [leaf]
    rows = {r["review_id"]: r for r in reviews if r["candidate_id"] == identity and r["submission_head"] == submission}
    chain = [leaf]
    while chain[-1]["supersedes"] is not None:
        chain.append(rows[chain[-1]["supersedes"]])
    return list(reversed(chain))


def versions(central, head, checker, reviews, identity):
    project, digest = integrity.CANDIDATE_ID.fullmatch(identity).groups()
    prefix = f"{integrity.INBOX_ROOT}/{project}/{digest}"
    # 후보가 실제 기본 이력에 최초 추가된 커밋에서 시작된 사슬만 허용한다.
    submitted = git(central, "log", "--diff-filter=A", "--format=%H", head, "--", prefix + "/candidate.json").splitlines()
    if len(submitted) != 1:
        return []
    submission = submitted[0].decode()
    chain = history(reviews, identity, submission)
    if not chain:
        return []
    if git(central, "diff", "--name-only", submission, head, "--", prefix):
        raise GoalError("changed_submission")
    checker.check_bundle(prefix)
    if checker.failures:
        raise GoalError("invalid_submission_bundle")
    manifest = json.loads(blob(central, submission, prefix + "/manifest.json"))
    candidate = json.loads(blob(central, submission, prefix + "/candidate.json"))
    try:
        conditions = json.loads(candidate.get("applicability", ""))
    except (ValueError, TypeError):
        conditions = None
    evidence = [e["source_path"] for e in manifest["evidence_files"]]
    previous, result = {}, []
    for review in chain:
        if review["decision"] != "accepted":
            continue
        for promotion in review["promotions"]:
            version = promotion["head_sha"]
            git(central, "merge-base", "--is-ancestor", submission, version)
            git(central, "merge-base", "--is-ancestor", version, head)
            log = blob(central, version, integrity.LOG)
            if not log or not integrity.has_token(log.decode(), identity):
                raise GoalError("missing_promotion_log")
            for doc in promotion["documents"]:
                if not (integrity.safe_relative(doc) and doc.startswith(integrity.BUNDLE + "/")
                        and checker.RESOLVER.is_concept_path(doc)):
                    raise GoalError("invalid_promotion_document")
                data = blob(central, version, doc)
                metadata = checker.metadata_of(data.decode()) if data else None
                if not metadata or identity not in integrity.ids_in(metadata.get("sources")):
                    raise GoalError("invalid_document_sources")
                actual = blob(central, head, doc)
                current = review == chain[-1] and actual == data
                status = "deleted" if actual is None else "current" if current else "historical"
                applicability = metadata.get("applies_when", "")
                structured = {k: v for k, v in conditions.items() if term_matches(applicability, v)} if isinstance(conditions, dict) else {}
                result.append(dict(candidate_id=identity, project_id=project, document=doc,
                                   document_commit=version, source_commit=manifest["source_commit"],
                                   evidence_refs=evidence if current else [], applies_when=applicability, environment=structured,
                                   supersedes=previous.get(doc), current=current, status=status,
                                   decision=chain[-1]["decision"] if not current else "accepted"))
                previous[doc] = version
    return result


def collect(central, head):
    api = workflow()
    try:
        checker = integrity.Checker(SimpleNamespace(central=central, base=None), api)
        checker.prepare()
        inbox = (blob(central, head, integrity.INBOX) or b"").decode()
        reviews = [json.loads(m.group(1)) for m in integrity.REVIEW_COMMENT.finditer(inbox)]
        if inbox.count(integrity.REVIEW_MARKER) != len(reviews) or any(checker.review_errors(r) for r in reviews):
            raise GoalError("invalid_review")
        return [r for identity in sorted({v["candidate_id"] for v in reviews})
                for r in versions(central, head, checker, reviews, identity)]
    except (integrity.UsageError, api.WorkflowError, UnicodeError, KeyError, TypeError):
        raise GoalError("invalid_central_source") from None


def rebuild(central, path):
    head = source(central)
    rows = collect(central, head)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS catalog_version (central TEXT, head TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS approved_documents (entry TEXT NOT NULL)")
        if source(central) != head:
            raise GoalError("stale_central")
        db.execute("DELETE FROM catalog_version")
        db.execute("DELETE FROM approved_documents")
        db.execute("INSERT INTO catalog_version VALUES (?,?)", (str(central), head))
        db.executemany("INSERT INTO approved_documents VALUES (?)", ((json.dumps(r),) for r in rows))
    return dict(index_status="current", central_commit=head, count=len(rows))


def term_matches(condition, value):
    terms = json.dumps(condition, ensure_ascii=False).casefold()
    return re.search(r"(?<!\w)" + re.escape(str(value).casefold()) + r"(?!\w)", terms) is not None


def applies(row, environment):
    condition = row["applies_when"]
    if row["environment"]:
        return matches(row["environment"], environment)
    if isinstance(condition, dict):
        return matches(condition, environment)
    return all(term_matches(condition, v) for v in environment.values())


def reader_domains(central, checkout):
    api = workflow()
    try:
        project, manifest = api.project_state(checkout)
        _, marker, _, registry = api.central_state(central)
        entry = registry["projects"].get(manifest["id"])
        if entry and marker["id"] == manifest["central_id"] and (central / entry["path"]).resolve() == project:
            return set(manifest["domains"]).intersection(entry["domains"])
    except (OSError, api.WorkflowError):
        pass
    return set()


def search(central, path, checkout, req):
    stale = dict(index_status="stale", results=[])
    try:
        head = source(central)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            if db.execute("SELECT central, head FROM catalog_version").fetchall() != [(str(central), head)]:
                return stale
            rows = [json.loads(r[0]) for r in db.execute("SELECT entry FROM approved_documents")]
    except (sqlite3.Error, GoalError):
        return stale
    domains = reader_domains(central, checkout)
    def visible(row):
        parts = PurePosixPath(row["document"]).relative_to(integrity.BUNDLE).parts
        return parts[0] != "domains" or (len(parts) > 2 and parts[1] in domains)
    query = req.get("query", "").casefold()
    results = []
    for row in rows:
        if not visible(row) or not applies(row, req["environment"]):
            continue
        if row["current"]:
            row["text"] = blob(central, head, row["document"]).decode()
        elif not req.get("include_history"):
            continue
        if query in row.get("text", "").casefold():
            results.append(row)
    if source(central) != head:
        return stale
    return dict(index_status="current", central_commit=head, results=results)
