"""Knowledge base: ingest, upload, sources, departments, quarantine, PII.

Eighth router out of main.py. Same rules: no prefix, full literal paths, guards
verbatim on the handlers, never `from app.main import ...`.

The ingest-sync machinery this router calls into (_sync_knowledge_dir,
_sync_docs, _prune_orphan_docs, _prune_orphan_knowledge, _source_lock,
_valid_knowledge_sources, KNOWLEDGE_DIR) now lives in app/ingest_sync.py,
which main's startup hooks drive as well. Both import it; neither re-exports
it.

MAX_UPLOAD_MB and _UPLOAD_CHUNK_BYTES move here rather than to runtime_config:
the upload handler is their only reader. tests/test_review_remediation imports
both from this module now - if a copy were left behind in main, that test would
read main's while the handler used these, identical today and silently divergent
the day either is tuned.
"""
import os
import json
import hashlib
import logging
import pathlib
import threading
import datetime as _dt

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Query,
                     UploadFile)
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app import jobs
from az_core.chunking import chunk_markdown_sections
from app.database import (add_document, list_sources, delete_source,
                          list_departments, list_pii_sources, get_source_ids,
                          delete_documents, restamp_reused_chunks,
                          chunk_metadata, restore_chunk_metadata,
                          get_rows, put_rows_back,
                          department_name_refusal, store_write_lock,
                          _prepare_chunk, _write_chunk)
from az_core.vector_store import check_records
from az_core import eval_hold as _eval_hold
from app.db import get_session
from app.ingest_sync import (KNOWLEDGE_DIR, _sync_knowledge_dir, _sync_docs,
                             _prune_orphan_docs, _prune_orphan_knowledge,
                             _source_lock, _valid_knowledge_sources)
from app.jwt_auth import (require_any_permission, require_owner, require_permission,
                          QuarantineItemId)
from app.logger import log, log_error
from app.metrics import increment
from az_core.pii import scan_pii, redact_pii
from app.runtime_config import PII_SCAN_MODE
from az_core.clock import utcnow
from az_core.env_num import env_int

logger = logging.getLogger(__name__)

router = APIRouter()


MAX_UPLOAD_MB                = env_int("MAX_UPLOAD_MB", "50")
# What the upload answers for a file of a handled type whose text could not
# be read (2026-10-31); the parser's words go to the log only.
EXTRACT_FAILED_DETAIL = ("Failed to extract text from this file. "
                         "The details are in the server's log.")
# Read granularity for uploads. Bounds how far past MAX_UPLOAD_MB a rejected
# body can push memory: at most one chunk beyond the limit, not the whole file.
_UPLOAD_CHUNK_BYTES          = 1024 * 1024
class IngestRequest(BaseModel):
    doc_id: str
    text: str
    metadata: dict = {}
    department: str = "general"


def _clears_department(current_user: dict, department: str | None) -> bool:
    """The read axis for a listing or review row: the caller's clearance
    level must reach the department's floor (rag_config.DEPARTMENT_MIN_LEVEL;
    an unlisted department fails closed to Owner-only). manage_kb is the
    action scope; the level decides what the listing may show, the same rule
    the file tools apply to directory listings. Since 2026-09-23.

    And below the Owner, only the shared department and the caller's own
    (2026-10-31) - what the chat reads for that account (rerank.retrieve: its
    own department and general, each under the level gate). With the level
    alone, a deployment that shared two departments at the Member floor
    showed an Admin in one the other's source names and held text here,
    while the chat never gives that account a word of it. Compared as the
    collections the names key (database._collection_name), the write check's
    comparison: "Sales" and the listing's label "sales" are one department."""
    from app.permissions import effective_level, is_owner
    from app.rag_config import department_min_level
    if effective_level(current_user) < department_min_level(department):
        return False
    if is_owner(current_user):
        return True
    from app.database import _collection_name
    return _collection_name(department) in {_collection_name("general"),
                                            _collection_name(current_user.get("department"))}


def _sources_the_caller_clears(current_user: dict, sources: list[dict]) -> list[dict]:
    return [s for s in sources if _clears_department(current_user, s.get("department"))]


@router.get("/api/admin/pii-sources")
def admin_pii_sources(current_user: dict = Depends(require_permission("manage_kb"))):
    """Sources flagged during PII scanning, limited to the departments the
    caller clears."""
    return {"sources": _sources_the_caller_clears(current_user, list_pii_sources()),
            "mode": PII_SCAN_MODE}


# -- Injection gate: quarantine review ----------------------------------------

@router.get("/api/admin/injection-sources")
def admin_injection_sources(current_user: dict = Depends(require_permission("manage_kb"))):
    """Sources carrying INDEXED-but-flagged chunks (tagged, not withheld),
    limited to the departments the caller clears."""
    from app.database import list_injection_flagged_sources
    from app.corpus_scan import INJECTION_SCAN_MODE
    return {"sources": _sources_the_caller_clears(current_user, list_injection_flagged_sources()),
            "mode": INJECTION_SCAN_MODE}


@router.get("/api/admin/kb/quarantine")
def admin_list_quarantine(status: str = "held",
                          current_user: dict = Depends(require_permission("manage_kb"))):
    """Content the injection gate WITHHELD from the corpus, awaiting review.
    A manage_kb surface, newest first, showing only the rows whose department
    the caller clears (the Owner sees every row). Release stays
    Owner-only below."""
    from app.models import QuarantinedDoc
    with get_session() as db:
        q = db.query(QuarantinedDoc)
        if status:
            q = q.filter(QuarantinedDoc.status == status)
        rows = [r for r in q.order_by(QuarantinedDoc.id.desc()).all()
                if _clears_department(current_user, r.department)]
        return {"items": [
            {"id": r.id, "source": r.source, "department": r.department,
             "trust_tier": r.trust_tier,
             "findings": json.loads(r.findings) if r.findings else [],
             "text_preview": (r.text or "")[:1000], "text_length": len(r.text or ""),
             "status": r.status, "created_at": r.created_at,
             "reviewed_at": r.reviewed_at}
            for r in rows
        ]}


