"""Application assembly.

After the router split this file builds the app and nothing else: middleware,
the ten include_router calls, the boot-time side effects, and the lifecycle
hooks with the one lifespan handler that runs them. No routes, no models, no
handlers, no business logic.

Direction is one-way and enforced by tests/test_module_hygiene.py: main imports
routers and the shared modules; nothing under app/ imports main.
"""
# FIRST, before any import below runs: every on/off
# setting of the host's environment is read (app/env_flags.py, one rule for
# all of them), and a value that is neither of a setting's two words stops
# the start HERE - before the database module, the vector store's client,
# the logger's file or the app object exist. A start that is going to be
# refused has then imported nothing and written nothing but the interpreter's
# own bytecode cache (the .pyc of this file and of app/env_flags.py, compiled
# before this line runs). Each module below
# still reads its own setting through the same table; this is what makes
# the refusal come first, and what reaches a setting that is only read when
# it is used. tests/test_env_flags_before_any_write.py pins the order and
# what a refused start left behind.
from app.env_flags import check_all as _check_on_off_settings
_check_on_off_settings()

import logging
import asyncio
import inspect
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from az_core import access_log
from az_core import eval_hold as _eval_hold
from app.auth import AuthMiddleware
from az_core.body_limit import BodySizeLimit
from app.jwt_auth import door_guard, permission_guard
from app.audit import purge_old_entries
from app.config import init_config_db
from app.db import init_db as _create_schema
from app.logger import log, log_error
from app.security import setup_claim_code, claim_code_source
from app.users import owner_exists, list_users   # the boot banner's occupancy check; the reserved-department sweep
# The startup hooks drive these; the kb router imports its own from the same
# module. One-way: main -> ingest_sync.
from app.ingest_sync import _sync_knowledge_dir, _sync_docs, _watch_knowledge_dir
# The seed loader runs at startup; the rest of the eval engine is the evals
# router's.
from app.eval_runner import sync_eval_questions_from_seed
# Imported as a MODULE so _startup_ingest_active is written THROUGH it and the
# evals router sees the rebind. A from-import would snapshot False forever.
from app import runtime_config
from app.runtime_config import _all_origins, _allow_all, ENABLE_AUDIT_LOG, MAX_JSON_BODY_BYTES
from app.env_flags import flag, states as on_off_states
from az_core.env_num import env_int

logger = logging.getLogger(__name__)

AUDIT_RETENTION_DAYS         = env_int("AUDIT_RETENTION_DAYS", "365")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)

# uvicorn's access log keeps each request's path and drops its query string
# (2026-11-16): a URL can carry what no log should keep. Installed here, at
# import, because uvicorn has configured its loggers before it imports the
# app - az_core/access_log.py says where that was read.
access_log.install()

# -- Startup and shutdown (2026-11-22) -----------------------------------------
# One lifespan handler runs the boot's hooks, in the order STARTUP_HOOKS names
# them at the bottom of this file, and SHUTDOWN_HOOKS when the app stops.
# FastAPI 0.162 keeps @app.on_event but marks it deprecated (starlette 1.0
# removed its own), and an app given a lifespan never runs a hook registered
# that way, so a new hook goes in one of the two tuples or it does not run;
# tests/test_lifespan.py holds that and the order. The rest is FastAPI's own
# default for those hooks, kept: a startup hook that raises stops the boot
# and runs no shutdown hook, the shutdown hooks run on any exit after a
# completed startup (an error included), and a plain function hook runs as
# well as a coroutine.
@asynccontextmanager
async def _lifespan(_app):
    for hook in STARTUP_HOOKS:
        await _run_hook(hook)
    try:
        yield
    finally:
        for hook in SHUTDOWN_HOOKS:
            await _run_hook(hook)


async def _run_hook(hook):
    result = hook()
    if inspect.isawaitable(result):
        await result


