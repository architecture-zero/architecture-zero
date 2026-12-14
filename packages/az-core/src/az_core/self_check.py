"""The instance checks itself (2026-10-02; the upgrade rehearsal's leg 5).

Until this module the disk and Ollama alerts were raised inside
GET /api/health/detailed and nowhere else, so they ran on the Monitoring tab's
30-second timer while an Owner had it open, and not at all otherwise. A box
nobody was watching sent nothing: the 2026-09-29 rehearsal stopped Ollama and
waited five minutes with nobody signed in - no alert - then made one Owner
read of the route, and the alert arrived within the second.

Now the same probes run on a timer from boot, through the same alert channels
and the same per-key cooldown (app.alerting). The detailed route calls the
same probes, so what an Owner sees on the Monitoring tab is what the timer
checks.

What it watches is decided by the deployment's startup hook, which passes it
in: the data volume's disk use always; Ollama through the given reader while
Ollama is on in Settings and the hook's own rule, if it passed one, holds -
watching_ollama, asked every pass (None: not watched here; the toggle is read
every pass - ollama_enabled says why); and the backup job's
and the restore drill's heartbeats through the given status reader - the same
function a public /api/backup-status probe serves, so the alarm and the probe
cannot disagree (None: this deployment's backups are watched elsewhere).
Everything else an operator wants watched from outside is in the runbook's
Monitoring section. This file is the same on every surface that carries it.

The retrieval lane (AZ-02, outside review 2026-10-06; fixed 2026-10-07):
readiness proved the database and nothing else, so an instance whose embed
service was down or misconfigured read ready while every governed query
failed. The startup hook passes the deployment's lane probe
(database.probe_retrieval_lane); each pass records what it found, an error
alerts like the others, and /api/health/ready reads the last pass through
rag_readiness() - never probing inline, because the probe reaches the embed
service and the vector store and an unauthenticated route must stay cheap and
inert. A last pass older than two intervals plus a minute reads "stale" and
fails readiness the same as an error: a lane nobody has proven lately is not
proven. Before the first pass it reads "pending"; with the timer off, "off".

Readiness is proof, never its absence (R-AZ-01, the outside re-review,
2026-10-07): the lane passes readiness only on a fresh pass that found it "ok"
or "not_required" (no operator documents in the store, none the deployment
expects there, and RAG_ONLY_MODE off - the documented no-corpus policy,
decided by a pass, not assumed; a deployment that expects a corpus reads an
empty store as an error, never as this). "pending", "off", "skipped"
(no probe wired), "stale" and "error" all fail it. They used to pass, so a
broken lane read ready from boot until the first pass, and indefinitely with
the timer off. So the first lane pass runs at boot, not one interval later; if
it fails, it is retried quietly every BOOT_RETRY_SECONDS until it passes or
the first regular pass is near - quietly, because a cold start whose embed
service is still loading is not an alert; the regular passes alert as before,
and readiness shows the failure throughout. The oldest pass readiness accepts
is two intervals plus a minute: 660 s at the default interval - a failure
shows at the next pass (within one interval), a pass that never finishes
shows once its predecessor is that old.

Older evidence never replaces newer (R-AZ-02, the outside follow-up review,
2026-10-08): the boot pass runs beside the timer, so a boot probe that came
back late landed after a newer timer pass and replaced its "error" with the
older "ok" - readiness went from 503 to 200 with nothing new proven - and,
stamped when it finished, the old answer read as fresh. Each pass now takes a
ticket before it probes: its result is recorded only if no pass that started
later has been recorded, and it is stamped with when it started, so a late
answer is as old as its question and one slower than the bound lands stale.
A failing result dropped that way is logged (self_check_failure_superseded):
it may have seen a failure the recorded pass missed, and the next pass will
say. Ollama's and Redis's records keep the same rule (the Owner's detailed
view probes Ollama beside the timer).

Ollama and Redis (the AZ-02 security read's Info, 2026-10-07): the
unauthenticated /api/health and /api/health/ready read Ollama's model list and
pinged Redis on every hit - an outbound call per anonymous request, across the
network wherever Ollama runs on another host. Each pass now records what it
found and those routes read that, as readiness reads the lane: "ok",
"unreachable" (Ollama) or "error" (Redis), and the same "pending", "stale" and
"off"; "skipped" where this deployment does not watch it. Neither fails
readiness: Ollama is one provider among several, and the backend runs without
Redis.

SELF_CHECK_INTERVAL_SECONDS (default 300; 0 turns the timer off - and with it
the lane's proof, so readiness answers 503 with rag "off"). The first full run
comes one interval after boot, so a restart is not itself an alert; only the
lane's quiet boot pass runs before it.
SELF_CHECK_BACKUP (default true) - false on a deployment that backs up some
other way and writes no backup-status.json. Alerts leave the box only when a
channel is configured (ALERT_WEBHOOK_URL, or the SMTP set): an instance with
none runs the probes and logs what changed, nothing else.
"""
import asyncio
import os
import shutil
import threading
import time