@router.post("/api/admin/kb/quarantine/{item_id}/release")
def admin_release_quarantine(item_id: QuarantineItemId,
                             current_user: dict = Depends(require_permission("manage_kb"))):
    """Owner override: re-ingest a held document into the corpus. The
    injection tag is PRESERVED (audit), only the withholding is waived
    (quarantine_exempt) - so a released doc is still labeled untrusted at
    retrieval and still governed by the data-not-instructions prompt rules.
    Owner-role only: releasing untrusted content is a trust decision, not a
    content-management one."""
    from app.permissions import is_owner
    if not is_owner(current_user):
        raise HTTPException(status_code=403, detail="Only the owner can release quarantined content.")
    # While an eval pass holds the corpus (az_core.eval_hold, 2026-12-19):
    # refused before any work, 409.
    _eval_hold.refuse_writes()
    from app.models import QuarantinedDoc
    from app.corpus_scan import finding_types
    with get_session() as db:
        row = db.get(QuarantinedDoc, item_id)
        if not row or row.status != "held":
            raise HTTPException(status_code=404, detail="No held quarantine item with that id.")
        source, department, text = row.source, row.department, row.text
        findings = json.loads(row.findings) if row.findings else []
    # The release re-ingests to the row's department: the reserved name is
    # refused here as on every other write door (a row could only carry it
    # from before the name was reserved).
    from app.help_docs import refuse_reserved_department
    refuse_reserved_department(department)
    # Re-ingest OUTSIDE the txn (embedding is slow); tag preserved, block
    # waived.
    #
    # The row is NOT marked released yet. It used to be flipped inside the
    # block above, which commits on exit - so an embed or upsert failure below
    # left the review record saying "released" with the content deleted and
    # never re-indexed, and this path had no exception handling at all. The
    # status is a claim about the corpus, so it may only be written once the
    # corpus actually says it.
    chunks = chunk_markdown_sections(text)
    meta = {"trust": "untrusted", "injection_flagged": "true",
            "injection_types": finding_types(findings)}
    # Add-then-prune, same reasoning as the upload path: never leave a window
    # where the source is absent from the index.
    desired: dict[str, tuple[int, str]] = {}
    for i, chunk in enumerate(chunks):
        doc_id = hashlib.md5(f"{department}::{source}::{chunk}".encode(),
                             usedforsecurity=False).hexdigest()
        desired.setdefault(doc_id, (i, chunk))
    # Under the source's lock (ingest_sync._source_lock) from the index read to
    # the status write: an upload of this source running beside the re-ingest
    # would interleave the two diffs. The hold is re-checked once the lock is
    # held - an upload that finished while this waited superseded it, and
    # releasing it now would put the old text back over the new.
    with _source_lock(source):
        with get_session() as db:
            r = db.get(QuarantinedDoc, item_id)
            if not r or r.status != "held":
                raise HTTPException(status_code=404, detail="No held quarantine item with that id.")
        existing = set(get_source_ids(source, department))
        added_ids: list[str] = []
        reused_before: dict[str, dict] = {}
        rewritten: list[str] = []
        pruning: list[str] = []
        before: dict = {}
        try:
            # Every row the release may write over or prune, read whole before
            # anything is written: the rows at the release's own ids, whatever
            # source holds them, and the source's own. A row of ANOTHER source
            # at one of these ids (only a caller-chosen /api/ingest doc_id
            # puts one there) is not in `existing`, so the diff below adds
            # over it and the add replaces it whole; the rollback deletes the
            # adds, and that row was then gone. The rollback puts back every
            # row it deleted that stood here before, and every row the prune
            # took.
            before = get_rows(sorted(desired.keys() | existing), department)
            for doc_id, (i, chunk) in desired.items():
                if doc_id in existing:
                    continue
                # Recorded BEFORE the write: a store that writes the
                # row and then raises, or a failure inside the add's own delete of
                # the row held at this id, left an id the rollback did not know -
                # the held text indexed under a row that reads held, or another
                # source's row gone. The rollback deletes every recorded id (one
                # never written is a no-op) and puts back, from `before`, what
                # stood there.
                added_ids.append(doc_id)
                add_document(doc_id, chunk, {"source": source, "chunk": i, **meta},
                             department=department, quarantine_exempt=True)
            # The ids skipped above kept the previous writer's metadata - a
            # deleted knowledge file's from_file stamp (the orphan prune then
            # deleted this release) and its curated tier instead of the
            # release's untrusted one (2026-10-29). They are this release's
            # now, under the same waiver: the tag kept, not re-quarantined.
            # Their metadata is read first, for the rollback below to put back.
            # A reused id whose stored text was not this release's chunk is
            # written whole with the held text (2026-10-29: a caller could
            # write a future chunk's id first); the restamp names those ids in
            # `rewritten`, and the rollback deletes them like the adds - the
            # held text must not stay live under the caller's metadata.
            reused = [(doc_id, chunk, {"source": source, "chunk": i, **meta})
                      for doc_id, (i, chunk) in desired.items() if doc_id in existing]
            reused_before = chunk_metadata([doc_id for doc_id, _, _ in reused], department)
            restamp_reused_chunks(reused, department, quarantine_exempt=True,
                                  rewritten=rewritten)
            stale = sorted(existing - desired.keys())
            if stale:
                pruning = stale
                delete_documents(stale, department)
            # Indexed. Only now is it released - still under the lock, so no
            # upload can supersede the hold between the index write and this.
            # Inside the try: a status write that fails is a failed release,
            # rolled back below and answered with the fixed sentence. After
            # the try, it left the held text indexed and the source's earlier
            # rows pruned under an item that read held, and the caller got
            # the store's own error.
            with get_session() as db:
                r = db.get(QuarantinedDoc, item_id)
                if r:
                    r.status = "released"
                    r.reviewed_at = utcnow().isoformat()
                    r.release_error = None
        except Exception as e:
            # Stay held and say why. A failed release that reports success is
            # the worst outcome here: the operator believes reviewed content is
            # live and searchable when it is neither.
            #
            # And UNDO the adds. "Held" is a claim that this content is not
            # searchable; add-then-prune means a failure in the prune leaves the
            # new chunks already indexed, so without this rollback the panel
            # would say held while the quarantined text was live in retrieval -
            # the exact inversion the quarantine exists to prevent.
            # Add-then-prune is the right order for durability of content the
            # user WANTS indexed; withheld content wants the opposite guarantee.
            if added_ids or rewritten:
                try:
                    delete_documents(added_ids + rewritten, department)
                except Exception:
                    logger.exception(
                        "quarantine release rollback FAILED for %s - %d chunks may be "
                        "indexed while the item reads held", source,
                        len(added_ids) + len(rewritten))
            # And put back what the restamp changed (2026-10-29): a failure
            # after it - the stale delete - left the reused rows reading as
            # this release's (untrusted, tagged, not file-owned) while the
            # item reads held. A row written whole with a caller's text was
            # deleted above, so it is not handed its old metadata back; a row
            # of the held text written whole for a key the release does not
            # write (2026-10-29) is handed it back like the others.
            # The row of a caller's text is put back whole below.
            #
            # The restore is handed `before`, the whole read made before
            # anything was written (2026-11-24): after the restamp a reused
            # row reads as this release's (no file stamp), so /api/ingest may
            # replace it before this runs, and the restore's update merged
            # the file's stamp onto the caller's text. A row no longer
            # holding its `before` text goes back whole from it now
            # (database.restore_chunk_metadata says how).
            reused_before = {i: m for i, m in reused_before.items() if i not in rewritten}
            if reused_before:
                try:
                    restore_chunk_metadata(reused_before, department, first_read=before)
                except Exception:
                    logger.exception(
                        "quarantine release rollback FAILED for %s - %d reused chunks "
                        "may carry the release's metadata while the item reads held",
                        source, len(reused_before))
            # And put back, whole, every row the deletes above took that
            # stood here before the release - another source's row at one of
            # its ids, a row of a caller's text at one - and every row the
            # prune took. None of them holds the held text: each was read
            # before anything was written.
            gone = {i: before[i] for i in [*added_ids, *rewritten, *pruning] if i in before}
            if gone:
                try:
                    put_rows_back(gone, department)
                except Exception:
                    logger.exception(
                        "quarantine release rollback FAILED for %s - %d rows that "
                        "stood before the release may be missing", source, len(gone))
            # The failure is written on the item where it can be: a status
            # write that failed above may fail here the same way, and the
            # answer must still be the fixed sentence below.
            try:
                with get_session() as db:
                    r = db.get(QuarantinedDoc, item_id)
                    if r:
                        r.release_error = f"{type(e).__name__}: {e}"[:300]
            except Exception:
                logger.exception(
                    "quarantine release: the failure could not be written on item %s",
                    item_id)
            # The caller gets the fixed sentence below, never the store's
            # words (file paths among them); the log gets those words bounded
            # to 300, the one rule for an internal error's detail (2026-10-30).
            log_error("quarantine_release_failed", quarantine_id=item_id,
                      source=source, admin_id=current_user["id"], error=str(e)[:300])
            raise HTTPException(status_code=500,
                                detail="Release failed; item remains held. See logs.")
    log("quarantine_released", quarantine_id=item_id, source=source,
        admin_id=current_user["id"], chunks=len(chunks))
    return {"status": "released", "source": source, "chunks": len(chunks)}


