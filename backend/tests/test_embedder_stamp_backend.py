"""The embedder stamp, as this backend keeps it (2026-12-01; az_core 1.8.0's
embedder_stamp and the vector store's write guard).

THE GAP. Nothing recorded which embedder made the stored vectors, and chunk
ids are content-addressed, so a new embedder - another model, an Ollama
version that feeds the model differently (0.30.0 began lowercasing
nomic-embed-text's input), task prefixes turned on - queried a store the old
one made with nothing failing: retrieval quietly worse, readiness green.

What these hold:
  - the retrieval lane's probe stamps the live embedder and compares it with
    every populated collection's stamp: another embedder fails readiness
    (embedder_mismatch, 503) with ONE log line naming what differs and never
    a vector; a collection with no stamp passes; EMBED_STAMP_ACCEPT naming
    the live embedder passes, and says so;
  - a query is embedded in the prefix mode of the collection it searches;
    a document in EMBED_PREFIX_MODE;
  - through the real store, the first write stamps a collection and a write
    from another embedder is refused with the row left as it was;
  - a bad EMBED_PREFIX_MODE or EMBED_STAMP_MIN_COSINE refuses to boot by
    name, never quoting the value;
  - the migration tool's trust tier is this backend's derive_trust.

Each FAILS on the code before the change (no stamp, no prefix mode, no
guard; the lane probe answered ok for any embedder that answered at the
store's width), except where a test says CONTROL.
"""
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

from app import database as db
from app.rag_config import derive_trust
from az_core import embedder_stamp as es
from az_core import self_check as sc

BACKEND = Path(__file__).resolve().parents[1]
LIVE_VERSION = "0.40.19"


def _vec(seed: float, width: int = 768):
    return [((i * 7919 + int(seed * 1000)) % 97) / 97.0 - 0.5 for i in range(width)]


PROBE_VECTOR = _vec(1.0)


class _Col:
    def __init__(self, name, n=3, embedder=None):
        self.name, self._n, self.embedder = name, n, embedder
        self.queried = []

    def count(self):
        return self._n

    def query(self, query_embeddings, n_results, include=None):
        self.queried.append(list(query_embeddings[0]))
        return {"ids": [[]], "documents": [[]], "metadatas": [[]], "distances": [[]]}


class _Client:
    def __init__(self, cols):
        self._cols = cols

    def list_collections(self):
        return list(self._cols)


def _stamp(version=LIVE_VERSION, mode="none", vector=PROBE_VECTOR, model=None):
    return es.make(model or db.EMBED_MODEL, version, mode, vector)


@pytest.fixture
def live(monkeypatch):
    """The live embedder: answers PROBE_VECTOR for the probe, reports
    LIVE_VERSION; the lane's log state reset."""
    monkeypatch.setattr(db, "_embed", lambda text, **kw: list(PROBE_VECTOR))
    monkeypatch.setattr(db, "_embed_server_version", lambda: LIVE_VERSION)
    monkeypatch.setattr(db, "_stamp_mismatch_last", ())
    monkeypatch.setattr(db, "_lane_failed_last", ())
    monkeypatch.setattr(db, "_live_stamp", None)
    monkeypatch.setattr(db, "EMBED_STAMP_ACCEPT", "")


# -- readiness -------------------------------------------------------------------


