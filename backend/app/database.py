import contextlib
import hashlib
import json
import os
import logging
import math
import re
import threading
import time
from datetime import date, datetime, timezone

import requests

from app.rag_config import (
    EMBED_MODEL, VECTOR_WEIGHT, BM25_WEIGHT, BM25_K1, BM25_B, BM25_FETCH,
    RECENCY_HALF_LIFE_DAYS, RECENCY_FLOOR, RERANK_FETCH,
    derive_trust, department_key,
)
from az_core import embedder_stamp
from az_core import eval_hold as _eval_hold
from az_core.env_num import env_float, env_int
from az_core.vector_store import PgVectorClient, check_records

log = logging.getLogger("database")

# Embeddings always use a stable local endpoint - decoupled from chat
# inference. EMBED_BASE defaults to the host's local Ollama so RAG works even
# when the chat's OLLAMA_BASE (app.providers, read through the URL saved in
# Settings) points at a remote/tunneled GPU box that may be down. This module
# defined an OLLAMA_BASE of its own, with another default host, that nothing
# read - removed 2026-10-30.
EMBED_BASE  = os.getenv("EMBED_BASE", "http://host.docker.internal:11434")

# THE EMBEDDER STAMP (2026-12-01; az_core/embedder_stamp.py says what one
# holds and why). Each collection records the embedder that made its
# vectors: the model, the embed server's version, the prefix mode below and
# a probe's fingerprint. A write of vectors stamps a collection that has no
# stamp and is refused by one whose stamp differs (the store's guard), and
# the retrieval lane's probe compares the query embedder with every
# populated collection's stamp, so readiness answers 503 while they differ.
#
# EMBED_PREFIX_MODE: how text is fed to the embedder. "none" (the default)
# embeds it as it is; "nomic" adds nomic-embed-text's task prefixes, a
# document as "search_document: <text>" and a query as "search_query:
# <text>". A store's vectors are made in one mode, so this must be the mode
# its stamp names (the stamp check refuses another); a query follows the
# mode of the collection it searches.
EMBED_PREFIX_MODE = (os.getenv("EMBED_PREFIX_MODE") or "none").strip().lower()
if EMBED_PREFIX_MODE not in embedder_stamp.PREFIX_MODES:
    # The value is not quoted: a setting on the wrong line can be a secret.
    raise RuntimeError("EMBED_PREFIX_MODE is none or nomic (unset means none)")
# EMBED_STAMP_ACCEPT: a deliberate migration window. Set to the label the
# mismatch line names for the LIVE embedder ("<model>@<version>/<mode>"), it
# lets readiness pass while that embedder queries a store another one made.
# It accepts only the embedder it names, so left set it accepts no later
# change, and it never lets a write mix two embedders in one collection.
EMBED_STAMP_ACCEPT = (os.getenv("EMBED_STAMP_ACCEPT") or "").strip()
# How close the probe of the same model and server version on two machines
# must be (a GPU node that embedded the documents, the CPU that embeds the
# queries): cosine 0.9999 by default.
EMBED_STAMP_MIN_COSINE = env_float("EMBED_STAMP_MIN_COSINE", "0.9999")
if not 0.0 < EMBED_STAMP_MIN_COSINE <= 1.0:
    raise RuntimeError("EMBED_STAMP_MIN_COSINE is a number above 0 and at most 1")

# The stamp of the embedder this process embeds with: (stamp, monotonic time
# it was made), rebound whole. Made from the retrieval lane probe's vector on
# every self-check pass, and before a document embed when it is missing or
# older than _LIVE_STAMP_MAX_AGE; read from memory by the store's write guard
# (_cached_live_stamp), which must never wait on an embed.
_live_stamp: tuple | None = None
_LIVE_STAMP_MAX_AGE = 600.0
_live_stamp_lock = threading.Lock()


def _embed_server_version() -> str | None:
    """The embed server's version as it reports it (Ollama's GET
    /api/version), or None when it reports none or cannot be asked. Never
    follows a redirect: the answer must come from EMBED_BASE itself."""
    try:
        r = requests.get(f"{EMBED_BASE}/api/version", timeout=5, allow_redirects=False)
        if r.status_code != 200:
            return None
        version = r.json().get("version")
        if not isinstance(version, str):
            return None
        return version.strip()[:64] or None
    except Exception:
        return None


def _stamp_from_probe(vector) -> dict:
    """The live stamp for `vector`, the embedder's answer for
    embedder_stamp.PROBE_TEXT embedded with no prefix."""
    return embedder_stamp.make(EMBED_MODEL, _embed_server_version(), EMBED_PREFIX_MODE, vector)


def _set_live_stamp(stamp: dict) -> None:
    global _live_stamp
    _live_stamp = (stamp, time.monotonic())


def _cached_live_stamp() -> dict | None:
    """The store's stamp provider (az_core.vector_store): the live stamp
    from memory, or None before one was made."""
    cached = _live_stamp
    return cached[0] if cached else None


def _warm_live_stamp() -> None:
    """Make the live stamp when it is missing or old, before a document
    embed: one embed of the probe and one version read, then from memory
    for _LIVE_STAMP_MAX_AGE. A failure is logged and leaves the old one (the
    document's own embed then fails or succeeds on its own); a write with no
    live stamp is written unguarded and unstamped, and the next one stamps."""
    cached = _live_stamp
    if cached and time.monotonic() - cached[1] < _LIVE_STAMP_MAX_AGE:
        return
    with _live_stamp_lock:
        cached = _live_stamp
        if cached and time.monotonic() - cached[1] < _LIVE_STAMP_MAX_AGE:
            return
        try:
            _set_live_stamp(_stamp_from_probe(
                _embed(embedder_stamp.PROBE_TEXT, retries=1, timeout=15)))
        except Exception as e:
            log.warning("embedder stamp: the live embedder could not be stamped: %s",
                        type(e).__name__)


def _embed_document(text: str) -> list[float]:
    """One document's vector, in EMBED_PREFIX_MODE, the live stamp made first
    so the store's write guard has it."""
    _warm_live_stamp()
    return _embed(embedder_stamp.prefixed(text, EMBED_PREFIX_MODE, "document"))


def _query_prefix_mode(col) -> str:
    """The prefix mode a query to `col` is embedded in: its stamp's, so a
    store made with task prefixes is asked with them; EMBED_PREFIX_MODE for a
    collection with no stamp yet."""
    stamp = getattr(col, "embedder", None)
    if isinstance(stamp, dict) and stamp.get("prefix_mode") in embedder_stamp.PREFIX_MODES:
        return stamp["prefix_mode"]
    return EMBED_PREFIX_MODE

# THE VECTOR STORE (2026-12-01): Postgres with pgvector, through az_core's
# vector_store, in place of the chromadb 0.5.23 this module embedded until that
# day. The client keeps chromadb's collection shape (az_core/vector_store.py
# says exactly what it keeps), so the calls below read as they did. Nothing
# connects here: the first call does, so importing this module needs no
# database. VECTOR_DATABASE_URL names the database and the role (the compose
# file's vectordb service by default); the password travels apart, in
# VECTOR_DB_PASSWORD, so the URL can sit in plain config and a log line, and
# neither is ever logged here. docker-compose.yml and .env.example have both.
VECTOR_DATABASE_URL = os.getenv("VECTOR_DATABASE_URL", "postgresql://az_app@vectordb:5432/az_vectors")
# The client guards every write of vectors with the live stamp (THE EMBEDDER
# STAMP, above): a collection with none takes it; one whose stamp differs
# refuses the write, EMBED_STAMP_ACCEPT or not.
client = PgVectorClient(
    VECTOR_DATABASE_URL,
    password=os.getenv("VECTOR_DB_PASSWORD") or None,
    pool_size=env_int("VECTOR_DB_POOL_SIZE", "8"),
    application_name="az-backend",
    stamp_provider=_cached_live_stamp,
    stamp_check=lambda stored, live: embedder_stamp.differences(
        stored, live, EMBED_STAMP_MIN_COSINE),
)

# The store write lock (2026-11-24): store_write_lock below says what it is.
# Re-entrant on purpose; read at each take, so a test can swap it.
_STORE_WRITE_LOCK = threading.RLock()


@contextlib.contextmanager
def store_write_lock():
    """A hold, for `with`, on the ONE process-wide lock that every write of
    chunk rows takes (2026-11-24).

    What it serializes: the writes this module makes to chunk rows -
    add_document's delete-before-upsert (_drop_held_rows) and its upsert
    (_write_chunk), the same pair for each add_documents_batch slice,
    restamp_reused_chunks' whole writes and its metadata updates with the
    re-read each update takes first, restore_chunk_metadata with the read of
    the text it restores onto, and put_rows_back; and POST /api/ingest's read
    of who holds its id together with the write that follows it. (Until
    2026-12-01 the boot's index maintenance took it too, around a rebuild of
    a sick collection; the store it repaired is gone, and the pass with it.)

    Still needed on Postgres: each store call is one transaction there, but
    the races below are between a READ and a later WRITE, two calls, which no
    single transaction covers.

    Why: /api/ingest refuses an id a system writer holds (from_file or
    auto_generated "true" - the knowledge file sync, the system records), and
    that refusal is a read followed by a write. The writers serialized per
    SOURCE (ingest_sync._source_lock), the system records took no lock, and a
    predicted content-addressed id names no source the route could lock - so
    a writer that landed the id between the route's read and its write had
    its row replaced by the caller's text. Now the route holds this lock from
    its read through its write and every writer takes it around its own
    write, so a writer's row lands either before the read (and is refused
    with a 409) or after the route's write (and replaces the caller's row).

    Re-entrant: the route holds it and then calls _write_chunk, which takes
    it again on the same thread. A plain Lock deadlocks there, and the
    caller's-own-id control in tests/test_ingest_ownership_race.py fails on
    its join timeout.

    Held around the write, never across an embed: add_document, each batch
    slice, the restamp and the route gate and embed first and then take it
    for the read and the write that must be one step, so writers do not
    queue behind one another's calls to the embedding service (the route's
    held its embed for one 2026-11-24 commit; a slow embed held every writer
    with it).

    Taken last: nothing that holds it takes a source lock or the upload lock,
    so the lock order written beside ingest_sync._source_lock stands.
    The deletes (delete_source, delete_file_chunks, delete_documents) do not
    take it: removing a row cannot put a caller's text where a writer's row
    was, and a delete that lands inside the route's hold leaves the end state
    a delete before its read would.

    NOT a caller-held index lock. Some forks carry a plain lock (named
    INDEX_WRITE_LOCK there) that callers hold across whole operations; this
    one is taken inside the write functions, so a new caller of a writer is
    covered without doing anything.

    Scope: one process. The backend runs as ONE uvicorn process (the
    Dockerfile's CMD passes no --workers), so a thread lock covers every
    writer in it: the routes, the startup syncs, the knowledge watcher, the
    queued-ingest worker. A maintenance script run as its own process
    (scripts/injection_probe.py beside a live server) is outside it; its
    writes are still whole rows in one transaction each, which every process
    sees at once.

    (The handle re-fetch that writers made under this lock from 2026-11-30,
    _current, went with the boot rebuild on 2026-12-01: nothing in the app
    drops and re-makes a collection any more, so a handle cannot outlive its
    collection between a writer's embed and its write.)

    THE EVAL HOLD (2026-12-19, az_core.eval_hold): every take is inside
    corpus_write(), entered BEFORE the lock, so a writer that waits out an
    eval pass holds no lock the pass could need (its injection cohort's plant
    writes through here, from the pass's own exempt thread). A nested take
    never waits (it holds the lock, and waiting there would stall the pass's
    plant behind it); it stamps instead. A request thread is refused
    (EvalHoldActive, answered 409 in main.py) rather than kept waiting. The
    three deletes take no lock, so each runs inside corpus_write() alone."""
    with _eval_hold.corpus_write():
        with _STORE_WRITE_LOCK:
            yield