@router.delete("/api/admin/kb/quarantine/{item_id}")
def admin_delete_quarantine(item_id: QuarantineItemId,
                            current_user: dict = Depends(require_permission("manage_kb"))):
    """Discard held content - it was never indexed, so this just marks the
    review row deleted (the text is retained for audit unless purged). A row
    the caller cannot read answers as absent, matching the listing.

    A discard is a write (2026-10-31): it decides, for a department, that the
    held content never enters it. So below the Owner it takes the write check
    the upload, the ingest and the source delete take - until that day it
    took the read axis alone, which was the clearance level, and an Admin in
    one shared department discarded another's held upload. The Owner, who
    writes anywhere, is not asked: the check's reserved-name refusal guards
    the index, and a discard writes only this review row, so a row held in
    that name before it was reserved can still be cleared."""
    from app.models import QuarantinedDoc
    from app.permissions import is_owner
    with get_session() as db:
        row = db.get(QuarantinedDoc, item_id)
        if not row or not _clears_department(current_user, row.department):
            raise HTTPException(status_code=404, detail="No quarantine item with that id.")
        if not is_owner(current_user):
            _check_department_write(current_user, row.department or "general",
                                    action="discard from")
        row.status = "deleted"
        row.reviewed_at = utcnow().isoformat()
    log("quarantine_deleted", quarantine_id=item_id, admin_id=current_user["id"])
    return {"status": "deleted", "id": item_id}
def _check_department_write(current_user: dict, department: str,
                            action: str = "ingest into"):
    """Write-authz: the Owner ingests anywhere; everyone else only 'general'
    or their own department (so an Admin can't write into an Owner-only
    collection). The source delete is a write and takes this same rule
    (2026-10-30); `action` only words its refusal."""
    # The product's own help collection (2026-09-21): reserved, refused at
    # every write door and for EVERY role, the Owner included - the pages come
    # from the image, the Help button cites them as the product's guidance,
    # and anything planted there would be wiped by the next boot's sync. The
    # Owner's write-anywhere below is authority over the operator's
    # departments; this name is not one of them.
    from app.help_docs import refuse_reserved_department
    refuse_reserved_department(department)
    from app.permissions import is_owner
    if is_owner(current_user):
        return
    # Compared as the collections they name (2026-10-31), the one derivation
    # the index keys a department by (database._collection_name): "Finance
    # Team", "finance team" and the listing's label "finance_team" are one
    # collection, and every spelling of "general" is the global one. Compared
    # as typed, an account stored in "Finance Team" was refused a delete from
    # its own department as the listing names it. Spellings that key different
    # collections (" general", "finance-team") still differ, so nothing past
    # the caller's own collection and the global one opens.
    from app.database import _collection_name
    allowed = {_collection_name("general"), _collection_name(current_user.get("department"))}
    if _collection_name(department) not in allowed:
        raise HTTPException(status_code=403, detail=f"Not permitted to {action} department: {department}")


