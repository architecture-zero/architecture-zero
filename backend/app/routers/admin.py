"""Instance administration: config, the model matrix, context, audit, backup.

Seventh router out of main.py. Same rules: no prefix, full literal paths, guards
verbatim on the handlers, never `from app.main import ...`.

_model_config_dict arrives here from the settings commit, which deliberately
left it behind: its only two callers are the /api/admin/model-config pair, and
moving it with the settings routes would have left them raising NameError at
request time with nothing covering them.

Six imports stay FUNCTION-LOCAL inside their handlers and are NOT hoisted -
usage_metrics, list_sources, _provider_for_model, sqlite3, and the vector
store's client and tempfile (run_backup: this module imports no store). list_sources in
particular is module-level in app/routers/kb.py, so hoisting it here would add a
second module-level binding of a name only one handler in this file reads - and
that handler rebinds it locally anyway.
"""
import os
import json
import shutil
import datetime as _dt

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from az_core import model_catalog
from app.audit import get_audit_log, export_audit_csv
from app.config import get_config, set_config, get_all_config_masked
from app.jwt_auth import require_owner, require_permission
from app.permissions import is_owner
from app.security import validate_outbound_url
from app.logger import log, log_error
from app.trust_panel import TRUST_NOTE_KEY, TRUST_NOTE_MAX_CHARS, clear_trust_cache
from app.runtime_config import (_config_or_default, _ollama_get, DEFAULT_MODEL,
                                EVAL_JUDGE_MODEL_DEFAULT, MAX_CONTEXT_TOKENS,
                                ENCRYPTION_AT_REST_VERIFIED, _DATA_DIR)
from az_core.clock import utcnow
from az_core.env_num import env_int

router = APIRouter()


class ContextConfigRequest(BaseModel):
    strategy: str


@router.get("/api/admin/context")
def get_context_config(current_user: dict = Depends(require_permission("manage_system"))):
    return {
        "strategy": get_config("context_strategy", "warn"),
        "max_tokens": MAX_CONTEXT_TOKENS,
        "encryption_verified": ENCRYPTION_AT_REST_VERIFIED,
    }


@router.patch("/api/admin/context")
def update_context_config(body: ContextConfigRequest, current_user: dict = Depends(require_permission("manage_system"))):
    if body.strategy not in ("warn", "summarize"):
        raise HTTPException(status_code=400, detail="strategy must be 'warn' or 'summarize'")
    set_config("context_strategy", body.strategy)
    log("config_update", key="context_strategy", value=body.strategy, admin_id=current_user["id"])
    return {"strategy": body.strategy}


@router.get("/api/admin/audit")
def admin_audit_log(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    username: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    model: str | None = Query(None),
    current_user: dict = Depends(require_permission("view_audit_log")),
):
    return get_audit_log(
        page=page,
        page_size=page_size,
        username_filter=username,
        date_from=date_from,
        date_to=date_to,
        model_filter=model,
    )


@router.get("/api/admin/audit/export")
def admin_audit_export(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    username: str | None = Query(None),
    current_user: dict = Depends(require_permission("view_audit_log")),
):
    return StreamingResponse(
        export_audit_csv(date_from=date_from, date_to=date_to, username_filter=username),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=audit_log.csv"},
    )


@router.get("/api/overview/metrics")
def overview_metrics(current_user: dict = Depends(require_permission("manage_system"))):
    """Overview dashboard aggregates: the KB map and usage/latency numbers,
    derived live at request time - nothing hand-kept. Latency percentiles
    come from the per-answer duration_ms rows; a window with no timed answers
    reports None, never zero. Operator data -> manage_system (internal ops
    detail is never a lower tier's to read)."""
    from app.audit import usage_metrics
    from app.database import list_sources
    dept_map: dict[str, dict] = {}
    for row in list_sources(None):
        d = row.get("department") or "general"
        agg = dept_map.setdefault(d, {"department": d, "sources": 0, "chunks": 0})
        agg["sources"] += 1
        agg["chunks"] += int(row.get("count") or 0)
    departments = sorted(dept_map.values(), key=lambda a: -a["chunks"])
    return {
        "kb": {
            "departments": departments,
            "total_sources": sum(a["sources"] for a in departments),
            "total_chunks": sum(a["chunks"] for a in departments),
        },
        "usage": usage_metrics(days=7),
        "generated_at": utcnow().isoformat(),
    }