GLOBAL_COLLECTION = "knowledge_base"

# THE HELP COLLECTION (in-product help, ported 2026-09-21): the product's own
# help pages, synced from the image at boot (app/help_docs.py). It uses the
# department machinery (add/search/delete by department name) but it is NOT a
# department: it never appears in the department list, the residue report,
# the source listing, the document count, the corpus fingerprint, or the
# injection and PII source lists. _is_corpus_collection is the ONE predicate
# every corpus-wide enumeration uses, so a new enumeration inherits the
# exclusion the way a new ingestion path inherits the injection gate.
HELP_DEPARTMENT = "help"
HELP_COLLECTION = "kb_help"   # == _collection_name(HELP_DEPARTMENT), pinned by a test

# A kb_general minted before 2026-10-26, when a department typed "General"
# got a collection of its own (_collection_name says why that ended). Every
# listing labels a kb_* collection by its suffix, so this one read "general" -
# the global collection's label - and a delete aimed at it from a listing hit
# the global collection instead. Nothing writes or reads it now; it is kept
# out of every enumeration and named at boot (legacy_general_count). Report,
# don't destroy: its content was readable only by that department's members
# and the Owner, so merging it into the collection everyone reads would widen
# who sees it.
LEGACY_GENERAL_COLLECTION = "kb_general"


def _is_corpus_collection(name: str) -> bool:
    """A kb_* DEPARTMENT collection - the global, help and legacy kb_general
    collections are not."""
    return name.startswith("kb_") and name not in (
        GLOBAL_COLLECTION, HELP_COLLECTION, LEGACY_GENERAL_COLLECTION)


def vector_store_report() -> dict:
    """What the boot logs about the vector store (2026-12-01): every
    collection with its row count and vector width, from one read, which
    also makes the store's tables when they are missing.

    It took the place of the boot's index maintenance (chroma_maintenance.py,
    2026-08 to 2026-12-01), which existed for the embedded store's failures
    alone: a record whose metadata outlived its vector after an unclean stop,
    debris a deleted collection left in its sqlite file and on disk, index
    parameters fixed at creation, a write-sick index only a rebuild cured,
    and cached segments a rebuild left behind. On Postgres a record's text,
    metadata and vector are one row written in one transaction, a deleted
    collection takes its rows with it (ON DELETE CASCADE), and there is no
    index to rebuild, so none of those can arise. What is left to say at boot
    is that the store answers and what it holds - said every boot, the clean
    ones included, so a silent boot means the step did not run."""
    return client.summary()


def _get_collection(department: str | None = None):
    """Return the store's collection for the given department.

    None and every spelling of "general" -> global knowledge_base collection.
    Any other value  -> kb_<department> collection (created on first use).
    """
    return client.get_or_create_collection(name=_collection_name(department))


def _collection_name(department: str | None = None) -> str:
    """The collection name for a department - ONE derivation, shared by the
    get-or-create path and the does-it-exist path so they cannot disagree.

    The SANITIZED name decides the global collection, not the spelling: until
    2026-10-26 only the exact "general" mapped there, so "General" minted
    kb_general, whose listing label is "general" (LEGACY_GENERAL_COLLECTION
    has the rest)."""
    if not department:
        return GLOBAL_COLLECTION
    # Sanitize: lowercase, replace spaces/special chars with underscore - in
    # rag_config.department_key since 2026-10-31, so the clearance floor is
    # looked up by the same key the collection is named by.
    safe = department_key(department)
    if safe == "general":
        return GLOBAL_COLLECTION
    return f"kb_{safe}"


# The vector store's own rule for a collection name: 3 to 63 characters,
# starting and ending with a letter or digit (az_core.vector_store's
# check_collection_name, which keeps chromadb's check_index_name on purpose
# when the store moved to Postgres, 2026-12-01, so no department name changed
# meaning with it).
_COLLECTION_NAME_MAX = 63


def department_name_refusal(department: str | None) -> str | None:
    """Why a department cannot be written to, or None when it can
    (2026-11-10): the sentence a write door answers.

    A department is created by its first write, as the collection
    _collection_name names, and the store refuses a name longer than 63
    characters or one that does not end in a letter or digit. The write doors
    passed any name through, so "sales-", "Sales Team!" (its key is
    "sales_team_") and a 61-character name each reached the store's own
    ValueError after the body had been read and scanned: a 500 that named
    neither the department nor the rule.

    Judged on the name the collection would have, so it refuses what the
    store would and nothing else (tests/test_department_name_shape.py
    compares the two). "kb_" comes first, so only the length and the last
    character are a department's to get wrong."""
    name = _collection_name(department)
    if len(name) > _COLLECTION_NAME_MAX:
        return ("Department name is too long: at most "
                f"{_COLLECTION_NAME_MAX - len('kb_')} characters")
    if name[-1] in "_-":
        return ("Department name must end with a letter or a digit (a-z, 0-9): "
                "a space or a symbol at the end cannot be stored")
    return None


def _existing_collection(department: str | None = None):
    """The department's collection, or None if it does not exist yet.

    The delete-side counterpart to _get_collection, which is get_or_create and
    therefore MINTS an empty collection as a side effect of being asked about
    one. That side effect is how ORDINARY code invents departments, not just
    probes: any maintenance path that calls delete_source when it has nothing
    to write ("if not rows: delete_source('metrics-current', 'metrics')")
    mints an empty collection on every run, which list_departments() then
    advertises as a real department.

    Found by the department-list invariant's boot report on a derived
    instance, whose residue turned out to come from exactly such ordinary
    paths - none of it probe residue. Without this helper, that report would
    fire at ERROR on every boot for a benign condition, and a guard that
    cries wolf every boot is one nobody reads.

    Deleting from a collection that does not exist is a no-op, so declining to
    create one is strictly better than creating it to find nothing inside.
    """
    name = _collection_name(department)
    # DELIBERATELY NOT wrapped in try/except. "the store cannot answer" is not
    # "this department does not exist", and collapsing the two would fail
    # OPEN on the delete path: DELETE /api/ingest/source would report success
    # and unlink the on-disk source while every chunk stayed indexed and
    # retrievable. Letting the error propagate is also exactly what happened
    # before this helper existed - _get_collection would have raised too - so
    # callers' error handling is unchanged.
    if not any(c.name == name for c in client.list_collections()):
        return None
    # Existence settled, hand off to the ONE place collection objects are
    # produced. Going straight to client.get_collection here would fork that
    # seam - and _get_collection is what the suite patches to stub collection
    # access, so a second path would quietly drop those stubs (the BM25 suite
    # caught exactly that). get_or_create on a collection already
    # proven to exist creates nothing.
    return _get_collection(department)


def _embed(text: str, retries: int = 2, timeout: float = 60) -> list[float]:
    """Embed with retry + backoff. One transient slow/failed embedding call
    must not abort a whole-file ingest: a big file rolls the dice hundreds of
    times, so big files die first without the retry. Timeout is per-attempt
    and sized for a CPU-contended box, not the idle-case latency (the lane
    probe below passes a shorter one: it asks one short sentence)."""
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            # No redirect is followed (2026-12-01): the text goes to
            # EMBED_BASE and nowhere a redirect names (a 307 would resend it).
            response = requests.post(
                f"{EMBED_BASE}/api/embeddings",
                json={"model": EMBED_MODEL, "prompt": text},
                timeout=timeout, allow_redirects=False,
            )
            response.raise_for_status()
            return response.json()["embedding"]
        except Exception as e:
            last_err = e
            if attempt < retries:
                log.warning("embed attempt %d/%d failed, retrying: %s",
                            attempt + 1, retries + 1, f"{type(e).__name__}: {e}"[:300])
                time.sleep(2 * (attempt + 1))
    raise last_err


# -- The retrieval lane, proven (AZ-02) ---------------------------------------
# The embedder stamp's probe since 2026-12-01 (it was "Is the retrieval lane
# answering?"): one embed per pass proves the lane and stamps the live
# embedder, from the same public sentence.
_LANE_PROBE_TEXT = embedder_stamp.PROBE_TEXT

# The collections the lane probe last found refusing its search - logged when
# that set changes, not every pass (the self-check's own rule for its log).
_lane_failed_last: tuple = ()
# The stamp mismatch the probe last logged, the same way.
_stamp_mismatch_last: tuple = ()


def embedder_mismatches(collections, live: dict) -> list[tuple[str, dict, list[str]]]:
    """(name, stored stamp, differences) for each collection whose stamp
    names another embedder than `live`. A collection with no stamp is not
    one: an empty store, or one no write has stamped yet, is allowed (its
    first write stamps it)."""
    out = []
    for col in collections:
        stored = getattr(col, "embedder", None)
        if not isinstance(stored, dict):
            continue
        problems = embedder_stamp.differences(stored, live, EMBED_STAMP_MIN_COSINE)
        if problems:
            out.append((col.name, stored, problems))
    return out


def _report_stamp_mismatch(mismatched: list, live: dict, accepted: bool) -> None:
    """One line naming what differs, when the set of mismatched collections
    (or its acknowledgment) changes: the collections, each stored label, the
    live label and the differing fields. Never a vector."""
    global _stamp_mismatch_last
    key = tuple((name, tuple(problems)) for name, _, problems in mismatched) + (accepted,)
    if key == _stamp_mismatch_last:
        return
    _stamp_mismatch_last = key
    if not mismatched:
        log.info("embedder_stamp_ok: every stamped collection was embedded by %s",
                 embedder_stamp.label(live))
        return
    by_stored: dict[str, list[str]] = {}
    for name, stored, problems in mismatched:
        by_stored.setdefault(f"{embedder_stamp.label(stored)} ({'; '.join(problems)})",
                             []).append(name)
    made = "; ".join(f"{', '.join(sorted(names))} by {what}" for what, names in by_stored.items())
    if accepted:
        log.warning("embedder_stamp_mismatch_acknowledged: %s; queries are embedded by %s, "
                    "which EMBED_STAMP_ACCEPT names, so readiness passes for this migration "
                    "window; writes into those collections stay refused", made,
                    embedder_stamp.label(live))
    else:
        log.error("embedder_stamp_mismatch: %s; queries are embedded by %s. Readiness fails "
                  "until the store is embedded again by this embedder (docs/runbook.md, "
                  "\"Moving a store to another embedder\"), the embedder that made it is put "
                  "back, or EMBED_STAMP_ACCEPT=%s acknowledges a migration window", made,
                  embedder_stamp.label(live), embedder_stamp.label(live))


