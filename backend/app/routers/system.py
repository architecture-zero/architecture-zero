"""System, health, monitoring, and trust-panel routes.

The first router extracted from main.py, so it sets the pattern for the other
85 routes: no prefix, full literal paths, guards carried verbatim, shared names
from app.runtime_config, and never `from app.main import ...`.

NO prefix= and NO router-level dependencies=[]. Seven of these paths are listed
in app/auth.py EXCLUDED_PATHS, which matches the literal request.url.path - a
prefix would silently un-exclude them and unauthenticated probers would start
getting 401s in production while the ENABLE_AUTH=false suite stayed green. A
router-level dependency would just as silently protect the six routes that are
anonymous by design.
"""
import os
import json
import secrets
import logging
import datetime as _dt

from fastapi import APIRouter, Depends, Request, Response

from app.database import count_documents
from app.config import get_config, instance_name
from app.jwt_auth import get_current_user, oauth2_scheme, require_owner, require_permission
from app.agent import get_tool_config
from app.providers import OPENAI_COMPAT, get_provider_config, offered_providers
from app.redis_client import redis_status
from app.security import get_security_config
from app.metrics import get_last_request_at, get_snapshot, prometheus_text
from app.alerting import get_config as get_alert_config
from az_core.self_check import ollama_model_list
from app import corpus_scan as _corpus_scan
from az_core import model_catalog
from app.runtime_config import (_config_or_default, _ollama_get, DEFAULT_MODEL,
                                RAG_ONLY_MODE, PII_SCAN_MODE, PII_OUTPUT_MODE,
                                COMP_FIGURE_GUARD,
                                PII_OUTPUT_REDACT_TYPES, ALLOW_GUEST_MODE,
                                guest_chat_available,
                                DEMO_DAILY_GUEST_LIMIT,
                                ENCRYPTION_AT_REST_VERIFIED, _DATA_DIR)
from az_core.env_num import env_float

router = APIRouter()


@router.get("/")
def read_root():
    return {"status": "online", "message": "Architecture Zero API is running."}

@router.get("/api/version")
def version():
    """Public build identity - the git SHA baked in at image-build time
    (Dockerfile ARG GIT_SHA, passed by whatever builds your image; the shipped
    compose file forwards `${GIT_SHA:-unknown}`). Lets a deploy check confirm
    the LIVE commit directly instead of inferring it. 'unknown' = built without
    the build-arg."""
    return {"sha": os.getenv("GIT_SHA", "unknown"), "service": "architecture-zero", "api_version": "1.0"}

@router.get("/api/health")
def health():
    """Unauthenticated, so it reads the self-check's last pass for Ollama and
    never calls it (2026-10-07, the AZ-02 security read's Info): "connected",
    "unreachable" (degraded), or why there is no word - pending, stale, off,
    skipped."""
    from az_core.self_check import ollama_readiness
    word = ollama_readiness()
    if word == "unreachable":
        return {"status": "degraded", "ollama": "unreachable"}
    return {"status": "healthy", "ollama": "connected" if word == "ok" else word}