from app.alerting import DISK_ALERT_THRESHOLD_PCT, fire as fire_alert
from app.logger import log, log_error
from app.env_flags import flag

SELF_CHECK_INTERVAL_SECONDS = int(os.getenv("SELF_CHECK_INTERVAL_SECONDS", "300"))
# How soon a failing boot pass of the lane is tried again (R-AZ-01).
BOOT_RETRY_SECONDS = 15
SELF_CHECK_BACKUP = flag("SELF_CHECK_BACKUP")


def _instance_name() -> str:
    """The name on an alert's subject: this instance's, through the one
    reader /api/status and MFA enrollment use (config.instance_name - the
    environment's VITE_INSTANCE_NAME where it is a name of its own, else the
    name saved in settings, else the product's). Until 2026-11-10 it was the
    variable alone, read once when this module was imported, so an instance
    named in its settings alerted under the product's name. Read when an
    alert is composed, never cached: a rename holds from the next alert.

    This file is one text on every surface that carries it, and a surface
    may take it before its config has that reader. There the name is what it
    was - the variable, else the product's - so the file copies as it is."""
    try:
        from app.config import instance_name
    except ImportError:
        return os.getenv("VITE_INSTANCE_NAME", "Architecture Zero")
    return instance_name()


def ollama_enabled() -> bool:
    """Whether Ollama is on: the toggle saved in Settings, through the one
    reader the chat, the picker and the Settings tab use
    (providers.get_provider_config: the saved value, then ENABLE_OLLAMA).
    Until 2026-10-30 this read ENABLE_OLLAMA alone, so an operator who turned
    Ollama off in Settings still got ollama_down alerts, and one who turned
    it on got no watch. Read every pass, never cached: a toggle saved after
    boot holds from the next pass."""
    from app.providers import get_provider_config
    return "ollama" in get_provider_config()["enabled_providers"]


def watching_ollama(ollama_get, ollama_watched=None) -> bool:
    """Whether a pass watches Ollama, decided now: the startup hook passed a
    reader, Ollama is on in Settings, and the hook's own rule - when it passed
    one - holds. The ONE decision (2026-10-31): the timer asks it at boot and
    every pass, and a route that probes Ollama beside the timer can ask it
    too, so the two cannot disagree. The rule is a callable asked each time,
    so a deployment that watches Ollama only under a condition of its own (the
    saved URL is a server it runs, say) needs no copy of this module, and a
    URL saved after boot holds from the next pass. No rule: exactly the reader
    and the toggle, as before."""
    return (ollama_get is not None and ollama_enabled()
            and (ollama_watched is None or bool(ollama_watched())))


def ollama_model_list(resp) -> list | None:
    """Ollama's model list from an answer to GET /api/tags, or None when the
    answer is not Ollama's: a 2xx whose body is an object carrying a "models"
    list - an empty list included (an Ollama with nothing pulled yet is
    reachable). The ONE shape check (2026-10-30) behind /api/status, the
    Settings Test button and the probe below, so the three cannot disagree
    about whether a URL is Ollama. A wrong base URL answering HTML, another
    service's JSON or an error page is None. Here, in the module every
    surface carries the same, so each surface's routes share it as is.

    And every entry a model with a name (2026-10-31): Ollama always names
    its models, and any list used to pass, so a list of bare names or of
    nameless objects read up on the timer and "Connected - n model(s)" on
    the Test button."""
    if not 200 <= resp.status_code < 300:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    models = body.get("models") if isinstance(body, dict) else None
    if not isinstance(models, list):
        return None
    if not all(isinstance(m, dict) and isinstance(m.get("name"), str) for m in models):
        return None
    return models