def probe_retrieval_lane(rag_only: bool, corpus_expected: bool = False) -> dict:
    """One pass over what a governed query needs (AZ-02, outside review
    2026-10-06; fixed 2026-10-07). Readiness proved the database and nothing
    else, while retrieval gets its embeddings from EMBED_BASE - a separate
    service that a healthy database, a healthy cloud chat provider or a healthy
    OLLAMA_BASE says nothing about.

    In order: the vector store answers a read; the embed service answers with
    a vector through the SAME _embed a query uses; every populated collection
    accepts that vector for a search. So a missing EMBED_MODEL fails here as it
    fails every query (the service refuses it), and so does a different model
    (it answers with a vector of the wrong width, which the search rejects).

    Each collection is searched the way a question searches it (2026-10-09):
    through _knn, at the k query_similar asks for when the chat lane retrieves
    (RERANK_FETCH candidates). The probe used to search the first populated
    collection only, at k=1, so a derived instance read ready for hours while
    its main collection refused the k every question asked (the embedded
    index of the time, near its size) - the probe never asked it that - and a
    sick collection that is not first in the list was never searched at all.
    The probe now proves what a question runs, and a collection that fails
    names itself in the log.

    Returns {"state": "ok"}, {"state": "not_required"} when this instance
    serves no retrieval (no operator documents, RAG_ONLY_MODE off - product
    help pages are not the operator's corpus, as in count_documents), or
    {"state": "error", "reason": <code>}. The reason is a fixed code, never
    exception text: it reaches the Owner's view and the alert. Once retrieval
    is required, the help collection is searched with the rest - the help lane
    reads it at the same k.

    The embedder stamp (2026-12-01): the probe's vector is the embedder
    stamp's probe, so the same pass stamps the live embedder and compares
    it with every populated collection's stamp. A collection made by
    another embedder - another model, server version or prefix mode, or a
    probe that moved - reads error (embedder_mismatch) after the searches
    pass, and one line names what differs (_report_stamp_mismatch), unless
    EMBED_STAMP_ACCEPT names the live embedder. A collection with no stamp
    passes.

    corpus_expected (the AZ-02 security read): a deployment whose corpus is
    never legitimately empty passes True, and an empty store reads error -
    without it a store that came back empty (a volume not mounted, an index
    wiped) read "not_required" and readiness stayed green, the gap again.
    The search asks for distances only, so no corpus text is pulled.

    READ-ONLY on the vector store, by rule: a probe that wrote would change
    what it measures, and with the embedded store of 2026-10 a write to a
    sick index crashed the process while every read stayed green, so a write
    probe would have been the outage it was meant to report. Called from the
    self-check timer, never from a request (az_core/self_check.py)."""
    global _lane_failed_last
    try:
        searched = []
        for c in client.list_collections():
            n = c.count()
            if n > 0:
                searched.append((c, n))
    except Exception:
        return {"state": "error", "reason": "vector_store_unreadable"}
    populated = [c for c, _ in searched if c.name != HELP_COLLECTION]
    if not populated and not rag_only and not corpus_expected:
        return {"state": "not_required"}
    # The embed service is asked first, even for an empty store a corpus is
    # expected in: a broken embed is also what leaves a store empty, and its
    # reason is the one an operator can act on (the 2026-10-08 read - the
    # store's emptiness used to be reported in its place).
    try:
        vector = _embed(_LANE_PROBE_TEXT, retries=1, timeout=15)
    except requests.HTTPError as e:
        code = getattr(e.response, "status_code", None)
        return {"state": "error",
                "reason": "embed_model_missing" if code == 404 else "embed_refused"}
    except Exception:
        return {"state": "error", "reason": "embed_unreachable"}
    if (not isinstance(vector, list) or not vector
            or not all(isinstance(x, (int, float)) for x in vector)):
        return {"state": "error", "reason": "embed_malformed"}
    # The embedder stamp (2026-12-01): the probe's vector stamps the live
    # embedder, kept for the store's write guard, and every populated
    # collection's stamp is compared with it. A stamp that cannot be made
    # (the vector is not finite) is a malformed answer.
    try:
        live = _stamp_from_probe(vector)
    except ValueError:
        return {"state": "error", "reason": "embed_malformed"}
    _set_live_stamp(live)
    mismatched = embedder_mismatches([c for c, _ in searched], live)
    accepted = bool(mismatched) and embedder_stamp.accepts(EMBED_STAMP_ACCEPT, live)
    _report_stamp_mismatch(mismatched, live, accepted)
    if not populated and corpus_expected:
        return {"state": "error", "reason": "vector_store_empty"}
    k = _fetch_k(RERANK_FETCH)
    failed = []
    for col, n in searched:
        try:
            _knn(col, vector, min(k, n), ["distances"], "probe_retrieval_lane")
        except Exception as e:
            failed.append((col.name, f"{type(e).__name__}: {str(e)[:160]}"))
    names = tuple(name for name, _ in failed)
    if names and names != _lane_failed_last:
        log.warning("probe_retrieval_lane: the search failed on %s",
                    "; ".join(f"{name} ({err})" for name, err in failed))
    _lane_failed_last = names
    if failed:
        return {"state": "error", "reason": "vector_search_failed"}
    if mismatched and not accepted:
        return {"state": "error", "reason": "embedder_mismatch"}
    return {"state": "ok"}


def _stem(token: str) -> str:
    """Light suffix stripper for BM25 tokens. Deliberately NOT a full
    stemmer - a handful of predictable rules, applied identically to
    documents and queries, so 'plugs' matches 'plug' and 'restarted' matches
    'restart' (the measured vocabulary-mismatch class). Length guards keep
    short words and 'string'/'thing'-type false suffixes intact; digits never
    match a rule, so identifiers (IPs, versions) pass through untouched.
    Over-stemming an occasional word is fine: both sides stem the same way
    and the cross-encoder reranker arbitrates the final order."""
    t = token
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"                       # stories -> story
    if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
        t = t[:-1]                                # machines -> machine
    if len(t) > 6 and t.endswith("ing"):
        t = t[:-3]                                # restarting -> restart
    elif len(t) > 5 and t.endswith("ed"):
        t = t[:-2]                                # restarted -> restart
    if len(t) > 2 and t[-1] == t[-2] and t[-1].isalpha():
        t = t[:-1]                                # shipped -> shipp -> ship
    if len(t) > 4 and t.endswith("e"):
        t = t[:-1]                                # change/changed both -> chang
    return t


def _tokenize(text: str) -> list[str]:
    # Guard None/empty: a chunk read mid-re-embed (department move) can
    # momentarily carry no text, and one None crashes the whole BM25 leg -
    # a chat 500 during any re-embed window.
    return [_stem(t) for t in re.findall(r'\w+', (text or "").lower())]


def _bm25_scores(query: str, docs: list[str], k1: float = BM25_K1, b: float = BM25_B) -> list[float]:
    tokenized_docs = [_tokenize(d) for d in docs]
    # 1.0 when every candidate has no word characters (punctuation-only or
    # empty chunks): avg_dl 0 divided below. The full-corpus leg guards the
    # same way.
    avg_dl = (sum(len(d) for d in tokenized_docs) / max(len(tokenized_docs), 1)) or 1.0
    query_terms = _tokenize(query)

    idf: dict[str, float] = {}
    N = len(docs)
    for term in set(query_terms):
        df = sum(1 for d in tokenized_docs if term in d)
        idf[term] = math.log((N - df + 0.5) / (df + 0.5) + 1)

    scores = []
    for doc_tokens in tokenized_docs:
        dl = len(doc_tokens)
        score = 0.0
        tf_map: dict[str, int] = {}
        for t in doc_tokens:
            tf_map[t] = tf_map.get(t, 0) + 1
        for term in query_terms:
            tf = tf_map.get(term, 0)
            score += idf.get(term, 0) * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avg_dl))
        scores.append(score)
    return scores


# --- Full-corpus BM25 leg ----------------------------------------------------
# query_similar's vector fetch can NEVER surface a chunk the embedding missed,
# and _bm25_scores only re-ranks that vector pool - so an exact-identifier
# query ("192.0.2.10") or a vocabulary-mismatched fact is unreachable: a
# pool-entry failure, not a ranking failure. This index scores BM25 over the
# WHOLE collection so the top lexical hits can be unioned into the candidate
# pool before fusion/rerank.
#
# Cached per collection in this process; every KB write goes through
# add_document/delete_source below, which invalidate it. A second process
# builds its own fresh index per run.
_LEX_INDEX: dict[str, dict] = {}


def _invalidate_lexical_index(col_name: str):
    _LEX_INDEX.pop(col_name, None)


def _get_lexical_index(col) -> dict:
    """Build (or return the cached) tokenized index for one collection:
    per-doc term frequencies + doc lengths + document frequencies. Texts and
    embeddings are NOT kept resident - rescued chunks are fetched by id."""
    cached = _LEX_INDEX.get(col.name)
    if cached is not None:
        return cached
    res = col.get(include=["documents"])  # ids are always returned
    ids = list(res.get("ids") or [])
    docs = res.get("documents") or []
    tf: list[dict[str, int]] = []
    dl: list[int] = []
    df: dict[str, int] = {}
    for doc in docs:
        tokens = _tokenize(doc or "")
        counts: dict[str, int] = {}
        for t in tokens:
            counts[t] = counts.get(t, 0) + 1
        tf.append(counts)
        dl.append(len(tokens))
        for t in counts:
            df[t] = df.get(t, 0) + 1
    idx = {
        "ids": ids, "tf": tf, "dl": dl, "df": df,
        "N": len(ids), "avg_dl": (sum(dl) / len(dl)) if dl else 1.0,
    }
    _LEX_INDEX[col.name] = idx
    return idx


def _lexical_top_ids(query: str, col, limit: int, exclude: set[str]) -> list[str]:
    """Top-`limit` chunk ids in the collection by full-corpus Okapi BM25,
    skipping ids already in the vector candidate set. Only positive scores
    qualify (at least one query term must appear in the chunk)."""
    idx = _get_lexical_index(col)
    if not idx["N"]:
        return []
    terms = _tokenize(query)
    N, avg_dl = idx["N"], idx["avg_dl"]
    idf = {t: math.log((N - idx["df"].get(t, 0) + 0.5) / (idx["df"].get(t, 0) + 0.5) + 1)
           for t in set(terms)}
    scored: list[tuple[float, str]] = []
    for i, doc_id in enumerate(idx["ids"]):
        if doc_id in exclude:
            continue
        counts, doc_len = idx["tf"][i], idx["dl"][i]
        score = 0.0
        for term in terms:
            f = counts.get(term, 0)
            if f:
                score += idf[term] * (f * (BM25_K1 + 1)) / (
                    f + BM25_K1 * (1 - BM25_B + BM25_B * doc_len / avg_dl))
        if score > 0:
            scored.append((score, doc_id))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [doc_id for _, doc_id in scored[:limit]]


def _cosine_distance(a, b) -> float:
    """The store's cosine distance (1 - cosine similarity, the distance a
    query returns) between a query embedding and a stored one, so
    BM25-rescued chunks get a REAL vector score for fusion and the rag
    threshold - not a fabricated floor. Neutral 1.0 on a zero vector (e.g. a
    mocked test embedder), as the store answers one."""
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 1.0
    return 1.0 - dot / math.sqrt(na * nb)


def _recency_multiplier(meta: dict) -> float:
    """Age-decay for chunks stamped with entry_date (dated log entries).
    max(RECENCY_FLOOR, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)); 1.0 for
    anything without a parseable entry_date, so fact docs are unaffected."""
    d = (meta or {}).get("entry_date")
    if not d:
        return 1.0
    try:
        age_days = (datetime.now(timezone.utc).date() - date.fromisoformat(str(d))).days
    except (ValueError, TypeError):
        return 1.0
    if age_days <= 0:
        return 1.0
    return max(RECENCY_FLOOR, 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))