# API docs UI (/docs, /redoc, /openapi.json) is OFF by default - it publishes
# the full API surface. Enable only in local dev with ENABLE_API_DOCS=true.
_API_DOCS = flag("ENABLE_API_DOCS")
app = FastAPI(
    title="Architecture Zero API",
    version="1.0",
    docs_url="/docs" if _API_DOCS else None,
    redoc_url="/redoc" if _API_DOCS else None,
    openapi_url="/openapi.json" if _API_DOCS else None,
    lifespan=_lifespan,
)


# -- A number the database cannot hold ----------------------------------------
# Every route refuses, in its own words, the whole numbers it reads that a
# column cannot hold (jwt_auth.row_id, stored_number_refusal,
# within_stored_range). This is the backstop for a field a route does not
# ask about yet: the database driver raises OverflowError on a number past
# 64 bits, and that is a 400 in words here, never a server error. The answer
# and the log line carry neither the number nor the message - only the
# route's path as declared, so an id in the path is not logged either.
#
# ONLY an overflow raised binding a value into a database statement. Any
# other OverflowError is the server's own (a date computed out of range, an
# integer too large for a float, from a setting or a stored value), and
# answering it as the caller's number would hide a fault behind a 400 at
# info level: it is raised again, so it stays a 500 and is logged as one.
NUMBER_OUT_OF_RANGE = "A number in the request is out of range."
_DATABASE_PACKAGES = ("sqlalchemy", "sqlite3", "psycopg2", "psycopg")


def _raised_binding_a_value(exc: BaseException) -> bool:
    """True when the innermost frame of the traceback is the database
    driver's or SQLAlchemy's own code - where a value is bound into a
    statement. The driver's own bind is C, so its caller (SQLAlchemy) is the
    innermost Python frame."""
    tb, frame = exc.__traceback__, None
    while tb is not None:
        frame, tb = tb.tb_frame, tb.tb_next
    module = frame.f_globals.get("__name__", "") if frame is not None else ""
    return module.split(".")[0] in _DATABASE_PACKAGES


@app.exception_handler(OverflowError)
async def _number_out_of_range(request: Request, exc: OverflowError):
    if not _raised_binding_a_value(exc):
        raise exc
    route = request.scope.get("route")
    log("request_number_out_of_range", method=request.method,
        route=getattr(route, "path", "(no route)"))
    return JSONResponse(status_code=400, content={"detail": NUMBER_OUT_OF_RANGE})


# The eval hold (2026-12-19, az_core.eval_hold): a corpus write on a request
# thread while an eval pass holds the corpus is refused, not kept waiting for
# the length of the pass. The routes that write ask before any work
# (refuse_writes); this answers the same 409 for a write any other route
# reaches, so none can hang or end in a 500.
@app.exception_handler(_eval_hold.EvalHoldActive)
async def _eval_hold_active(request: Request, exc: _eval_hold.EvalHoldActive):
    route = request.scope.get("route")
    log("corpus_write_refused_eval_hold", method=request.method,
        route=getattr(route, "path", "(no route)"))
    return JSONResponse(status_code=409, content={"detail": str(exc)})
# The peer door's request ceiling (2026-11-16, the security read of the POST
# door): a peer's question rides a POST body, held to PEER_QUERY_MAX_BYTES by
# the asker and clipped to it at the door, so a body past 64 KiB - what
# uvicorn's h11 bound held the GET's whole request head to - is no question.
# Without it the door parsed up to the default JSON ceiling from a keyed peer
# before the clip. NARROWER than the default, so it is not a door in
# body_limit's sense (is_door asks only of a wider figure) and asks no
# credential there - the X-Peer-Key gate is AuthMiddleware's; never wider
# than the default, which would make it one.
PEER_DOOR_BODY_BYTES = (min(64 * 1024, MAX_JSON_BODY_BYTES) if MAX_JSON_BODY_BYTES > 0
                        else 64 * 1024)