def ollama_can_chat(model: dict) -> bool:
    """Whether a model from Ollama's /api/tags can answer a chat.

    Ollama names what each model can do in `capabilities` ("completion",
    "tools", "vision", "thinking", "embedding"); an embedding model such as
    nomic-embed-text lists only "embedding" and fails every chat turn, so a
    model picker leaves it out. When the field is there it decides. An older
    Ollama sends none (0.22.1 has none, 0.40.19 does, read 2026-12-11): there
    the name decides - a name with "embed" in it is left out, every other
    model stays. A field that is not a list reads as no field.

    Here since 1.8.3: each backend's model route carried its own copy of this
    (2026-12-11), and the same rule in several places is how they come to
    disagree."""
    caps = model.get("capabilities")
    if isinstance(caps, list):
        return "completion" in caps
    return "embed" not in str(model.get("name", "")).lower()


def redis_enabled() -> bool:
    return bool(os.getenv("REDIS_URL", "").strip())


# Ollama's and Redis's last pass ({"ok", "at"}) and whether this deployment
# watches them - what /api/health and /api/health/ready read. Rebound whole.
_ollama_last: dict | None = None
_ollama_wired = False
_redis_last: dict | None = None
_redis_wired = False

# Each recorded probe pass takes a ticket before it probes: its place in line
# and its start time. Its result is recorded only if no pass that started
# later has been, stamped with that start (R-AZ-02). The lock makes the claim
# and the write one step; the probes run in worker threads.
_record_lock = threading.Lock()
_tickets_issued = 0
_newest_recorded = {"rag": 0, "ollama": 0, "redis": 0}


def _ticket() -> tuple[int, float]:
    """A pass's place in line and its start time - taken before it probes."""
    global _tickets_issued
    with _record_lock:
        _tickets_issued += 1
        return _tickets_issued, time.time()


def _claim(kind: str, ticket: int) -> bool:
    """Called under _record_lock: True, and the record is this pass's to
    write, when no pass that started later has been recorded."""
    if ticket <= _newest_recorded[kind]:
        return False
    _newest_recorded[kind] = ticket
    return True


def _dropped(kind: str, failing: bool, reason: str | None = None) -> None:
    """A result that a later-started pass outranked is not recorded. A failing
    one is logged, outside the lock: it may have seen a failure the recorded
    pass missed (the R-AZ-02 read's Info)."""
    if failing:
        log("self_check_failure_superseded", check=kind, reason=reason)


def probe_disk(data_dir: str) -> dict:
    """Disk use of the data volume, and the alert over the threshold."""
    try:
        usage = shutil.disk_usage(data_dir)
    except Exception as e:
        # Bounded and typed (2026-10-31): the detailed health view serves it,
        # and it was the OS's words whole.
        return {"error": f"{type(e).__name__}: {e}"[:300]}
    pct = round(usage.used / usage.total * 100, 1)
    result = {"used_gb": round(usage.used / 1e9, 2),
              "total_gb": round(usage.total / 1e9, 2),
              "pct": pct, "ok": pct < DISK_ALERT_THRESHOLD_PCT}
    if not result["ok"]:
        fire_alert("disk_high", f"Disk usage high - {_instance_name()}",
                   f"Disk at {pct}% ({result['used_gb']} GB used)")
    return result