def test_a_store_another_embedder_made_is_not_ready_and_one_line_says_why(
        monkeypatch, live, caplog):
    old = _stamp(version="0.22.1")
    monkeypatch.setattr(db, "client", _Client([_Col("knowledge_base", embedder=old),
                                               _Col("kb_sales", embedder=old),
                                               _Col("kb_new")]))
    with caplog.at_level(logging.INFO, logger="database"):
        assert db.probe_retrieval_lane(rag_only=False) == {
            "state": "error", "reason": "embedder_mismatch"}
        db.probe_retrieval_lane(rag_only=False)            # said once, not every pass
    lines = [r.getMessage() for r in caplog.records if "embedder_stamp" in r.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    assert line.startswith("embedder_stamp_mismatch: kb_sales, knowledge_base by "
                           f"{db.EMBED_MODEL}@0.22.1/none (server_version 0.22.1 != {LIVE_VERSION})")
    assert f"queries are embedded by {db.EMBED_MODEL}@{LIVE_VERSION}/none" in line
    assert f"EMBED_STAMP_ACCEPT={db.EMBED_MODEL}@{LIVE_VERSION}/none" in line
    assert "kb_new" not in line                             # no stamp is no mismatch
    assert "[" not in line and len(line) < 600
    # The live stamp the probe made is what the store's write guard reads.
    assert db._cached_live_stamp()["server_version"] == LIVE_VERSION


def test_a_lowercasing_engine_of_the_same_version_is_caught_by_the_probe(monkeypatch, live,
                                                                        caplog):
    moved = _stamp(vector=_vec(2.0))
    monkeypatch.setattr(db, "client", _Client([_Col("knowledge_base", embedder=moved)]))
    with caplog.at_level(logging.ERROR, logger="database"):
        assert db.probe_retrieval_lane(rag_only=False)["reason"] == "embedder_mismatch"
    assert "probe cosine" in caplog.text


@pytest.mark.parametrize("stored", [None, "same", "seam"])
def test_no_stamp_the_same_embedder_or_the_cpu_gpu_seam_is_ready(monkeypatch, live, stored):
    """CONTROL for None (an unstamped store read ready before too); FIX for
    the others only in that the stamp exists to compare."""
    stamp = {None: None, "same": _stamp(),
             "seam": _stamp(vector=[x + (1e-5 if i % 2 else -1e-5)
                                    for i, x in enumerate(PROBE_VECTOR)])}[stored]
    monkeypatch.setattr(db, "client", _Client([_Col("knowledge_base", embedder=stamp)]))
    assert db.probe_retrieval_lane(rag_only=False) == {"state": "ok"}


def test_an_acknowledgment_naming_the_live_embedder_passes_and_says_so(monkeypatch, live,
                                                                       caplog):
    monkeypatch.setattr(db, "client", _Client([_Col("knowledge_base",
                                                    embedder=_stamp(version="0.22.1"))]))
    monkeypatch.setattr(db, "EMBED_STAMP_ACCEPT", f"{db.EMBED_MODEL}@{LIVE_VERSION}/none")
    with caplog.at_level(logging.WARNING, logger="database"):
        assert db.probe_retrieval_lane(rag_only=False) == {"state": "ok"}
    assert "embedder_stamp_mismatch_acknowledged" in caplog.text
    assert "writes into those collections stay refused" in caplog.text
    # One naming another embedder accepts nothing.
    monkeypatch.setattr(db, "EMBED_STAMP_ACCEPT", f"{db.EMBED_MODEL}@0.40.18/none")
    assert db.probe_retrieval_lane(rag_only=False)["reason"] == "embedder_mismatch"


def test_the_readiness_route_answers_503_on_a_mismatch(client, monkeypatch, live, tmp_path):
    monkeypatch.setattr(sc, "SELF_CHECK_INTERVAL_SECONDS", 300)
    monkeypatch.setattr(sc, "_rag_wired", True, raising=False)
    monkeypatch.setattr(sc, "_started_at", time.time(), raising=False)
    monkeypatch.setattr(sc, "_rag_last", None, raising=False)
    monkeypatch.setattr(sc, "fire_alert", lambda *a, **k: None)
    monkeypatch.setenv("ENABLE_OLLAMA", "false")
    import az_core.boot_history as bh
    monkeypatch.setattr(bh, "crash_loop_readiness", lambda now=None: ("ok", False))
    monkeypatch.setattr(db, "client", _Client([_Col("knowledge_base",
                                                    embedder=_stamp(version="0.22.1"))]))
    sc.run_self_check(str(tmp_path), rag_probe=lambda: db.probe_retrieval_lane(False))
    r = client.get("/api/health/ready")
    assert r.status_code == 503 and r.json()["checks"]["rag"] == "error"
    assert sc.rag_status()["reason"] == "embedder_mismatch"


# -- prefixes ----------------------------------------------------------------------


def test_a_query_takes_the_prefix_mode_of_the_collection_it_searches(monkeypatch):
    asked = []

    def embed(text, **kw):
        asked.append(text)
        return list(PROBE_VECTOR)

    monkeypatch.setattr(db, "_embed", embed)
    monkeypatch.setattr(db, "BM25_FETCH", 0)
    monkeypatch.setattr(db, "EMBED_PREFIX_MODE", "none")
    nomic = _Col("knowledge_base", embedder=_stamp(mode="nomic"))
    monkeypatch.setattr(db, "_get_collection", lambda department=None: nomic)
    db.query_similar("Where Is The Gateway?")
    assert asked == ["Where Is The Gateway?", "search_query: Where Is The Gateway?"]
    assert len(nomic.queried) == 1
    # An unstamped collection is asked in EMBED_PREFIX_MODE, once.
    asked.clear()
    plain = _Col("knowledge_base")
    monkeypatch.setattr(db, "_get_collection", lambda department=None: plain)
    monkeypatch.setattr(db, "EMBED_PREFIX_MODE", "nomic")
    db.query_similar("q")
    assert asked == ["search_query: q"]


def test_a_document_is_embedded_in_the_configured_mode(monkeypatch):
    monkeypatch.setattr(db, "EMBED_PREFIX_MODE", "nomic")
    asked = []
    monkeypatch.setattr(db, "_embed", lambda text, **kw: asked.append(text) or [0.1] * 4)
    db._embed_document("Doc One")
    sent = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"embeddings": [[0.1] * 4]}

    kwargs = []
    monkeypatch.setattr(db.requests, "post",
                        lambda url, json=None, **k: kwargs.append(k) or sent.append(json) or _Resp())
    db._embed_batch(["Doc Two"])
    assert asked == ["search_document: Doc One"]
    assert sent[0]["input"] == ["search_document: Doc Two"]
    monkeypatch.setattr(db, "EMBED_PREFIX_MODE", "none")
    db._embed_batch(["Doc Three"])
    assert sent[1]["input"] == ["Doc Three"]
    # The documents go to EMBED_BASE and nowhere a redirect names.
    assert all(k.get("allow_redirects") is False for k in kwargs)