@router.get("/api/admin/config")
def admin_get_config(current_user: dict = Depends(require_permission("manage_system"))):
    # MASKED: this guard is manage_system, a permission an Owner can grant, and
    # provider credentials are not part of what it is for.
    return get_all_config_masked()


# The config keys that hold on/off: admin_set_config accepts exactly true/false
# or a string for them, and stores "true" or "false".
_BOOL_KEYS = ("allow_model_selection", "allow_rag_toggle", "default_rag_enabled",
              "guest_mode_enabled")


@router.patch("/api/admin/config")
def admin_set_config(body: dict, current_user: dict = Depends(require_permission("manage_system"))):
    allowed = {"system_prompt", "instance_name", "primary_color", "suggestions",
               "allow_model_selection", "allow_rag_toggle",
               "default_model", "chat_model",
               # Eval instrument pins: writer + judge for eval runs,
               # admin-settable but guarded - run_evals refuses a same-family
               # writer/judge pair regardless of what these are set to.
               "eval_answer_model", "eval_judge_model",
               # The rerank seam's per-call config keys - the whole point of
               # the seam is that an A/B or an operator flip is a config
               # change, not a restart. The hosted-VENDOR latch is deliberately
               # not here: RERANK_HOSTED_ALLOWED is host-env only, so no config
               # write can start vendor egress.
               #
               # That clause used to end "so no config write can start
               # third-party egress", full stop, three lines above
               # rerank_remote_url - which took an arbitrary URL with no scheme
               # check and no host allowlist and is POSTed candidate chunk text
               # by the rerank path. The latch is only consulted on the hosted
               # -vendor branch, so the remote-http leg had none. The claim is
               # now narrowed to what is true, and the key is owner-gated below
               # to match ollama_base_url, which is the identical
               # arbitrary-destination capability and already requires owner.
               "rerank_enabled", "rerank_model", "rerank_provider",
               "rerank_remote_url", "rerank_hosted_vendor", "rerank_hosted_model",
               "rag_similarity_threshold",
               "default_rag_enabled", "guest_mode_enabled",
               # The trust panel's note (2026-12-12): plain text the public
               # page shows, capped below; no answer path reads it. A literal,
               # as every key here (the 500-sweep test reads them as strings);
               # tests/test_trust_note.py pins it to TRUST_NOTE_KEY.
               "trust_panel_note"}
    # Refuse unknown keys BY NAME (2026-08-27). Both skips below used to be a
    # bare `continue`: a key outside the allowlist, and a non-list `suggestions`,
    # were dropped in silence and answered 200 - and the audit line logged the
    # keys SUBMITTED rather than the keys WRITTEN, so the record agreed with the
    # caller that a discarded write had happened. A well-behaved client only
    # sends allowlisted keys, so the drop was invisible in normal use; the first
    # caller to send a new key would have gotten a silent no-op with no way to
    # find out.
    unknown = sorted(k for k in body if k not in allowed)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown config key(s): {', '.join(unknown)}")
    # Every key is stored as text. A key with a shape of its own is checked
    # by name below (suggestions is a list, the on/off keys take true/false,
    # the threshold a number); for every other key a list, an object or null
    # is refused here, by name, before anything is written: the write loop
    # stores str(value), so those were saved as their printed form - a null
    # model name as the word "None". A number or true/false is still stored
    # as its text, as it always was.
    _shaped = {"suggestions", "rag_similarity_threshold"} | set(_BOOL_KEYS)
    _not_text = sorted(k for k, v in body.items()
                       if k not in _shaped and (v is None or isinstance(v, (list, dict))))
    if _not_text:
        raise HTTPException(
            status_code=400,
            detail=f"{', '.join(_not_text)} must be text, not a list, an object or null")
    # Validated BEFORE the write loop (moved 2026-08-27): a mid-loop 400 left
    # every earlier key in the body already written and the audit line skipped -
    # a partial write reported as refused, the same lying-response class as the
    # bare `continue` this endpoint was cured of the same day.
    # The error string says "a list of strings" and the check only tested LIST,
    # so a list CONTAINING a non-string passed here and was then silently
    # dropped element-by-element in the write loop below - the element-level
    # survivor of the very silent-drop class this endpoint was cured of. An
    # operator posting ["a", 42, "b"] got 200 and two suggestions. Refuse what
    # the message already claims to refuse.
    if "suggestions" in body:
        _sugg = body["suggestions"]
        if not isinstance(_sugg, list) or any(not isinstance(s, str) for s in _sugg):
            raise HTTPException(
                status_code=400,
                detail="suggestions must be a list of strings")
    # rag_similarity_threshold is read back with float() on the chat path, so a
    # value that will not parse is not a bad setting - it is an outage. One
    # typo in the admin field wrote "0.4 " or "high" and every subsequent chat
    # request 500'd until someone edited the row back, with nothing in the UI
    # to say why. Validated HERE, in the same pre-write block as suggestions,
    # so the refusal happens before anything is stored.
    if "rag_similarity_threshold" in body:
        _raw = body["rag_similarity_threshold"]
        # REJECT BOOLEANS EXPLICITLY. bool is a subclass of int, so float(True)
        # is 1.0 and sails through the range check - then str(True) stores the
        # string "True", which float() cannot parse on the chat path. That is
        # the exact outage this validator was added to prevent, arriving through
        # the validator itself. OverflowError is caught too: a JSON integer too
        # large for a float raises it, not ValueError, and an unhandled one is a
        # 500 where the caller deserves a 400.
        if isinstance(_raw, bool):
            raise HTTPException(
                status_code=400,
                detail="rag_similarity_threshold must be a number between 0 and 1")
        try:
            _thr = float(_raw)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(
                status_code=400,
                detail="rag_similarity_threshold must be a number between 0 and 1")
        if _thr != _thr:   # NaN survives float() and every comparison below
            raise HTTPException(
                status_code=400,
                detail="rag_similarity_threshold must be a number between 0 and 1")
        if not 0.0 <= _thr <= 1.0:
            raise HTTPException(
                status_code=400,
                detail="rag_similarity_threshold must be between 0 and 1")
    # The trust panel's note goes on the PUBLIC page, so it is held to one
    # short line here, before the first write (the panel caps it again on
    # read). Text only, as the pass above already requires.
    if isinstance(body.get(TRUST_NOTE_KEY), str) and len(body[TRUST_NOTE_KEY].strip()) > TRUST_NOTE_MAX_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"{TRUST_NOTE_KEY} must be at most {TRUST_NOTE_MAX_CHARS} characters")
    # OWNER-ONLY KEYS, checked before anything is written so a mixed body is
    # refused whole rather than half-applied. rerank_remote_url is an arbitrary
    # destination for candidate chunk text - the same capability as
    # ollama_base_url, which PUT /api/settings already gates behind
    # require_owner. Sitting at the strictly lower manage_system with no scheme
    # check and no host allowlist was an inconsistency with no stated reason,
    # and the allowlist comment three lines up asserted it could not happen.
    _owner_only = {"rerank_remote_url"} & set(body.keys())
    if _owner_only and not is_owner(current_user):
        raise HTTPException(
            status_code=403,
            detail=f"Owner access required to set: {', '.join(sorted(_owner_only))}")
    # Owner-gated is not the same as checked: the rerank path POSTs candidate
    # chunk text to this address, and until 2026-10-02 it took any string - the
    # cloud metadata address included. Same pre-write block, same reason.
    if "rerank_remote_url" in body:
        if not isinstance(body["rerank_remote_url"], str):
            raise HTTPException(status_code=400, detail="rerank_remote_url must be a string")
        body["rerank_remote_url"] = validate_outbound_url(body["rerank_remote_url"])

    # Boolean keys accept exactly bool and str, refused HERE in the same
    # pre-write pass as suggestions (hardening cleanup item 6, rider A3-1,
    # 2026-09-13). The loop's fallback below is Python truthiness, and the
    # string parse only ever saw strings, so a truthy NON-string - ["false"],
    # {"x": 0}, 2, 0.5 - stored "true" and OPENED the toggle: the one shape
    # that still mis-parsed toward the permissive side. A mid-loop 400 would
    # re-open the partial-write class this endpoint was cured of on
    # 2026-08-27, which is why the refusal sits before the first write.
    _bool_keys = _BOOL_KEYS
    _not_bool = sorted(k for k in _bool_keys
                       if k in body and not isinstance(body[k], (bool, str)))
    if _not_bool:
        raise HTTPException(
            status_code=400,
            detail=f"{', '.join(_not_bool)} must be a boolean")
    # The judge is the ruler, a pin: a family alias written for it is stored
    # as the version it resolves to now (model_catalog), so a new model
    # shipping never moves what a score means - and one that resolves to no
    # version is refused here, before the first write, so the body is refused
    # whole rather than half-applied.
    for _k in _PINNED_ON_SAVE:
        if isinstance(body.get(_k), str):
            body[_k] = _pinned_judge(body[_k])
    written = []
    for key, value in body.items():
        if key == "suggestions":
            # Type is guaranteed by the pre-write validator, so this only drops
            # blank entries. Content is stored VERBATIM - no .strip() - because
            # silently rewriting what an operator typed is the smaller cousin of
            # silently discarding it.
            value = json.dumps([s for s in value if s.strip()])
        elif key in _bool_keys:
            # NOT `"true" if value else "false"`. That is Python truthiness on
            # the raw JSON value, so the STRING "false" - and "no", and "0" -
            # are all truthy and were written as "true", inverting exactly the
            # intent an operator expressed. Harmless while these keys only drove
            # checkboxes; default_rag_enabled now decides whether retrieval runs
            # for every caller that omits use_rag, so a writer that flips an
            # operator's "off" into "on" changes what the instance serves.
            #
            # An ALLOW-list of true-words, not a deny-list of false-words
            # (2026-09-10): under the deny-list an unrecognized string such as
            # "yes please" or a typo opened the toggle; a gate that mis-parses
            # must close, so anything not recognizably true stores "false".
            if isinstance(value, str):
                value = "true" if value.strip().lower() in (
                    "true", "1", "yes", "on") else "false"
            else:
                # Only a real bool reaches here: the pre-write pass above
                # refused every other type (2026-09-13).
                value = "true" if value else "false"
        set_config(key, str(value))
        written.append(key)
    # Accumulated in the loop rather than taken from body.keys(), so it stays
    # honest if a skip is ever reintroduced. Be clear about what it does and
    # does not prove TODAY: nothing in the loop skips - every unwritable key is
    # refused with 400 or 403 before it - so this list currently equals the
    # submitted keys, and the earlier "record of what CHANGED" wording claimed
    # more than that. It is also not a transaction receipt: set_config opens and
    # commits its own session per key, so an exception partway through leaves
    # the earlier keys committed and no line here at all.
    log("admin_config_update", admin_id=current_user["id"], keys=sorted(written))
    if TRUST_NOTE_KEY in written:
        # The panel is cached a minute; a saved note shows on the next load.
        clear_trust_cache()
    return get_all_config_masked()


