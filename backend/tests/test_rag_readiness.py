"""The retrieval lane, proven (AZ-02, outside review 2026-10-06; fixed 2026-10-07).

THE GAP. /api/health/ready proved the database and nothing else. Retrieval gets
its embeddings from EMBED_BASE, a separate service from the chat provider, so an instance with a healthy database and a
healthy cloud chat provider read ready while every governed query failed - and
the monitors that probe readiness stayed quiet.

The review's closure list, each a test below: a healthy database and cloud chat
with a broken embed lane reads not ready; so does a missing or a wrong embed
model, a stale background check, and a vector store that cannot be read. Then
the guard that keeps the fix from becoming the outage: the readiness request
itself never reaches the embed service or the vector store.

Every case that runs the real embed call answers requests.post itself, so no
test here reaches a live embed server, whatever this machine is running. The
headline and stale tests fail on the code before the fix for the behavioral
reason (ready, no lane check); the others call the new probe and fail there on
the missing API; the never-probes test passes on both by design - it pins the
rule the fix must keep.

R-AZ-01 (the outside re-review, 2026-10-07): readiness is proof, never its
absence. "pending", "off" and "skipped" used to pass, so a broken lane read
ready from boot until the first pass, and forever with the timer off; this
file's own pending and off tests asserted 200. Now only a fresh pass that found
the lane ok, or not required, is ready, and the first pass runs at boot - its
tests fail on the code before it (pending, off and unwired answered 200; the
first pass came one interval in).

Every collection, at the k a question asks (2026-10-09): the probe searched the
first populated collection only, at k=1, so a derived instance read ready for
hours while its main collection refused every question's k (the embedded
index of the time, near its size) - the probe never asked it that - and a sick
collection anywhere
but first was never searched at all. The tests in that section
fail on the code before it for the behavioral reason: a sick second collection
read ready, every search asked for 1, the help collection was never searched,
and nothing named the failing collection.
"""
import asyncio
import inspect
import logging
import threading
import json
import time

import pytest
import requests

from app import database as db
from az_core import self_check as sc
from app.rag_config import RERANK_FETCH

_BOUND = 2 * 300 + 60   # two intervals and a minute, at the 300 s interval
_HELP = getattr(db, "HELP_COLLECTION", None)
# The k query_similar asks each collection for when the chat lane retrieves
# (RERANK_FETCH candidates) - written out, not read from the module under test.
_SERVING_K = max(RERANK_FETCH * 2, 10)
# A search refused above some k. The embedded store of 2026-10 refused a k
# near a small index's size with these words (hnswlib); the exact Postgres
# store (2026-12-01) refuses none, but a collection that cannot answer the k
# a question asks must still read as not ready, whatever the cause.
_REFUSED = "Cannot return the results in a contigious 2D array. Probably ef or M is too small"


class _Col:
    def __init__(self, name="knowledge_base", n=3, query_error=None, max_k=None):
        self.name, self._n, self._query_error = name, n, query_error
        # A refusal of any k above max_k (max_k=0: the collection refuses
        # every k - dead to search).
        self._max_k = max_k
        self.queried, self.included, self.asked = [], [], []

    def count(self):
        return self._n

    def query(self, query_embeddings, n_results, include=None):
        self.queried.append(len(query_embeddings[0]))
        self.included.append(include)
        self.asked.append(n_results)
        if self._query_error:
            raise self._query_error
        if self._max_k is not None and n_results > self._max_k:
            raise RuntimeError(_REFUSED)
        return {"ids": [["x"]]}


class _Client:
    def __init__(self, cols=(), error=None):
        self._cols, self._error = list(cols), error

    def list_collections(self):
        if self._error:
            raise self._error
        return self._cols


def _response(status, body):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.url = "http://embed.test/api/embeddings"
    return r


def _refused(*a, **k):
    raise requests.ConnectionError("connection refused")


