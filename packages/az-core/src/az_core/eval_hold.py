"""The eval hold: while an eval pass runs, the knowledge base holds still.

WHY (2026-12-19). A gated eval is a pair of answer passes that must measure
ONE corpus: the corpus fingerprint each pass stamps has to be the same on
both. Nothing held ingestion while a pass ran, so "ingestion quiet" was kept
by hand, and a pair was lost to a sync that ingested two small edits during
its first pass: two fingerprints, so the pair could not count, and the cost of
both passes went with it.

THE HOLD is one row in the backend's state store (app.state_store), so every
process of the instance reads one answer: the backend's own threads, an eval
script run beside it in the same container, and a deploy step that asks
`python -m az_core.eval_hold status` before it restarts the backend.

- A pass TAKES the hold before it stamps its corpus and keeps it to its end;
  a script that runs several passes keeps ONE hold across all of them, so a
  pair is held as one. One holder at a time: a second pass is refused.
- It takes it only on a quiet corpus: no corpus write for QUIET_SECONDS, so a
  pass never starts in the middle of a sync. A writer stamps the time before
  each write; the take reads that stamp before it lands the hold and again
  after, and steps back when a write began in between.
- Every corpus write runs inside corpus_write(): a backend wraps each store
  write with it, and each lock it takes around a write, entered before the
  lock. The outermost one on a thread asks the hold (wait_to_write()). While a
  pass holds the corpus, a writer on a background thread waits there, holding
  no lock, and goes on when the pass ends: nothing is dropped and nothing
  re-runs. One inside another never waits (its thread may hold a lock the
  pass needs) but stamps the write time, so a write that runs long keeps the
  corpus from reading quiet. The pass's own thread is exempt (exempt(); an
  injection cohort's plant and its cleanup are part of the pass).
- A request thread and the event loop never wait: a route would hang for the
  length of a pass, and a sleep on the loop stalls every request. Their write
  raises EvalHoldActive, which the backend answers 409. A route that writes
  calls refuse_writes() before it starts, so it is refused before any work.

WHY A WRITE AND A TAKE CANNOT MISS EACH OTHER. The writer reads the hold,
stamps, and reads the hold again; the take reads the stamp, lands the hold,
and reads the stamp again. If the writer's second read missed the hold, the
hold landed after the writer's stamp, so the take's second read sees the
stamp and steps back. If the take's second read missed the stamp, the stamp
came after the hold landed, so the writer's second read sees the hold and
waits. The stamp is written at most once every STAMP_EVERY_SECONDS per
process, and a skipped stamp cannot matter: the one before it is that recent,
and the take's quiet check never asks for less than STAMP_EVERY_SECONDS.
What the hold cannot see is a gap inside one write: if two of its store
writes are more than QUIET_SECONDS apart, a pass can start between them, and
the second lands while the pass runs. A backend keeps its embedding outside
its write lock, so no such gap is expected; its end-of-pass fingerprint check
names a pass whose corpus moved anyway.

LIVENESS. A dead pass never freezes the knowledge base:
- a thread of the holding process beats every BEAT_SECONDS, and the row
  expires TTL_SECONDS after its last beat, so a hold outlives its process by
  at most TTL_SECONDS;
- a hold whose process is gone (same host, no /proc entry for its pid) is
  cleared on the next read, and so is one that names this very process when
  this process holds nothing (a restarted backend that got its old pid back).

FAIL-OPEN FOR WRITERS, FAIL-CLOSED FOR THE TAKE. A writer that cannot read the
store writes anyway, and the failure is logged: the hold is a measurement
guarantee, not a security control, and a store hiccup must not freeze the
knowledge base. A take that cannot read or write the store refuses the pass,
which then has not started. Each pass's own corpus stamp still says what it
measured either way.
"""

import asyncio
import contextlib
import os
import socket
import threading
import time
import uuid

from app import state_store
from app.logger import log, log_error

from az_core.env_num import env_float, env_int

HOLD_KEY = "eval:hold"
WRITE_KEY = "corpus:last_write"