# -- Model pinning matrix -----------------------------------------------------
# Each slot reports value/default/overridden (+ effective where blank follows
# a chain) so a drifted dial is visible at a glance, and same_family_warning
# is computed at read time - the admin sees the writer/judge collision when
# DIALING it, not on the next refused eval run. Effective values mirror the
# REAL resolution chains verbatim: chat (chat route) falls to default_model;
# eval_writer falls to default_model (run_evals' own chain, NOT via
# chat_model); judge falls to EVAL_JUDGE_MODEL_DEFAULT.

# The eval JUDGE is the ruler: a PIN. A family alias ("claude-sonnet-latest")
# written for it - here or through the config route above - is stored as the
# version it resolves to at that moment, so a new release never changes what a
# score means; moving the judge is a deliberate, once-only act (a new era).
# The eval WRITER may follow a family like any other slot: it rolls with new
# releases, so the next run shows what a new model brings, and every run
# records the exact version it used (a run resolves its writer once).
_PINNED_ON_SAVE = ("eval_judge_model",)


def _pinned_judge(value: str) -> str:
    """The judge's stored value: the version a family alias resolves to now,
    or a 400 with nothing saved. resolve() hands an alias back as written for
    a family the live list, the last answer and FAMILY_FALLBACK all miss (a
    cold catalog, a family newer than the map); storing that would let a
    later release move what a score means."""
    pinned = model_catalog.resolve(value.strip())
    if model_catalog.is_alias(pinned):
        raise HTTPException(
            status_code=400,
            detail=(f"eval_judge '{value.strip()}' names a model family with no "
                    "version known right now - pick a version, or retry once "
                    "the model list is reachable"))
    return pinned


