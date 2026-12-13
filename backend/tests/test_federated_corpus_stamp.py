"""A run that asks the peers stamps the corpus it measured, theirs included (2026-12-13).

The eval stamps each run with a corpus fingerprint, so two runs that measured
different corpora never read as one (the trust panel bands only runs that share
it). The stamp read this instance's store alone. On an instance whose
departments live in its peers, a run with use_peers measures the peers' stores
too, so a peer's corpus could change while two runs kept one stamp and banded
together.

Now:
- the peer door's source check also answers `corpus`, the fingerprint of what
  the asking key may read there (database.fingerprint_of, the hub's own hash);
- the asker reads it back, by its exact shape or not at all;
- a run with use_peers folds every enabled peer's fingerprint into its stamp
  (peers.federated_corpus_fingerprint), the shape unchanged; a peer that cannot
  say makes the stamp "unavailable:<why>";
- the panel bands no run whose corpus stamp carries no digest: two runs that
  could not identify their corpus are not one corpus.

The FIX tests fail on the code before this change; the CONTROL tests pass on both.
"""
import hashlib
import json
import logging
import re

import pytest

import app.peers as peers
import app.trust_panel as tp
from app.db import get_session
from app.models import EvalResult
from tests.test_peer_door_limit_and_sources import (  # noqa: F401 - fixtures
    HELD, KEY_A, KEY_B, _check, closed_circuit, door)
from tests.test_peers_pinned import PEER, PUBLIC, _capture_sends, _resolver, _response
from tests.test_trust_panel import _ensure_questions, _seed_mixed_run, _seed_uniform_run

HUB = "src=2;chunks=9;sha=aaaaaaaaaaaa"
FP_ENG = "src=19;chunks=300;sha=111111111111"
FP_SUP = "src=9;chunks=80;sha=222222222222"
# The shape and the hash, pinned here rather than imported, so the CONTROLs run
# on the code before this change too.
SHAPE = re.compile(r"^src=([0-9]+);chunks=([0-9]+);sha=([0-9a-f]{12})$")


def fingerprint_of(listing):
    triples = sorted((s["source"], s["department"], s["count"]) for s in listing)
    digest = hashlib.sha256(json.dumps(triples, ensure_ascii=False, separators=(",", ":"))
                            .encode("utf-8")).hexdigest()[:12]
    return f"src={len(triples)};chunks={sum(t[2] for t in triples)};sha={digest}"


# --- the door ---------------------------------------------------------------------

def test_fix_the_check_answers_the_fingerprint_of_what_the_key_may_read(door):
    client, _, _ = door
    pub = _check(client, KEY_A, [])
    assert pub.status_code == 200, pub.text
    assert pub.json().get("corpus") == fingerprint_of(HELD["general"])
    full = _check(client, KEY_B, [])
    assert full.json().get("corpus") == fingerprint_of(HELD["general"] + HELD["engineering"])
    # the restricted department, above every peer rung, is never in it
    assert full.json()["corpus"] != fingerprint_of(
        HELD["general"] + HELD["engineering"] + HELD["restricted"])


def test_fix_the_fingerprint_names_nothing(door):
    client, _, _ = door
    fp = _check(client, KEY_B, ["runbook.md"]).json().get("corpus") or ""
    assert SHAPE.match(fp)
    for word in ("welcome", "runbook", "handbook", "engineering", "general"):
        assert word not in fp


def test_control_the_hubs_own_fingerprint_is_the_same_hash(monkeypatch):
    """corpus_fingerprint() now calls fingerprint_of; its value for a listing is
    the one it always gave (the stamps already stored stay comparable)."""
    import app.database as database
    listing = [{"source": "b.md", "department": "general", "count": 4},
               {"source": "a.md", "department": "sales", "count": 2}]
    monkeypatch.setattr(database, "list_sources", lambda: listing)
    assert database.corpus_fingerprint() == fingerprint_of(listing)


# --- the asker --------------------------------------------------------------------

@pytest.mark.parametrize("sent,read", [
    (FP_ENG, FP_ENG),
    (None, None),                                         # a peer older than it
    ("src=1;chunks=2;sha=<script>", None),                # any other shape
    (FP_ENG + ";names=welcome.md", None),
    (12, None),
])
def test_fix_the_asker_reads_the_fingerprint_by_its_shape_or_not_at_all(
        monkeypatch, closed_circuit, sent, read):
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})
    payload = {"counts": {}, "unsearchable": 0}
    if sent is not None:
        payload["corpus"] = sent
    _capture_sends(monkeypatch, route=lambda req: _response(status=200, payload=payload))
    got = peers.check_peer_sources(PEER, [])
    assert got.get("corpus", "missing") == read


# --- the run's stamp ----------------------------------------------------------------

def _answers(monkeypatch, by_id):
    """Each peer's source check answers by its id: a fingerprint, None, or an
    exception to raise."""
    asked = []

    def fake(peer, names, timeout=None):
        asked.append((peer["id"], list(names)))
        got = by_id[peer["id"]]
        if isinstance(got, Exception):
            raise got
        return {"counts": {}, "unsearchable": 0, "corpus": got}

    monkeypatch.setattr(peers, "check_peer_sources", fake)
    return asked


ENG = {"id": "eng", "name": "Engineering", "url": "https://eng.example.com", "enabled": True}
SUP = {"id": "sup", "name": "Support", "url": "https://sup.example.com", "enabled": True}


def test_fix_a_peers_corpus_that_changed_moves_the_stamp(monkeypatch):
    _answers(monkeypatch, {"eng": FP_ENG, "sup": FP_SUP})
    before = peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
    _answers(monkeypatch, {"eng": "src=19;chunks=301;sha=333333333333", "sup": FP_SUP})
    after = peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
    assert before != after
    assert before != HUB