# How long the corpus must have gone unwritten before a pass may start.
QUIET_SECONDS = env_int("EVAL_HOLD_QUIET_SECONDS", "60")
# The row's life after its last beat, and how often the holder beats.
TTL_SECONDS = env_int("EVAL_HOLD_TTL_SECONDS", "300")
BEAT_SECONDS = env_float("EVAL_HOLD_BEAT_SECONDS", "60")
# How often a waiting writer reads the hold again.
POLL_SECONDS = env_float("EVAL_HOLD_POLL_SECONDS", "5")
# A process stamps the write time at most this often. The quiet check never
# asks for less than this (a stamp skipped as too recent must still fail it);
# a test suite sets both to 0.
STAMP_EVERY_SECONDS = env_float("EVAL_HOLD_STAMP_EVERY_SECONDS", "5")
_WRITE_STAMP_TTL = 7 * 86400
_STORE_ERROR_EVERY = 60.0

REFUSAL = ("An eval pass is running, and the knowledge base takes no writes "
           "until it ends. Try again when it has finished.")


class HoldRefused(Exception):
    """The pass could not take the hold; str() says why. `retry` is False
    when waiting cannot help (this process already holds it)."""

    def __init__(self, why: str, retry: bool = True):
        super().__init__(why)
        self.retry = retry


class EvalHoldActive(Exception):
    """A corpus write on a thread that must not wait, while a pass holds the
    corpus. The backend answers it 409 with str(exc)."""


class _NotOurs(Exception):
    """Inside a store update: the row is not the hold this call is about."""


_local = threading.local()
_mine_lock = threading.Lock()
_mine: dict | None = None
_beat_stop: threading.Event | None = None
_stamp_lock = threading.Lock()
_last_stamp = 0.0
# Minus infinity, not 0: monotonic() counts from boot, and a box less than a
# minute up would otherwise never log its first store error.
_last_store_error = float("-inf")


def _thread_name() -> str:
    return threading.current_thread().name


def _must_not_wait() -> bool:
    """The event loop's own thread, or a request's worker thread (Starlette
    runs a plain-def route on anyio's worker threads, named so)."""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        pass
    return _thread_name().startswith("AnyIO worker thread")


def _store_error(where: str, e: BaseException) -> None:
    """Logged at most once a minute: a store that is down fails every write's
    read, and one line says so."""
    global _last_store_error
    now = time.monotonic()
    if now - _last_store_error >= _STORE_ERROR_EVERY:
        _last_store_error = now
        log_error("eval_hold_store_unreadable", where=where,
                  error=f"{type(e).__name__}: {e}"[:300])


def mine() -> dict | None:
    """The hold this process holds, or None."""
    with _mine_lock:
        return dict(_mine) if _mine is not None else None


def _stale(doc: dict) -> str | None:
    """Why a stored hold is dead, or None when it may be live. A hold from
    another host is left to its expiry: nothing here can see its process."""
    if doc.get("host") != socket.gethostname():
        return None
    pid = doc.get("pid")
    if pid == os.getpid():
        held_here = mine()
        if held_here is None or held_here.get("token") != doc.get("token"):
            return "it names this process, which holds no such hold"
        return None
    if isinstance(pid, int) and os.path.isdir("/proc") and not os.path.exists(f"/proc/{pid}"):
        return "its process is gone"
    return None


def _end(token) -> bool:
    """Expire the hold if it is still the one `token` names; True when it was.
    A compare-and-set on the store's row version, so a newer hold is never
    touched."""
    def mutate(doc):
        if not token or doc.get("token") != token:
            raise _NotOurs()
        doc["released_at"] = time.time()
    try:
        state_store.update(HOLD_KEY, mutate, ttl=0, default={}, keep_expiry=False)
        return True
    except _NotOurs:
        return False


def held() -> dict | None:
    """The live hold, or None. A dead one is cleared on the way (logged).
    Raises when the store cannot be read; callers decide what that means."""
    doc = state_store.get(HOLD_KEY)
    if not doc or doc.get("released_at"):
        return None
    why = _stale(doc)
    if why:
        try:
            _end(doc.get("token"))
        except Exception as e:  # noqa: BLE001 - the expiry clears it anyway
            _store_error("stale_clear", e)
        log_error("eval_hold_stale_cleared", holder=doc.get("holder"),
                  pid=doc.get("pid"), why=why)
        return None
    return doc


