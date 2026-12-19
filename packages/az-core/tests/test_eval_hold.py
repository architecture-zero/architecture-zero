"""az_core.eval_hold: while an eval pass runs, the corpus holds still.

Run with no backend installed: a stand-in `app` package in sys.modules gives
the module a state store with the real one's contract (rows that expire,
put_if_absent's one winner, update's read-modify-write that writes nothing
when the mutation raises) and a logger that records each event.

Each test names what it pins; the threads all join with a timeout, so a
writer that never resumes fails the test instead of hanging the suite.
"""

import asyncio
import importlib
import os
import socket
import sys
import threading
import time
import types

import pytest


class _Store:
    """In memory, with the real store's expiry and update semantics."""

    def __init__(self):
        self.rows = {}          # key -> (value dict, expires_at)
        self.lock = threading.Lock()
        self.shift = 0.0
        self.fail = False

    def now(self):
        return time.time() + self.shift

    def _check(self):
        if self.fail:
            raise ConnectionError("store down")

    def get(self, key):
        self._check()
        with self.lock:
            row = self.rows.get(key)
            if row is None:
                return None
            if row[1] is not None and row[1] <= self.now():
                del self.rows[key]
                return None
            return dict(row[0])

    def put(self, key, value, ttl, *, keep_expiry=False):
        self._check()
        with self.lock:
            self.rows[key] = (dict(value), self.now() + ttl)

    def put_if_absent(self, key, value, ttl):
        self._check()
        with self.lock:
            row = self.rows.get(key)
            if row is not None and not (row[1] is not None and row[1] <= self.now()):
                return False
            self.rows[key] = (dict(value), self.now() + ttl)
            return True

    def update(self, key, mutate, ttl, *, default, keep_expiry=True):
        self._check()
        with self.lock:
            now = self.now()
            row = self.rows.get(key)
            live = row is not None and not (row[1] is not None and row[1] <= now)
            doc = dict(row[0]) if live else dict(default)
            mutate(doc)                     # a raise writes nothing
            expires = row[1] if (live and keep_expiry) else now + ttl
            self.rows[key] = (doc, expires)
            return doc

    def delete(self, key):
        self._check()
        with self.lock:
            self.rows.pop(key, None)


