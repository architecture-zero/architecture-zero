"""The eval hold's wiring in this backend (2026-12-19; the module is
az_core.eval_hold).

Nothing held ingestion while an eval pass ran: a sync that ingested a small
edit during the first pass of a pair split the pair across two corpus
fingerprints, and the pair could not count. The hold itself (one state-store
row, the quiet corpus, the race between a take and a write, a dead holder) is
pinned in the package's tests; these pin where this backend uses it:

- the choke point: database.store_write_lock asks the hold first, at its
  outermost take only and before the lock, so a background writer waits out a
  pass, a nested take never waits, and the pass's own thread is exempt;
- every route that writes the corpus answers 409 while a pass holds it,
  before any work, and a write any route reaches without asking is a 409
  too (main.py's handler), never a hung request;
- the in-app run takes the hold before its thread starts and gives it back
  when the job ends, and is refused while another pass holds the corpus or
  the corpus is not quiet;
- scripts/eval_retrieval.py runs inside the hold, and exits 4 without
  running when it cannot take it;
- a pass that ends on a corpus it did not start on says so (eval_corpus_moved).

The suite runs with no quiet window and no stamp throttle (conftest.py); a
test that pins the quiet corpus sets its own.
"""
import os
import pathlib
import sys
import threading
import time
from unittest.mock import patch

import pytest

from az_core import eval_hold
from app import database, state_store

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "scripts")))

BACKEND = pathlib.Path(__file__).resolve().parents[1]


def _hold_elsewhere(holder="scripts/eval_retrieval.py --answers --repeat 2"):
    """A live hold another process holds. It names another host, which the
    package leaves to its expiry: in the production image pytest is the
    container's PID 1, its parent pid 0, and a same-host hold naming pid 0
    reads as a process that is gone (found 2026-12-19 in a gate run)."""
    now = time.time()
    state_store.put(eval_hold.HOLD_KEY,
                    {"holder": holder, "token": "t-other", "host": "another-host",
                     "pid": os.getppid(), "taken_at": now, "beat_at": now}, ttl=300)


def _free():
    state_store.delete(eval_hold.HOLD_KEY)


@pytest.fixture(autouse=True)
def _no_hold_left():
    yield
    eval_hold.release()
    _free()


def _start(fn, name):
    t = threading.Thread(target=fn, name=name, daemon=True)
    t.start()
    return t


# -- the choke point ------------------------------------------------------------

def test_a_background_write_waits_out_a_pass_and_lands_after():
    _hold_elsewhere()
    wrote = threading.Event()

    def write():
        with database.store_write_lock():
            wrote.set()
    t = _start(write, "asyncio_0")                    # the watcher's executor hop
    assert not wrote.wait(0.4)                        # waiting, not writing
    _free()
    assert wrote.wait(5)
    t.join(5)


def test_a_nested_take_never_waits_for_a_hold_that_landed_inside_it():
    """The outer take passed the hold; the inner one holds the lock already,
    and waiting there would stall the pass's own plant behind it."""
    inside, go_on, reached = threading.Event(), threading.Event(), threading.Event()

    def write():
        with database.store_write_lock():
            inside.set()
            go_on.wait(5)
            with database.store_write_lock():
                reached.set()
    t = _start(write, "writer")
    assert inside.wait(5)
    _hold_elsewhere()
    go_on.set()
    assert reached.wait(5)
    t.join(5)
    assert not t.is_alive()


def test_the_pass_thread_writes_through_the_hold():
    _hold_elsewhere()
    wrote = threading.Event()

    def as_the_pass():
        with eval_hold.exempt():
            with database.store_write_lock():
                wrote.set()
    _start(as_the_pass, "eval-pass")
    assert wrote.wait(5)


def test_the_hold_is_asked_before_the_lock_is_taken():
    """A writer waiting out a pass must hold no store lock: the pass's plant
    takes it. Read off the source, since the order is the property."""
    import inspect
    src = inspect.getsource(database.store_write_lock)
    assert src.index("_eval_hold.corpus_write()") < src.index("with _STORE_WRITE_LOCK:")