def _refuse_unstorable_department(department: str | None) -> None:
    """The two doors that CREATE a department - ingest and upload - refuse a
    name the vector store cannot hold, in a sentence, before the body is read
    (2026-11-10; database.department_name_refusal has the rule). Asked after
    the write check, so who may write where is answered first. The source
    delete and the quarantine review do not ask: they create no collection,
    and a row held under such a name before this must still be discardable."""
    refusal = department_name_refusal(department)
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)


def _ingest_trust(current_user: dict, requested: str | None = None) -> str:
    """Provenance tier for API/upload ingestion (injection gate). Owner-role
    content is the owner's own -> curated (an Owner may explicitly request a
    lower tier, e.g. a batch run under the owner account stamping
    'untrusted'); every other caller is clamped to untrusted - a non-owner
    must not be able to author policy-tier content, whatever they claim.

    LOWER only. Until 2026-10-03 the Owner's request was honored in either
    direction, so `system` - the tier only app.system_records stamps, the
    instance's own live truth - could be minted through this route while this
    docstring said "lower". Declaring content less trusted is useful when
    ingesting third-party material knowingly; declaring it more trusted is only
    ever a way past the policy. trust_rank had no caller here, which is how the
    module-hygiene check surfaced it."""
    from app.permissions import is_owner
    from app.rag_config import (TRUST_TIER_CURATED, TRUST_TIER_UNTRUSTED,
                                TRUST_TIER_ORDER, trust_rank)
    if is_owner(current_user):
        if requested in TRUST_TIER_ORDER and trust_rank(requested) >= trust_rank(TRUST_TIER_CURATED):
            return requested
        return TRUST_TIER_CURATED
    return TRUST_TIER_UNTRUSTED


from app.quarantine import resolve_moot_holds, write_quarantine_row as _write_quarantine_row


_HELD_ID_REFUSAL = ("That doc_id belongs to a knowledge file or a "
                    "system record; choose another id.")


def _refuse_an_id_a_writer_holds(doc_id: str, department: str | None) -> None:
    """409 when a system writer holds the id - the knowledge file sync
    (from_file) or the system records (auto_generated): one read by id,
    metadata only, and a fixed sentence that echoes nothing stored.
    /api/ingest asks it twice (2026-11-24; the route says why)."""
    held = chunk_metadata([doc_id], department).get(doc_id) or {}
    if held.get("from_file") == "true" or held.get("auto_generated") == "true":
        raise HTTPException(status_code=409, detail=_HELD_ID_REFUSAL)


# What /api/ingest answers for a record the vector store cannot hold
# (2026-12-01). Fixed words: it echoes nothing the caller sent.
_UNSTORABLE_RECORD = ("The doc_id, text or metadata cannot be stored: a doc_id is 1 to 512 "
                      "characters with no NUL, and each metadata value is a string, a whole "
                      "or finite number, or true or false.")


def _refuse_unstorable_record(request: "IngestRequest") -> None:
    """A 422 for a record the store would refuse, before anything is read,
    scanned, embedded or written (2026-12-01). The store refuses an id over
    512 characters or holding a NUL, and a metadata value that is not a
    string, a finite number or a bool (az_core.vector_store.check_records);
    the embedded store before it refused the metadata alike. Asked only by
    the write, that refusal came after the row under the id was dropped (an
    upsert that replaces deletes first, database._drop_held_rows) and answered
    500. The text's NUL characters are taken out below, so they are not a
    reason here."""
    try:
        check_records([request.doc_id], [request.metadata or None],
                      [request.text.replace("\x00", "")])
    except ValueError:
        raise HTTPException(status_code=422, detail=_UNSTORABLE_RECORD) from None