@pytest.fixture
def lane(monkeypatch):
    """The timer started at the 300 s interval with the probe wired, no pass
    yet; alerts recorded instead of sent; the embed retry's pause skipped."""
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 300)
    monkeypatch.setattr(sc, "_rag_wired", True, raising=False)
    monkeypatch.setattr(sc, "_started_at", time.time(), raising=False)
    monkeypatch.setattr(sc, "_rag_last", None, raising=False)
    monkeypatch.setattr(db, "_lane_failed_last", (), raising=False)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    # Readiness's other checks must not decide or slow these tests: the chat
    # provider is not under test (its /api/tags read waits out a 3 s timeout
    # where nothing answers), and the crash-loop word is fixed at ok (the route
    # asks crash_loop_readiness since 2026-10-08).
    monkeypatch.setenv("ENABLE_OLLAMA", "false")
    try:
        import az_core.boot_history as _boot_history
        monkeypatch.setattr(_boot_history, "crash_loop_readiness", lambda now=None: ("ok", False))
    except ImportError:
        pass
    fired = []
    monkeypatch.setattr(sc, "fire_alert", lambda key, *a, **k: fired.append(key))
    return fired


def _timer_pass(data_dir, rag_only=False, **probe_kw):
    """What the self-check timer runs, once. On a build without the lane probe
    it checks nothing about retrieval - which is the gap."""
    if "rag_probe" in inspect.signature(sc.run_self_check).parameters:
        return sc.run_self_check(
            data_dir, rag_probe=lambda: db.probe_retrieval_lane(rag_only, **probe_kw))
    return sc.run_self_check(data_dir)


def _ready(client):
    r = client.get("/api/health/ready")
    return r.status_code, r.json()["checks"]


def test_the_reviews_case_a_broken_embed_lane_is_not_ready(
        client, monkeypatch, lane, real_embed, tmp_path):
    """Healthy database, cloud chat (Ollama off), a corpus to serve, and an
    embed service nothing answers."""
    monkeypatch.setenv("ENABLE_OLLAMA", "false")
    monkeypatch.setattr(db, "client", _Client([_Col()]))
    monkeypatch.setattr(requests, "post", _refused)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503, checks
    assert checks["db"] == "ok" and checks.get("rag") == "error"
    assert "rag_down" in lane
    assert sc.rag_status()["reason"] == "embed_unreachable"


@pytest.mark.parametrize("code,reason", [(404, "embed_model_missing"), (500, "embed_refused")])
def test_a_missing_embed_model_is_not_ready(
        client, monkeypatch, lane, real_embed, tmp_path, code, reason):
    monkeypatch.setattr(db, "client", _Client([_Col()]))
    monkeypatch.setattr(requests, "post", lambda *a, **k: _response(
        code, {"error": 'model "nomic-embed-text" not found, try pulling it first'}))
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == reason


def test_a_wrong_width_embed_model_is_not_ready(client, monkeypatch, lane, tmp_path):
    """A different model answers - with a vector the index was not built at.
    The search rejects it, as it would reject every query."""
    col = _Col(query_error=ValueError("Embedding dimension 1024 does not match 768"))
    monkeypatch.setattr(db, "client", _Client([col]))
    monkeypatch.setattr(db, "_embed", lambda *a, **k: [0.1] * 1024)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "vector_search_failed"
    assert col.queried == [1024]


def test_a_vector_store_that_cannot_be_read_is_not_ready(client, monkeypatch, lane, tmp_path):
    monkeypatch.setattr(db, "client", _Client(error=RuntimeError("segment unreadable")))
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "vector_store_unreadable"


def test_a_stale_pass_is_not_ready_even_when_it_said_ok(client, monkeypatch, lane):
    """The timer stopped, or a pass hung: the last word was ok, but nobody has
    proven the lane for longer than the bound."""
    monkeypatch.setattr(sc, "_rag_last",
                        {"state": "ok", "reason": None, "at": time.time() - _BOUND - 5},
                        raising=False)
    status, checks = _ready(client)
    assert status == 503 and checks.get("rag") == "stale", checks
    monkeypatch.setattr(sc, "_rag_last",
                        {"state": "ok", "reason": None, "at": time.time() - _BOUND + 5})
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "ok"