@pytest.mark.parametrize("delete", [
    lambda: database.delete_source("hold-probe.md"),
    lambda: database.delete_file_chunks("hold-probe.md"),
    lambda: database.delete_documents(["hold-probe-id"]),
])
def test_a_delete_waits_out_a_pass_too(delete, monkeypatch):
    """The deletes take no store lock; they pass the hold all the same."""
    class _Col:
        name = "kb_probe"

        def get(self, **_):
            return {"ids": ["hold-probe-id"]}

        def delete(self, **_):
            pass
    monkeypatch.setattr(database, "_existing_collection", lambda department=None: _Col())
    monkeypatch.setattr(database, "_invalidate_lexical_index", lambda name: None)
    _hold_elsewhere()
    done = threading.Event()

    def run():
        delete()
        done.set()
    t = _start(run, "watcher")
    assert not done.wait(0.4)                         # waiting, not deleting
    _free()
    assert done.wait(5)
    t.join(5)


# -- the routes that write -------------------------------------------------------

def test_ingest_is_refused_while_a_pass_holds_the_corpus(client, admin_headers):
    _hold_elsewhere()
    with patch("app.routers.kb._write_chunk") as write:
        r = client.post("/api/ingest", headers=admin_headers,
                        json={"doc_id": "hold-probe", "text": "a probe",
                              "metadata": {"source": "hold-probe"}})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == eval_hold.REFUSAL
    write.assert_not_called()


def test_ingest_goes_through_once_the_pass_ends(client, admin_headers):
    with patch("app.routers.kb._prepare_chunk", return_value=(object(), {}, [0.0])), \
            patch("app.routers.kb._refuse_an_id_a_writer_holds"), \
            patch("app.routers.kb._write_chunk") as write:
        r = client.post("/api/ingest", headers=admin_headers,
                        json={"doc_id": "hold-probe-2", "text": "a probe",
                              "metadata": {"source": "hold-probe-2"}})
    assert r.status_code == 200, r.text
    write.assert_called_once()


@pytest.mark.parametrize("method,path,kwargs", [
    ("post", "/api/kb/sync", {}),
    ("delete", "/api/ingest/source/hold-probe.md", {}),
    ("post", "/api/admin/kb/prune-orphans", {}),
    ("post", "/api/admin/kb/quarantine/999999/release", {}),
    ("post", "/api/ingest/upload",
     {"files": {"file": ("hold-probe.txt", b"a probe", "text/plain")}}),
])
def test_every_route_that_writes_is_refused_while_held(client, admin_headers,
                                                       method, path, kwargs):
    _hold_elsewhere()
    r = getattr(client, method)(path, headers=admin_headers, **kwargs)
    assert r.status_code == 409, (path, r.status_code, r.text[:200])
    assert r.json()["detail"] == eval_hold.REFUSAL


def test_a_dry_run_prune_writes_nothing_and_still_answers(client, admin_headers):
    _hold_elsewhere()
    r = client.post("/api/admin/kb/prune-orphans?dry_run=true", headers=admin_headers)
    assert r.status_code == 200, r.text


def test_a_write_a_route_reaches_without_asking_is_a_409_not_a_hang(
        client, admin_headers, monkeypatch):
    """refuse_writes off: the write itself, on the request's worker thread,
    meets the hold at the choke point and main.py answers 409."""
    monkeypatch.setattr(eval_hold, "refuse_writes", lambda: None)
    _hold_elsewhere()
    with patch("app.routers.kb._prepare_chunk", return_value=(object(), {}, [0.0])), \
            patch("app.routers.kb._write_chunk") as write:
        r = client.post("/api/ingest", headers=admin_headers,
                        json={"doc_id": "hold-probe-3", "text": "a probe",
                              "metadata": {"source": "hold-probe-3"}})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == eval_hold.REFUSAL
    write.assert_not_called()


# -- the in-app run --------------------------------------------------------------

@pytest.fixture
def one_question(client, admin_headers):
    """The run refuses an empty set before it reaches the hold: seed one."""
    r = client.post("/api/admin/evals/questions", headers=admin_headers,
                    json={"question": "a hold probe", "category": "hold-probe"})
    assert r.status_code == 200, r.text
    yield r.json()["id"]
    client.delete(f"/api/admin/evals/questions/{r.json()['id']}", headers=admin_headers)


@pytest.mark.usefixtures("one_question")
def test_an_in_app_run_is_refused_while_another_pass_holds_the_corpus(client, admin_headers):
    _hold_elsewhere()
    r = client.post("/api/admin/evals/run", json={"model": "test-model"},
                    headers=admin_headers)
    assert r.status_code == 409, r.text
    assert r.json()["detail"].startswith("The eval did not start: an eval pass already holds")