@router.post("/api/ingest")
def ingest(request: IngestRequest, current_user: dict = Depends(require_permission("manage_kb"))):
    from app.corpus_scan import QuarantinedContent
    _check_department_write(current_user, request.department or "general")
    _refuse_unstorable_department(request.department)
    _refuse_unstorable_record(request)
    _eval_hold.refuse_writes()    # an eval pass holds the corpus: 409 before any work
    # An id a system writer holds is refused at the door (2026-10-29). The
    # knowledge file sync and the system records write content-addressed ids
    # (md5 of department, source and chunk text) and skipped an id already
    # stored, so they did not rewrite one: a caller's text upserted under such
    # an id stayed in place of the file's or the record's own text until that
    # source changed. A kept id with different text can arise only through
    # this route, so it closes here: one read by id (metadata only) in the
    # department's collection as the write below resolves it, before any scan
    # or write, and a 409 whose fixed sentence echoes nothing stored. Every
    # other stored id is written over - re-sending your own id is this
    # route's normal use - and REPLACED whole since 2026-10-29, as the
    # runbook says: the write deletes a stored row before its upsert
    # (database._write_chunk, _drop_held_rows), so a key an earlier send set and this one
    # does not is gone; nothing relied on the merge the upsert alone made.
    # The "false" writes below were the per-key answer to that merge and
    # stay (every reader compares == "true"). Uploads, connector rows and
    # released rows are not covered by the refusal: a manage_kb holder may
    # already delete those whole, and their writers are this route's trust
    # level. Re-open if a non-owner role gains manage_kb on a department
    # holding uploads it should not be able to rewrite.
    #
    # This read cannot see an id written here BEFORE the writer's row exists
    # (a future chunk's id, predicted from its text). That half is the
    # writers' own (2026-10-29): a kept id is kept only if its stored text is
    # the writer's, and is written whole otherwise when the writer next runs
    # over that source (database.restamp_reused_chunks for the file sync, the
    # upload and the release; system_records._ingest); an id written here
    # under ANOTHER source reads as new to the writer, and its add replaces
    # the row (database._drop_held_rows); and one written here with the
    # writer's EXACT text ends that run holding exactly the writer's
    # metadata, none of this route's keys (2026-10-29,
    # database._kept_metadata_differs). The refusal still matters for an
    # id that exists: the file sync re-runs a file only when it changes.
    #
    # The check is made twice (2026-11-24). Here, first, so an id a writer
    # already holds is refused before any scan or embed, as it always was.
    # And again under database.store_write_lock right before the write -
    # the check that holds: every writer of chunk rows takes that lock around
    # its own write, so a writer's row lands before that read (refused
    # there) or after this route's write (and replaces it). Until 2026-11-24
    # a writer that landed the id between this route's read and its write
    # had its row replaced by the caller's text: the writers serialize per
    # source (ingest_sync._source_lock), the system records took no lock,
    # and a predicted id names no source this route could lock.
    # Everything that depends only on the caller's text - the PII scan, the
    # injection gate's scan, the embed - runs between the two checks, outside
    # the lock, so the hold is one metadata read and one write and no writer
    # waits on this route's embed. A request refused at the second check has
    # spent its scans and its embed for nothing; only a writer landing in
    # that window causes it. A quarantined text is refused at the gate,
    # before the lock is taken. tests/test_ingest_ownership_race.py runs a
    # real writer into each window.
    _refuse_an_id_a_writer_holds(request.doc_id, request.department)
    # Without NUL characters (2026-12-01): the vector store is Postgres, whose
    # text cannot hold one, and the chunkers take them out of every file
    # (az_core.chunking._without_nul). The caller chose the id, so nothing is hashed
    # from this text and taking them out here moves no id.
    text = request.text.replace("\x00", "")
    meta = dict(request.metadata)
    # `auto_generated` is not a caller's to claim. It is what marks content as a
    # LIVE SYSTEM RECORD in the label the model reads, and what lifts a chunk to
    # the front of the pool on status questions - so a caller who can set it can
    # dress arbitrary text as the instance's own live truth, whatever trust tier
    # the line below then assigns. Only app.system_records writes it.
    #
    # Written "false", not just dropped (2026-10-29), for the reason given for
    # from_file below: the upsert MERGED metadata on a stored id, so a doc_id
    # equal to a system record's id kept that row's "true" under the caller's
    # text. Every reader compares == "true".
    meta["auto_generated"] = "false"
    # Nor is `from_file`. It marks a chunk the knowledge file sync wrote, and the
    # sync's orphan prune deletes a source whose every chunk carries it once no
    # file of that name is on disk - so a claimed stamp would put this document
    # up for deletion at the next boot. Only app.ingest_sync writes it.
    #
    # Written "false", not just dropped (2026-10-29): the caller chooses the
    # doc_id and add_document upserted, which on a stored id MERGED metadata -
    # a doc_id equal to a file-synced chunk's kept that row's "true", and the
    # prune deleted this text. Every reader compares == "true".
    meta["from_file"] = "false"
    meta["trust"] = _ingest_trust(current_user, meta.get("trust"))
    # The PII verdict is written both ways (2026-10-29): the doc_id is the
    # caller's and the upsert MERGED metadata, so clean text re-sent over an
    # id flagged before kept its "true". With the scan off nothing is written,
    # as on the upload. The injection verdict is the per-chunk gate's
    # (database._gate_chunk), which writes it both ways itself.
    if PII_SCAN_MODE != "off":
        findings = scan_pii(text)
        if findings:
            if PII_SCAN_MODE == "redact":
                text = redact_pii(text)
            meta["pii_flagged"] = "true"
            meta["pii_types"] = ",".join(f["type"] for f in findings)
            log("pii_detected", source=meta.get("source", "?"), findings=findings, mode=PII_SCAN_MODE)
        else:
            meta["pii_flagged"] = "false"
            meta["pii_types"] = ""
    try:
        col, meta, embedding = _prepare_chunk(request.doc_id, text, meta,
                                              department=request.department)
    except QuarantinedContent as q:
        return _write_quarantine_row(q.source, q.department, q.trust_tier,
                                     q.text, q.findings)
    with store_write_lock():
        _refuse_an_id_a_writer_holds(request.doc_id, request.department)
        _write_chunk(col, request.doc_id, text, meta, embedding)   # takes it again: re-entrant
    increment("ingest_total")
    log("ingest", doc_id=request.doc_id, department=request.department)
    return {"status": "ingested", "doc_id": request.doc_id}


@router.get("/api/ingest/sources")
def get_sources(department: str | None = None, current_user: dict = Depends(require_permission("manage_kb"))):
    # Limited to the departments the caller clears. An explicit
    # ?department= above the caller's level lists nothing rather than
    # refusing: the department names are code, not a secret.
    return {"sources": _sources_the_caller_clears(current_user, list_sources(department=department))}


@router.post("/api/kb/sync")
def kb_sync(current_user: dict = Depends(require_permission("manage_kb"))):
    _eval_hold.refuse_writes()    # an eval pass holds the corpus: 409 before any stage runs
    from datetime import datetime, timezone
    from app.system_records import sync_system_records
    # Records last, same order as boot: they report corpus counts, which are
    # only true once the two file syncs above have finished changing them.
    out = {
        "synced_at":       datetime.now(timezone.utc).isoformat(),
        "files":           _sync_knowledge_dir(),
        "docs":            _sync_docs(),
    }
    # The product's help pages too (2026-09-21), so a help index lost to an
    # unclean stop comes back on the operator's sync, not only on a restart.
    from app.runtime_config import HELP_DOCS_SYNC
    if HELP_DOCS_SYNC:
        from app import help_docs
        out["help"] = help_docs.sync()
    out["system_records"] = sync_system_records()
    # The per-source report is on the read axis (2026-10-31): below the
    # Owner it names only the sources whose department the caller clears,
    # by the classifier the sync itself stamps with (dept_for_source) - the
    # file listing's rule. It named every synced source, Owner-only internal
    # files included, to the caller the listing hides them from. The sync
    # itself still runs over everything.
    from app.permissions import is_owner
    if not is_owner(current_user):
        from app.rag_config import dept_for_source
        for key in ("files", "docs"):
            out[key] = {name: res for name, res in out[key].items()
                        if _clears_department(current_user, dept_for_source(name))}
    return out