@pytest.fixture
def host(monkeypatch):
    """A stand-in host, a fresh eval_hold module bound to it, and quick
    timings (each test sets the quiet window it needs)."""
    store = _Store()
    events = []
    root = types.ModuleType("app")
    root.__path__ = []
    store_mod = types.ModuleType("app.state_store")
    for name in ("get", "put", "put_if_absent", "update", "delete"):
        setattr(store_mod, name, getattr(store, name))
    logger = types.ModuleType("app.logger")
    logger.log = lambda event, **f: events.append((event, f))
    logger.log_error = lambda event, **f: events.append((event, f))
    root.state_store, root.logger = store_mod, logger
    monkeypatch.setitem(sys.modules, "app", root)
    monkeypatch.setitem(sys.modules, "app.state_store", store_mod)
    monkeypatch.setitem(sys.modules, "app.logger", logger)
    sys.modules.pop("az_core.eval_hold", None)
    eh = importlib.import_module("az_core.eval_hold")
    monkeypatch.setattr(eh, "QUIET_SECONDS", 0)
    monkeypatch.setattr(eh, "STAMP_EVERY_SECONDS", 0.0)
    monkeypatch.setattr(eh, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(eh, "BEAT_SECONDS", 3600.0)
    ns = types.SimpleNamespace(eh=eh, store=store, events=events)
    yield ns
    eh.release()
    sys.modules.pop("az_core.eval_hold", None)


def _names(events):
    return [e for e, _ in events]


def _foreign(eh, **over):
    """A live hold another process on this host holds (the parent: alive)."""
    doc = {"holder": "a script", "token": "t-foreign", "host": socket.gethostname(),
           "pid": os.getppid(), "taken_at": time.time(), "beat_at": time.time()}
    doc.update(over)
    return doc


def _in_thread(fn, name="writer"):
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - handed to the test
            box["error"] = e
    t = threading.Thread(target=run, name=name, daemon=True)
    t.start()
    return t, box


# -- taking and giving back ---------------------------------------------------

def test_one_holder_at_a_time_and_release_frees_it(host):
    eh = host.eh
    doc = eh.take("pass one")
    assert eh.held()["token"] == doc["token"] and eh.mine()["token"] == doc["token"]
    with pytest.raises(eh.HoldRefused) as again:
        eh.take("pass two")
    assert again.value.retry is False                  # this process holds it
    eh.release()
    assert eh.held() is None and eh.mine() is None
    assert "eval_hold_taken" in _names(host.events)
    assert "eval_hold_released" in _names(host.events)


def test_another_process_holding_refuses_a_take(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    with pytest.raises(eh.HoldRefused) as refused:
        eh.take("pass")
    assert refused.value.retry is True and "a script" in str(refused.value)


def test_release_never_ends_a_hold_that_is_not_ours(host):
    eh = host.eh
    eh.take("pass")
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)  # replaced under us
    eh.release()
    assert eh.held()["token"] == "t-foreign"


# -- the quiet corpus --------------------------------------------------------

def test_a_recent_write_refuses_the_take_until_the_corpus_is_quiet(host, monkeypatch):
    eh = host.eh
    monkeypatch.setattr(eh, "QUIET_SECONDS", 60)
    host.store.put(eh.WRITE_KEY, {"at": time.time() - 10}, ttl=600)
    with pytest.raises(eh.HoldRefused, match="written"):
        eh.take("pass")
    assert eh.held() is None
    host.store.put(eh.WRITE_KEY, {"at": time.time() - 61}, ttl=600)
    eh.take("pass")
    assert eh.held() is not None


def test_the_quiet_check_never_asks_for_less_than_the_stamp_interval(host, monkeypatch):
    eh = host.eh
    monkeypatch.setattr(eh, "QUIET_SECONDS", 0)
    monkeypatch.setattr(eh, "STAMP_EVERY_SECONDS", 5.0)
    host.store.put(eh.WRITE_KEY, {"at": time.time() - 2}, ttl=600)
    with pytest.raises(eh.HoldRefused, match="written"):
        eh.take("pass")


def test_a_write_that_begins_as_the_hold_lands_makes_the_take_step_back(host, monkeypatch):
    """The take's side of the race: the stamp is read again after the hold
    lands, and a newer one releases it."""
    eh = host.eh
    real = host.store.put_if_absent

    def landing_with_a_write(key, value, ttl):
        won = real(key, value, ttl)
        host.store.put(eh.WRITE_KEY, {"at": time.time()}, ttl=600)
        return won
    monkeypatch.setattr(sys.modules["app.state_store"], "put_if_absent", landing_with_a_write)
    with pytest.raises(eh.HoldRefused, match="began as the hold was taken"):
        eh.take("pass")
    assert eh.held() is None and eh.mine() is None


def test_a_writer_that_sees_the_hold_on_its_second_read_waits(host, monkeypatch):
    """The writer's side of the race: its first read missed the hold, it
    stamped, and its second read sees it - so it waits instead of writing."""
    eh = host.eh
    real_stamp = eh._stamp
    order = []

    def stamp_then_a_take_lands():
        real_stamp()
        host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
        order.append("hold landed")
    monkeypatch.setattr(eh, "_stamp", stamp_then_a_take_lands)
    t, box = _in_thread(lambda: (eh.wait_to_write(), order.append("wrote")))
    time.sleep(0.2)
    assert order == ["hold landed"]                     # still waiting
    monkeypatch.setattr(eh, "_stamp", real_stamp)
    host.store.delete(eh.HOLD_KEY)
    t.join(5)
    assert not t.is_alive() and order == ["hold landed", "wrote"]


# -- writers -------------------------------------------------------------------

def test_a_background_writer_waits_while_held_and_goes_on_after(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    t, box = _in_thread(eh.wait_to_write, name="sync-thread")
    time.sleep(0.2)
    assert t.is_alive()                                 # waiting, not writing
    host.store.delete(eh.HOLD_KEY)
    t.join(5)
    assert not t.is_alive() and "error" not in box
    names = _names(host.events)
    assert names.count("corpus_write_waits") == 1 and "corpus_write_resumed" in names


def test_a_free_corpus_lets_the_write_through_and_stamps_it(host):
    eh = host.eh
    eh.wait_to_write()
    assert eh.last_write_at() == pytest.approx(time.time(), abs=5)


def test_the_pass_thread_is_exempt(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)

    def as_the_pass():
        with eh.exempt():
            eh.wait_to_write()
        return "wrote"
    t, box = _in_thread(as_the_pass)
    t.join(5)
    assert box.get("value") == "wrote"


def test_exempt_ends_with_its_block(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    with eh.exempt():
        pass
    with pytest.raises(eh.EvalHoldActive):
        asyncio.run(_write_on_the_loop(eh))


async def _write_on_the_loop(eh):
    eh.wait_to_write()


def test_a_request_thread_is_refused_not_kept_waiting(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    t, box = _in_thread(eh.wait_to_write, name="AnyIO worker thread")
    t.join(5)
    assert isinstance(box.get("error"), eh.EvalHoldActive)
    assert str(box["error"]) == eh.REFUSAL


def test_the_event_loop_is_refused_not_slept_on(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    with pytest.raises(eh.EvalHoldActive):
        asyncio.run(_write_on_the_loop(eh))


# -- corpus_write: the wrapper every corpus write runs in -------------------------

def test_the_outermost_corpus_write_waits_out_a_pass(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)

    def write():
        with eh.corpus_write():
            return "wrote"
    t, box = _in_thread(write, name="sync-thread")
    time.sleep(0.2)
    assert t.is_alive()                                 # waiting, not writing
    host.store.delete(eh.HOLD_KEY)
    t.join(5)
    assert box.get("value") == "wrote"


def test_a_write_inside_another_never_waits_and_keeps_the_corpus_busy(host):
    """The outer write may hold a lock the pass needs: the inner one goes on,
    and its stamp keeps a long write from reading quiet."""
    eh = host.eh
    inside, go_on = threading.Event(), threading.Event()
    seen = {}

    def write():
        with eh.corpus_write():
            inside.set()
            go_on.wait(5)
            seen["before"] = eh.last_write_at()
            with eh.corpus_write():
                seen["after"] = eh.last_write_at()
        return "wrote"
    t, box = _in_thread(write, name="sync-thread")
    assert inside.wait(5)
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    time.sleep(0.05)
    go_on.set()
    t.join(5)
    assert box.get("value") == "wrote"
    assert seen["after"] > seen["before"]


def test_a_write_that_fails_leaves_its_thread_outermost_again(host):
    eh = host.eh

    def on_a_request_thread():
        with pytest.raises(ValueError):
            with eh.corpus_write():
                raise ValueError("the write failed")
        host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
        with eh.corpus_write():          # outermost again: asks the hold
            pass
    t, box = _in_thread(on_a_request_thread, name="AnyIO worker thread")
    t.join(5)
    assert isinstance(box.get("error"), eh.EvalHoldActive)


def test_the_pass_thread_writes_through_and_stamps_nothing(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)

    def as_the_pass():
        with eh.exempt():
            with eh.corpus_write():
                with eh.corpus_write():
                    pass
        return "wrote"
    t, box = _in_thread(as_the_pass)
    t.join(5)
    assert box.get("value") == "wrote"
    assert eh.last_write_at() is None


def test_a_write_inside_another_goes_on_when_the_store_is_down(host):
    eh = host.eh
    with eh.corpus_write():
        host.store.fail = True
        with eh.corpus_write():
            pass
    assert "eval_hold_store_unreadable" in _names(host.events)


def test_a_store_it_cannot_read_lets_the_write_through_once_logged(host):
    eh = host.eh
    host.store.fail = True
    eh.wait_to_write()
    eh.wait_to_write()
    assert _names(host.events).count("eval_hold_store_unreadable") == 1


def test_the_first_store_error_is_logged_on_a_box_just_booted(host, monkeypatch):
    """monotonic() counts from boot: a runner up for 5 s still logs it."""
    eh = host.eh
    monkeypatch.setattr(eh.time, "monotonic", lambda: 5.0)
    host.store.fail = True
    eh.wait_to_write()
    assert _names(host.events).count("eval_hold_store_unreadable") == 1


def test_a_take_that_cannot_reach_the_store_refuses(host):
    eh = host.eh
    host.store.fail = True
    with pytest.raises(eh.HoldRefused, match="could not be read or written"):
        eh.take("pass")
    assert eh.mine() is None


def test_refuse_writes_while_held_and_not_after(host):
    eh = host.eh
    eh.refuse_writes()
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    with pytest.raises(eh.EvalHoldActive):
        eh.refuse_writes()
    host.store.fail = True
    eh.refuse_writes()                                  # fail-open, as the write is


# -- a dead holder never freezes the corpus ----------------------------------

def test_a_hold_past_its_expiry_is_gone(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    host.store.shift = 301
    assert eh.held() is None


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="reads /proc")
def test_a_hold_whose_process_is_gone_is_cleared(host):
    eh = host.eh
    dead = 4_000_000                                    # past pid_max
    host.store.put(eh.HOLD_KEY, _foreign(eh, pid=dead), ttl=300)
    assert eh.held() is None
    assert "eval_hold_stale_cleared" in _names(host.events)
    eh.take("pass")                                     # and the corpus can be held again


def test_a_hold_naming_this_process_which_holds_none_is_cleared(host):
    """A restarted backend that got its old pid back (pid 1 in a container)."""
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh, pid=os.getpid()), ttl=300)
    assert eh.held() is None
    assert "eval_hold_stale_cleared" in _names(host.events)


def test_a_hold_from_another_host_is_left_to_its_expiry(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh, host="another-box", pid=4_000_000), ttl=300)
    assert eh.held()["token"] == "t-foreign"


def test_the_beat_keeps_the_hold_alive_and_stops_on_release(host, monkeypatch):
    eh = host.eh
    monkeypatch.setattr(eh, "BEAT_SECONDS", 0.05)
    eh.take("pass")
    first = eh.held()["beat_at"]
    time.sleep(0.3)
    assert eh.held()["beat_at"] > first
    eh.release()
    time.sleep(0.2)
    assert not [t for t in threading.enumerate() if t.name == "eval-hold-beat"]


def test_a_lost_hold_is_never_brought_back_by_a_beat(host, monkeypatch):
    eh = host.eh
    monkeypatch.setattr(eh, "BEAT_SECONDS", 0.05)
    eh.take("pass")
    host.store.delete(eh.HOLD_KEY)
    time.sleep(0.3)
    assert eh.held() is None
    assert "eval_hold_lost" in _names(host.events)


# -- the context manager a script uses ----------------------------------------

def test_hold_waits_for_a_busy_corpus_then_runs_the_body_exempt(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    said = []
    threading.Timer(0.3, lambda: host.store.delete(eh.HOLD_KEY)).start()
    with eh.hold("the pair", wait_seconds=5, say=said.append):
        assert eh.mine()["holder"] == "the pair"
        host.store.put("unrelated", {}, ttl=1)
        eh.wait_to_write()                              # exempt: no wait, no raise
    assert eh.mine() is None and eh.held() is None
    assert said and said[0].startswith("eval hold: waiting")


def test_hold_gives_up_when_the_wait_runs_out(host):
    eh = host.eh
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    with pytest.raises(eh.HoldRefused):
        with eh.hold("the pair", wait_seconds=0.2):
            pytest.fail("the body ran without the hold")


def test_hold_releases_when_the_body_raises(host):
    eh = host.eh
    with pytest.raises(RuntimeError):
        with eh.hold("the pair"):
            raise RuntimeError("the pass died")
    assert eh.held() is None and eh.mine() is None


# -- the deploy step's line ---------------------------------------------------

def test_status_line_and_main(host, capsys):
    eh = host.eh
    assert eh.status_line() == "EVAL_HOLD free"
    host.store.put(eh.HOLD_KEY, _foreign(eh), ttl=300)
    assert eh.status_line().startswith("EVAL_HOLD held by a script for ")
    assert eh._main(["status"]) == 0
    assert capsys.readouterr().out.startswith("EVAL_HOLD held")
    host.store.fail = True
    assert eh._main(["status"]) == 1
    assert capsys.readouterr().out.startswith("EVAL_HOLD unknown")
    assert eh._main([]) == 2