def test_before_the_first_pass_pending_then_stale(client, monkeypatch, lane):
    """No pass yet proves nothing: pending is not ready (R-AZ-01)."""
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "pending"
    monkeypatch.setattr(sc, "_started_at", time.time() - _BOUND - 5)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "stale"


def test_a_healthy_lane_is_ready_and_searched_with_the_query_legs_vector(
        client, monkeypatch, lane, real_embed, tmp_path):
    col = _Col()
    # Where product help pages exist they come first and hold the most. The
    # operator's corpus is searched whatever comes first - every populated
    # collection is (2026-10-09) - and the help collection with the same vector.
    cols = ([_Col(name=_HELP, n=40)] if _HELP else []) + [col]
    monkeypatch.setattr(db, "client", _Client(cols))
    sent = []

    def _post(url, json=None, timeout=None, **k):
        sent.append((url, json, timeout))
        return _response(200, {"embedding": [0.25] * 768})
    monkeypatch.setattr(requests, "post", _post)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "ok"
    url, body, timeout = sent[0]
    assert url.endswith("/api/embeddings") and body["prompt"] == db._LANE_PROBE_TEXT
    assert body.get("model")
    assert timeout == 15   # the probe's own bound, not the ingest's 60
    assert col.queried == [768]
    assert col.included == [["distances"]]   # no corpus text pulled into the probe
    if _HELP:
        assert cols[0].queried == [768] and cols[0].included == [["distances"]]
    assert "rag_down" not in lane


def test_no_operator_corpus_asks_nothing_of_the_lane(client, monkeypatch, lane, tmp_path):
    cols = [_Col(name=_HELP, n=40)] if _HELP else []
    monkeypatch.setattr(db, "client", _Client(cols))
    called = []
    monkeypatch.setattr(db, "_embed", lambda *a, **k: called.append(1) or [0.0])
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "not_required"
    assert called == []
    assert all(c.asked == [] for c in cols)   # help pages alone: nothing searched


def test_an_empty_store_where_a_corpus_is_expected_is_not_ready(
        client, monkeypatch, lane, tmp_path):
    """The security read's case: a store that came back empty (a volume not
    mounted, an index wiped) read not_required and readiness stayed green.
    A deployment that declares its corpus is never empty reads it as an error
    once the embed service has answered (asked first since 2026-10-08)."""
    monkeypatch.setattr(db, "client", _Client([]))
    called = []
    monkeypatch.setattr(db, "_embed", lambda *a, **k: called.append(1) or [0.0])
    _timer_pass(str(tmp_path), corpus_expected=True)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "vector_store_empty" and called == [1]


def test_an_empty_expected_store_names_a_dead_embed_service_first(
        client, monkeypatch, lane, real_embed, tmp_path):
    """A broken embed is also what leaves a store empty: the reason an
    operator can act on comes first (the 2026-10-08 read - the store's
    emptiness was reported in its place)."""
    monkeypatch.setattr(db, "client", _Client([]))
    monkeypatch.setattr(requests, "post", _refused)
    _timer_pass(str(tmp_path), corpus_expected=True)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "embed_unreachable"


def test_rag_only_mode_requires_the_lane_with_no_corpus(
        client, monkeypatch, lane, real_embed, tmp_path):
    monkeypatch.setattr(db, "client", _Client([]))
    monkeypatch.setattr(requests, "post", _refused)
    _timer_pass(str(tmp_path), rag_only=True)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "embed_unreachable"


def test_a_crashing_probe_reads_error_not_silence(client, monkeypatch, lane, tmp_path):
    sc.run_self_check(str(tmp_path), rag_probe=lambda: 1 / 0)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "probe_crashed" and "rag_down" in lane


def test_the_timer_off_reads_off_and_is_not_ready(client, monkeypatch, lane):
    """With the timer off nothing ever proves the lane, so readiness cannot
    vouch for it - indefinitely green was the gap (R-AZ-01)."""
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 0)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "off"


def test_no_wired_probe_is_not_ready(client, monkeypatch, lane):
    monkeypatch.setattr(sc, "_rag_wired", False)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "skipped"