@router.get("/api/health/ready")
def health_ready():
    """Readiness probe - checks DB, a crash loop, the retrieval lane, Redis and
    Ollama. Returns 503 if any critical check fails."""
    checks: dict[str, str] = {}
    ready = True

    # DB check (critical)
    try:
        from app.db import get_session
        from sqlalchemy import text as _text
        with get_session() as s:
            s.execute(_text("SELECT 1"))
        checks["db"] = "ok"
    except Exception as e:
        # /api/health/ready is UNAUTHENTICATED (auth.py EXCLUDED_PATHS) so the
        # monitoring prober can reach it - which makes an interpolated exception
        # disclosure to anyone. Body says pass/fail; detail goes to the log.
        logging.getLogger("uvicorn.error").error("readiness: db check failed: %s", f"{type(e).__name__}: {e}"[:300])
        checks["db"] = "error"
        ready = False

    # Crash-loop check (critical; ported from upstream 2026-10-08). Liveness
    # cannot see a crash loop - a process that dies every few minutes still
    # answers 200 in between, which is how upstream lost 10.5 hours to 97
    # restarts with zero alerts on 2026-08-20. Cheap and inert by design: reads
    # a small JSON file, never touches the vector store, so the probe can never become the
    # outage (that incident's own finding was that an in-process write probe
    # WOULD be the segfault). The word comes from az_core/boot_history.py, which
    # also logs it when it changes (never per request): "looping (N boots/Ws)"
    # fails readiness; "ok", "unwatched" (built without GIT_SHA), "unrecorded"
    # (this boot's stamp could not be written) and "unavailable" pass - fail
    # open, but said (the 2026-10-08 read).
    try:
        from az_core.boot_history import crash_loop_readiness
        checks["crash_loop"], _loop_failing = crash_loop_readiness()
    except Exception as e:
        logging.getLogger("uvicorn.error").warning("readiness: crash-loop check unavailable: %s", f"{type(e).__name__}: {e}"[:300])
        checks["crash_loop"], _loop_failing = "unavailable", False  # fail OPEN - never invent an outage
    if _loop_failing:
        ready = False

    # Retrieval lane (critical when this instance serves retrieval) - AZ-02,
    # outside review 2026-10-06; fixed 2026-10-07. A healthy database said
    # nothing about the embed service retrieval depends on, so an instance
    # whose every governed query failed read ready. This reads the self-check
    # timer's last pass and never probes here: the probe reaches the embed
    # service and the vector store, and this route is unauthenticated. Only a
    # fresh pass that found the lane "ok", or "not_required" (no operator
    # documents, none waiting in KNOWLEDGE_DIR, RAG_ONLY_MODE off), is ready;
    # "pending" (no pass yet - the first runs at boot), "off" (timer
    # disabled), "skipped" (no probe wired), "stale" and "error" all fail it
    # (R-AZ-01, the outside re-review, 2026-10-07: pending and off used to
    # pass, so a broken lane read ready).
    # The reason stays in the Owner's /api/health/detailed - this body says
    # pass/fail.
    from az_core.self_check import log_readiness_change, rag_readiness
    checks["rag"], _rag_failing = rag_readiness()
    log_readiness_change(checks["rag"], _rag_failing)
    if _rag_failing:
        ready = False

    # Redis and Ollama (non-critical: the backend falls back to the database
    # without Redis, and cloud providers work without Ollama) - the self-check
    # timer's last pass, never probed here (2026-10-07, the AZ-02 security
    # read's Info: each anonymous hit pinged Redis and read Ollama's model list).
    from az_core.self_check import ollama_readiness, redis_readiness
    checks["redis"] = redis_readiness()
    checks["ollama"] = ollama_readiness()

    if not ready:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"ready": False, "checks": checks})
    return {"ready": True, "checks": checks}

@router.get("/api/status", dependencies=[Depends(get_current_user)])
def status():
    ollama_ok = False
    loaded_models = []
    try:
        # Connected means a 2xx whose body is Ollama's model list - the rule
        # GET /api/settings/test-ollama holds (2026-10-30). The flag used to be
        # set the moment ANY JSON came back, before the status or the list was
        # read, so a wrong base URL that answers JSON (another service's 404, a
        # health route) read "connected" with no models. The check is the one
        # the Settings Test button and the self-check's probe ask
        # (self_check.ollama_model_list), never a copy of it.
        models = ollama_model_list(_ollama_get("/api/tags", timeout=5))
        if models is not None:
            loaded_models = [m["name"] for m in models]
            ollama_ok = True
    except Exception:
        pass

    try:
        doc_count = count_documents()
    except Exception:
        doc_count = 0

    return {
        "ollama": "connected" if ollama_ok else "unreachable",
        "models_available": loaded_models,
        "rag_documents": doc_count,
        # Read from the module that actually gates - a posture surface that
        # re-derives the flag can disagree with enforcement.
        "auth_enabled": __import__("app.auth", fromlist=["ENABLE_AUTH"]).ENABLE_AUTH,
        "rag_only_mode": RAG_ONLY_MODE,
        # The one reader the MFA issuer and the alert subjects use. This was
        # the environment variable alone, so an instance named in its
        # settings reported the product's name here.
        "instance_name": instance_name(),
        "redis": redis_status(),
        "agent_tools": get_tool_config(),
        "security": get_security_config(),
        # Guest wallet backstop. It is fail-open by design (0 = inert), so
        # without a positive signal an operator cannot tell "off" from "on" in
        # a running deployment - the same reason injection_scan_mode is here.
        "guest_daily_limit": DEMO_DAILY_GUEST_LIMIT,
        "provider": get_provider_config(),
        "pii_scan_mode": PII_SCAN_MODE,
        # Output-side PII: the answer lanes' filter. Same fail-open class as
        # the ingest scan - off is silent - so the normalised mode and the
        # types redact masks are the positive signal that it is live.
        "pii_output_mode": PII_OUTPUT_MODE,
        "pii_output_redact_types": list(PII_OUTPUT_REDACT_TYPES),
        # The pay-figure guard (2026-11-06): redact unless set to exactly off.
        "comp_figure_guard": COMP_FIGURE_GUARD,
        # Corpus injection gate (distinct from security.injection_protection,
        # which screens the USER's prompt). This one screens content ENTERING
        # the corpus and is the positive signal that the gate is live - a
        # fail-open control is silent when off, so it gets a status surface.
        "injection_scan_mode": _corpus_scan.INJECTION_SCAN_MODE,
        "encryption_verified": ENCRYPTION_AT_REST_VERIFIED,
    }