def probe_ollama(ollama_get) -> dict:
    """Ollama's model list within 3 s, and the alert when it does not answer
    or answers with something else. Recorded for the health routes, unless a
    pass that started later already was (R-AZ-02).

    Up means Ollama's model list (ollama_model_list), not any HTTP 200
    (2026-10-30): the body went unread, so a wrong base URL answering HTML
    read up, and the alert fired only when the request raised."""
    global _ollama_last
    ticket, started = _ticket()
    try:
        t0 = time.perf_counter()
        r = ollama_get("/api/tags", timeout=3)
        ok = ollama_model_list(r) is not None
        result = {"name": "ollama", "ok": ok,
                  "latency_ms": round((time.perf_counter() - t0) * 1000, 2)}
    except Exception:
        r = None
        result = {"name": "ollama", "ok": False, "latency_ms": None}
    if r is None:
        fire_alert("ollama_down", f"Ollama unreachable - {_instance_name()}",
                   "Ollama did not respond within 3s. Chat will fail for Ollama models.")
    elif not result["ok"]:
        fire_alert("ollama_down", f"Ollama unreachable - {_instance_name()}",
                   f"Ollama's URL answered HTTP {r.status_code} without a model "
                   "list. Chat will fail for Ollama models.")
    with _record_lock:
        recorded = _claim("ollama", ticket)
        if recorded:
            _ollama_last = {"ok": result["ok"], "at": started}
    if not recorded:
        _dropped("ollama", not result["ok"])
    return result


def probe_redis() -> dict:
    """Redis answers a ping within 2 s. Recorded for the health routes, unless
    a pass that started later already was; no alert - the backend falls back
    to the database without it."""
    global _redis_last
    ticket, started = _ticket()
    try:
        import redis as _redis
        _redis.from_url(os.getenv("REDIS_URL", "").strip(), socket_connect_timeout=2,
                        socket_timeout=2).ping()
        ok = True
    except Exception:
        ok = False
    with _record_lock:
        recorded = _claim("redis", ticket)
        if recorded:
            _redis_last = {"ok": ok, "at": started}
    if not recorded:
        _dropped("redis", not ok)
    return {"name": "redis", "ok": ok}


def probe_backups(backup_state, kinds=("backup", "drill")) -> dict:
    """The heartbeats named in `kinds` (each read from <kind>-status.json:
    by default the backup job's and the restore drill's) through the given
    status reader; an alert for each one that is not ok. A deployment that
    runs no drill passes ("backup",)."""
    states = {kind: backup_state(f"{kind}-status.json") for kind in kinds}
    for kind, st in states.items():
        if not st.get("ok"):
            age = st.get("age_hours")
            fire_alert(f"backup_{kind}", f"Backup alarm: {kind} not ok - {_instance_name()}",
                       f"{kind}: {st.get('reason', 'unknown')}"
                       + (f" (age {age}h)" if age is not None else "")
                       + ". The host job writes its status into the data directory;"
                         " the runbook's Backups section.")
    return states


# The retrieval lane's last pass ({"state", "reason", "at"}), whether the
# startup hook wired a probe, and when the timer started - what readiness reads.
# Each is rebound whole, never mutated, so a reader never sees half a pass.
_rag_last: dict | None = None
_rag_wired = False
_started_at: float | None = None


def _stale_after() -> float:
    return 2 * SELF_CHECK_INTERVAL_SECONDS + 60


def _freshness(last: dict | None, wired: bool, now: float) -> str | None:
    """None when a watched check's last pass is fresh; otherwise the word for
    why it says nothing now - skipped, off, pending or stale."""
    if not wired:
        return "skipped"
    if SELF_CHECK_INTERVAL_SECONDS <= 0:
        return "off"
    if last is None:
        if _started_at is not None and now - _started_at <= _stale_after():
            return "pending"
        return "stale"
    age = now - last["at"]
    # A pass from the future means the wall clock stepped back: its age is
    # unknowable, so it proves nothing (the R-AZ-01 read's Info). Five seconds
    # of slack keeps an NTP correction from flapping readiness.
    if age > _stale_after() or age < -5:
        return "stale"
    return None