class ModelConfigUpdate(BaseModel):
    default: str | None = None       # "" = reset to DEFAULT_MODEL
    chat: str | None = None          # "" = follow default
    eval_writer: str | None = None   # "" = follow default
    eval_judge: str | None = None    # "" = reset to EVAL_JUDGE_MODEL_DEFAULT


def _model_config_dict() -> dict:
    from app.providers import _provider_for_model
    default = _config_or_default("default_model", DEFAULT_MODEL)
    chat_raw = get_config("chat_model", "").strip()
    writer_raw = get_config("eval_answer_model", "").strip()
    judge = _config_or_default("eval_judge_model", EVAL_JUDGE_MODEL_DEFAULT)
    writer_effective = writer_raw or default
    try:
        same_family = _provider_for_model(writer_effective) == _provider_for_model(judge)
    except Exception:
        same_family = False
    # `resolved` is the version a slot sends right now - a family alias's
    # newest model, any other value as it is - so the panel can say what
    # "newest Opus" means today.
    resolve = model_catalog.resolve
    return {
        "default": {"value": default, "resolved": resolve(default), "default": DEFAULT_MODEL,
                    "overridden": default != DEFAULT_MODEL},
        "chat": {"value": chat_raw, "effective": chat_raw or default,
                 "resolved": resolve(chat_raw or default),
                 "default": "", "overridden": chat_raw != ""},
        "eval_writer": {"value": writer_raw, "effective": writer_effective,
                        "resolved": resolve(writer_effective),
                        "default": "", "overridden": writer_raw != ""},
        "eval_judge": {"value": judge, "resolved": resolve(judge),
                       "default": EVAL_JUDGE_MODEL_DEFAULT,
                       "overridden": judge != EVAL_JUDGE_MODEL_DEFAULT},
        "same_family_warning": same_family,
    }