def test_a_single_embed_follows_no_redirect(monkeypatch):
    seen = []

    def post(url, json=None, **k):
        seen.append(k)
        r = requests.Response()
        r.status_code, r._content = 200, b'{"embedding": [0.5, 0.5]}'
        return r

    monkeypatch.setattr(db.requests, "post", post)
    assert _conftest("_REAL_EMBED")("x") == [0.5, 0.5]
    assert seen[0].get("allow_redirects") is False


# -- the live stamp ------------------------------------------------------------------


def _conftest(name):
    """The real function conftest kept before it stood one in."""
    return getattr(sys.modules["tests.conftest"], name)


def test_the_live_stamp_is_made_once_and_kept(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "_embed", lambda text, **kw: calls.append(text) or list(PROBE_VECTOR))
    monkeypatch.setattr(db, "_embed_server_version", lambda: LIVE_VERSION)
    monkeypatch.setattr(db, "_live_stamp", None)
    real = _conftest("_REAL_WARM_LIVE_STAMP")
    real()
    real()
    assert calls == [es.PROBE_TEXT]
    assert db._cached_live_stamp() == {**_stamp(), "stamped_at": db._cached_live_stamp()["stamped_at"]}


def test_a_live_stamp_that_cannot_be_made_keeps_the_old_one_and_names_no_text(monkeypatch,
                                                                              caplog):
    real = _conftest("_REAL_WARM_LIVE_STAMP")
    old = _stamp(version="0.40.18")
    monkeypatch.setattr(db, "_live_stamp", (old, time.monotonic() - 10_000))

    def down(text, **kw):
        raise requests.ConnectionError(f"refused while sending {text}")

    monkeypatch.setattr(db, "_embed", down)
    with caplog.at_level(logging.WARNING, logger="database"):
        real()
    assert db._cached_live_stamp() is old
    assert "ConnectionError" in caplog.text and es.PROBE_TEXT not in caplog.text