def probe_rag(rag_probe, alert: bool = True) -> dict:
    """One pass of the retrieval-lane probe the startup hook wired; recorded
    for readiness - stamped with when it started, and only if no pass that
    started later has been recorded (R-AZ-02) - and an alert when it fails
    (not from the quiet boot pass)."""
    global _rag_last
    ticket, started = _ticket()
    try:
        found = rag_probe()
        state, reason = found["state"], found.get("reason")
    except Exception as e:
        log_error("self_check_rag_probe_crashed", error=str(e)[:300])
        state, reason = "error", "probe_crashed"
    if state not in ("ok", "not_required", "error"):
        # Fail closed and say so: an unknown word must not reach the public body
        # or slip past the alert (the R-AZ-01 read's Info).
        state, reason = "error", "probe_unknown_state"
    if state == "error" and alert:
        fire_alert("rag_down", f"Retrieval lane failing - {_instance_name()}",
                   f"The retrieval lane failed its check ({reason}). Answers that "
                   "need the knowledge base will fail until it recovers - the "
                   "runbook's Monitoring section.")
    with _record_lock:
        recorded = _claim("rag", ticket)
        if recorded:
            _rag_last = {"state": state, "reason": reason, "at": started}
    if not recorded:
        _dropped("rag", state == "error", reason)
    return {"state": state, "reason": reason}


def _rag_word(last: dict | None, now: float) -> tuple[str, bool]:
    """Readiness's word for one recorded pass (or none), and whether it fails."""
    word = _freshness(last, _rag_wired, now)
    if word is not None:
        return word, True
    return last["state"], last["state"] not in ("ok", "not_required")


def rag_readiness(now: float | None = None) -> tuple[str, bool]:
    """(the word /api/health/ready shows for the lane, whether it fails
    readiness). Reads the last pass; never probes. Only a fresh pass that found
    the lane ok, or not required here, is ready: pending, off, skipped, stale and
    error all fail (R-AZ-01)."""
    return _rag_word(_rag_last, time.time() if now is None else now)


# The lane word the readiness route last logged: it logs a change, not every
# anonymous request (a timer-off deployment used to log an ERROR per hit).
_ready_logged: str | None = None


def log_readiness_change(word: str, failing: bool) -> None:
    """The readiness route's log line for the lane - written when its word
    changes, never per request."""
    global _ready_logged
    if word == _ready_logged:
        return
    _ready_logged = word
    if failing:
        log_error("readiness_rag_failing", word=word)
    else:
        log("readiness_rag_ok", word=word)


def ollama_readiness(now: float | None = None) -> str:
    """The word the health routes show for Ollama, from the last pass: ok or
    unreachable, else skipped/off/pending/stale. Never probes."""
    last = _ollama_last
    word = _freshness(last, _ollama_wired, time.time() if now is None else now)
    if word is not None:
        return word
    return "ok" if last["ok"] else "unreachable"


def redis_readiness(now: float | None = None) -> str:
    """The word /api/health/ready shows for Redis, from the last pass: ok or
    error, else skipped/off/pending/stale. Never probes."""
    last = _redis_last
    word = _freshness(last, _redis_wired, time.time() if now is None else now)
    if word is not None:
        return word
    return "ok" if last["ok"] else "error"


def rag_status() -> dict:
    """The Owner's view of the lane: the readiness word plus the last pass's
    reason and when it started - all from one read of the record, so a pass
    landing meanwhile cannot mix two passes into one view (the R-AZ-02 read's
    Info). Never on an unauthenticated route."""
    last = _rag_last
    word, failing = _rag_word(last, time.time())
    return {"state": word, "failing": failing,
            "reason": last.get("reason") if last else None,
            "checked_at": round(last["at"]) if last else None}


# What the last pass found failing, and when it was last written down: the log
# says when a check starts failing and when it recovers, plus a reminder each
# alert cooldown while it stays down - not a line every interval.
_last_failing: tuple = ()
_last_logged: float = 0.0


def _note(failing: list) -> None:
    global _last_failing, _last_logged
    from app.alerting import get_config as _alert_config
    now = time.time()
    if tuple(failing) != _last_failing:
        if failing:
            log("self_check_failing", checks=failing)
        else:
            log("self_check_recovered", checks=list(_last_failing))
        _last_failing, _last_logged = tuple(failing), now
    elif failing and now - _last_logged >= _alert_config()["cooldown_seconds"]:
        log("self_check_failing", checks=failing, reminder=True)
        _last_logged = now