def _hybrid_rank(docs: list, distances: list, metadatas: list, query: str, n_results: int,
                 collections: list | None = None) -> list[dict]:
    """Apply BM25 reranking to a combined result set and return top n_results.
    Recency-weighted: the ORDER (which candidates survive into the reranker's
    pool) decays with entry_date age; the returned similarity score does not,
    so the rag threshold keeps its meaning.

    `collections` (2026-11-10): the collection each doc was READ from, one
    name per doc. It rides through the ghost filter and the sort below, so
    every candidate leaves stamped with the collection it was read from
    (`collection`), the field the hosted-rerank tier rule reads
    (rerank._score_hosted). Left out, or not one name per doc, nothing is
    stamped: a candidate with no stamp is never public to that rule."""
    # A GHOST is a result with no text: with the embedded store of 2026-09 an
    # id its index returned after a SECOND process deleted the piece under it
    # (reproduced 2026-09-28), which raised here and failed every search near
    # it. The Postgres store (2026-12-01) returns a row's text, metadata and
    # distance from the same row, so that route is closed; the drop stays for
    # a row stored with no text, which costs a thinner answer and not an
    # error. A live piece whose metadata is missing reads as having none.
    cols = list(collections) if collections is not None else []
    if len(cols) != len(docs):
        cols = [None] * len(docs)
    rows = list(zip(docs, distances, metadatas, cols))
    live = [(d, dist, m if isinstance(m, dict) else {}, col)
            for d, dist, m, col in rows if isinstance(d, str) and d]
    if len(live) != len(rows):
        log.warning("retrieval dropped %d result(s) with no document",
                    len(rows) - len(live))
    docs = [x[0] for x in live]
    distances = [x[1] for x in live]
    metadatas = [x[2] for x in live]
    cols = [x[3] for x in live]
    if not docs:
        return []

    vector_scores = [1 - (d / 2) for d in distances]
    max_v = max(vector_scores) or 1
    norm_vector = [s / max_v for s in vector_scores]

    bm25 = _bm25_scores(query, docs)
    max_b = max(bm25) or 1
    norm_bm25 = [s / max_b for s in bm25]

    combined = sorted(
        zip(docs, metadatas, vector_scores,
            [(VECTOR_WEIGHT * v + BM25_WEIGHT * b) * _recency_multiplier(m)
             for v, b, m in zip(norm_vector, norm_bm25, metadatas)],
            cols),
        key=lambda x: x[3],
        reverse=True
    )

    return [
        {"text": doc, "source": meta.get("source", "unknown"), "score": round(vs, 4),
         # DB-truth generated chunks (app/system_records.py stamps auto_generated on
         # ingest); carried through so retrieval can rank them first on status
         # questions and the context builder can mark them authoritative.
         "auto_generated": meta.get("auto_generated") == "true",
         # Provenance trust tier (injection gate): stamped at ingest, derived
         # for pre-gate chunks (rag_config.derive_trust). format_context
         # labels and orders the context by it; the prompt's
         # data-not-instructions rules enforce it at answer time.
         "trust": derive_trust(meta),
         "injection_flagged": (meta or {}).get("injection_flagged") == "true",
         # The collection stamp (2026-11-10; the docstring says who reads it):
         # the NAME of the collection the query read this text from, never a
         # metadata field (an ingest writes those).
         **({"collection": col} if isinstance(col, str) and col else {})}
        for doc, meta, vs, _, col in combined[:n_results]
    ]


def _gate_chunk(doc_id: str, text: str, metadata: dict, department: str | None,
                quarantine_exempt: bool) -> dict:
    """The UNTRUSTED-CORPUS INJECTION GATE, factored so BOTH write shapes -
    single add_document and the batched add_documents_batch - run the same
    checks (one gate; a second write path must never become a second choke
    point). Returns the stamped metadata; raises QuarantinedContent for hot
    untrusted content (fail-closed)."""
    from app import corpus_scan
    meta = dict(metadata or {})
    trust = derive_trust(meta)
    meta["trust"] = trust
    if corpus_scan.INJECTION_SCAN_MODE != "off":
        already_tagged = meta.get("injection_flagged") == "true"
        findings = corpus_scan.scan(text)
        if findings:
            if (not quarantine_exempt
                    and corpus_scan.should_quarantine(trust, findings)):
                raise corpus_scan.QuarantinedContent(
                    meta.get("source", doc_id), department, trust, text, findings)
            meta["injection_flagged"] = "true"
            meta["injection_types"] = corpus_scan.finding_types(findings)
            # Curated/system hits are expected (the corpus quotes attack
            # strings); log only the tiers where a finding is signal - and
            # only when the calling endpoint hasn't already recorded it
            # (per-doc, not per-chunk).
            if trust in corpus_scan.UNTRUSTED_TIERS and not already_tagged:
                from app.logger import log as event_log
                event_log("injection_detected", source=meta.get("source", doc_id),
                          trust=trust, types=meta["injection_types"],
                          quarantined=False, mode=corpus_scan.INJECTION_SCAN_MODE)
        elif not already_tagged:
            # Written both ways (2026-10-29). Chunk ids are content-addressed
            # and the store's upsert and update MERGE metadata (chromadb's
            # rule, kept by az_core.vector_store), so while the gate
            # only ever ADDED "true", a chunk a later write kept carried an
            # earlier write's tag for good - the attack line gone from the
            # document, the kept chunks still labeled flagged in the context
            # and listed as flagged sources. A clean chunk with no writer
            # "true" is stamped "false", its types emptied; a writer's
            # document-level "true" still wins (already_tagged). Every reader
            # compares == "true".
            meta["injection_flagged"] = "false"
            meta["injection_types"] = ""
    return meta


def add_document(doc_id: str, text: str, metadata: dict, department: str | None = None,
                 quarantine_exempt: bool = False):
    """Index one chunk - and run the UNTRUSTED-CORPUS INJECTION GATE.

    The gate itself lives in _gate_chunk, shared by BOTH write shapes: single
    writes land here (file watcher, system-record producer, ingest/upload endpoints)
    while multi-chunk writes land in add_documents_batch (connector modules
    and the file delta path) - so the gate cannot be walked around: each
    chunk gets its provenance trust tier stamped, is scanned for
    injection-shaped content, and hot UNTRUSTED content raises
    QuarantinedContent instead of being indexed (fail-closed; the ingest
    endpoints catch it and write a review row). The owner's own
    curated/system content is TAGGED, never withheld - the corpus
    legitimately quotes injection strings. quarantine_exempt=True is the
    owner-reviewed release path: the tag stays (audit), the block is waived.
    """
    col, meta, embedding = _prepare_chunk(doc_id, text, metadata, department,
                                          quarantine_exempt)
    _write_chunk(col, doc_id, text, meta, embedding)


def _prepare_chunk(doc_id: str, text: str, metadata: dict, department: str | None = None,
                   quarantine_exempt: bool = False):
    """add_document's first half, nothing written and no lock taken
    (2026-11-24): the gate (QuarantinedContent raises here), the collection,
    the embed. Returns (collection, stamped metadata, vector) for
    _write_chunk. Split out for POST /api/ingest, which runs this before it
    takes the store write lock so its hold is only its ownership read and
    the write; add_document runs both halves in the order it always ran."""
    meta = _gate_chunk(doc_id, text, metadata, department, quarantine_exempt)
    col = _get_collection(department)
    return col, meta, _embed_document(text)


def _write_chunk(col, doc_id: str, text: str, meta: dict, embedding: list[float]) -> None:
    """add_document's second half: the write of a chunk _prepare_chunk
    gated and embedded, and only the write, under the store write lock
    (2026-11-24; store_write_lock says why)."""
    # The store's refusals asked BEFORE the stored row is dropped (2026-12-01):
    # a write the store would refuse (an id too long, a metadata value that is
    # not a scalar, text with a NUL - a caller's /api/ingest can send each)
    # must leave the row it was replacing where it is, not delete it and fail.
    check_records([doc_id], [meta], [text])
    _embedder_preflight(col)
    with store_write_lock():
        _drop_held_rows(col, [doc_id])
        col.upsert(
            ids=[doc_id],
            embeddings=[embedding],
            documents=[text],
            metadatas=[meta]
        )
        _invalidate_lexical_index(col.name)


def _embedder_preflight(col) -> None:
    """The store's embedder guard, asked BEFORE a writer drops the rows it
    replaces (2026-12-01), as check_records asks the store's other refusals:
    a write the guard would refuse (another embedder than the collection's
    stamp names) leaves the rows it was replacing where they are, instead of
    deleting them and then failing. The write itself is guarded again under
    the collection's lock. A stand-in collection with no guard is not asked."""
    check = getattr(col, "check_embedder", None)
    if callable(check):
        check()


def _drop_held_rows(col, ids: list[str]) -> None:
    """Delete the rows already stored under any of ids, so the upsert that
    follows REPLACES them (2026-10-29). The store's upsert MERGES metadata on
    a stored id: a key the earlier row held and this write does not set
    survived under the new text. A diffing writer reads its own source by
    `source`, so a row a manage_kb holder pre-wrote through /api/ingest under
    a future chunk's id with ANOTHER source read as a new id to it, and the
    add kept that caller's keys - an entry_date that demotes the chunk in
    retrieval, a pii_flagged that lists the writer's source among the PII
    sources. Every add goes through here, /api/ingest's re-send of its own id
    included: the row is what this write says, nothing of an earlier one.

    Called after the embed and right before the upsert, so a failed embed
    deletes nothing. The cost is one ids-only read per call (per slice in the
    batch): the writers pass only the ids their diff found new, so an
    unchanged re-sync never reaches it, and the delete runs only for an id a
    row holds."""
    held = col.get(ids=ids, include=[])["ids"]
    if held:
        col.delete(ids=list(held))


# One embed call + one upsert per slice of this many chunks: a connector sync
# can push hundreds of chunks through what would otherwise be one embed round
# trip + one upsert PER CHUNK. 64 keeps the /api/embed payload comfortably
# small.
EMBED_BATCH_SIZE = env_int("EMBED_BATCH_SIZE", "64")