# -- Backup status probe ------------------------------------------------------
# Host-side backup jobs write backup-status.json / drill-status.json into the
# data dir (bind mount). An uptime check probes this endpoint and alerts on
# non-200. Unauthenticated by design (auth EXCLUDED_PATHS): the prober has no
# JWT, and the body discloses only ok/age/reason. Missing, stale, or failed
# status = 503 - a backup job that silently stops running MUST alarm (guards
# fail LOUD).

BACKUP_STATUS_DIR = os.getenv("BACKUP_STATUS_DIR", "/app/data")
BACKUP_MAX_AGE_HOURS = env_float("BACKUP_MAX_AGE_HOURS", "30")


def _backup_job_state(fname: str) -> dict:
    path = os.path.join(BACKUP_STATUS_DIR, fname)
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception:
        return {"ok": False, "age_hours": None, "reason": "status file missing/unreadable"}
    last = data.get("last_success")
    if not last:
        return {"ok": False, "age_hours": None, "reason": "never succeeded"}
    try:
        ts = _dt.datetime.strptime(last, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return {"ok": False, "age_hours": None, "reason": "unparseable last_success"}
    age_h = round((_dt.datetime.now(_dt.timezone.utc) - ts).total_seconds() / 3600, 1)
    if age_h > BACKUP_MAX_AGE_HOURS:
        return {"ok": False, "age_hours": age_h, "reason": f"stale (>{BACKUP_MAX_AGE_HOURS:g}h)"}
    if not data.get("ok"):
        # most recent run failed even though an older success is still fresh -
        # alarm now, don't wait for the success to age out
        return {"ok": False, "age_hours": age_h, "reason": "last run failed"}
    return {"ok": True, "age_hours": age_h}

@router.get("/api/backup-status")
def backup_status():
    backup = _backup_job_state("backup-status.json")
    drill = _backup_job_state("drill-status.json")
    body = {"ok": backup["ok"] and drill["ok"], "backup": backup, "drill": drill}
    if not body["ok"]:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content=body)
    return body