def run_self_check(data_dir: str, ollama_get=None, backup_state=None,
                   backup_kinds=("backup", "drill"), rag_probe=None,
                   ollama_watched=None) -> dict:
    """One pass of every probe this deployment watches; the log says what changed.

    `ollama_watched` is the startup hook's own rule for Ollama, asked this
    pass through watching_ollama (None: no rule beyond the reader and the
    Settings toggle)."""
    result = {"disk": probe_disk(data_dir)}
    if watching_ollama(ollama_get, ollama_watched):
        result["ollama"] = probe_ollama(ollama_get)
    if redis_enabled():
        result["redis"] = probe_redis()
    if backup_state is not None and SELF_CHECK_BACKUP:
        result["backups"] = probe_backups(backup_state, backup_kinds)
    if rag_probe is not None:
        result["rag"] = probe_rag(rag_probe)
    failing = []
    if not result["disk"].get("ok"):
        failing.append("disk")
    if "ollama" in result and not result["ollama"]["ok"]:
        failing.append("ollama")
    if "redis" in result and not result["redis"]["ok"]:
        failing.append("redis")
    if result.get("rag", {}).get("state") == "error":
        failing.append("rag")
    for kind, st in result.get("backups", {}).items():
        if not st.get("ok"):
            failing.append(kind)
    _note(failing)
    return result


async def _boot_lane_pass(rag_probe, interval: float) -> None:
    """Prove the retrieval lane at boot, so readiness need not wait an interval
    for its first word (R-AZ-01). Quiet: no alert, however it ends - a cold
    start whose embed service is still loading is not an incident. While it
    fails, it is retried every BOOT_RETRY_SECONDS until it passes or the first
    regular pass, which alerts as usual, is near: no retry starts within one
    retry period of it, so every boot pass starts before the timer's first
    (the R-AZ-02 read: a retry starting just after it outranked it). It runs as
    its own task beside the timer, so neither a failing boot pass nor one that
    never returns delays the first full pass (the R-AZ-01 read: awaiting it in
    front of the timer pushed every alert of that boot back an interval, and a
    hung probe stopped the timer for good)."""
    deadline = time.monotonic() + interval
    while True:
        try:
            found = await asyncio.to_thread(probe_rag, rag_probe, False)
        except Exception as e:
            log_error("self_check_boot_pass_crashed", error=str(e)[:300])
            return
        if found["state"] != "error" or time.monotonic() + 2 * BOOT_RETRY_SECONDS >= deadline:
            return
        await asyncio.sleep(BOOT_RETRY_SECONDS)


async def self_check_loop(data_dir: str, ollama_get=None, backup_state=None,
                          backup_kinds=("backup", "drill"), rag_probe=None,
                          ollama_watched=None) -> None:
    """The timer. Started from the startup hook; the probes run off the event
    loop (a blocking disk or HTTP read must never stall a request). Whether
    Ollama is watched is decided here for the boot and again by every pass,
    which is handed the hook's rule (2026-10-31)."""
    global _rag_wired, _ollama_wired, _redis_wired, _started_at
    _rag_wired, _started_at = rag_probe is not None, time.time()
    # The saved toggle is a database read, and the hook's rule may read it
    # too, so the boot's decision is made off the event loop (2026-10-30).
    _ollama_wired = await asyncio.to_thread(watching_ollama, ollama_get, ollama_watched)
    _redis_wired = redis_enabled()
    interval = SELF_CHECK_INTERVAL_SECONDS
    if interval <= 0:
        log("self_check_off")
        return
    log("self_check_started", interval_seconds=interval,
        ollama=_ollama_wired, redis=_redis_wired,
        backups=backup_state is not None and SELF_CHECK_BACKUP,
        rag=rag_probe is not None)
    boot = asyncio.create_task(_boot_lane_pass(rag_probe, interval)) if rag_probe is not None else None
    try:
        while True:
            await asyncio.sleep(interval)
            try:
                found = await asyncio.to_thread(run_self_check, data_dir, ollama_get,
                                                backup_state, backup_kinds, rag_probe,
                                                ollama_watched)
            except Exception as e:
                log_error("self_check_crashed", error=str(e)[:300])
            else:
                # The pass read the saved toggle and the hook's rule; the
                # health routes' word for Ollama follows it (2026-10-30) -
                # skipped once either says no, watched once both say yes,
                # never the boot's reading for the life of the process.
                _ollama_wired = "ollama" in (found or {})
    finally:
        if boot is not None:
            boot.cancel()