@router.get("/api/kb/files")
def kb_files(current_user: dict = Depends(require_permission("manage_kb"))):
    if not os.path.isdir(KNOWLEDGE_DIR):
        return {"files": [], "directory": KNOWLEDGE_DIR}
    ingested_names = {s["source"] for s in list_sources()}
    # The walk is the sync's own (ingest_sync._valid_knowledge_sources: the
    # whole tree, the watched extensions, each file keyed by its path
    # relative to the knowledge root in posix form - a root file by its bare
    # name), so the listing names exactly what the sync ingests, under the
    # name it stamps, and the ingested flag compares that name. Until
    # 2026-10-28 this read the root alone (iterdir) and keyed by basename: a
    # subfolder file was ingested and never listed, and its flag could not
    # be computed. The department is what the classifier says of that same
    # name (rag_config.dept_for_source keys by it - RESTRICTED_PREFIXES is a
    # path prefix); a name above the caller's level is left out of the
    # listing, subfolder or root alike. Only names the walk itself produced
    # reach the filesystem, nothing from the request; a file gone between
    # the walk and its stat is simply not listed.
    from app.rag_config import dept_for_source
    root = pathlib.Path(KNOWLEDGE_DIR)
    files = []
    for rel in sorted(_valid_knowledge_sources(KNOWLEDGE_DIR)):
        if not _clears_department(current_user, dept_for_source(rel)):
            continue
        try:
            stat = (root / rel).stat()
        except OSError:
            continue
        files.append({
            "name":     rel,
            "size":     stat.st_size,
            "modified": _dt.datetime.fromtimestamp(stat.st_mtime, tz=_dt.timezone.utc).isoformat(),
            "ingested": rel in ingested_names,
        })
    return {"files": files, "directory": KNOWLEDGE_DIR}


# The department NAMES, for the KB tab's picker and the Users tab's
# (2026-10-30): a manage_users holder already reads every account's
# department in the user listing, so reading the names is no new privilege.
# (Moving an account between departments is the Owner's alone since
# 2026-10-31 - routers/users.change_department - and below the Owner an
# account is created only in the creator's own department or the shared one,
# routers/users.add_user.) Names only; what a department holds stays behind
# the read axis.
@router.get("/api/ingest/departments")
def get_departments(current_user: dict = Depends(require_any_permission("manage_kb", "manage_users"))):
    return {"departments": list_departments()}


# {source:path}, 2026-10-28: the sync keys a subfolder file by its path
# relative to the knowledge root, so a listed source can hold a slash. With a
# one-segment parameter such a name missed the route - the server decodes the
# request path before matching, so docs%2Fx.md and docs/x.md both answered
# 404 - and the source was listed and could not be deleted. The name is an
# index key, never a filesystem path: the body below hands it to the index
# verbatim and builds nothing from it.
@router.delete("/api/ingest/source/{source:path}")
def remove_source(source: str, department: str | None = None, current_user: dict = Depends(require_permission("manage_kb"))):
    # An empty or whitespace-only name is no source's name and is refused
    # (2026-10-29). The convertor above made the empty remainder match:
    # DELETE /api/ingest/source/ (and the bare path, through its 307) reached
    # here, deleted nothing, and answered 200 "deleted". A non-name answers
    # 400 with a fixed detail, decided from the string alone before the lock
    # and before any index read - no oracle, and the same answer every
    # deployment of this route gives for a name that cannot be a source.
    if not source.strip():
        raise HTTPException(status_code=400, detail="Invalid source name")
    # A delete is a write (2026-10-30): the caller must be one who may WRITE
    # the department the source lives in - the upload's own check, so the
    # Owner anywhere and everyone else only general or their own department.
    # The route checked the manage_kb scope alone until then, so an Admin
    # could remove a source from a department it could not upload to. No
    # department is the global collection (delete_source), so it is checked
    # as general. The check refuses the reserved help name first, as it did
    # here before (the pages would return at the next boot anyway). Before
    # the lock and before any index call: a refusal leaves the source as it
    # was.
    _check_department_write(current_user, department or "general",
                            action="delete from")
    _eval_hold.refuse_writes()    # an eval pass holds the corpus: 409 before the lock
    # Under the source's lock (ingest_sync._source_lock): a delete landing
    # mid-upload of the same source took the chunks written so far and left
    # the rest of the file indexed behind it.
    with _source_lock(source):
        delete_source(source, department=department)
    return {"status": "deleted", "source": source, "department": department or "general"}


@router.post("/api/ingest/upload")
async def upload_file(
    file: UploadFile = File(...),
    department: str = Form("general"),
    current_user: dict = Depends(require_permission("manage_kb")),
):
    _check_department_write(current_user, department or "general")
    _refuse_unstorable_department(department)
    name = file.filename or "upload"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    # Read in chunks and stop AT the limit. `await file.read()` pulled the
    # whole body into RAM first and checked the size after, so the limit only
    # ever described files small enough not to need one - a body larger than
    # the container's memory took the process down via the OOM killer before
    # the 413 could be raised. The cap is enforced on the way in now.
    limit = MAX_UPLOAD_MB * 1024 * 1024
    buf = bytearray()
    while True:
        piece = await file.read(_UPLOAD_CHUNK_BYTES)
        if not piece:
            break
        buf.extend(piece)
        if len(buf) > limit:
            await file.close()
            raise HTTPException(status_code=413, detail=f"File too large (max {MAX_UPLOAD_MB} MB)")
    data = bytes(buf)
    # OFF THE EVENT LOOP (2026-10-04). This route is async for the body read
    # above, and an async route runs ON the event loop - so everything after
    # the read ran there too: extraction, the scans, and the embed loop, one
    # model call per chunk. One large upload stalled every other request on
    # the process until its last chunk landed (measured that day on an
    # instance running this handler's shape: a file watcher re-ingesting 207
    # chunks left /api/health unanswered for ~22 minutes). The read stays here
    # because it awaits; the rest runs on a worker thread.
    return await run_in_threadpool(_ingest_upload, name, ext, data, department,
                                   current_user)