# INNERMOST (added first): the request-body ceiling, so the JSON parser is
# never handed more than MAX_JSON_BODY_BYTES on any route a caller can reach
# before authentication. The two ingest doors carry their own figure - see
# az_core/body_limit.py, and its note on why the upload door is no longer exempt.
# AuthMiddleware sits outside it and already answers 401 to a bearer-less
# request on a non-excluded route before any body is read.
app.add_middleware(
    BodySizeLimit,
    default_limit=MAX_JSON_BODY_BYTES,
    per_path={
        # the file plus its multipart envelope; the handler bounds the FILE
        "/api/ingest/upload": (env_int("MAX_UPLOAD_MB", "50") + 1) * 1024 * 1024,
        "/api/ingest": env_int("MAX_UPLOAD_MB", "50") * 1024 * 1024,   # the JSON text-ingest door
        # the peer door: a narrower figure (PEER_DOOR_BODY_BYTES above)
        "/api/query-kb": PEER_DOOR_BODY_BYTES,
        "/api/query-kb/sources": PEER_DOOR_BODY_BYTES,   # the pre-flight's source check
    },
    # A path with a wider figure is a door, and a door asks its route's own
    # question on the headers, with nothing read - whatever ENABLE_AUTH says,
    # because with auth off the middleware outside admits everyone and the
    # routes answer only after their body has been read and parsed. Each door
    # names its route's guard (routers/kb.py: require_permission("manage_kb"));
    # no credential is 401 here, an account without the permission the
    # route's 403.
    wider_for=door_guard({
        "/api/ingest/upload": permission_guard("manage_kb"),
        "/api/ingest": permission_guard("manage_kb"),
    }),
)
app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _allow_all else _all_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers. Registered at IMPORT time, not in a startup hook: conftest does
# `from app.main import app` and expects a populated route table the moment that
# import returns. An include_router inside a startup hook leaves the TestClient
# short a router with no error message to say so.
#
# And AHEAD of the schema step below. The auth router refuses at import on a
# value of its two-factor switch that is neither of the switch's two words
# (routers/auth.py, _require_mfa_from_env), and a boot that is going to refuse
# must refuse before the schema step has created or seeded anything. (The
# vector store's client is opened by an import above this one, and on a
# path that holds no store yet that open makes the store's directory and
# its database file. The two-factor switch is one of the on/off settings,
# and the check at the top of this file reads every one of them before
# that import, so a refused value never reaches it.)
# tests/test_require_mfa_flag.py pins that the refusal finds no table made.
from app.routers import (  # noqa: E402  (app must exist first)
    system as system_router,
    settings as settings_router,
    peers as peers_router,
    auth as auth_router,          # NOT app.auth - that is the middleware module
    sessions as sessions_router,
    users as users_router,
    admin as admin_router,
    kb as kb_router,
    evals as evals_router,
    chat as chat_router,
)

app.include_router(system_router.router)
app.include_router(settings_router.router)
app.include_router(peers_router.router)
app.include_router(auth_router.router)
app.include_router(sessions_router.router)
app.include_router(users_router.router)
app.include_router(admin_router.router)
app.include_router(kb_router.router)
app.include_router(evals_router.router)
app.include_router(chat_router.router)

_create_schema()   # create all tables via SQLAlchemy (idempotent)
# az_core's host contract (2026-11-29): the shared modules come from the
# az_core package (requirements-core.txt) and use some of this backend's own
# modules by name. check() raises naming any it does not offer, here, before
# anything is served, instead of in the code path that needs it later.
from az_core import host_contract as _az_core_host
_az_core_host.check()
# A database a restore put back keeps no session (2026-11-17): the restore
# writes restored.json into the data directory, and this reads it once - on
# the schema just settled, before anything is served - revoking every
# session the archive carried. az_core/restore_flag.py says why and how it fails.
from az_core.restore_flag import consume_restore_flag as _consume_restore_flag
_consume_restore_flag()
init_config_db()   # seed config defaults
from app.config import encrypt_plaintext_secrets as _sweep_secrets
from app.db import one_way_changes_allowed as _one_way_ok
# Held, like the seed sweep in init_db, when the boot could not copy the
# database first (app/db.py, "A copy before the first one-way change").
_moved = _sweep_secrets() if _one_way_ok() else 0
if _moved:
    print(f"provider-key sweep: encrypted {_moved} plaintext secret(s) at rest", flush=True)
if ENABLE_AUDIT_LOG:
    purge_old_entries(AUDIT_RETENTION_DAYS)