def test_the_oldest_pass_accepted_is_two_intervals_and_a_minute(client, monkeypatch, lane):
    """The documented bound, both sides of it: 660 s at the default interval."""
    assert sc._stale_after() == 660
    for age, expected in ((659, 200), (661, 503)):
        monkeypatch.setattr(sc, "_rag_last", {"state": "ok", "reason": None, "at": time.time() - age})
        assert _ready(client)[0] == expected, age


def _run_loop_until(monkeypatch, probe, done, seconds=5.0):
    """The real timer at the 300 s interval with only the lane wired, until
    `done()` or the deadline; then stopped."""
    async def go():
        task = asyncio.create_task(sc.self_check_loop(".", None, None, rag_probe=probe))
        end = time.monotonic() + seconds
        while time.monotonic() < end and not done():
            await asyncio.sleep(0.02)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(go())


def test_the_first_lane_pass_runs_at_boot_not_an_interval_later(client, monkeypatch, lane):
    calls = []
    _run_loop_until(monkeypatch, lambda: calls.append(1) or {"state": "ok"}, lambda: bool(calls))
    assert calls, "no pass within seconds of the timer starting at a 300 s interval"
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "ok"


def test_a_dead_embed_service_is_not_ready_from_boot_and_the_boot_pass_is_quiet(
        client, monkeypatch, lane, real_embed, tmp_path):
    monkeypatch.setattr(db, "client", _Client([_Col()]))
    monkeypatch.setattr(requests, "post", _refused)
    passes = []

    def probe():
        passes.append(1)
        return db.probe_retrieval_lane(False)
    _run_loop_until(monkeypatch, probe, lambda: bool(passes) and sc._rag_last is not None)
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert lane == [], "the boot pass alerted"


def test_a_failing_boot_pass_is_retried_until_the_lane_comes_up(client, monkeypatch, lane):
    monkeypatch.setattr(sc, "BOOT_RETRY_SECONDS", 0.01)
    answers = [{"state": "error", "reason": "embed_unreachable"}] * 2 + [{"state": "ok"}]
    seen = []

    def probe():
        seen.append(1)
        return answers[min(len(seen), len(answers)) - 1]
    _run_loop_until(monkeypatch, probe, lambda: len(seen) >= 3)
    assert len(seen) >= 3
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "ok"
    assert lane == []


def test_a_stalled_boot_pass_is_not_ready(client, monkeypatch, lane):
    release, started = threading.Event(), threading.Event()

    def probe():
        started.set()
        release.wait(5)
        return {"state": "ok"}

    async def go():
        task = asyncio.create_task(sc.self_check_loop(".", None, None, rag_probe=probe))
        await asyncio.to_thread(started.wait, 5)
        status, checks = await asyncio.to_thread(_ready, client)
        release.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return status, checks
    status, checks = asyncio.run(go())
    assert status == 503 and checks["rag"] == "pending"


def test_the_readiness_request_never_probes(client, monkeypatch, lane):
    """The rule the fix must keep: the probe must never become the outage. The
    unauthenticated route reads the last pass and never reaches the embed
    service or the vector store."""
    touched = []

    class _Tripwire:
        def list_collections(self):
            touched.append("vector store")
            return []
    monkeypatch.setattr(db, "client", _Tripwire())
    monkeypatch.setattr(db, "_embed", lambda *a, **k: touched.append("embed") or [0.0])
    for _ in range(3):
        client.get("/api/health/ready")
    assert touched == []


def test_the_reason_reaches_the_detailed_view_not_the_public_body(
        client, admin_headers, monkeypatch, lane, tmp_path):
    monkeypatch.setattr(db, "client", _Client(error=RuntimeError("segment unreadable")))
    _timer_pass(str(tmp_path))
    r = client.get("/api/health/ready")
    assert "vector_store_unreadable" not in r.text and "segment" not in r.text
    detail = client.get("/api/health/detailed", headers=admin_headers).json()
    assert detail["rag"]["state"] == "error"
    assert detail["rag"]["reason"] == "vector_store_unreadable"