# One upload writes at a time. On the event loop they were serialized by
# accident - a blocked loop runs one handler - and off it, two at once would
# interleave their set diffs against the same index: one prunes what the
# other just added. The queued path is serial by its single worker
# (app/jobs.py); this is the same rule for the synchronous one. Extraction and
# the scans run outside it - they touch no index. Inside it the upload also
# takes its source's lock (ingest_sync._source_lock), which every other writer
# of that source name takes too - and always in that order, this lock first
# (the lock order is written beside _source_lock).
_UPLOAD_WRITE_LOCK = threading.Lock()


def _ingest_upload(name: str, ext: str, data: bytes, department: str,
                   current_user: dict) -> dict:
    """Everything upload_file does after the body is read, on a worker thread.
    What it answers - the quarantine row, an HTTPException, the queued or the
    ingested payload - reaches the caller unchanged through run_in_threadpool."""
    _eval_hold.refuse_writes()    # an eval pass holds the corpus: 409 before extraction
    # Shared extractor - a file type behaves identically whether it arrives
    # by upload or any future batch path.
    from app.text_extract import (PARSER_MISSING_DETAIL, ExtractError,
                                  extract_text, parser_missing)
    try:
        text = extract_text(name, data)
    except ExtractError as e:
        raise HTTPException(status_code=400 if e.unsupported else 422,
                            detail=str(e))
    except Exception as e:
        # A MISSING PARSER IS THE SERVER'S FAULT, NOT THE FILE'S (2026-10-29).
        # It answered the 422 below, so a build without pypdf refused every
        # PDF as if its bytes were unreadable, with the library's words in
        # the detail. A 500 with a fixed sentence naming the type; the
        # library's words go to the log only, bounded.
        if parser_missing(e):
            log_error("ingest_parser_missing", source=name, ext=ext,
                      error=f"{type(e).__name__}: {e}"[:300])
            raise HTTPException(status_code=500,
                                detail=PARSER_MISSING_DETAIL.format(ext=ext))
        # A fixed sentence (2026-10-31): the detail carried the parser's own
        # words after "Failed to extract text: ". They go to the log, bounded.
        log_error("ingest_extract_failed", source=name, ext=ext,
                  error=f"{type(e).__name__}: {e}"[:300])
        raise HTTPException(status_code=422, detail=EXTRACT_FAILED_DETAIL)

    # Injection gate: scan the FULL document text BEFORE chunking (a payload
    # spanning a chunk boundary must not dodge the scan, and the caller must
    # learn their upload was withheld synchronously). add_document stays the
    # per-chunk backstop; the tag meta below keeps it quiet.
    from app import corpus_scan
    trust = _ingest_trust(current_user)
    inj_meta: dict = {}
    if corpus_scan.INJECTION_SCAN_MODE != "off":
        inj_findings = corpus_scan.scan(text)
        if inj_findings:
            if corpus_scan.should_quarantine(trust, inj_findings):
                return _write_quarantine_row(name, department, trust, text, inj_findings)
            inj_meta = {
                "injection_flagged": "true",
                "injection_types": corpus_scan.finding_types(inj_findings),
            }
            if trust in corpus_scan.UNTRUSTED_TIERS:
                log("injection_detected", source=name, trust=trust,
                    types=inj_meta["injection_types"], quarantined=False,
                    mode=corpus_scan.INJECTION_SCAN_MODE)
        else:
            # Both verdicts are written both ways (2026-10-29): chunk ids are
            # content-addressed and the store MERGES metadata, so a clean
            # version that wrote no tag left an earlier version's "true" on
            # every chunk it kept. "false" with empty types; every reader
            # compares == "true".
            inj_meta = {"injection_flagged": "false", "injection_types": ""}

    # PII scan on full document text (before chunking for best detection
    # accuracy). With the scan off nothing was scanned, so no PII tag is
    # written at all - no claim either way; a tag left from a time the scan
    # was on stays as it was, out of scope here (2026-10-29).
    pii_findings: list[dict] = []
    pii_meta: dict = {}
    if PII_SCAN_MODE != "off":
        pii_findings = scan_pii(text)
        if pii_findings:
            if PII_SCAN_MODE == "redact":
                text = redact_pii(text)
            pii_meta = {
                "pii_flagged": "true",
                "pii_types": ",".join(f["type"] for f in pii_findings),
            }
            log("pii_detected", source=name, findings=pii_findings, mode=PII_SCAN_MODE)
        else:
            pii_meta = {"pii_flagged": "false", "pii_types": ""}

    pii_summary = None
    if PII_SCAN_MODE != "off":
        pii_summary = {"found": bool(pii_findings), "mode": PII_SCAN_MODE, "types": [f["type"] for f in pii_findings]}

    chunk_meta = {"trust": trust, **inj_meta, **pii_meta}

    # QUEUED PATH (ENABLE_ASYNC_JOBS, off by default). Everything that decides
    # whether this content may be indexed has already run above and run
    # synchronously: extraction, the full-text injection scan, the quarantine
    # decision, PII redaction, and the trust tier derived from THIS caller.
    # Only chunking, embedding and the index diff are deferred - a queued
    # upload is never a deferred security decision, and the tier travels in
    # chunk_meta because the worker has no request user to derive it from.
    #
    # Read through jobs.async_enabled() rather than a from-imported flag: a
    # from-import binds the value at import time and makes it unpatchable.
    if jobs.async_enabled():
        job_id = jobs.create_job(source=name, department=department)
        try:
            jobs.dispatch_ingest(job_id, name, text, department,
                                 extra_meta=chunk_meta)
        except jobs.JobQueueFull as e:
            # The row exists already, so a refusal has to close it out. Left
            # queued it would describe a document no queue ever accepted.
            jobs.update_job(job_id, status="failed", error=str(e))
            raise HTTPException(status_code=503, detail=f"Ingest queue is full: {e}")
        log("ingest_upload_queued", source=name, job_id=job_id,
            department=department)
        # Same key set as the sync return, so one client can read both without
        # branching on which keys exist. chunks is genuinely unknown here - the
        # document has not been chunked yet - and job_id is where the count
        # eventually shows up.
        return {"status": "queued", "job_id": job_id, "source": name,
                "chunks": None, "department": department, "pii": pii_summary}

    chunks = chunk_markdown_sections(text)
    # ADD-THEN-PRUNE, the same set-diff _ingest_file uses. Chunk ids are
    # CONTENT-ADDRESSED - md5(dept::name::chunk-text) - so the new version's
    # chunks are written first and only the chunks whose text is genuinely gone
    # are deleted, last.
    #
    # This replaces a delete_source() that ran BEFORE the embed loop. Any
    # failure after that delete - an embed timeout, a store upsert error, the
    # process dying - turned "update this document" into "delete this
    # document", and the try only caught QuarantinedContent, so ordinary
    # infrastructure failures escaped with the old copy already gone. There is
    # now no window in which the source is absent: worst case the index briefly
    # holds both versions' chunks, which retrieval reads as the same document.
    #
    # Positional ids from before this change match nothing in the desired set,
    # so a source's first upload after this ships prunes its whole old
    # generation in the same pass - one full swap, then deltas forever.
    desired: dict[str, tuple[int, str]] = {}
    for i, chunk in enumerate(chunks):
        doc_id = hashlib.md5(f"{department}::{name}::{chunk}".encode(),
                             usedforsecurity=False).hexdigest()
        desired.setdefault(doc_id, (i, chunk))
    # The global lock first, then the source's - the fixed order.
    with _UPLOAD_WRITE_LOCK, _source_lock(name):
        existing = set(get_source_ids(name, department))
        try:
            for doc_id, (i, chunk) in desired.items():
                if doc_id in existing:
                    continue
                add_document(doc_id, chunk, {"source": name, "chunk": i, **chunk_meta},
                             department=department)
            # An id this upload shares with what is indexed was skipped above
            # and still carries the previous writer's metadata - the file
            # sync's from_file stamp included, which put this upload up for
            # the knowledge orphan prune (2026-10-29). It is this upload's now.
            restamp_reused_chunks(
                [(doc_id, chunk, {"source": name, "chunk": i, **chunk_meta})
                 for doc_id, (i, chunk) in desired.items() if doc_id in existing],
                department)
        except corpus_scan.QuarantinedContent as q:
            # Backstop for a pattern that anchors at a chunk boundary and fires
            # chunk-level-only: drop what this upload added and quarantine the
            # WHOLE document (full text, not the chunk) instead of 500ing
            # mid-loop. The previous version stays indexed - nothing was
            # deleted.
            added = [d for d in desired if d not in existing]
            if added:
                delete_documents(added, department)
            return _write_quarantine_row(name, department, q.trust_tier, text,
                                         q.findings)
        # Every chunk of the new version is indexed. Only now do the chunks
        # that this version no longer contains get dropped.
        stale = sorted(existing - desired.keys())
        if stale:
            delete_documents(stale, department)
        # The new version is live, so an earlier upload of this file still
        # held for review is a stale snapshot - releasing it would put the old
        # text back over this one. It leaves the queue as superseded.
        # Bookkeeping: the upload IS indexed, so a failure here is logged,
        # never this upload's error.
        try:
            resolve_moot_holds(name, department)
        except Exception as e:
            # Bounded to 300, the rule for an internal error's detail
            # (2026-10-30); the queued path's twin in app/jobs.py too.
            log_error("quarantine_supersede_failed", source=name, error=str(e)[:300])

    increment("ingest_total")
    log("ingest_upload", source=name, chunks=len(chunks), ext=ext, department=department)
    return {"status": "ingested", "source": name, "chunks": len(chunks), "department": department, "pii": pii_summary}