async def _record_boot_on_startup():
    """Stamp this boot BEFORE anything that can hang or die.

    Registered FIRST deliberately - ahead of startup_tasks, whose background
    task runs the vector store's boot read and the ingest syncs: the steps a
    sick vector index died in (upstream lost 10.5 hours to that on 2026-08-20,
    on the embedded store of the time), and a crash
    loop is only visible if the boot that is about to fail still got counted.
    Feeds the crash_loop check in /api/health/ready (az_core/boot_history.py).
    """
    try:
        from az_core.boot_history import log_boot, record_boot
        record_boot()
        # One line per boot saying whether the crash-loop check watches this
        # process - "unwatched" (built without GIT_SHA) or "unrecorded" (the
        # stamp could not be written) otherwise show only as a word in an
        # anonymous readiness body (the 2026-10-08 read).
        log_boot()
    except Exception as e:
        # Never stops startup, but said: a module that cannot run leaves the
        # crash-loop check off (the 2026-10-08 read's L1).
        log_error("boot_history_unavailable", error=type(e).__name__)


async def _claim_code_on_startup():
    """Print the first-Owner claim code while this deployment is UNCLAIMED.

    This is the line that makes the claim gate usable. Without it the operator
    has a required secret and no way to learn it, so the banner is part of the
    control rather than a convenience.

    Printed with print(), not log(). The logger fans out to stdout AND to a file
    under LOG_DIR, and a bootstrap secret does not belong in a file that
    outlives the ten minutes it is useful for. Docker still captures stdout,
    which is the surface an operator actually reads.

    The structured line beside it carries the SOURCE and never the value, so
    "the claim gate is armed" is a positive signal in the JSON logs - the same
    reason the persona-divergence hook emits its clean line. A guard that is
    silent when healthy cannot be told apart from a guard that is not running.

    Silent once an Owner exists: there is nothing to claim, setup answers 403,
    and printing a dead code at every boot would train the operator to scroll
    past the banner on the one boot where it matters.
    """
    try:
        if owner_exists():
            log("setup_claim_gate", state="claimed")
            return
        code = setup_claim_code()
        log("setup_claim_gate", state="unclaimed", code_source=claim_code_source())
        print(
            "\n"
            "  ================================================================\n"
            "   THIS DEPLOYMENT IS UNCLAIMED - whoever reaches it first can\n"
            "   take it. Claiming it requires the code below.\n"
            "\n"
            f"     claim code:  {code}\n"
            "\n"
            "   Claim it (see docs/runbook.md step 5):\n"
            "     curl -X POST localhost:8000/api/auth/setup \\\n"
            "       -H 'Content-Type: application/json' \\\n"
            '       -d \'{"username":"owner","password":"<strong password>",\n'
            "            \"claim_code\":\"<the code above>\"}'\n"
            "\n"
            "   The code dies the moment the deployment is claimed, and a\n"
            "   restart before then mints a new one.\n"
            "\n"
            "   Running more than one worker? Each worker mints its OWN code,\n"
            "   so a pasted code fails on the other workers - set\n"
            "   SETUP_CLAIM_CODE to pin one value across all of them.\n"
            "  ================================================================\n",
            flush=True,
        )
    except Exception as e:
        # Never take the boot down over the banner. A failure here leaves the
        # gate itself intact - verify_setup_claim_code mints on first read, so
        # setup still refuses every caller; it just means nobody was handed the
        # code and the operator needs SETUP_CLAIM_CODE.
        log_error("setup_claim_gate_crashed", error=f"{type(e).__name__}: {e}"[:300])