@router.get("/api/config", dependencies=[Depends(get_current_user)])
def public_config():
    """Instance branding + usage-control config. Covered by AuthMiddleware
    when ENABLE_AUTH=true (not in EXCLUDED_PATHS)."""
    raw = get_config("suggestions", "[]")
    try:
        suggestions = json.loads(raw)
    except Exception:
        suggestions = []
    return {
        "instance_name":         get_config("instance_name", "Architecture Zero"),
        "primary_color":         get_config("primary_color",  "#2563eb"),
        "suggestions":           suggestions,
        "allow_model_selection": get_config("allow_model_selection", "true") == "true",
        "allow_rag_toggle":      get_config("allow_rag_toggle", "true") == "true",
        "default_model":         _config_or_default("default_model", DEFAULT_MODEL),
        # What a chat request with no explicit model actually gets (chat_model
        # pin, else default) - the client displays this instead of keeping its
        # own copy that silently bypasses the server pins.
        "chat_model_effective":  get_config("chat_model", "").strip()
                                 or _config_or_default("default_model", DEFAULT_MODEL),
        # The version that answers right now: a family alias ("newest Opus")
        # resolved, any other value as it is - what the chat screen names.
        "chat_model_resolved":   model_catalog.resolve(
            get_config("chat_model", "").strip()
            or _config_or_default("default_model", DEFAULT_MODEL)),
        # Fallback matches config.py's seeded default. It read "false" until
        # 2026-08-28, when the seed flipped to "true" and this was missed -
        # so a database whose config rows had not been seeded would have
        # reported retrieval off while the platform intended it on.
        "default_rag_enabled":   get_config("default_rag_enabled", "true") == "true",
        # EFFECTIVE: what a visitor actually gets. This is the value a chat
        # client wants, and the only one it should act on.
        "guest_mode_enabled":    guest_chat_available(),
        # STORED: the admin half alone. Reported separately because the admin
        # UI EDITS this half - a control bound to the effective value writes
        # the AND back into the row and silently erases the operator's setting
        # whenever the host env half is off.
        "guest_mode_configured": get_config("guest_mode_enabled", "false") == "true",
        # And the host half, so the UI can say WHY a configured toggle is not
        # taking effect instead of just showing it off.
        "guest_mode_env_allowed": ALLOW_GUEST_MODE,
    }

# -- Monitoring & Alerting ----------------------------------------------------

_OTEL_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")

@router.get("/api/health/detailed")
def health_detailed(current_user: dict = Depends(require_owner)):
    import time as _time
    from az_core.self_check import probe_disk, probe_ollama, ollama_enabled, rag_status
    result: dict = {}

    # Disk usage - the same probe the instance's own timer runs (az_core/self_check.py),
    # so what this route shows is what the timer checks.
    result["disk"] = probe_disk(_DATA_DIR)

    # The retrieval lane's last pass with its reason (AZ-02). Shown, not
    # re-run: a pass can take half a minute when the embed service is down.
    result["rag"] = rag_status()

    # The crash-loop check's word with what it read (az_core/boot_history.py), so
    # an Owner can see when the check is off - "unwatched" or "unrecorded" -
    # and not only in an anonymous readiness body (the 2026-10-08 read). A module
    # that cannot load costs this one entry, never the whole view.
    try:
        from az_core.boot_history import crash_loop_status
        result["crash_loop"] = crash_loop_status()
    except Exception:
        result["crash_loop"] = {"state": "unavailable", "failing": False}

    # DB response time
    try:
        from app.db import get_session
        from app import models as _models  # noqa: F401 - ensure ORM is loaded
        from sqlalchemy import text as _text
        t0 = _time.perf_counter()
        with get_session() as s:
            s.execute(_text("SELECT 1"))
        result["db_ms"] = round((_time.perf_counter() - t0) * 1000, 2)
    except Exception as e:
        result["db_ms"] = None
        # The driver's words, type first and bounded (2026-10-31).
        result["db_error"] = f"{type(e).__name__}: {e}"[:300]

    # Provider health. The toggles and keys are the ones saved in Settings,
    # through the reader the chat, the picker and the Settings tab use
    # (providers.get_provider_config: the saved value, then the environment).
    # Until 2026-10-31 the OpenAI and Anthropic rows read ENABLE_OPENAI /
    # ENABLE_ANTHROPIC and the key from the environment alone, so a provider
    # turned on in Settings had no row here, one turned off kept its row, and
    # a key saved in Settings read as missing.
    providers = []
    _cfg = get_provider_config()
    # One row per provider the picker offers (2026-10-31): offered_providers is
    # the one predicate behind /api/models and the chat's dispatch gate - the
    # toggle OR a configured key for OpenAI and Anthropic, a key alone for the
    # registry. The OpenAI and Anthropic rows read the toggle alone, and the
    # registry loop skipped OpenAI, so a key-only OpenAI or Anthropic was
    # offered in the picker with no row here. A provider toggled on without a
    # key is offered too, and its row reads not ok, as before.
    _offered = offered_providers()

    if ollama_enabled():
        providers.append(probe_ollama(_ollama_get))
    if "openai" in _offered:
        providers.append({"name": "openai", "ok": _cfg["openai_configured"], "latency_ms": None})
    if "anthropic" in _offered:
        providers.append({"name": "anthropic", "ok": _cfg["anthropic_configured"], "latency_ms": None})
    # Keyed registry providers ("ok" = key present: a key is what offers them).
    for _name in OPENAI_COMPAT:
        if _name != "openai" and _name in _offered:
            providers.append({"name": _name, "ok": True, "latency_ms": None})

    result["providers"] = providers

    # Last chat request
    last = get_last_request_at()
    result["last_request_at"] = (
        _dt.datetime.fromtimestamp(last).isoformat() if last else None
    )

    result["otel_configured"] = bool(_OTEL_ENDPOINT)
    result["alerts"]  = get_alert_config()
    result["metrics"] = get_snapshot()
    return result