@router.get("/api/admin/jobs")
def admin_ingest_jobs(limit: int = Query(50, ge=1, le=200),
                      current_user: dict = Depends(require_permission("manage_kb"))):
    """Status of queued ingestion. Lives beside upload rather than in the admin
    router because manage_kb is the permission and this is the KB domain - the
    /api/admin/ prefix describes the audience, not the module.

    `enabled` is the posture, `queued` the live depth: a list of finished jobs
    on an instance with async ingest switched off reads as a working queue
    unless the payload says otherwise.

    The rows are on the read axis (2026-10-31): below the Owner, only the
    departments the caller clears (_clears_department - the shared one and
    its own, under the level gate), as the source listings and the
    quarantine queue. Every department's rows - source names and
    departments - went to any manage_kb holder. The depth stays a count.
    """
    from app.permissions import is_owner
    keep = None if is_owner(current_user) else (lambda d: _clears_department(current_user, d))
    return {"enabled": jobs.async_enabled(),
            "queued": jobs.pending_count(),
            "max_queued": jobs.ASYNC_JOB_MAX_QUEUED,
            "jobs": jobs.list_jobs(limit, keep=keep)}


@router.post("/api/admin/kb/prune-orphans")
def prune_orphans_endpoint(dry_run: bool = Query(False), force: bool = Query(False),
                           current_user: dict = Depends(require_owner)):
    """Observable orphan purge: delete docs/ AND knowledge/ sources with no
    file on disk, and report exactly what was removed + which docs/ sources
    remain in the index. `deleted` carries both namespaces. dry_run lists what
    WOULD go and removes nothing; force lifts the knowledge prune's cap
    (_KNOWLEDGE_PRUNE_CAP) for a deliberate mass removal - the startup sync
    refuses one larger than that."""
    if not dry_run:
        _eval_hold.refuse_writes()    # an eval pass holds the corpus: 409
    docs = _prune_orphan_docs(dry_run=dry_run)
    know = _prune_orphan_knowledge(force=force, dry_run=dry_run)
    out = {"deleted": docs["deleted"] + know["deleted"],
           "docs_sources_in_index": docs.get("docs_sources_in_index", []),
           "knowledge_mixed": know.get("mixed", [])}
    if dry_run:
        out["would_delete"] = docs.get("would_delete", []) + know.get("would_delete", [])
    if know.get("skipped"):
        out["knowledge_skipped"] = know["skipped"]
    return out


@router.get("/api/admin/kb/rerank-status")
def rerank_status_endpoint(current_user: dict = Depends(require_owner)):
    """Is the cross-encoder reranker actually loaded on this box, or silently
    falling back to raw similarity order? Reports the load error + a
    self-test."""
    from app.rerank import status
    return status()