def test_fix_the_stamp_keeps_its_shape_with_the_counts_summed(monkeypatch):
    asked = _answers(monkeypatch, {"eng": FP_ENG, "sup": FP_SUP})
    fp = peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
    m = SHAPE.match(fp)
    assert m and (int(m.group(1)), int(m.group(2))) == (2 + 19 + 9, 9 + 300 + 80)
    assert asked == [("eng", []), ("sup", [])]            # no source name is sent
    assert tp._short_fp(fp) is not None                    # the panel reads its digest


def test_fix_the_peers_listed_order_does_not_move_it(monkeypatch):
    _answers(monkeypatch, {"eng": FP_ENG, "sup": FP_SUP})
    assert (peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
            == peers.federated_corpus_fingerprint(HUB, [SUP, ENG]))


def test_fix_a_peer_that_cannot_be_asked_makes_it_unavailable(monkeypatch, caplog):
    _answers(monkeypatch, {"eng": FP_ENG,
                           "sup": peers.PeerSourceCheckFailed("timed out after 8s")})
    with caplog.at_level(logging.WARNING, logger="app.peers"):
        fp = peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
    assert fp == "unavailable:PeerSourceCheckFailed"
    assert "sup" in caplog.text and "timed out" in caplog.text
    assert "sup.example.com" not in caplog.text


def test_fix_a_peer_that_reports_no_fingerprint_makes_it_unavailable(monkeypatch):
    _answers(monkeypatch, {"eng": FP_ENG, "sup": None})
    assert (peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
            == "unavailable:PeerCorpusUnreported")


def test_fix_any_other_error_is_unavailable_and_never_raises(monkeypatch):
    _answers(monkeypatch, {"eng": RuntimeError("boom"), "sup": FP_SUP})
    assert (peers.federated_corpus_fingerprint(HUB, [ENG, SUP])
            == "unavailable:PeerSourceCheckFailed")


def test_fix_with_no_peers_the_stamp_is_the_hubs(monkeypatch):
    asked = _answers(monkeypatch, {})
    assert peers.federated_corpus_fingerprint(HUB, []) == HUB
    assert asked == []


def test_fix_a_hub_that_cannot_say_stays_unavailable_and_asks_no_peer(monkeypatch):
    asked = _answers(monkeypatch, {"eng": FP_ENG})
    assert (peers.federated_corpus_fingerprint("unavailable:OperationalError", [ENG])
            == "unavailable:OperationalError")
    assert asked == []


def _run(monkeypatch, run_id, use_peers):
    import app.eval_runner as runner
    monkeypatch.setattr("app.database.corpus_fingerprint", lambda: HUB)
    monkeypatch.setattr("app.rerank.retrieve", lambda q, top_k=None, user_level=None: [])
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(runner, "_peer_pieces", lambda query, as_level: [])
    monkeypatch.setattr(peers, "get_peers",
                        lambda: [ENG, SUP, {**SUP, "id": "off", "enabled": False}])
    asked = _answers(monkeypatch, {"eng": FP_ENG, "sup": FP_SUP})
    questions = [{"id": i, "question": f"q{i}", "category": "general",
                  "expected_source": None, "notes": "n", "as_level": None}
                 for i in (1, 2)]
    try:
        runner._run_eval_job(run_id, "2026-12-13T00:00:00", questions, model="m",
                             use_rag=True, n_results=5, retrieval_only=True,
                             use_peers=use_peers)
        with get_session() as db:
            stamps = {r.corpus_fingerprint for r in db.query(EvalResult)
                      .filter(EvalResult.run_id == run_id).all()}
    finally:
        with get_session() as db:
            db.query(EvalResult).filter(EvalResult.run_id == run_id).delete()
    return stamps, asked


def test_fix_a_run_with_use_peers_stamps_the_peers_too(monkeypatch):
    stamps, asked = _run(monkeypatch, "fed-stamp-peers", use_peers=True)
    assert stamps == {peers.federated_corpus_fingerprint(HUB, [ENG, SUP])}
    assert HUB not in stamps
    assert {pid for pid, _ in asked} == {"eng", "sup"}     # every enabled peer, no other


def test_control_a_run_without_peers_stamps_the_hub_alone_and_asks_none(monkeypatch):
    stamps, asked = _run(monkeypatch, "fed-stamp-hub", use_peers=False)
    assert stamps == {HUB}
    assert asked == []


# --- the panel ----------------------------------------------------------------------

def _two_runs(corpus):
    tp.clear_trust_cache()
    with get_session() as db:
        db.query(EvalResult).delete()
        n_other, n_honesty = _ensure_questions(db)
        _seed_uniform_run(db, "run-a", "2026-12-13T01:00:00", n_other, n_honesty)
        _seed_mixed_run(db, "run-b", "2026-12-13T02:00:00", n_other)
        db.flush()
        if corpus is not None:
            db.query(EvalResult).update({"corpus_fingerprint": corpus})
    return tp.derive_trust_panel(admin=False)


def test_fix_two_runs_that_could_not_identify_their_corpus_never_band(client):
    out = _two_runs("unavailable:PeerSourceCheckFailed")
    assert (out["correctness"]["low"], out["correctness"]["high"],
            out["correctness"]["runs"]) == (66.7, 66.7, 1)


def test_control_two_runs_on_one_identified_corpus_still_band(client):
    out = _two_runs(None)                                   # the seeds' own digest
    assert (out["correctness"]["low"], out["correctness"]["high"],
            out["correctness"]["runs"]) == (66.7, 100.0, 2)