async def _require_mfa_on_startup():
    """One line per boot saying whether a password sign-in requires an
    enrolled authenticator: `require_mfa`, state on or off.

    The switch is a host environment variable the auth router reads once, at
    import, and a value that is neither of its two words stops that import -
    so this hook only runs on a boot whose value was recognised, and the line
    says which way it was read. An operator who sets the variable and restarts
    has one line to look for, and it is there when the switch is off too: a
    guard that is silent when healthy cannot be told apart from a guard that
    is not running.

    A log line and nothing else. The routes a caller reaches with no session
    (/api/auth/config, the health and trust reads) do not report this, and the
    claim route is ordered so an anonymous caller cannot read it there either.
    """
    try:
        auth_router.log_require_mfa()
    except Exception as e:
        # Never take the boot down over a log line. The switch itself is read
        # at import and enforced in the routes; this only says its state.
        log_error("require_mfa_line_crashed", error=f"{type(e).__name__}: {e}"[:300])


async def _on_off_settings_on_startup():
    """One line per boot naming every on/off setting the host's environment
    carries and which way each was read: `on_off_settings`, with one field
    per row of app/env_flags.py - the variable's name, and the word on or
    off.

    Each of those settings is read by one rule (the word true, the word
    false, unset or empty for the row's default, and a refusal to start for
    anything else), so this hook only runs on a boot where every value was
    recognised. What the line adds is the answer an operator otherwise has to
    work out from an env file and a table of defaults: what this process is
    running with, the rows nobody set included. A setting that is silent
    when it is off cannot be told apart from one that was never read.

    The words on and off and never a value. A log line and nothing else: no
    route answers with this list. It is the ENVIRONMENT's reading - where a
    row is only the default of a setting an admin can save (the provider
    switches), the saved setting governs and the admin panel shows it.
    """
    try:
        log("on_off_settings", **on_off_states())
    except Exception as e:
        # Never take the boot down over a log line: every row was already
        # read where it is used. The refusal's own text never carries a value.
        log_error("on_off_settings_line_crashed", error=f"{type(e).__name__}: {e}"[:300])


async def _system_prompt_divergence_on_startup():
    """Report a persona that the 2026-08-27 DB-first change moved.

    get_system_prompt() used to let env SYSTEM_PROMPT beat the stored row, which
    made the persona row PATCH /api/admin/config writes a no-op. Inverting it
    fixes the write path and changes nothing for a never-edited deployment -
    init_config_db() seeds the row from the same env var - EXCEPT where env and
    row disagree (env edited after first boot, or a row saved while the env
    override kept it unread). That deployment has been served the env value and
    is now served its row, invisibly. This names it. The clean line is emitted too, so a guard that
    is silent when healthy cannot be mistaken for a guard that is not running.

    Lengths only, never the text: a persona can carry deployment-specific
    instructions and this line lands in ordinary logs.
    """
    try:
        from app.config import system_prompt_divergence
        diverged = system_prompt_divergence()
        if diverged:
            env_val, served = diverged
            log_error("system_prompt_env_divergence",
                      note=("env SYSTEM_PROMPT differs from the served row; the "
                            "ROW is served. Clear the row to adopt the env value, "
                            "or unset the env var to stop the mismatch."),
                      env_chars=len(env_val), served_chars=len(served))
        else:
            log("system_prompt_source_agrees")
    except Exception as e:
        log_error("system_prompt_divergence_check_crashed", error=f"{type(e).__name__}: {e}"[:300])


# The boot's background sync - startup_tasks' _bg task: the SQL-only stages,
# the vector store's boot read, the knowledge and docs syncs with their orphan prunes,
# the help pages and system records, then the knowledge watcher - runs unless
# BOOT_BACKGROUND_SYNC=false. Only the test suite sets it (conftest,
# 2026-10-29): the session TestClient's startup ran those prunes in executor
# threads WHILE a test held their seams monkeypatched, so the admin prune's dry
# run could see the boot thread's delete. Read at startup, not at import, so a
# test that needs the boot sync opts in with monkeypatch.setenv. Read by the
# one rule of app/env_flags.py: unset or empty keeps it on, as production
# always has booted, and a value that is neither `true` nor `false` refuses
# to start where it used to be read as on.
def _boot_sync_enabled() -> bool:
    return flag("BOOT_BACKGROUND_SYNC")