def _embed_batch(texts: list[str]) -> list[list[float]]:
    """Batch embeddings: ONE HTTP round trip via Ollama's /api/embed (accepts
    an input array) instead of one /api/embeddings call per text. Falls back
    to the per-text legacy endpoint - which carries the retry/backoff - when
    the batch endpoint is unavailable or answers with an unexpected shape.

    Documents only: each text is fed in EMBED_PREFIX_MODE (a document's
    prefix in mode nomic), and the live embedder stamp is made first when it
    is missing or old, so the store's write guard has it (2026-12-01)."""
    if not texts:
        return []
    _warm_live_stamp()
    texts = [embedder_stamp.prefixed(t, EMBED_PREFIX_MODE, "document") for t in texts]
    try:
        # Timeout SCALES with the batch's PAYLOAD: Ollama computes the input
        # array sequentially, and embed time tracks TOKENS, not text count -
        # a flat per-text budget still times out on a slice of big chunks,
        # and then the serial fallback pays the full cost AGAIN on top (the
        # double-pay this formula exists to kill). Budget = 30s floor + the
        # larger of 12s/text or 1s per 250 chars. Known limit, on the
        # record: the budget also pays QUEUE WAIT behind earlier batches in
        # a single-lane embed server, and no payload-derived formula can
        # cover lane contention - if that bites, the fix space is the lane,
        # not another coefficient.
        response = requests.post(
            f"{EMBED_BASE}/api/embed",
            json={"model": EMBED_MODEL, "input": texts},
            timeout=30 + max(12 * len(texts),
                             sum(len(t) for t in texts) // 250),
            allow_redirects=False,   # as _embed: the documents go to EMBED_BASE only
        )
        response.raise_for_status()
        embs = response.json().get("embeddings")
        if isinstance(embs, list) and len(embs) == len(texts):
            return embs
        log.warning("_embed_batch: unexpected /api/embed response shape; "
                    "falling back to per-text embeddings")
    except Exception as e:
        log.warning("_embed_batch: batch endpoint failed (%s); "
                    "falling back to per-text embeddings", f"{type(e).__name__}: {e}"[:300])
    return [_embed(t) for t in texts]


def add_documents_batch(entries: list[tuple[str, str, dict]],
                        department: str | None = None,
                        quarantine_exempt: bool = False) -> int:
    """Batched ingestion for multi-chunk writes (connector modules and the
    file delta path).

    Every chunk passes the SAME gate as add_document (_gate_chunk), and the
    whole batch is gated BEFORE anything is written - so a hot chunk
    withholds the entire file with zero partial index (no chunk-boundary
    half-ingested state). Then one embed call + one upsert per
    EMBED_BATCH_SIZE slice. Returns chunks written; QuarantinedContent
    propagates for the caller to quarantine the file (the upload/connector
    pattern)."""
    if not entries:
        return 0
    ids: list[str] = []
    texts: list[str] = []
    metas: list[dict] = []
    for doc_id, text, metadata in entries:
        meta = _gate_chunk(doc_id, text, metadata, department, quarantine_exempt)
        ids.append(doc_id)
        texts.append(text)
        metas.append(meta)
    col = _get_collection(department)
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        sl = slice(start, start + EMBED_BATCH_SIZE)
        embeddings = _embed_batch(texts[sl])
        # Each slice embeds first, then takes the store write lock for its
        # write alone (2026-11-24; store_write_lock says why).
        check_records(ids[sl], metas[sl], texts[sl])   # before the drop (_write_chunk)
        _embedder_preflight(col)
        with store_write_lock():
            _drop_held_rows(col, ids[sl])   # a write replaces, never merges (2026-10-29)
            col.upsert(ids=ids[sl], embeddings=embeddings,
                       documents=texts[sl], metadatas=metas[sl])
    _invalidate_lexical_index(col.name)
    return len(ids)


# The gate's injection verdict on a chunk. A kept row's other keys are compared
# with the writer's exactly (_kept_metadata_differs); these two follow
# _scan_tags_differ, which reads the verdict as its readers do and scans only
# where the answer can differ.
_INJECTION_KEYS = ("injection_flagged", "injection_types")


def _kept_metadata_differs(stored: dict, metadata: dict | None, text: str) -> bool:
    """Whether a kept row's stored metadata is not exactly what this writer
    writes for it (2026-10-29). Every key but the injection verdict is
    compared as stored: an extra key, a missing one or another value - the
    chunk index, the from_file stamp, auto_generated, the PII tag, the tier
    (_gate_chunk stamps derive_trust of the writer's metadata, so that is the
    value compared). Until this, the restamp compared the stamp, the tier and
    the scan tags alone, so a key a caller pre-wrote under a future chunk's
    exact text and the writer does not write - an entry_date that demotes
    the chunk in retrieval, a pii_flagged with the PII scan off - read as the
    writer's. The injection verdict is _scan_tags_differ's."""
    want = dict(metadata or {})
    want["trust"] = derive_trust(want)
    if ({k: v for k, v in stored.items() if k not in _INJECTION_KEYS}
            != {k: v for k, v in want.items() if k not in _INJECTION_KEYS}):
        return True
    return _scan_tags_differ(stored, metadata, text)


def _scan_tags_differ(stored: dict, metadata: dict | None, text: str) -> bool:
    """Whether a kept row's injection tag, read as == "true" on both sides,
    is not what this write decides for it (2026-10-29) - the part of
    _kept_metadata_differs that a plain comparison cannot make without a
    scan. The PII tag is the writer's per document and is compared there
    exactly, with every other key (2026-10-29: here, a writer that carried
    none - the PII scan off - left a stored "true" standing).

    The injection verdict is _gate_chunk's: the writer's document-level
    "true", else the chunk's own scan; with the scan off the gate stamps
    nothing of its own and a writer's value passes through, so a stored
    "true" the writer does not write differs (2026-10-29: until then it stood
    unless the writer named the key). Cheapest first, scanning only where the
    answer can differ:
      - the writer says "true": decided "true", no scan;
      - the row reads not "true" and the writer does not either: no scan. The
        row was gated over this same text, so its tag is that text's verdict;
        a verdict that moved since (new patterns, the scan switched on) is
        out of scope here, as before this comparison existed, and reaches the
        row when its text next changes;
      - the row reads "true" and the writer does not: one scan of that row's
        text - it stays "true" only if its own text is hot.
    So an everyday re-sync of a file with no flagged chunk still pays one
    metadata read per slice, no scan and no write; a file with flagged
    sections pays one regex scan per flagged kept chunk, and writes nothing
    while those chunks are still hot."""
    m = metadata or {}
    held = stored.get("injection_flagged") == "true"
    if m.get("injection_flagged") == "true":
        return not held
    from app import corpus_scan
    if corpus_scan.INJECTION_SCAN_MODE == "off":
        return held
    if not held:
        return False
    return not corpus_scan.scan(text)


def _rows_by_id(got: dict) -> dict[str, tuple[str | None, dict, object]]:
    """A get's rows as id -> (text, metadata, vector). The vector is None when
    the get did not include it; the store answers a 2-D numpy array, so it is
    tested against None and never for truth."""
    vectors = got.get("embeddings")
    if vectors is None:
        vectors = [None] * len(got["ids"])
    return {i: (d, m or {}, v) for i, d, m, v in
            zip(got["ids"], got["documents"], got["metadatas"], vectors)}


def restamp_reused_chunks(entries: list[tuple[str, str, dict]],
                          department: str | None = None,
                          quarantine_exempt: bool = False,
                          rewritten: list[str] | None = None,
                          stored_rows: dict | None = None) -> int:
    """A writer owns every chunk it writes, the ids it REUSED included.

    Chunk ids are content-addressed with one formula for every writer, and the
    delta diff skips an id already indexed - so a write whose chunk text
    matched a chunk already stored under the same name wrote nothing to that
    row, and the row kept the previous writer's metadata. When that writer was
    the knowledge file sync, an upload's row kept from_file="true", the source
    still read as wholly file-owned, and the knowledge orphan prune deleted the
    upload (2026-10-29). The reverse the same day: a knowledge file synced over
    an upload's identical text kept the upload's rows - no stamp, the
    uploader's tier - so the file sync passes the ids it kept here too.

    entries are the (id, text, metadata) the writer would write for the ids it
    kept. A kept row ends this call holding exactly the metadata the writer
    writes (2026-10-29), as a fresh write of it would: _kept_metadata_differs
    compares every stored key with the writer's - an extra key, a missing
    one, another value - and the injection tag by _scan_tags_differ. A row
    already the writer's is left as it is, so a re-sync of an unchanged file
    pays one read per slice and no write. A row that differs gets the
    writer's metadata through the same gate as add_document, every such row
    gated before anything is written, and nothing is re-embedded (same text,
    same vector):
      - when the row holds no key the writer does not write, by update - the
        store MERGES the given metadata, so the row then holds exactly it
        (an edit above a section moves the kept rows' chunk index this way,
        one metadata update per moved row, the vectors untouched);
      - when it holds such a key, WHOLE: deleted, then added with the
        writer's metadata and its STORED vector, since a merge cannot remove
        a key and the store's API refuses None. Until 2026-10-29 every row
        went by update with from_file overwritten "false", so a key a caller
        pre-wrote under a future chunk's exact text and the writer does not
        write - an entry_date that demotes the chunk in retrieval, a
        pii_flagged with the PII scan off - stayed under the writer's stamp.
    The writer's metadata is written as it is, so a row of a writer with no
    from_file holds none (it read "false" before; every reader compares
    == "true"). Reads and writes go in EMBED_BATCH_SIZE slices, so each of
    the store's calls stays a bounded size. Returns the count written.

    The read takes each kept row's text, metadata and vector in the SAME get
    per slice: the vector, for a row written whole, is the added cost
    (2026-10-29) - one vector per kept row read, no extra call and no embed.
    stored_rows, when given, is that read already made by the caller over
    its source (id -> (text, metadata, vector), get_source_rows - the system
    records writer), and no get is made here.

    quarantine_exempt is add_document's: the quarantine release passes it
    (2026-10-29), so the Owner's waiver covers the ids the release reuses as
    it covers the ones it adds - the tag stays, the block is waived.

    A kept id is kept only if the stored text IS the writer's (2026-10-29).
    Every rule above assumes it and nothing checked it: the ids are
    content-addressed, so a manage_kb holder who can predict a FUTURE chunk's
    text can write that id first through /api/ingest, with other text and the
    same source (the route's refusal of an id a system writer holds cannot see
    a row that does not exist yet). This restamp then stamped the caller's
    text as the writer's - for the file sync, from_file "true" and the curated
    tier. So a row whose text is not the writer's is written WHOLE with the
    writer's text and a fresh embedding, embedded before anything is written
    or deleted. rewritten, when given, gets the ids of those rows - the
    caller's text, not the writer's - before their delete, for a caller that
    must undo them (the release's rollback); a row of the writer's own text
    written whole for a key is not among them, and its rollback is the
    metadata snapshot's.

    The update path is decided on the row as read, and a row can change
    before the update (2026-11-24): each update slice reads its rows again
    under the store write lock, and one no longer as read is written whole
    in that hold, its id in `rewritten` when its text was not the writer's.
    The comment at that step says why."""
    if not entries:
        return 0
    col = _existing_collection(department)
    if col is None:
        return 0   # nothing indexed here, so nothing was reused
    current: dict[str, tuple[str | None, dict, object]] = {}
    if stored_rows is not None:
        current = {doc_id: stored_rows[doc_id] for doc_id, _, _ in entries
                   if doc_id in stored_rows}
    else:
        for start in range(0, len(entries), EMBED_BATCH_SIZE):
            current.update(_rows_by_id(col.get(
                ids=[doc_id for doc_id, _, _ in entries[start:start + EMBED_BATCH_SIZE]],
                include=["metadatas", "documents", "embeddings"])))
    ids: list[str] = []
    metas: list[dict] = []
    kept: list[tuple[str, object]] = []               # per update id: its text, its stored vector
    fresh: list[tuple[str, str, dict]] = []           # embedded here
    reuse: list[tuple[str, str, dict, list]] = []     # its stored vector
    foreign: list[str] = []
    for doc_id, text, metadata in entries:
        if doc_id not in current:
            continue
        held_text, old, vector = current[doc_id]
        if held_text != text:
            fresh.append((doc_id, text,
                          _gate_chunk(doc_id, text, metadata, department, quarantine_exempt)))
            foreign.append(doc_id)
            continue
        if not _kept_metadata_differs(old, metadata, text):
            continue
        meta = _gate_chunk(doc_id, text, metadata, department, quarantine_exempt)
        if not set(old) - set(meta):
            ids.append(doc_id)
            metas.append(meta)
            kept.append((text, vector))
        elif vector is None:
            fresh.append((doc_id, text, meta))   # no stored vector to reuse
        else:
            reuse.append((doc_id, text, meta,
                          vector.tolist() if hasattr(vector, "tolist") else list(vector)))
    if foreign:
        log.warning("restamp: %d kept id(s) in %s held text that is not the "
                    "writer's; written whole", len(foreign), col.name)
    embeddings: list[list[float]] = []
    for start in range(0, len(fresh), EMBED_BATCH_SIZE):
        embeddings += _embed_batch([t for _, t, _ in fresh[start:start + EMBED_BATCH_SIZE]])
    if rewritten is not None:
        rewritten.extend(foreign)
    whole = [(i, t, m, e) for (i, t, m), e in zip(fresh, embeddings)] + reuse
    # The writes under the store write lock (2026-11-24; store_write_lock says
    # why), every embed above already made. Per slice, like the batch.
    for start in range(0, len(whole), EMBED_BATCH_SIZE):
        _replace_rows(col, whole[start:start + EMBED_BATCH_SIZE])
    if whole:
        _invalidate_lexical_index(col.name)
    # The update path was decided on each row as READ above, outside any lock:
    # the writer's text, and no key the writer does not write. A write landing
    # since then - /api/ingest may replace such a row, which is not stamped
    # yet (an upload's row holding a knowledge file's exact text) - would get
    # the writer's metadata MERGED onto it: the writer's stamp on the caller's
    # text, or the caller's keys beside that stamp. So each slice is read
    # again under the store write lock, and a row no longer as read is
    # written WHOLE in that same hold (2026-11-24): the writer's text with the
    # vector read above for it, that text's own. Its id goes to `rewritten`
    # when the text it held was not the writer's. A row gone since is left
    # gone, as the update left it; one with no stored vector is embedded
    # outside the lock and written after.
    late: list[tuple[str, str, dict]] = []
    moved = 0
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        sl = slice(start, start + EMBED_BATCH_SIZE)
        with store_write_lock():
            got = col.get(ids=ids[sl], include=["documents", "metadatas"])
            now = {i: (d, m or {}) for i, d, m in zip(
                got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or [])}
            same: list[tuple[str, dict]] = []
            again: list[tuple[str, str, dict, list]] = []
            for doc_id, meta, (text, vector) in zip(ids[sl], metas[sl], kept[sl]):
                if doc_id not in now:
                    continue
                held_text, held_meta = now[doc_id]
                if held_text == text and not set(held_meta) - set(meta):
                    same.append((doc_id, meta))
                    continue
                moved += 1
                if held_text != text and rewritten is not None:
                    rewritten.append(doc_id)
                if vector is None:
                    late.append((doc_id, text, meta))
                else:
                    again.append((doc_id, text, meta, vector.tolist()
                                  if hasattr(vector, "tolist") else list(vector)))
            if same:
                col.update(ids=[i for i, _ in same], metadatas=[m for _, m in same])
            if again:
                _replace_rows(col, again)
    for start in range(0, len(late), EMBED_BATCH_SIZE):
        sl = late[start:start + EMBED_BATCH_SIZE]
        vectors = _embed_batch([t for _, t, _ in sl])
        _replace_rows(col, [(i, t, m, v) for (i, t, m), v in zip(sl, vectors)])
    if moved:
        log.warning("restamp: %d kept row(s) in %s changed between the read and "
                    "the write; written whole", moved, col.name)
        _invalidate_lexical_index(col.name)
    return len(ids) + len(whole)


def _replace_rows(col, rows: list[tuple[str, str, dict, list]]) -> None:
    """Write each (id, text, metadata, vector) WHOLE - deleted, then added -
    under the store write lock (2026-11-24): the store's update and upsert
    MERGE metadata, so only a delete removes a key a row should not keep."""
    check_records([w[0] for w in rows], [w[2] for w in rows],
                  [w[1] for w in rows])   # before the delete (_write_chunk)
    _embedder_preflight(col)
    with store_write_lock():
        col.delete(ids=[w[0] for w in rows])
        col.upsert(ids=[w[0] for w in rows], embeddings=[w[3] for w in rows],
                   documents=[w[1] for w in rows], metadatas=[w[2] for w in rows])


def chunk_metadata(ids: list[str], department: str | None = None) -> dict[str, dict]:
    """The stored metadata of each id that is indexed, keyed by id; an id that
    is not stored is absent. The quarantine release's snapshot before it
    re-stamps the ids it reuses (2026-10-29), for restore_chunk_metadata to
    put back if the release then fails; and /api/ingest's read of the one id
    it was sent, to refuse an id a system writer holds (2026-10-29). Read in
    EMBED_BATCH_SIZE slices."""
    col = _existing_collection(department) if ids else None
    if col is None:
        return {}
    out: dict[str, dict] = {}
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        got = col.get(ids=ids[start:start + EMBED_BATCH_SIZE], include=["metadatas"])
        out.update({i: dict(m) for i, m in zip(got["ids"], got["metadatas"]) if m})
    return out


def restore_chunk_metadata(snapshot: dict[str, dict], department: str | None = None,
                           first_read: dict | None = None) -> int:
    """Write a chunk_metadata snapshot back: every key each row held returns
    to its value - the from_file stamp and the trust tier among them. A key
    written since that the row did not hold stays (the store's update MERGES
    metadata and its API refuses None, so a key cannot be removed). No
    re-embed. Returns the count written.

    first_read (2026-11-24): the caller's whole read of these rows from
    before it wrote anything (get_rows: id -> (text, metadata, vector)).
    The update merges onto whatever text the row holds when it runs, and a
    row the caller restamped reads as the caller's own until this restore -
    no writer's stamp - so /api/ingest may replace it in between; the update
    then put the writer's stamp (from_file "true", the curated tier) on the
    caller's text. With first_read, each slice reads its rows' text under
    the store write lock: a row still holding its first-read text is
    restored by the update alone; one holding other text goes back WHOLE -
    the first-read text and vector with the snapshot's metadata
    (_replace_rows). A row with no vector in the first read is embedded
    outside the lock, then written; a row absent from the read is updated as
    before (the store ignores an update of an id it does not hold)."""
    col = _existing_collection(department) if snapshot else None
    if col is None:
        return 0
    ids = list(snapshot)
    late: list[tuple[str, str, dict]] = []
    whole = 0
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        sl = ids[start:start + EMBED_BATCH_SIZE]
        # It writes a writer's stamps back, so it takes the store write lock
        # like every writer (2026-11-24) - and reads the text it restores
        # them onto inside the same hold.
        with store_write_lock():
            same, again = list(sl), []
            if first_read is not None:
                got = col.get(ids=sl, include=["documents"])
                now = dict(zip(got.get("ids") or [], got.get("documents") or []))
                same = []
                for doc_id in sl:
                    earlier = first_read.get(doc_id)
                    if doc_id not in now or earlier is None or now[doc_id] == earlier[0]:
                        same.append(doc_id)
                    elif earlier[2] is None:
                        late.append((doc_id, earlier[0], snapshot[doc_id]))
                    else:
                        vector = earlier[2]
                        again.append((doc_id, earlier[0], snapshot[doc_id],
                                      vector.tolist() if hasattr(vector, "tolist")
                                      else list(vector)))
            if same:
                col.update(ids=same, metadatas=[snapshot[i] for i in same])
            if again:
                _replace_rows(col, again)
                whole += len(again)
    for start in range(0, len(late), EMBED_BATCH_SIZE):
        sl = late[start:start + EMBED_BATCH_SIZE]
        vectors = _embed_batch([t for _, t, _ in sl])
        _replace_rows(col, [(i, t, m, v) for (i, t, m), v in zip(sl, vectors)])
        whole += len(sl)
    if whole:
        log.warning("restore: %d row(s) in %s held other text than the first read; "
                    "put back whole", whole, col.name)
        _invalidate_lexical_index(col.name)
    return len(ids)


def get_rows(ids: list[str], department: str | None = None) -> dict[str, tuple[str | None, dict, object]]:
    """The rows stored at ids, whole: id -> (text, metadata, vector); an id no
    row holds is absent. Read in EMBED_BATCH_SIZE slices. The quarantine
    release's read, before it writes anything, of every row it may write over
    or prune - the rows at its own ids, whatever source holds them, and the
    source's own - for put_rows_back to return if the release then fails."""
    col = _existing_collection(department) if ids else None
    if col is None:
        return {}
    out: dict[str, tuple[str | None, dict, object]] = {}
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        out.update(_rows_by_id(col.get(ids=ids[start:start + EMBED_BATCH_SIZE],
                                       include=["documents", "metadatas", "embeddings"])))
    return out


def put_rows_back(rows: dict[str, tuple[str | None, dict, object]],
                  department: str | None = None) -> int:
    """Write rows read by get_rows back as they were: the text, every key of
    the metadata and the stored vector (a row read without one is embedded
    again). Not gated: each was stored, and gated, before.

    Written first, deleted only where it must be: per slice, one upsert of
    every row puts back its text, vector and every key it held, and no row is
    ever absent. The store MERGES metadata on that upsert and its API refuses
    None, so a row that held a key the restored row does not (read before
    the upsert) still carries it; for those rows alone a delete and a second
    write follow. Between that delete and that write such a row is absent,
    and a write that fails there loses it: a key can leave a row only by the
    row's delete, and the store's calls are one transaction each, never two
    together. The earlier
    text is already back by then.
    When the store refuses the first upsert, a row holding other text than
    the one being put back (the release's) is deleted before the error goes
    on: held means not searchable comes first, and that row's earlier
    version is lost. Returns the count written."""
    if not rows:
        return 0
    col = _get_collection(department)
    ids = list(rows)
    for start in range(0, len(ids), EMBED_BATCH_SIZE):
        sl = ids[start:start + EMBED_BATCH_SIZE]
        vectors = []
        for doc_id in sl:
            vector = rows[doc_id][2]
            if vector is None:
                vectors.append(_embed_document(rows[doc_id][0]))
            else:
                vectors.append(vector.tolist() if hasattr(vector, "tolist") else list(vector))
        # It puts writers' rows back, so it takes the store write lock like
        # every writer (2026-11-24): from its read of what is held through its
        # last write of the slice, any embed above already made.
        with store_write_lock():
            held = col.get(ids=sl, include=["metadatas", "documents"])
            wider = [doc_id for doc_id, meta in zip(held["ids"], held["metadatas"])
                     if set(meta or {}) - set(rows[doc_id][1])]
            other_text = [doc_id for doc_id, doc in zip(held["ids"], held["documents"])
                          if doc != rows[doc_id][0]]
            try:
                col.upsert(ids=sl, embeddings=vectors, documents=[rows[i][0] for i in sl],
                           metadatas=[rows[i][1] for i in sl])
            except Exception:
                # Read again first: an upsert that wrote and then raised
                # has already put the earlier text back, and the read made before
                # it would delete rows it restored. Only a row whose stored text is
                # not the text being put back is deleted; when this read fails too,
                # the read made before the write decides.
                try:
                    now = col.get(ids=sl, include=["documents"])
                    other_text = [i for i, doc in zip(now["ids"], now["documents"])
                                  if doc != rows[i][0]]
                except Exception:
                    pass
                if other_text:
                    col.delete(ids=other_text)
                raise
            if wider:
                at = {doc_id: n for n, doc_id in enumerate(sl)}
                col.delete(ids=wider)
                col.upsert(ids=wider, embeddings=[vectors[at[i]] for i in wider],
                           documents=[rows[i][0] for i in wider],
                           metadatas=[rows[i][1] for i in wider])
    _invalidate_lexical_index(col.name)
    return len(ids)


class RetrievalUnavailable(RuntimeError):
    """Retrieval is DOWN, not empty - an outage.

    Exists so callers can tell an infrastructure outage from "the corpus has
    nothing on this". Without it the two are the same value ([]), and the chat
    path speaks an outage to the user as a confident "I don't have that
    information". Raised on an outage - the query could not be embedded, or a collection
    failed and none that answered returned a candidate; a partial failure returns the
    surviving candidates, because those are real.
    """


def _fetch_k(n_results: int) -> int:
    """How many candidates query_similar asks each collection for: twice what
    its caller keeps, never fewer than ten. The lane probe asks each
    collection for what the chat lane asks (probe_retrieval_lane), through
    this same function, so the two cannot drift apart."""
    return max(n_results * 2, 10)


def _knn(col, embedding: list[float], k: int, include: list[str], caller: str) -> dict:
    """One collection's vector search at k - query_similar and the lane probe
    both search through here, so the probe proves the search a question runs.

    Exact (2026-12-01): the store compares every row of the collection and
    returns the k nearest, so a k up to the collection's size is always
    answered whole. Until that day this halved k and searched again whenever
    the embedded index refused a k near its own size (hnswlib's "contigious
    2D array" refusal), a workaround for an approximate graph that is gone.
    Any failure raises. `caller` named the search in that retry's log line;
    the two call sites still pass it, and nothing reads it now."""
    return col.query(query_embeddings=[embedding], n_results=k, include=include)


def query_similar(query: str, n_results: int = 5,
                  department: str | list[str] | None = None,
                  only_department: bool = False) -> list[dict]:
    """Hybrid vector + BM25 search. Merges the global KB with each department
    KB given. Accepts a single department or a list (e.g. the user's own
    department plus a query-routed one - see app/routing.py); the global
    collection is always queried.

    only_department=True reads the named department's collection ALONE, with
    no global merge - the help lane (2026-09-21): product help must never be
    answered from the operator's documents, and it is the one caller that
    wants exactly one collection.

    Raises RetrievalUnavailable on an outage - the query could not be
    embedded, or a collection failed and none that answered returned a
    candidate - which each caller must say as one, never as an empty result.
    A collection that failed beside one that returned candidates costs only
    its own candidates.

    The query is embedded in the prefix mode of each collection it searches
    (2026-12-01, _query_prefix_mode): EMBED_PREFIX_MODE first, and once more
    only for a collection whose stamp names the other mode, whose own
    failure then costs that collection alone."""
    try:
        query_vectors = {EMBED_PREFIX_MODE: _embed(
            embedder_stamp.prefixed(query, EMBED_PREFIX_MODE, "query"))}
    except Exception as e:
        # Nothing can be searched without the query's vector: a TOTAL outage,
        # said as one - not a bare error that hides the cause, and never an
        # empty result read as "nothing on this".
        raise RetrievalUnavailable(
            "retrieval unavailable: the query could not be embedded (%s)"
            % type(e).__name__) from e
    fetch_k = _fetch_k(n_results)

    all_docs: list[str] = []
    all_distances: list[float] = []
    all_metas: list[dict] = []
    # The collection each doc is read from, one name per entry of all_docs,
    # from BOTH legs below: the collection stamp (_hybrid_rank's docstring).
    all_cols: list = []
    failed_collections: list[str] = []

    departments = [department] if isinstance(department, str) else list(department or [])
    collections_to_query = [] if only_department else [_get_collection()]  # global unless scoped
    seen_names = {GLOBAL_COLLECTION}
    for dept in departments:
        if not dept or dept == "general":
            continue
        col = _existing_collection(dept)
        if col is None:
            continue  # nothing indexed there; asking must not create it
        if col.name not in seen_names:
            seen_names.add(col.name)
            collections_to_query.append(col)

    for col in collections_to_query:
        try:
            count = col.count()
            if count == 0:
                continue
            mode = _query_prefix_mode(col)
            if mode not in query_vectors:
                query_vectors[mode] = _embed(embedder_stamp.prefixed(query, mode, "query"))
            embedding = query_vectors[mode]
            # A failure of the search lands in the except below.
            results = _knn(col, embedding, min(fetch_k, count),
                           ["documents", "distances", "metadatas"], "query_similar")
            vector_ids = results["ids"][0] if results.get("ids") else []
            # Read whole before any of it is kept, so a malformed answer adds
            # no row and the stamps stay aligned with the texts they name.
            _docs = results["documents"][0] if results["documents"] else []
            _dists = results["distances"][0] if results["distances"] else []
            _metas = results["metadatas"][0] if results["metadatas"] else []
            all_docs.extend(_docs)
            all_distances.extend(_dists)
            all_metas.extend(_metas)
            all_cols.extend([getattr(col, "name", None)] * len(_docs))
        except Exception as e:
            # Don't hide infrastructure failures behind an empty result - a
            # down store otherwise reads as "no knowledge found" in
            # chat.
            #
            # Logging and continuing alone IS hiding it: the caller receives
            # [] and cannot tell "the corpus has nothing on this" from "the
            # index is down", and in RAG_ONLY_MODE the chat path turns [] into
            # its refusal - an OUTAGE spoken to the user as a confident claim
            # about the corpus. So each failure is counted here and a TOTAL
            # failure raises below. A PARTIAL failure still degrades quietly
            # on purpose: the surviving collections returned real candidates,
            # so the answer is narrower rather than wrong.
            failed_collections.append(getattr(col, "name", "?"))
            log.warning("query_similar: query failed on collection %s: %s", getattr(col, "name", "?"), f"{type(e).__name__}: {e}"[:300])
            continue

        # Full-corpus BM25 leg: union in the top lexical hits the embedding
        # never surfaced. Rescued chunks get their true cosine distance (from
        # the stored embedding) so fusion and the rag threshold treat them
        # exactly like vector-fetched candidates. The leg failing must never
        # break retrieval - the vector results above still stand.
        if BM25_FETCH <= 0:
            continue
        try:
            rescued = _lexical_top_ids(query, col, BM25_FETCH, exclude=set(vector_ids))
            if not rescued:
                continue
            got = col.get(ids=rescued, include=["documents", "metadatas", "embeddings"])
            for doc, meta, emb in zip(got.get("documents") or [],
                                      got.get("metadatas") or [],
                                      got.get("embeddings") if got.get("embeddings") is not None else []):
                # The distance first: a raise here keeps the whole row out,
                # never a text without its distance or its stamp.
                dist = _cosine_distance(embedding, emb)
                all_docs.append(doc)
                all_distances.append(dist)
                all_metas.append(meta)
                all_cols.append(getattr(col, "name", None))
        except Exception as e:
            log.warning("query_similar: BM25 leg failed on collection %s: %s",
                        getattr(col, "name", "?"), f"{type(e).__name__}: {e}"[:300])

    # An outage, not an empty corpus, whenever a collection failed and no
    # collection that answered returned a candidate: every one failed, or the
    # ones that did not are empty (an empty collection is skipped above, so a
    # failed department beside an empty global would otherwise come back as
    # [] and be narrated as missing knowledge). A failure beside a collection
    # that returned candidates stays partial: those candidates are real.
    if failed_collections and not all_docs:
        raise RetrievalUnavailable(
            "retrieval unavailable: %d of %d collection(s) failed (%s) and none "
            "that answered returned a candidate"
            % (len(failed_collections), len(collections_to_query),
               ", ".join(failed_collections)))

    return _hybrid_rank(all_docs, all_distances, all_metas, query, n_results,
                        collections=all_cols)


def list_sources(department: str | None = None) -> list[dict]:
    """List ingested sources. department=None returns all collections merged
    with a dept label."""
    if department is not None:
        # List only the specified department's collection
        col = _existing_collection(department)
        if col is None:
            return []
        results = col.get(include=["metadatas"])
        counts: dict[str, int] = {}
        for meta in results["metadatas"]:
            source = meta.get("source", "unknown")
            counts[source] = counts.get(source, 0) + 1
        dept_label = department if department else "general"
        return [{"source": s, "count": c, "department": dept_label} for s, c in sorted(counts.items())]

    # Aggregate across all collections
    all_collections = [GLOBAL_COLLECTION] + [
        c.name for c in client.list_collections() if _is_corpus_collection(c.name)
    ]
    merged: dict[tuple[str, str], int] = {}
    for col_name in all_collections:
        dept_label = "general" if col_name == GLOBAL_COLLECTION else col_name[3:]
        try:
            col = client.get_or_create_collection(name=col_name)
            results = col.get(include=["metadatas"])
            for meta in results["metadatas"]:
                source = meta.get("source", "unknown")
                merged[(source, dept_label)] = merged.get((source, dept_label), 0) + 1
        except Exception:
            pass

    return [
        {"source": s, "count": c, "department": d}
        for (s, d), c in sorted(merged.items())
    ]


def departments_unsearchable(departments: list[str]) -> list[str]:
    """The departments among `departments` whose collection holds chunks and
    still refuses a search (2026-12-12, for the peer door's source check).

    A get can answer while a search cannot (the vector extension gone, a
    vector of another width), so visibility is not retrievability: each
    non-empty collection is asked an actual search, with one of its own stored
    embeddings so the probe cannot fail on dimension - the eval script's knn
    probe, for the collections a peer key may read. A collection that does not
    exist yet, or holds nothing, has nothing to search and is not counted."""
    broken = []
    for d in departments:
        col = _existing_collection(d)
        if col is None:
            continue
        try:
            n = col.count()
            if not n:
                continue
            got = col.get(limit=1, include=["embeddings"])
            # Never `or` on this: embeddings may come back as an array, and
            # bool() of one raises (the script's probe's first live run).
            embs = got.get("embeddings")
            emb = list(embs[0]) if embs is not None and len(embs) else [0.0] * 768
            col.query(query_embeddings=[emb], n_results=min(5, n))
        except Exception as e:
            log.warning("collection for department %r refuses a search: %s", d,
                        f"{type(e).__name__}: {e}"[:300])
            broken.append(d)
    return broken


def list_file_sources() -> list[dict]:
    """Every indexed source with its chunk count AND how many of those chunks
    the file sync wrote (metadata from_file="true", stamped by
    ingest_sync._ingest_file_locked), per department. The knowledge orphan
    prune reads it, and must touch only sources the file sync wholly owns: an
    upload is named by its file name - the same shape as a knowledge file -
    and carries no from_file stamp, and neither do API ingests or generated
    records.

    Enumerated through _is_corpus_collection like every corpus-wide listing:
    the help pages carry the same from_file stamp and have no file under
    KNOWLEDGE_DIR, so a listing that reached kb_help would offer every help
    page to the prune. A collection that cannot be read is skipped (its
    sources are simply not candidates), never guessed at."""
    names = [GLOBAL_COLLECTION] + [
        c.name for c in client.list_collections() if _is_corpus_collection(c.name)
    ]
    merged: dict[tuple[str, str], list[int]] = {}
    for col_name in names:
        dept_label = "general" if col_name == GLOBAL_COLLECTION else col_name[3:]
        col = _existing_collection(None if col_name == GLOBAL_COLLECTION else dept_label)
        if col is None:
            continue
        try:
            metas = col.get(include=["metadatas"])["metadatas"]
        except Exception as e:
            log.warning("list_file_sources: collection %s unreadable, its sources "
                        "are not prune candidates: %s", col_name, f"{type(e).__name__}: {e}"[:300])
            continue
        for meta in metas:
            m = meta or {}
            row = merged.setdefault((m.get("source", "unknown"), dept_label), [0, 0])
            row[0] += 1
            if m.get("from_file") == "true":
                row[1] += 1
    return [{"source": s, "department": d, "count": c, "file_chunks": f}
            for (s, d), (c, f) in sorted(merged.items())]


def corpus_fingerprint() -> str:
    """A compact, deterministic identity for the corpus AS IT IS RIGHT NOW.

    Why this exists: an eval score is not a property of the system; it is a
    property of (system, corpus, question set). Pinning the writer model and
    the question set still leaves the corpus unrecorded - two runs can differ
    by points with no record that the thing being measured moved underneath
    them. The fingerprint does NOT make two such runs comparable - nothing
    can, after the fact. It makes their INCOMPARABILITY visible instead of
    silent, the same bargain the writer-model stamp strikes.

    Cheap by construction: derived from the already-materialised source/count
    listing, so it re-embeds nothing and re-reads no documents. Sorted before
    hashing so the value depends on corpus CONTENT SHAPE, not on dict or
    collection iteration order. Never raises - an unavailable fingerprint is
    recorded as such, because a run that cannot identify its corpus must not
    look like one that can.
    """
    try:
        sources = list_sources()
    except Exception as e:  # a stamp is diagnostic; it must never fail a run
        return f"unavailable:{type(e).__name__}"
    return fingerprint_of(sources)


# The composed shape of a corpus fingerprint, read back where one is combined
# with another (the eval's stamp across the peers a run asks). A value of any
# other shape is not a fingerprint, whatever it says.
FINGERPRINT_SHAPE = re.compile(r"^src=([0-9]{1,9});chunks=([0-9]{1,12});sha=([0-9a-f]{12})$")


def fingerprint_of(sources: list[dict]) -> str:
    """The fingerprint of one source listing ([{source, department, count}]):
    corpus_fingerprint() over this instance's whole store, and the peer
    door's source check over exactly what the asking key may read
    (2026-12-13). One function, so both sides hash the same way."""
    triples = sorted((s["source"], s["department"], s["count"]) for s in sources)
    chunks = sum(t[2] for t in triples)
    digest = hashlib.sha256(
        json.dumps(triples, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    return f"src={len(triples)};chunks={chunks};sha={digest}"


def delete_source(source: str, department: str | None = None):
    col = _existing_collection(department)
    if col is None:
        return  # nothing to delete from, and asking must not create one
    with _eval_hold.corpus_write():     # no lock: store_write_lock says why
        results = col.get(where={"source": source}, include=["metadatas"])
        if results["ids"]:
            col.delete(ids=results["ids"])
            _invalidate_lexical_index(col.name)


def delete_file_chunks(source: str, department: str | None = None) -> int:
    """Delete only the chunks of a source that a file sync wrote - the ones
    stamped from_file="true" - and leave any other chunk under that name.

    delete_source removes every chunk keyed by a name, which is right for
    removing a whole source and wrong for cleaning up one writer's leftovers:
    an upload is keyed by its file name too, so a purge of a stale file-sync
    key through delete_source also deleted any upload that shared the name.
    Returns the count deleted (2026-10-29: a file that now yields no text is
    removed through here, and logged only when something went)."""
    col = _existing_collection(department)
    if col is None:
        return 0  # nothing to delete from, and asking must not create one
    with _eval_hold.corpus_write():     # no lock: store_write_lock says why
        results = col.get(where={"$and": [{"source": source}, {"from_file": "true"}]},
                          include=["metadatas"])
        if results["ids"]:
            col.delete(ids=results["ids"])
            _invalidate_lexical_index(col.name)
    return len(results["ids"])


def get_source_ids(source: str, department: str | None = None) -> list[str]:
    """All chunk ids currently indexed for a source. The read half of delta
    ingestion: ids are content-addressed, so comparing this set against the
    desired set yields exactly what to embed and what to drop."""
    col = _existing_collection(department)
    if col is None:
        return []
    return list(col.get(where={"source": source}).get("ids") or [])


def get_source_rows(source: str, department: str | None = None) -> dict[str, tuple[str | None, dict, object]]:
    """get_source_ids with each id's stored text, metadata and vector, as
    id -> (text, metadata, vector): the system-records writer's read. It
    keeps an id only if the stored text is the record's own, and hands the
    kept rows to restamp_reused_chunks (stored_rows) so they end holding
    exactly the record's metadata, a row written whole reusing its vector
    (restamp_reused_chunks says why, 2026-10-29). The same one get by source;
    the metadata and the vectors are its added cost (2026-10-29 - it read
    the text alone, as get_source_documents)."""
    col = _existing_collection(department)
    if col is None:
        return {}
    return _rows_by_id(col.get(where={"source": source},
                               include=["documents", "metadatas", "embeddings"]))


def delete_documents(ids: list[str], department: str | None = None):
    """Delete specific chunks by id. The delete half of delta ingestion -
    delete_source stays for whole-source removal (the source-delete route,
    the orphan prunes, the ingest's general-residue purge); the watcher's
    delete of a removed file takes only the file sync's rows, through
    delete_file_chunks (2026-10-29)."""
    if not ids:
        return
    col = _existing_collection(department)
    if col is None:
        return  # nothing to delete from, and asking must not create one
    with _eval_hold.corpus_write():     # no lock: store_write_lock says why
        col.delete(ids=ids)
        _invalidate_lexical_index(col.name)


def _department_partition() -> tuple[list[str], list[str]]:
    """Split kb_* collections into (real, residue) by whether they hold documents.

    The residue class: delete_source removes DOCUMENTS while the collection
    object survives, so an empty leftover is invisible to an honest
    "residual entries = 0" AND to corpus_fingerprint() (which hashes
    (source, department, count) triples and sees nothing for an empty one) -
    yet it used to surface as an invented department on /api/ingest/departments.
    A collection whose count cannot be read is not provably real, so it goes to
    residue too (fail-closed) rather than riding a department list on faith.
    """
    real, residue = [], []
    for col in client.list_collections():
        if not _is_corpus_collection(col.name):
            continue
        try:
            n = col.count()
        except Exception:
            n = 0
        (real if n > 0 else residue).append(col.name[3:])
    return sorted(real), sorted(residue)


def department_residue() -> list[str]:
    """Department names whose collections exist but hold ZERO documents.

    The observable half of the department-list invariant: residue never
    appears in list_departments(), but it is never silently swallowed either -
    startup reports it, and this seam is what tests and operators check.
    Deleting it is NOT this function's job: a non-empty collection is evidence
    (something other than a clean run put content there), and even an empty one
    is a fact about which tool cleaned up imperfectly. Report, don't destroy.
    """
    return _department_partition()[1]


def legacy_general_count() -> int | None:
    """Records in a pre-2026-10-26 kb_general, or None when there is none.

    Startup names a non-None answer, because those records are unreachable by
    construction (every spelling of "general" resolves to the global
    collection now) and left out of every listing - silent, they would just
    be lost. Moving them is the operator's call: re-ingest under "general" if
    everyone may read them, or under a department that is not a spelling of
    "general" if not."""
    for col in client.list_collections():
        if col.name == LEGACY_GENERAL_COLLECTION:
            return col.count()
    return None


def list_departments() -> list[str]:
    """Return the REAL departments: "general" plus every kb_* collection that
    actually holds documents.

    THE DEPARTMENT-LIST INVARIANT: a department list holds only real
    departments. Enumerating COLLECTIONS while delete_source removes DOCUMENTS
    is how an internal probe's empty leftovers can end up advertised on an
    admin surface - and _get_collection's get_or_create means even a delete or
    query naming a novel department mints an empty collection as a side
    effect. Empty collections are excluded here BY CONSTRUCTION, so no surface
    derived from this list - the /api/ingest/departments endpoint included -
    can advertise one, and the exclusion is logged loudly rather than silently
    applied.
    """
    real, residue = _department_partition()
    if residue:
        log.warning(
            "department-list invariant: excluded %d empty kb_* collection(s) "
            "(residue, not real departments): %s",
            len(residue), ", ".join(residue))
    return sorted(["general"] + real)


def count_documents(department: str | None = None) -> int:
    """Count total documents, optionally scoped to a department."""
    if department is not None:
        col = _existing_collection(department)
        return col.count() if col is not None else 0
    total = 0
    for col in client.list_collections():
        if col.name in (HELP_COLLECTION, LEGACY_GENERAL_COLLECTION):
            continue   # product help pages are not the operator's documents;
                       # a legacy kb_general is unreachable (its constant)
        try:
            total += col.count()
        except Exception:
            pass
    return total


def list_injection_flagged_sources() -> list[dict]:
    """Unique sources carrying injection_flagged chunks, with their trust
    tier - the admin visibility surface for the injection gate
    (tagged-not-quarantined content; quarantined content never reaches the
    index and lives in the quarantined_docs table instead)."""
    all_collection_names = [GLOBAL_COLLECTION] + [
        c.name for c in client.list_collections() if _is_corpus_collection(c.name)
    ]
    flagged: dict[tuple, dict] = {}
    for col_name in all_collection_names:
        dept_label = "general" if col_name == GLOBAL_COLLECTION else col_name[3:]
        try:
            col = client.get_or_create_collection(name=col_name)
            results = col.get(include=["metadatas"])
            for meta in results["metadatas"]:
                if meta.get("injection_flagged") == "true":
                    source = meta.get("source", "unknown")
                    key = (source, dept_label)
                    if key not in flagged:
                        flagged[key] = {
                            "source": source,
                            "department": dept_label,
                            "trust": derive_trust(meta),
                            "injection_types": meta.get("injection_types", ""),
                        }
        except Exception:
            pass
    return list(flagged.values())


def list_pii_sources() -> list[dict]:
    """Return unique sources that were flagged during PII scanning."""
    all_collection_names = [GLOBAL_COLLECTION] + [
        c.name for c in client.list_collections() if _is_corpus_collection(c.name)
    ]
    flagged: dict[tuple, dict] = {}
    for col_name in all_collection_names:
        dept_label = "general" if col_name == GLOBAL_COLLECTION else col_name[3:]
        try:
            col = client.get_or_create_collection(name=col_name)
            results = col.get(include=["metadatas"])
            for meta in results["metadatas"]:
                if meta.get("pii_flagged") == "true":
                    source = meta.get("source", "unknown")
                    key = (source, dept_label)
                    if key not in flagged:
                        flagged[key] = {
                            "source": source,
                            "department": dept_label,
                            "pii_types": meta.get("pii_types", ""),
                        }
        except Exception:
            pass
    return list(flagged.values())