@router.get("/api/admin/model-config")
def admin_get_model_config(current_user: dict = Depends(require_permission("manage_system"))):
    return _model_config_dict()


@router.patch("/api/admin/model-config")
def admin_set_model_config(body: ModelConfigUpdate,
                           current_user: dict = Depends(require_permission("manage_system"))):
    # The judge is the one slot that can refuse, so it resolves before the
    # first write and a refused save changes nothing (the 2026-10-15 check-up
    # review: the slots above it were written, then the 400).
    judge = None
    if body.eval_judge is not None:
        judge = _pinned_judge(body.eval_judge) or EVAL_JUDGE_MODEL_DEFAULT
    if body.default is not None:
        set_config("default_model", body.default.strip() or DEFAULT_MODEL)
    if body.chat is not None:
        set_config("chat_model", body.chat.strip())
    if body.eval_writer is not None:
        set_config("eval_answer_model", body.eval_writer.strip())
    if judge is not None:
        set_config("eval_judge_model", judge)
    log("model_config_update", admin_id=current_user["id"],
        keys=[k for k, v in (("default", body.default), ("chat", body.chat),
                             ("eval_writer", body.eval_writer),
                             ("eval_judge", body.eval_judge)) if v is not None])
    return _model_config_dict()


@router.get("/api/admin/models")
def admin_get_models(current_user: dict = Depends(require_permission("manage_system"))):
    try:
        data = _ollama_get("/api/tags", timeout=5).json()
        models = [m["name"] for m in data.get("models", [])]
    except Exception:
        models = []
    return {"models": models}


# -- Admin backup -------------------------------------------------------------

_BACKUP_DIR           = os.path.join(_DATA_DIR, "backups")
_BACKUP_RETENTION_DAYS = env_int("BACKUP_RETENTION_DAYS", "30")
# The vector store's dump, at the top of each archive (run_backup says why).
VECTOR_DUMP_FILE      = "vector-store.sql"


@router.get("/api/admin/backup/status")
def admin_backup_status(current_user: dict = Depends(require_owner)):
    return {
        "last_backup": get_config("last_backup_timestamp", None),
        "last_backup_file": get_config("last_backup_file", None),
    }