async def startup_tasks():
    # The test suite's switch (2026-10-29), decided before the flag below is
    # armed, so an instance booted without the background sync never reads as
    # mid-ingest. Loud, never silent: such an instance serves whatever the
    # index already held and watches no knowledge file. Not a return: the
    # self-check timer at the end of this hook is not boot sync and starts
    # either way.
    boot_sync = _boot_sync_enabled()
    if not boot_sync:
        log_error("boot_background_sync_off",
                  note="BOOT_BACKGROUND_SYNC=false: no boot sync, no knowledge watcher")
    # Set BEFORE create_task, not as the first line inside the coroutine. A
    # task is only scheduled by create_task, so the flag stayed False from
    # here until the loop first ran _bg - and the eval runner reads this flag
    # to refuse a run mid-ingest. Narrow window, wrong side of the guard.
    # Module attribute, not a module global: the evals router reads
    # runtime_config.<name>, so a rebind here has to be visible there. A
    # surviving `global` would bind a phantom app.main attribute instead -
    # main arming its own copy while the router reads a permanent False.
    if boot_sync:
        runtime_config._startup_ingest_active = True

    async def _bg():

        def _report_sync(stage: str, res: dict):
            """Startup syncs must not discard their results dict - a per-file
            ingest error (one embed timeout killing a whole big file) is
            otherwise INVISIBLE and only found via fingerprint archaeology.
            Errors log loudly; the summary line doubles as the 'boot sync
            done' sentinel in docker logs."""
            errors = {k: v.get("error", "") for k, v in res.items() if v.get("status") == "error"}
            counts = {"ok": 0, "skipped": 0, "pruned": 0, "error": len(errors)}
            for v in res.values():
                s = v.get("status")
                if s in counts and s != "error":
                    counts[s] += 1
            if errors:
                log_error("startup_sync_errors", stage=stage, errors=errors)
            log("startup_sync_done", stage=stage, **counts)

        # SQL-ONLY sync FIRST - it touches only the relational DB (no
        # embedding), so it must not sit behind the embed-heavy index syncs
        # below: a millisecond SQL upsert waiting many minutes behind docs
        # embedding means the question set silently does not appear until
        # then. Its result log lands in the first second so a miss is
        # visible at once.
        try:
            # Reconcile the live eval-question set with the repo seed file
            # (push=deploy; additive + label updates only, never deletes).
            await asyncio.get_running_loop().run_in_executor(None, sync_eval_questions_from_seed)
        except Exception as e:
            logging.getLogger("uvicorn.error").warning("eval seed sync on startup failed: %s", f"{type(e).__name__}: {e}"[:300])
        try:
            # Guest retention floor: age out anonymous sessions (0 disables).
            # Guest rows are already content-only; aging them out makes "no
            # user tracking" also mean "no content hoarding".
            days = env_int("GUEST_RETENTION_DAYS", "30")
            if days > 0:
                from app.history import purge_anonymous_sessions
                purged = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: purge_anonymous_sessions(days))
                log("guest_retention_purge", days=days, **purged)
        except Exception as e:
            logging.getLogger("uvicorn.error").warning("guest retention purge failed: %s", f"{type(e).__name__}: {e}"[:300])
        try:
            # Ingest jobs run on a thread in THIS process, so a restart leaves
            # any queued or running row describing work that nothing is doing.
            # Fail them here, with the reason, rather than let the status
            # surface claim progress forever. SQL-only, so it belongs in this
            # stage rather than behind the embed-heavy syncs.
            from app.jobs import reconcile_orphaned_jobs
            orphans = await asyncio.get_running_loop().run_in_executor(
                None, reconcile_orphaned_jobs)
            log("ingest_jobs_reconciled", **orphans)
        except Exception as e:
            logging.getLogger("uvicorn.error").warning("ingest job reconcile failed: %s", f"{type(e).__name__}: {e}"[:300])

        # THE VECTOR STORE, after the SQL-only stages and BEFORE the syncs
        # (2026-12-01): one read that makes its tables when they are missing
        # and says what each collection holds, every boot, the clean ones
        # included - a step that is silent when healthy is indistinguishable
        # from one that is not running. It took the place of the embedded
        # store's index maintenance (database.vector_store_report says why
        # that pass is gone). Embed-free, and it rides the background task like
        # every other store-touching boot stage, so a database that is slow to
        # answer cannot sit in front of the first health check; one that does
        # not answer at all is logged here and seen by readiness
        # (probe_retrieval_lane), and the syncs below fail per file.
        try:
            from app.database import client as _vector_client, vector_store_report
            report = await asyncio.get_running_loop().run_in_executor(
                None, vector_store_report)
            log("vector_store", collections=report, **_vector_client.describe())
        except Exception as e:
            log_error("vector_store_unreachable", error=f"{type(e).__name__}: {e}"[:300])

        # EMBED-HEAVY syncs (knowledge + docs). These can run for many
        # minutes on a loaded box; _startup_ingest_active stays True across
        # them so an eval RUN can't measure a half-embedded corpus.
        try:
            # force=False: skip unchanged files (fingerprint + indexed-count
            # check) - a full re-embed of the whole corpus on every boot is
            # freeze-grade burst load. Manual /api/kb/sync still forces.
            res = await asyncio.get_running_loop().run_in_executor(None, lambda: _sync_knowledge_dir(force=False))
            _report_sync("knowledge", res)
        except Exception as e:
            log_error("startup_sync_crashed", stage="knowledge", error=f"{type(e).__name__}: {e}"[:300])
        try:
            res = await asyncio.get_running_loop().run_in_executor(None, lambda: _sync_docs(force=False))
            _report_sync("docs", res)
        except Exception as e:
            log_error("startup_sync_crashed", stage="docs", error=f"{type(e).__name__}: {e}"[:300])
        # IN-PRODUCT HELP (2026-09-21): the help pages shipped in the image
        # into their reserved collection (app/help_docs.py). Off the request
        # path like the two syncs above; a changed page costs one batch embed,
        # an unchanged one a sha256. A failed sync logs loudly and the
        # previous pages keep serving - nothing here can stop the API from
        # coming up. The disabled line is emitted too: a lane that is silent
        # when off is indistinguishable from one that failed.
        if runtime_config.HELP_DOCS_SYNC:
            try:
                from app import help_docs
                res = await asyncio.get_running_loop().run_in_executor(None, help_docs.sync)
                log("help_docs_sync", **res)
            except Exception as e:
                log_error("help_docs_sync_failed", error=str(e)[:200])
        else:
            log("help_docs_sync_disabled")
        # An account already IN the reserved department (only possible on an
        # instance that had such a department before the name was reserved):
        # an Owner-role account there would have the help pages merged into
        # its normal answers. The two department doors refuse the name now;
        # this names what they cannot reach. Loud, not fatal.
        try:
            from app.database import HELP_DEPARTMENT
            stuck = [u.get("username") for u in list_users()
                     if (u.get("department") or "").strip().lower() == HELP_DEPARTMENT]
            if stuck:
                log_error("reserved_department_accounts", accounts=stuck,
                          note="move these accounts to another department - the help "
                               "pages merge into their normal answers while they stay")
        except Exception as e:
            log_error("reserved_department_check_crashed", error=f"{type(e).__name__}: {e}"[:300])
        # Live-system records LAST of the three ingest stages: the corpus record
        # reports source and chunk counts, and those are only true for this boot
        # once both file syncs have finished moving them. Still inside the
        # background task, so the startup-ingest window is open and an eval run
        # cannot measure a half-written record.
        try:
            from app.system_records import sync_system_records
            res = await asyncio.get_running_loop().run_in_executor(
                None, sync_system_records)
            _report_sync("system-records", res)
        except Exception as e:
            log_error("startup_sync_crashed", stage="system-records", error=f"{type(e).__name__}: {e}"[:300])
        # DEPARTMENT-LIST INVARIANT: report residue at every boot, not just
        # when someone happens to call the endpoint. An empty kb_* collection
        # here means some tool created it and cleaned up imperfectly -
        # list_departments() already excludes it BY CONSTRUCTION; this is what
        # keeps it from being invisible. The clean line is emitted too: a guard
        # silent when healthy is indistinguishable from one that is not
        # running. It rides the BACKGROUND task rather than an awaited startup
        # hook on purpose - every store-touching boot task here does, so a
        # wedged metadata read cannot sit in front of the first health check.
        try:
            from app.database import department_residue
            residue = await asyncio.get_running_loop().run_in_executor(
                None, department_residue)
            if residue:
                log_error("department_residue_found", departments=residue)
            else:
                log("department_residue_clean")
        except Exception as e:
            log_error("department_residue_check_crashed", error=f"{type(e).__name__}: {e}"[:300])
        # A kb_general from before 2026-10-26 (database.LEGACY_GENERAL_COLLECTION):
        # unreachable and unlisted by construction, so named here or nowhere.
        try:
            from app.database import legacy_general_count
            n = await asyncio.get_running_loop().run_in_executor(
                None, legacy_general_count)
            if n is not None:
                log_error("legacy_kb_general_found", records=n)
        except Exception as e:
            log_error("legacy_kb_general_check_crashed", error=f"{type(e).__name__}: {e}"[:300])

        runtime_config._startup_ingest_active = False
        asyncio.create_task(_watch_knowledge_dir())

    async def _bg_guarded():
        """The flag is armed before the task exists, so only a finally can be
        trusted to disarm it. _bg clears it on its own happy path; this covers
        the rest - an escape from outside the per-stage try blocks, or a
        cancellation. A stuck True flag is not cosmetic: the eval runner reads
        it to refuse a run mid-ingest, so it would block every eval until the
        process restarted, with nothing in the logs naming why."""
        try:
            await _bg()
        finally:
            runtime_config._startup_ingest_active = False

    if boot_sync:
        asyncio.create_task(_bg_guarded())
    # The instance checks itself (2026-10-02): disk, Ollama and the backup
    # heartbeats on a timer, through the same alerts the Monitoring tab's
    # reads raise - before this, an unwatched box sent nothing. What it
    # watches is passed in here: the data volume, Ollama through the same
    # reader the detailed route uses, and the two heartbeats through the
    # reader /api/backup-status serves. And the retrieval lane (AZ-02,
    # 2026-10-07): embed service plus vector store, read-only, whose last pass
    # /api/health/ready reads. Its corpus is expected while KNOWLEDGE_DIR holds
    # a document the sync would ingest (2026-10-08), so an empty store beside
    # one reads error; asked on every pass, so a directory filled or emptied
    # after boot counts. A client deployment that starts empty stays
    # not_required.
    from az_core.self_check import self_check_loop
    from app.runtime_config import _DATA_DIR, _ollama_get, RAG_ONLY_MODE
    from app.routers.system import _backup_job_state
    from app.database import probe_retrieval_lane
    from app.ingest_sync import _knowledge_dir_has_documents
    asyncio.create_task(self_check_loop(
        _DATA_DIR, _ollama_get, _backup_job_state,
        rag_probe=lambda: probe_retrieval_lane(RAG_ONLY_MODE, corpus_expected=_knowledge_dir_has_documents())))


async def _close_vector_store_on_shutdown():
    """Close the vector store's idle connections at a graceful stop
    (2026-12-01), so the database ends them cleanly rather than at a
    dropped socket. Nothing is waiting to be written: every store call is
    committed when it returns. (Until that day this hook flushed the
    embedded chromadb's un-persisted HNSW tail, the vector-loss class of
    that store.)"""
    try:
        from app.database import client
        client.close()
        log("vector_store_closed")
    except Exception as e:
        log_error("vector_store_close_failed", error=f"{type(e).__name__}: {e}"[:300])


# The order the lifespan runs them in (_lifespan, near the top). It is the
# order the @app.on_event decorators registered them in before 2026-11-22:
# the boot stamp first, so a boot that dies later was still counted.
STARTUP_HOOKS = (
    _record_boot_on_startup,
    _claim_code_on_startup,
    _require_mfa_on_startup,
    _on_off_settings_on_startup,
    _system_prompt_divergence_on_startup,
    startup_tasks,
)
SHUTDOWN_HOOKS = (
    _close_vector_store_on_shutdown,
)