def test_the_servers_version_is_read_without_following_a_redirect(monkeypatch):
    real = _conftest("_REAL_EMBED_SERVER_VERSION")
    seen = {}

    def get(url, timeout=None, allow_redirects=True):
        seen.update(url=url, allow_redirects=allow_redirects)
        r = requests.Response()
        r.status_code, r._content = 200, json.dumps({"version": " 0.40.19 "}).encode()
        return r

    monkeypatch.setattr(db.requests, "get", get)
    assert real() == "0.40.19"
    assert seen == {"url": f"{db.EMBED_BASE}/api/version", "allow_redirects": False}
    for status, body in ((302, {}), (404, {}), (200, {"version": 5}), (200, {"version": ""})):
        def answer(url, timeout=None, allow_redirects=True, s=status, b=body):
            r = requests.Response()
            r.status_code, r._content = s, json.dumps(b).encode()
            return r
        monkeypatch.setattr(db.requests, "get", answer)
        assert real() is None

    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(db.requests, "get", boom)
    assert real() is None


# -- the write guard, through the real store ---------------------------------------------


def test_the_first_write_stamps_and_another_embedder_is_refused(monkeypatch, vector_store):
    guarded = type(vector_store)(os.environ["AZ_TEST_VECTOR_DATABASE_URL"],
                                 password=os.getenv("AZ_TEST_VECTOR_DB_PASSWORD") or None,
                                 pool_size=2, stamp_provider=db._cached_live_stamp)
    try:
        monkeypatch.setattr(db, "client", guarded)
        monkeypatch.setattr(db, "_live_stamp", (_stamp(), time.monotonic()))
        monkeypatch.setattr(db, "_embed", lambda text, **kw: [0.5] * 8)
        db.add_document("c1", "First chunk text.", {"source": "a.md"})
        col = guarded.get_collection("knowledge_base")
        assert col.embedder["server_version"] == LIVE_VERSION
        monkeypatch.setattr(db, "_live_stamp", (_stamp(version="0.41.0"), time.monotonic()))
        from az_core.vector_store import EmbedderMismatchError
        # Refused before the row it replaces is dropped (_embedder_preflight):
        # the stored chunk stays, whole.
        with pytest.raises(EmbedderMismatchError):
            db.add_document("c1", "Replacement text.", {"source": "a.md"})
        with pytest.raises(EmbedderMismatchError):
            db.add_documents_batch([("c1", "Replacement text.", {"source": "a.md"}),
                                    ("c2", "Another chunk.", {"source": "a.md"})])
        got = col.get(include=["documents"])
        assert got["ids"] == ["c1"] and got["documents"] == ["First chunk text."]
    finally:
        guarded.close()


# -- settings refused by name -----------------------------------------------------------


@pytest.mark.parametrize("name, value", [
    ("EMBED_PREFIX_MODE", "Bogus-Value-77"),
    ("EMBED_STAMP_MIN_COSINE", "1.5"),
    ("EMBED_STAMP_MIN_COSINE", "Bogus-Value-77"),
])
def test_a_bad_setting_refuses_to_boot_by_name_and_never_quotes_it(name, value):
    env = {**os.environ, name: value}
    done = subprocess.run([sys.executable, "-c", "import app.database"], capture_output=True,
                          text=True, env=env, cwd=str(BACKEND), timeout=300)
    assert done.returncode != 0
    assert name in done.stderr
    assert value not in done.stderr


def test_a_good_setting_boots(monkeypatch):
    """CONTROL: the two words, any case, and the default."""
    env = {**os.environ, "EMBED_PREFIX_MODE": "NoMiC", "EMBED_STAMP_MIN_COSINE": "0.999"}
    done = subprocess.run([sys.executable, "-c",
                           "import app.database as d; print(d.EMBED_PREFIX_MODE, "
                           "d.EMBED_STAMP_MIN_COSINE)"],
                          capture_output=True, text=True, env=env, cwd=str(BACKEND), timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split()[-2:] == ["nomic", "0.999"]


# -- the migration tool reads trust as this backend does ------------------------------


@pytest.mark.parametrize("meta", [
    None, {}, {"trust": "system"}, {"trust": "curated"}, {"trust": "external"},
    {"trust": "untrusted"}, {"trust": "bogus"}, {"auto_generated": "true"},
    {"from_file": "true"}, {"auto_generated": "true", "from_file": "true"},
    {"trust": "external", "from_file": "true"}, {"auto_generated": True},
    {"from_file": "false"}, {"source": "x.md"},
])
def test_the_import_tools_trust_tier_is_derive_trust(meta):
    from az_core.vector_import import trust_tier
    assert trust_tier(meta) == derive_trust(meta)