def test_the_startup_hook_wires_the_lane_probe(client):
    """The conftest runs the timer off, so readiness reads "off" in the rest
    of the suite - but the hook must still have passed the probe in."""
    assert sc._rag_wired is True

# -- The R-AZ-01 security read's follow-ups (2026-10-07) ----------------------

def _drive_loop(monkeypatch, probe, seconds, on_full_pass):
    """The real timer at a short interval with only the lane wired; the full
    pass recorded instead of run."""
    monkeypatch.setattr(sc, "run_self_check", lambda *a: on_full_pass(time.monotonic()) or {})

    async def go():
        task = asyncio.create_task(sc.self_check_loop(".", None, None, rag_probe=probe))
        await asyncio.sleep(seconds)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    start = time.monotonic()
    asyncio.run(go())
    return start


def test_a_boot_pass_that_fails_throughout_does_not_delay_the_first_full_pass(client, monkeypatch, lane):
    """Awaiting the boot pass in front of the timer pushed the first full pass -
    and with it every alert of that boot - back by nearly an interval."""
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 0.4)
    monkeypatch.setattr(sc, "BOOT_RETRY_SECONDS", 0.05)
    full = []
    start = _drive_loop(monkeypatch, lambda: {"state": "error", "reason": "embed_unreachable"}, 0.7, full.append)
    assert full, "no full pass at all"
    assert full[0] - start < 0.6, f"first full pass at {full[0] - start:.2f}s - one interval is 0.4s"


def test_a_boot_probe_that_never_returns_does_not_stop_the_timer(client, monkeypatch, lane):
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 0.2)
    release = threading.Event()
    full = []
    try:
        _drive_loop(monkeypatch, lambda: release.wait(10) and {"state": "ok"}, 0.7, full.append)
    finally:
        release.set()
    assert len(full) >= 2, "the timer stopped behind a hung boot probe"


def test_an_unknown_probe_state_is_an_error_that_alerts_and_is_not_published(client, monkeypatch, lane):
    sc.probe_rag(lambda: {"state": "degraded"})
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "probe_unknown_state"
    assert "rag_down" in lane


def test_a_pass_from_the_future_reads_stale(client, monkeypatch, lane):
    """The wall clock stepped back an hour: a pass's age is unknowable then, so
    it proves nothing."""
    monkeypatch.setattr(sc, "_rag_last", {"state": "ok", "reason": None, "at": time.time() + 3600})
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "stale"


def test_readiness_logs_a_failing_lane_once_not_per_request(client, monkeypatch, lane):
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(sc, "_ready_logged", None, raising=False)
    lines = []
    monkeypatch.setattr(sc, "log_error", lambda event, **kw: lines.append((event, kw.get("word"))))
    for _ in range(4):
        client.get("/api/health/ready")
    assert lines == [("readiness_rag_failing", "off")]


# -- Every collection, at the k a question asks (2026-10-09) -------------------

def _vector(monkeypatch, width=8):
    monkeypatch.setattr(db, "_embed", lambda *a, **k: [0.1] * width)


def _search_failures(caplog):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("probe_retrieval_lane: the search failed")]


@pytest.mark.parametrize("sick_kw", [
    {"max_k": 0},
    {"query_error": RuntimeError("Error executing plan: Internal error: Error finding id")},
], ids=["dead to search at every k", "a failing segment"])
def test_a_sick_collection_that_is_not_first_is_not_ready(
        client, monkeypatch, lane, tmp_path, sick_kw):
    """The probe searched only the first populated collection, so a department
    whose index could not search read ready behind a healthy first one."""
    first, sick = _Col(n=50), _Col(name="kb_finance", n=30, **sick_kw)
    monkeypatch.setattr(db, "client", _Client([first, sick]))
    _vector(monkeypatch)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error", checks
    assert sc.rag_status()["reason"] == "vector_search_failed"
    assert "rag_down" in lane
    assert first.asked and sick.asked
    # Asked once, at the k a question asks: the search is exact since
    # 2026-12-01 and nothing halves k and asks again (it halved down to 1
    # against the embedded store's refusals until then).
    assert sick.asked == [min(30, _SERVING_K)]
    assert "kb_finance" not in client.get("/api/health/ready").text