# A SCRAPER CANNOT HOLD A LOGIN. /metrics is authenticated (correctly - it
# reports request volumes and error counts), but the only credential this
# platform issued was a 30-minute access token, and Prometheus has no way to
# refresh one. So the Monitoring tab shipped a "download scrape config" button
# whose output could never work against any deployment: a scrape either 401s
# forever or dies 30 minutes after an operator pastes a token in by hand.
#
# METRICS_TOKEN is the missing credential: a long-lived static secret that opens
# THIS ONE read-only endpoint and nothing else. UNSET BY DEFAULT, in which case
# only the session half below applies - a session holding view_analytics, or
# nothing.
# Compared with compare_digest because a scrape token is guessable by timing
# otherwise, and an empty or whitespace value is treated as unset so a blank
# line in .env cannot open the endpoint to everyone.
async def _metrics_auth(request: Request, credentials=Depends(oauth2_scheme)):
    token = (os.getenv("METRICS_TOKEN") or "").strip()
    if token:
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            presented = header.removeprefix("Bearer ").strip()
            # ENCODE BOTH. compare_digest on str raises TypeError the moment
            # either side holds a non-ASCII character ("comparing strings with
            # non-ASCII characters is not supported"), and the presented half is
            # attacker-controlled - so `Authorization: Bearer cafe` with an
            # accent turned a wrong credential into an unhandled 500 on a route
            # anyone can reach. Bytes compare in constant time for any input.
            if secrets.compare_digest(presented.encode("utf-8"), token.encode("utf-8")):
                return {"id": None, "username": "metrics-scraper", "role": "scraper"}
    # No scrape token, or it did not match: fall back to a real session, which
    # keeps the endpoint reachable from a signed-in curl and keeps the 401
    # identical to what it was when METRICS_TOKEN is unset. The session must
    # hold view_analytics (the Owner, or the Admin preset) - counters are
    # usage stats, which is what that scope names; since 2026-09-23, matching
    # the forks' token-or-analytics guard.
    from fastapi import HTTPException
    from app.permissions import effective_permissions, is_owner
    user = await get_current_user(credentials)
    if not is_owner(user) and "view_analytics" not in effective_permissions(user):
        raise HTTPException(status_code=403, detail="Permission required: view_analytics")
    return user


@router.get("/metrics")
def metrics_endpoint(_auth: dict = Depends(_metrics_auth)):
    return Response(content=prometheus_text(), media_type="text/plain; version=0.0.4; charset=utf-8")

# -- Public trust panel --------------------------------------------------------

@router.get("/api/trust")
def trust_panel_public():
    """The public measured-trust panel (auth EXCLUDED_PATHS by design - the
    point is that visitors see it). Every number derives live from stored
    eval rows: per-corpus, band-not-point, honesty never blended, zero
    hand-set values. The public variant carries no model names and no
    deficit list."""
    from app.trust_panel import derive_trust_panel
    return derive_trust_panel(admin=False)

@router.get("/api/admin/trust")
def trust_panel_admin(current_user: dict = Depends(require_permission("view_analytics"))):
    """The operator variant: same derivation, plus provenance and working
    bands behind auth."""
    from app.trust_panel import derive_trust_panel
    return derive_trust_panel(admin=True)