@router.post("/api/admin/backup")
def run_backup(current_user: dict = Depends(require_owner)):
    from app.db import is_pre_update_dir
    timestamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_name = f"az_backup_{timestamp}"
    os.makedirs(_BACKUP_DIR, exist_ok=True)

    # A folder of this run's own (2026-12-01): two runs in the same second
    # (the scheduled job and the button) shared `_stage_<timestamp>` and, with
    # the vector store's dump written into it, could each truncate the
    # other's dump into one garbled file.
    import tempfile
    stage_dir = tempfile.mkdtemp(prefix=f"_stage_{timestamp}_", dir=_BACKUP_DIR)

    # THE VECTOR STORE, AS ONE DUMP (2026-12-01). The store is Postgres, in a
    # database of its own, so nothing of it is in the data directory the loop
    # below copies: the archive carries it as VECTOR_DUMP_FILE, a psql script
    # that recreates and refills the store (docs/runbook.md, "Restoring a
    # backup"), read in one REPEATABLE READ snapshot, so a write landing while
    # it runs is wholly in it or wholly out. That closes the window the
    # embedded store's backup only narrowed: its vector files were plain
    # copies a writer could advance past, after a flush of their unwritten
    # tail that a process of its own (scripts/backup_cron.py) could not reach.
    # Any process can read a database, so the scheduled run dumps the same
    # store the serving process writes.
    #
    # An archive WITHOUT the store is not a backup of this instance: the
    # documents that came from no file (uploads, API ingests) have no other
    # copy. So a dump that fails still leaves the archive - every SQLite file
    # in it is worth keeping - but the backup is not recorded as the last
    # backup, the failure is logged, and the caller gets a 503 naming the
    # archive; the scheduled job sees the error and records a failed run, so
    # /api/backup-status alarms.
    vector_dump_error = None

    try:
        try:
            from app.database import client as vector_store
            with open(os.path.join(stage_dir, VECTOR_DUMP_FILE), "wb") as out:
                counts = vector_store.dump(out)
            log("backup_vector_dump", **counts)
        except Exception as e:
            vector_dump_error = f"{type(e).__name__}: {e}"[:300]
            log_error("backup_vector_dump_failed", error=vector_dump_error)
            try:
                os.remove(os.path.join(stage_dir, VECTOR_DUMP_FILE))
            except OSError:
                pass
        for item in os.listdir(_DATA_DIR):
            if item == "backups":
                continue
            # A dump left in the data directory by a restore is not this
            # instance's store now; the one written above is.
            if item == VECTOR_DUMP_FILE:
                continue
            # The pre-update copy (app.db, 2026-10-02) holds the old plaintext
            # secrets for its keep window; an archive must not carry them on.
            if is_pre_update_dir(os.path.join(_DATA_DIR, item)):
                continue
            src = os.path.join(_DATA_DIR, item)
            dst = os.path.join(stage_dir, item)
            # WAL databases must NOT be copied as loose files while writers
            # are live: db + -wal + -shm are three copy2 calls at three
            # instants, and the restored trio can be inconsistent or drop
            # the WAL tail (SQLite documents this). The sqlite backup API
            # takes a consistent snapshot of a live database instead; the
            # sidecars are then redundant and deliberately skipped.
            if item.endswith(("-wal", "-shm")):
                continue
            # `.sqlite3` is here because the embedded vector store of the
            # releases before 2026-12-01 kept chroma.sqlite3 in this directory,
            # and a data directory from one of them still holds it: until its
            # content is moved into the Postgres store it is the only copy of
            # what that store held, so it is still archived, and archived
            # consistently. Matching only `.db` once sent it down the copy2
            # branch below - copied live and mid-write, while the skip above
            # dropped the -wal holding its most recent commits.
            if item.endswith((".db", ".sqlite3")):
                import sqlite3
                src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
                dst_conn = sqlite3.connect(dst)
                try:
                    with dst_conn:
                        src_conn.backup(dst_conn)
                finally:
                    src_conn.close()
                    dst_conn.close()
                continue
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        archive_path = shutil.make_archive(
            os.path.join(_BACKUP_DIR, archive_name), "gztar", stage_dir
        )
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    if vector_dump_error is not None:
        # Recorded as nothing, and no older archive is pruned for it: a store
        # that stays down for longer than the retention window must not age
        # the last whole archives out behind a row of partial ones.
        log_error("backup_incomplete", admin=current_user["username"],
                  file=os.path.basename(archive_path), missing="vector store")
        raise HTTPException(status_code=503, detail=(
            f"The archive {os.path.basename(archive_path)} was written without the "
            "vector store, which could not be read; it is not a whole backup. "
            "The details are in the server's log."))

    cutoff = _dt.datetime.now() - _dt.timedelta(days=_BACKUP_RETENTION_DAYS)
    for fname in os.listdir(_BACKUP_DIR):
        if not (fname.startswith("az_backup_") and fname.endswith(".tar.gz")):
            continue
        fpath = os.path.join(_BACKUP_DIR, fname)
        if os.path.getmtime(fpath) < cutoff.timestamp() and fpath != archive_path:
            os.remove(fpath)

    now_iso = _dt.datetime.now().isoformat()
    set_config("last_backup_timestamp", now_iso)
    set_config("last_backup_file", os.path.basename(archive_path))
    log("backup_created", admin=current_user["username"], file=os.path.basename(archive_path))
    return {
        "status": "completed",
        "file": os.path.basename(archive_path),
        "timestamp": now_iso,
        "size_bytes": os.path.getsize(archive_path),
    }