def test_each_collection_is_searched_at_the_k_a_question_asks(
        client, monkeypatch, lane, tmp_path):
    """query_similar asks each collection for min(fetch_k, its size), fetch_k
    being the chat lane's; the probe asked the first collection for 1 and the
    others for nothing."""
    small = _Col(n=3)
    mid = _Col(name="kb_ops", n=92)
    big = _Col(name="kb_sales", n=_SERVING_K * 4)
    monkeypatch.setattr(db, "client", _Client([small, mid, big]))
    _vector(monkeypatch)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 200 and checks["rag"] == "ok"
    assert small.asked == [3]
    assert mid.asked == [min(92, _SERVING_K)]
    assert big.asked == [_SERVING_K]


def test_a_collection_that_refuses_the_serving_k_reads_as_a_question_would(
        client, monkeypatch, lane, tmp_path, caplog):
    """The incident's shape: 92 chunks, refusing the k a question asks. The
    probe runs the search a question runs, at that k, so it reads what a
    question would get. Until 2026-12-01 a question's search halved k on the
    embedded index's refusal and was answered, and this pinned the probe
    agreeing (ready). The search is exact now and halves nothing: a question
    asked of such a collection fails, so the probe reads not ready, and names
    the collection in the log. With the old k=1 it was never asked at all."""
    col = _Col(n=92, max_k=46)
    monkeypatch.setattr(db, "client", _Client([col]))
    _vector(monkeypatch)
    k0 = min(92, _SERVING_K)
    with caplog.at_level(logging.WARNING, logger="database"):
        _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert col.asked == [k0]
    if k0 > 46:
        assert status == 503 and checks["rag"] == "error"
        assert any("knowledge_base" in m for m in _search_failures(caplog))
    else:
        assert status == 200 and checks["rag"] == "ok"


@pytest.mark.skipif(not _HELP, reason="no help collection on this surface")
def test_the_help_collection_is_searched_once_retrieval_is_required(
        client, monkeypatch, lane, tmp_path):
    """The help lane reads the help collection at the chat lane's k, so a help
    index that cannot search fails the lane too, once there is a corpus to
    serve. With help pages alone the lane is not required and nothing is
    searched (test_no_operator_corpus_asks_nothing_of_the_lane)."""
    help_col, corpus = _Col(name=_HELP, n=40, max_k=0), _Col(n=3)
    monkeypatch.setattr(db, "client", _Client([help_col, corpus]))
    _vector(monkeypatch)
    _timer_pass(str(tmp_path))
    status, checks = _ready(client)
    assert status == 503 and checks["rag"] == "error"
    assert sc.rag_status()["reason"] == "vector_search_failed"
    assert corpus.asked == [3]


def test_a_failing_collection_is_named_in_the_log_once_not_every_pass(
        client, monkeypatch, lane, tmp_path, caplog):
    """The reason stays a fixed code (it reaches the alert and the Owner's
    view); the log says which collection failed and how - when that changes,
    not every pass."""
    healthy = _Col(n=50)
    sick = _Col(name="kb_finance", n=30, query_error=RuntimeError("segment reader failed"))
    monkeypatch.setattr(db, "client", _Client([healthy, sick]))
    _vector(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="database"):
        for _ in range(3):
            _timer_pass(str(tmp_path))
        failures = _search_failures(caplog)
        assert len(failures) == 1, failures
        assert "kb_finance" in failures[0] and "segment reader failed" in failures[0]
        # Recovered, then sick again: a new incident, named again.
        monkeypatch.setattr(db, "client", _Client([healthy]))
        _timer_pass(str(tmp_path))
        monkeypatch.setattr(db, "client", _Client([healthy, sick]))
        _timer_pass(str(tmp_path))
    assert len(_search_failures(caplog)) == 2
    assert sc.rag_status()["reason"] == "vector_search_failed"