def last_write_at() -> float | None:
    """When a corpus write last began (the stamp), or None."""
    doc = state_store.get(WRITE_KEY)
    try:
        return float(doc["at"]) if doc and "at" in doc else None
    except (TypeError, ValueError):
        return None


def _stamp() -> None:
    """Record that a corpus write is beginning (throttled per process)."""
    global _last_stamp
    now = time.time()
    with _stamp_lock:
        if now - _last_stamp < STAMP_EVERY_SECONDS:
            return
    state_store.put(WRITE_KEY, {"at": now}, ttl=_WRITE_STAMP_TTL)
    with _stamp_lock:
        _last_stamp = max(_last_stamp, now)


def _age(since) -> str:
    try:
        s = max(0, int(time.time() - float(since)))
    except (TypeError, ValueError):
        return "an unknown time"
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def _beat(token: str) -> bool:
    """Refresh the hold's expiry; False when it is no longer ours."""
    def mutate(doc):
        if doc.get("token") != token or doc.get("released_at"):
            raise _NotOurs()
        doc["beat_at"] = time.time()
    try:
        state_store.update(HOLD_KEY, mutate, ttl=TTL_SECONDS, default={},
                           keep_expiry=False)
        return True
    except _NotOurs:
        return False


def _beat_loop(doc: dict, stop: threading.Event) -> None:
    while not stop.wait(BEAT_SECONDS):
        try:
            if not _beat(doc["token"]):
                log_error("eval_hold_lost", holder=doc["holder"],
                          note="the row is gone or another's: writers no longer wait")
                return
        except Exception as e:  # noqa: BLE001 - one missed beat is not a lost hold
            _store_error("beat", e)


def take(holder: str) -> dict:
    """Take the hold for this process, or raise HoldRefused saying why.
    Returns the hold. The caller releases it (release()), in a finally."""
    global _mine, _beat_stop
    if mine() is not None:
        raise HoldRefused("this process already holds the corpus", retry=False)
    try:
        current = held()
        if current is not None:
            raise HoldRefused(
                f"an eval pass already holds the corpus ({current.get('holder', '?')}, "
                f"for {_age(current.get('taken_at'))})")
        before = last_write_at()
        now = time.time()
        quiet = max(QUIET_SECONDS, STAMP_EVERY_SECONDS)
        if before is not None and now - before < quiet:
            raise HoldRefused(
                f"the corpus was written {_age(before)} ago; a pass starts once it "
                f"has gone {quiet:g} s without a write")
        doc = {"holder": str(holder)[:200], "token": uuid.uuid4().hex,
               "host": socket.gethostname(), "pid": os.getpid(),
               "taken_at": now, "beat_at": now}
        if not state_store.put_if_absent(HOLD_KEY, doc, ttl=TTL_SECONDS):
            raise HoldRefused("another eval pass took the corpus first")
        after = last_write_at()
        if after is not None and (before is None or after > before):
            _end(doc["token"])
            raise HoldRefused("a corpus write began as the hold was taken; a pass "
                              "starts once the corpus is quiet")
    except HoldRefused:
        raise
    except Exception as e:  # noqa: BLE001 - fail closed: no hold, no pass
        raise HoldRefused(f"the hold could not be read or written "
                          f"({type(e).__name__})") from e
    stop = threading.Event()
    with _mine_lock:
        _mine, _beat_stop = dict(doc), stop
    threading.Thread(target=_beat_loop, args=(dict(doc), stop), daemon=True,
                     name="eval-hold-beat").start()
    log("eval_hold_taken", holder=doc["holder"], pid=doc["pid"])
    return dict(doc)


def release() -> None:
    """Give the hold back (a no-op when this process holds none). Writers that
    waited go on at their next read of the hold."""
    global _mine, _beat_stop
    with _mine_lock:
        doc, stop = _mine, _beat_stop
        _mine, _beat_stop = None, None
    if doc is None:
        return
    if stop is not None:
        stop.set()
    try:
        _end(doc["token"])
    except Exception as e:  # noqa: BLE001 - its expiry frees it within TTL_SECONDS
        log_error("eval_hold_release_failed", holder=doc["holder"],
                  error=f"{type(e).__name__}: {e}"[:300])
    log("eval_hold_released", holder=doc["holder"],
        held_s=int(time.time() - doc["taken_at"]))