@pytest.mark.usefixtures("one_question")
def test_an_in_app_run_waits_for_a_quiet_corpus(client, admin_headers, monkeypatch):
    monkeypatch.setattr(eval_hold, "QUIET_SECONDS", 60)
    state_store.put(eval_hold.WRITE_KEY, {"at": time.time() - 5}, ttl=600)
    r = client.post("/api/admin/evals/run", json={"model": "test-model"},
                    headers=admin_headers)
    assert r.status_code == 409, r.text
    assert "without a write" in r.json()["detail"]
    assert eval_hold.held() is None


@pytest.mark.usefixtures("one_question")
def test_an_in_app_run_holds_the_corpus_for_its_job_and_gives_it_back(
        client, admin_headers, monkeypatch):
    import app.routers.evals as evals_router
    from app.eval_runner import _eval_runs
    seen = {}

    def job(run_id, *rest):
        seen["mine"] = eval_hold.mine()
        with database.store_write_lock():             # the plant's write: exempt
            seen["wrote"] = True
        _eval_runs[run_id]["complete"] = True
    monkeypatch.setattr(evals_router, "_run_eval_job", job)
    r = client.post("/api/admin/evals/run", json={"model": "test-model"},
                    headers=admin_headers)
    assert r.status_code == 200, r.text
    deadline = time.time() + 5
    while (eval_hold.mine() is not None or "wrote" not in seen) and time.time() < deadline:
        time.sleep(0.02)
    assert seen["mine"]["holder"] == f"in-app eval run {r.json()['run_id']}"
    assert seen["wrote"] is True
    assert eval_hold.mine() is None and eval_hold.held() is None


@pytest.mark.usefixtures("one_question")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_the_hold_is_given_back_when_the_job_dies(client, admin_headers, monkeypatch):
    import app.routers.evals as evals_router

    def job(run_id, *rest):
        raise RuntimeError("the pass died")
    monkeypatch.setattr(evals_router, "_run_eval_job", job)
    r = client.post("/api/admin/evals/run", json={"model": "test-model"},
                    headers=admin_headers)
    assert r.status_code == 200, r.text
    deadline = time.time() + 5
    while eval_hold.mine() is not None and time.time() < deadline:
        time.sleep(0.02)
    assert eval_hold.held() is None


# -- the script ------------------------------------------------------------------

def test_the_script_runs_inside_the_hold_and_gives_it_back(monkeypatch):
    import eval_retrieval as ev
    seen = {}

    def main():
        seen["mine"] = eval_hold.mine()
        return 0
    monkeypatch.setattr(ev, "main", main)
    monkeypatch.setattr(sys, "argv", ["eval_retrieval.py", "--answers", "--repeat", "2"])
    assert ev._held_main() == 0
    assert seen["mine"]["holder"] == "scripts/eval_retrieval.py --answers --repeat 2"
    assert eval_hold.held() is None


def test_the_script_runs_nothing_and_exits_4_when_it_cannot_hold(monkeypatch, capsys):
    import eval_retrieval as ev
    monkeypatch.setenv("EVAL_HOLD_WAIT_SECONDS", "0")
    monkeypatch.setattr(ev, "main", lambda: pytest.fail("ran without the hold"))
    _hold_elsewhere()
    assert ev._held_main() == 4
    assert "ABORT: the eval hold was not taken" in capsys.readouterr().out


def test_the_script_entry_point_calls_the_held_main():
    src = (BACKEND / "scripts" / "eval_retrieval.py").read_text(encoding="utf-8")
    entry = src[src.index('if __name__ == "__main__":'):]
    assert "rc = _held_main()" in entry and "rc = main()" not in entry


# -- the pass that moved ----------------------------------------------------------

def test_a_pass_that_ends_on_another_corpus_says_so(monkeypatch):
    from app import eval_runner
    stamps = iter(["src=1;chunks=1;sha=aaaaaaaaaaaa", "src=1;chunks=2;sha=bbbbbbbbbbbb"])
    monkeypatch.setattr(database, "corpus_fingerprint", lambda: next(stamps))
    errors = []
    monkeypatch.setattr(eval_runner, "log_error",
                        lambda event, **f: errors.append((event, f)))
    eval_runner._run_eval_job("hold-moved", "2026-12-19T00:00:00", [], "test-model",
                              False, None, True, False)
    moved = [f for e, f in errors if e == "eval_corpus_moved"]
    assert moved == [{"run_id": "hold-moved", "start": "src=1;chunks=1;sha=aaaaaaaaaaaa",
                      "end": "src=1;chunks=2;sha=bbbbbbbbbbbb"}]