@contextlib.contextmanager
def exempt():
    """The pass's own thread: its writes never wait for its own hold."""
    prev = getattr(_local, "exempt", False)
    _local.exempt = True
    try:
        yield
    finally:
        _local.exempt = prev


@contextlib.contextmanager
def hold(holder: str, wait_seconds: float = 0, say=None):
    """Take the hold (waiting up to wait_seconds while the corpus is held or
    busy, telling `say` at most once a minute), run the body exempt, and give
    the hold back however the body ends. Raises HoldRefused when the wait runs
    out."""
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    last_said = None
    while True:
        try:
            take(holder)
            break
        except HoldRefused as e:
            now = time.monotonic()
            if not e.retry or now >= deadline:
                raise
            if say is not None and (last_said is None or now - last_said >= 60):
                say(f"eval hold: waiting ({e})")
                last_said = now
            time.sleep(min(max(POLL_SECONDS, 0.01) * 3, max(0.01, deadline - now)))
    try:
        with exempt():
            yield
    finally:
        release()


def wait_to_write() -> None:
    """Called before a corpus write, outside every lock a pass could need.
    Returns when the write may go on; raises EvalHoldActive on a thread that
    must not wait. Never raises for a store it cannot read (fail-open)."""
    if getattr(_local, "exempt", False):
        return
    waited_since = None
    doc = None
    while True:
        try:
            doc = held()
            if doc is None:
                _stamp()
                doc = held()
        except Exception as e:  # noqa: BLE001 - fail open, logged
            _store_error("write", e)
            return
        if doc is None:
            if waited_since is not None:
                log("corpus_write_resumed", thread=_thread_name(),
                    waited_s=int(time.monotonic() - waited_since))
            return
        if _must_not_wait():
            raise EvalHoldActive(REFUSAL)
        if waited_since is None:
            waited_since = time.monotonic()
            log("corpus_write_waits", thread=_thread_name(), holder=doc.get("holder"))
        time.sleep(POLL_SECONDS)


def _note_write() -> None:
    """A write inside another: stamp the time, never wait. Fail-open."""
    try:
        _stamp()
    except Exception as e:  # noqa: BLE001 - fail open, logged
        _store_error("write", e)


@contextlib.contextmanager
def corpus_write():
    """Around every corpus write, and every lock taken around one, entered
    before the lock. The outermost on a thread asks the hold
    (wait_to_write()); one inside it never waits, since its thread may hold a
    lock the pass needs, and stamps instead. The pass's own thread does
    neither."""
    depth = getattr(_local, "depth", 0)
    if depth == 0:
        wait_to_write()
    elif not getattr(_local, "exempt", False):
        _note_write()
    _local.depth = depth + 1
    try:
        yield
    finally:
        _local.depth = depth


def refuse_writes() -> None:
    """For a route that writes the corpus: raise EvalHoldActive, before any
    work, while a pass holds it. Fail-open on a store it cannot read, as the
    write itself would be."""
    try:
        doc = held()
    except Exception as e:  # noqa: BLE001 - fail open, logged
        _store_error("route", e)
        return
    if doc is not None:
        raise EvalHoldActive(REFUSAL)


def status_line() -> str:
    """One line for a deploy step: 'EVAL_HOLD free' or 'EVAL_HOLD held ...'."""
    doc = held()
    if doc is None:
        return "EVAL_HOLD free"
    return (f"EVAL_HOLD held by {doc.get('holder', '?')} for "
            f"{_age(doc.get('taken_at'))}")


def _main(argv) -> int:
    if list(argv) != ["status"]:
        print("usage: python -m az_core.eval_hold status")
        return 2
    try:
        print(status_line())
        return 0
    except Exception as e:  # noqa: BLE001 - the caller reads 'unknown' as unknown
        print(f"EVAL_HOLD unknown ({type(e).__name__})")
        return 1


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:]))
