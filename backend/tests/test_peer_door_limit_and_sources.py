"""The peer door: a read limit per KEY, and a source check for the eval
pre-flight (2026-12-12).

THE LIMIT. /api/query-kb served keyed peers (with ECO_EXPOSE_KB on) with no
bound on how OFTEN a key could read. Every read is an embed and a search on
this box, and an asking instance that opens its peer lane to visitors passes
their load through, bounded only by caps this instance does not own. Now each
key may read PEER_READ_MAX_REQUESTS times in a sliding PEER_READ_WINDOW,
counted by the key's id (a digest, never the key, never an address), and past
that the read is 429. (A derived instance carried this since 2026-11-20; the
core did not, which is what these tests found failing.)

THE SOURCE CHECK. The eval script's pre-flight confirms every expected source
is visible before a number counts, and it read this instance's store alone.
An instance whose departments live in its peers' stores runs its answer pass
through this door, so its pre-flight could never pass. Now it asks each
enabled peer, at /api/query-kb/sources, how many chunks it holds for each
expected source this store lacks, read from what that key may already query,
and how many of those collections refuse a search.

FIX (fails on the code before):
  - a key past its limit is answered 429 by GET, by POST and at the source
    check alike (one count per key), the refusal logged without the key, and
    the store not asked
  - the count is per key, never per address
  - the store keeps a digest of the key, never the key or the address
  - the window rolls off
  - a count that cannot be taken refuses the read (503, outage words only)
  - a limit of 0 serves no read
  - the defaults the code reads are the ones .env.example documents
  - the source check answers a count per name asked and nothing else, read
    only from the global collection and the departments the key's rung may
    read, by the scorer's matcher; the names are never logged
  - the source check counts unsearchable collections, and a store that
    cannot be read is the door's 503
  - the source check refuses an over-long list or name (422), never clips
  - the asker returns the counts for exactly the names asked, and every
    failure RAISES with its reason (an older peer, a rejected key, an open
    circuit, a timeout, a malformed answer) - never an empty answer
  - the pre-flight passes when a source the hub lacks is in an enabled peer,
    names that peer, and fails when a peer cannot be read or cannot search
  - the retrieval pass says it reads the hub alone when peers are enabled
CONTROL (passes before and after):
  - under the limit a keyed read is served as before, by either method
  - an unstamped caller is refused 403, and nothing is counted
  - an unkeyed or wrongly keyed caller is the middleware's 401, and nothing
    is counted
  - with no peers enabled the pre-flight reads the hub alone, as it did
"""
import os
import re
import sys
from pathlib import Path

import pytest

import app.auth as auth
from app import peers, security, state_store
from app.routers import chat as chat_router
from tests.test_peers_pinned import PEER, PUBLIC, _capture_sends, _resolver, _response

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR / "scripts"))
import eval_retrieval as ev  # noqa: E402

KEY_A = "pk-alpha-" + "a1" * 16
KEY_B = "pk-bravo-" + "b2" * 16
URL = "/api/query-kb"
SOURCES_URL = "/api/query-kb/sources"
OUTAGE_DETAIL = "This instance's knowledge base is unavailable right now."


def _refusal(limit: int, window: int) -> str:
    return f"Too many reads with this peer key: max {limit} per {window}s. Try again later."


# --- the door's fixtures --------------------------------------------------------

# What each collection holds, by department label, for the source check.
HELD = {
    "general": [{"source": "local:handbook/welcome.md", "count": 3, "department": "general"}],
    "engineering": [{"source": "local:engineering/runbook.md", "count": 5,
                     "department": "engineering"}],
    "restricted": [{"source": "local:restricted/salaries.md", "count": 2,
                    "department": "restricted"}],
}
# The rung each department needs: engineering is at a public-to-all level,
# restricted is above every peer scope but owner.
FLOORS = {"engineering": 1, "restricted": 99}


@pytest.fixture
def door(client, monkeypatch):
    """Two keys on the door (public and all), the store recorded rather than
    searched, three departments with their floors, and every collection
    searchable."""
    monkeypatch.setattr(auth, "ECO_EXPOSE_KB", True)
    monkeypatch.setattr(auth, "PEER_KEY_SCOPES", {KEY_A: "public", KEY_B: "all"})
    asked: list = []
    read: list = []

    def similar(q, n_results, department=None):
        asked.append(q)
        return [{"text": "piece one", "source": "a.md", "score": 0.9}]

    def sources(department=None):
        read.append(department)
        return HELD.get(department, [])

    monkeypatch.setattr(chat_router, "query_similar", similar)
    monkeypatch.setattr(chat_router, "list_departments",
                        lambda: ["general", "engineering", "restricted"])
    # raising=False: on the code before these names do not exist, and the
    # tests must fail on what the door answers, not on the patch.
    monkeypatch.setattr(chat_router, "list_sources", sources, raising=False)
    monkeypatch.setattr(chat_router, "departments_unsearchable", lambda depts: [],
                        raising=False)
    import app.rag_config as rc
    monkeypatch.setattr(rc, "department_min_level", lambda d: FLOORS.get(d, 99))
    return client, asked, read


def _limit(monkeypatch, n, window=60):
    # raising=False: on the code before these names do not exist, and the
    # test must fail on what the door answers, not on the patch.
    monkeypatch.setattr(security, "PEER_READ_MAX_REQUESTS", n, raising=False)
    monkeypatch.setattr(security, "PEER_READ_WINDOW", window, raising=False)


def _get(client, key, q="the question", **headers):
    return client.get(URL, params={"q": q}, headers={"X-Peer-Key": key, **headers})


def _post(client, key, q="the question"):
    return client.post(URL, json={"q": q}, headers={"X-Peer-Key": key})


def _check(client, key, names):
    return client.post(SOURCES_URL, json={"sources": names}, headers={"X-Peer-Key": key})


# --- the limit ------------------------------------------------------------------

def test_fix_a_key_past_its_limit_is_refused_by_either_method_and_at_the_check(
        door, monkeypatch):
    client, asked, read = door
    _limit(monkeypatch, 3)
    logged: list = []
    monkeypatch.setattr("app.logger.log",
                        lambda *a, **kw: logged.append((a[0] if a else None, kw)))
    assert [_get(client, KEY_A).status_code, _post(client, KEY_A).status_code,
            _check(client, KEY_A, ["welcome.md"]).status_code] == [200, 200, 200]
    over = [_get(client, KEY_A), _post(client, KEY_A), _check(client, KEY_A, ["welcome.md"])]
    assert [r.status_code for r in over] == [429, 429, 429]
    assert all(r.json() == {"detail": _refusal(3, 60)} for r in over)
    assert len(asked) == 2 and read == ["general"]
    refusals = [kw for event, kw in logged if event == "peer_read_rate_limited"]
    assert len(refusals) == 3 and all(kw.get("scope") == "public" for kw in refusals)
    assert KEY_A not in repr(logged)


def test_fix_the_count_is_per_key_never_per_address(door, monkeypatch):
    client, _, _ = door
    _limit(monkeypatch, 2)
    assert [_get(client, KEY_A).status_code for _ in range(2)] == [200, 200]
    assert _get(client, KEY_A).status_code == 429
    assert _get(client, KEY_B).status_code == 200
    for claimed in ({"X-Real-IP": "198.51.100.7"}, {"X-Forwarded-For": "203.0.113.9"}):
        assert _get(client, KEY_A, **claimed).status_code == 429


def test_fix_the_store_keeps_a_digest_never_the_key(door):
    client, _, _ = door
    assert _get(client, KEY_A).status_code == 200
    assert _post(client, KEY_B).status_code == 200
    counted = state_store.keys("peer_read:")
    assert len(counted) == 2, counted
    assert counted == sorted(f"peer_read:{auth.peer_key_id(k)}" for k in (KEY_A, KEY_B)) or \
        set(counted) == {f"peer_read:{auth.peer_key_id(k)}" for k in (KEY_A, KEY_B)}
    held = repr(counted) + repr([state_store.get(k) for k in state_store.keys()])
    for secret in (KEY_A, KEY_B, "testclient"):
        assert secret not in held


def test_fix_the_window_rolls_off(door, monkeypatch):
    client, _, _ = door
    _limit(monkeypatch, 2, window=60)
    base = 1_900_000_000.0
    monkeypatch.setattr(state_store, "_now", lambda: base)
    assert [_get(client, KEY_A).status_code for _ in range(3)] == [200, 200, 429]
    monkeypatch.setattr(state_store, "_now", lambda: base + 61)
    assert _get(client, KEY_A).status_code == 200


def test_fix_a_count_that_cannot_be_taken_refuses_the_read(door, monkeypatch):
    client, asked, read = door

    def _broken(*a, **kw):
        raise RuntimeError("database is locked at /srv/internal/path.db")

    monkeypatch.setattr(state_store, "bump_window", _broken)
    for r in (_get(client, KEY_A), _check(client, KEY_A, ["welcome.md"])):
        assert r.status_code == 503, r.text
        assert r.json() == {"detail": OUTAGE_DETAIL}
    assert asked == [] and read == []


def test_fix_a_limit_of_zero_serves_no_read(door, monkeypatch):
    client, asked, _ = door
    _limit(monkeypatch, 0)
    assert _get(client, KEY_A).status_code == 429
    assert asked == []


def test_fix_the_defaults_are_the_documented_ones():
    example = (BACKEND_DIR.parent / ".env.example").read_text(encoding="utf-8")
    documented = dict(re.findall(r"^(PEER_READ_MAX_REQUESTS|PEER_READ_WINDOW)=(\d+)\s*$",
                                 example, re.MULTILINE))
    assert documented == {"PEER_READ_MAX_REQUESTS": "120", "PEER_READ_WINDOW": "60"}
    assert getattr(security, "PEER_READ_MAX_REQUESTS", None) == 120
    assert getattr(security, "PEER_READ_WINDOW", None) == 60


def test_control_under_the_limit_a_read_is_served_as_before(door):
    client, asked, _ = door
    for r in (_get(client, KEY_A), _post(client, KEY_A), _get(client, KEY_B)):
        assert r.status_code == 200, r.text
        assert r.json() == {"results": [{"text": "piece one", "source": "a.md", "score": 0.9}]}
    assert asked == ["the question"] * 3


def test_control_an_unstamped_caller_is_refused_and_not_counted(door, monkeypatch):
    client, asked, _ = door
    monkeypatch.setattr(auth, "ECO_EXPOSE_KB", False)
    r = _get(client, KEY_A)
    assert r.status_code == 403 and "not enabled" in r.json()["detail"]
    assert state_store.keys("peer_read:") == [] and asked == []


def test_control_a_wrong_or_missing_key_is_401_and_not_counted(door):
    client, asked, _ = door
    assert _get(client, "not-a-key").status_code == 401
    assert client.get(URL, params={"q": "x"}).status_code == 401
    assert state_store.keys("peer_read:") == [] and asked == []


def test_fix_the_check_meets_the_reads_gate(door, monkeypatch):
    """The source check is behind the same gate as the read: a wrong or
    missing key is the middleware's 401, an unstamped caller the route's 403,
    and none of them is counted or reads the store."""
    client, _, read = door
    assert _check(client, "not-a-key", ["welcome.md"]).status_code == 401
    assert client.post(SOURCES_URL, json={"sources": ["welcome.md"]}).status_code == 401
    monkeypatch.setattr(auth, "ECO_EXPOSE_KB", False)
    r = _check(client, KEY_A, ["welcome.md"])
    assert r.status_code == 403 and "not enabled" in r.json()["detail"]
    assert state_store.keys("peer_read:") == [] and read == []


# --- the source check -------------------------------------------------------------

def test_fix_the_check_counts_only_what_the_keys_rung_may_read(door):
    """A public key reads the global collection alone; an all key adds the
    departments at its rung and never one above it. Each answer holds a count
    for exactly the names asked."""
    client, _, read = door
    names = ["handbook/welcome.md", "engineering/runbook.md", "restricted/salaries.md",
             "never-ingested.md"]
    pub = _check(client, KEY_A, names)
    assert pub.status_code == 200, pub.text
    # `corpus`, the fingerprint of what the key may read (2026-12-13), is
    # pinned in tests/test_federated_corpus_stamp.py.
    assert {k: v for k, v in pub.json().items() if k != "corpus"} == {
        "counts": {"handbook/welcome.md": 3, "engineering/runbook.md": 0,
                   "restricted/salaries.md": 0, "never-ingested.md": 0},
        "unsearchable": 0}
    assert read == ["general"]
    read.clear()
    full = _check(client, KEY_B, names)
    assert full.json()["counts"] == {"handbook/welcome.md": 3, "engineering/runbook.md": 5,
                                     "restricted/salaries.md": 0, "never-ingested.md": 0}
    assert read == ["general", "engineering"]          # restricted never opened


def test_fix_the_check_matches_by_the_scorers_rule(door):
    """A bare file name matches its path; the same name in a different folder
    does not (eval_runner._source_matches), and names are read lowercased."""
    client, _, _ = door
    r = _check(client, KEY_B, ["WELCOME.md", "other/welcome.md", "runbook.md"])
    assert r.json()["counts"] == {"welcome.md": 3, "other/welcome.md": 0, "runbook.md": 5}


def test_fix_the_check_names_nothing_in_its_log(door, monkeypatch):
    client, _, _ = door
    logged: list = []
    monkeypatch.setattr(chat_router, "log",
                        lambda *a, **kw: logged.append((a[0] if a else None, kw)))
    assert _check(client, KEY_B, ["engineering/runbook.md", "secret-plan.md"]).status_code == 200
    (event, kw), = [x for x in logged if x[0] == "peer_sources_checked"]
    assert kw["asked"] == 2 and kw["found"] == 1 and kw["unsearchable"] == 0
    assert "runbook" not in repr(logged) and "secret-plan" not in repr(logged)


def test_fix_the_check_counts_unsearchable_collections(door, monkeypatch):
    client, _, _ = door
    monkeypatch.setattr(chat_router, "departments_unsearchable",
                        lambda depts: [d for d in depts if d == "engineering"])
    assert _check(client, KEY_A, ["welcome.md"]).json()["unsearchable"] == 0
    assert _check(client, KEY_B, ["welcome.md"]).json()["unsearchable"] == 1


def test_fix_a_store_that_cannot_be_read_is_the_doors_503(door, monkeypatch):
    client, _, _ = door

    def _down(department=None):
        raise RuntimeError("connection refused at 10.0.0.5:5432")

    monkeypatch.setattr(chat_router, "list_sources", _down)
    r = _check(client, KEY_A, ["welcome.md"])
    assert r.status_code == 503 and r.json() == {"detail": OUTAGE_DETAIL}


def test_fix_the_check_refuses_an_over_long_list_or_name(door):
    client, _, read = door
    too_many = [f"doc{i}.md" for i in range(chat_router.PEER_SOURCE_CHECK_MAX + 1)]
    assert _check(client, KEY_A, too_many).status_code == 422
    assert _check(client, KEY_A, ["x" * (chat_router.PEER_SOURCE_NAME_MAX + 1)]).status_code == 422
    assert _check(client, KEY_A, too_many[:-1]).status_code == 200      # at the bound: served
    assert read == ["general"]


# --- the asker ----------------------------------------------------------------------

@pytest.fixture
def closed_circuit(monkeypatch):
    monkeypatch.setattr(peers, "_circuit_open", lambda peer_id: False)
    writes: list = []
    monkeypatch.setattr(peers, "_record_success", lambda *a: writes.append(a))
    monkeypatch.setattr(peers, "_record_failure", lambda *a: writes.append(a))
    return writes


def test_fix_the_asker_posts_the_names_and_returns_their_counts(monkeypatch, closed_circuit):
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})
    sent = _capture_sends(monkeypatch, route=lambda req: _response(
        status=200, payload={"counts": {"a.md": 4, "b.md": 0, "extra.md": 9, "c.md": True},
                             "unsearchable": 0}))
    got = peers.check_peer_sources(PEER, ["a.md", "b.md", "c.md"])
    # no `corpus` in the answer (a peer older than 2026-12-13) reads as None
    assert got == {"counts": {"a.md": 4, "b.md": 0, "c.md": 0}, "unsearchable": 0,
                   "corpus": None}
    (_, req), = sent
    assert req.method == "POST" and req.url.endswith("/api/query-kb/sources")
    assert "a.md" not in req.url
    assert closed_circuit == []                     # the breaker is never written


@pytest.mark.parametrize("status,words", [
    (404, "older version"), (405, "older version"), (401, "rejected this instance"),
    (403, "rejected this instance"), (429, "HTTP 429"), (503, "HTTP 503")])
def test_fix_every_failed_answer_raises_with_its_reason(monkeypatch, closed_circuit, status, words):
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})
    _capture_sends(monkeypatch, route=lambda req: _response(
        status=status, payload={"detail": "echo of a.md"}))
    with pytest.raises(peers.PeerSourceCheckFailed) as e:
        peers.check_peer_sources(PEER, ["a.md"])
    assert words in str(e.value) and "a.md" not in str(e.value)
    assert closed_circuit == []


@pytest.mark.parametrize("payload", [["a.md"], {"counts": [], "unsearchable": 0},
                                     {"counts": {}, "unsearchable": "0"},
                                     {"counts": {}, "unsearchable": True}, {"counts": {}}])
def test_fix_a_malformed_answer_raises(monkeypatch, closed_circuit, payload):
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})
    _capture_sends(monkeypatch, route=lambda req: _response(status=200, payload=payload))
    with pytest.raises(peers.PeerSourceCheckFailed, match="shape"):
        peers.check_peer_sources(PEER, ["a.md"])


def test_fix_an_open_circuit_fails_without_asking(monkeypatch):
    monkeypatch.setattr(peers, "_circuit_open", lambda peer_id: True)
    sent = _capture_sends(monkeypatch, route=lambda req: _response(status=200, payload={}))
    with pytest.raises(peers.PeerSourceCheckFailed, match="circuit is open"):
        peers.check_peer_sources(PEER, ["a.md"])
    assert sent == []


def test_fix_a_timeout_raises(monkeypatch, closed_circuit):
    import requests
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})

    def _slow(req):
        raise requests.exceptions.ReadTimeout("read timed out for http://peer/?a.md")

    _capture_sends(monkeypatch, route=_slow)
    with pytest.raises(peers.PeerSourceCheckFailed) as e:
        peers.check_peer_sources(PEER, ["a.md"], timeout=3)
    assert "timed out after 3s" in str(e.value) and "a.md" not in str(e.value)


# --- the pre-flight -------------------------------------------------------------------

class _Col:
    name = "knowledge_base"

    def count(self):
        return 1

    def get(self, limit=None, include=None):
        return {"embeddings": [[0.0] * 4]}

    def query(self, query_embeddings=None, n_results=None):
        return {"ids": [["x"]]}


class _Client:
    def list_collections(self):
        return [_Col()]


def _q(expected):
    return type("Q", (), {"expected_source": expected})()


@pytest.fixture
def hub(monkeypatch):
    """The hub holds handbook/welcome.md; its one collection searches."""
    import app.database as dbmod
    monkeypatch.setattr(dbmod, "client", _Client())
    monkeypatch.setattr(ev, "list_sources", lambda department=None: [
        {"source": "local:handbook/welcome.md", "department": "general", "count": 2}])
    monkeypatch.setattr(ev, "RETIRED_SOURCES", {})


def _peers(monkeypatch, listed, answers):
    """`listed` enabled peers; `answers` maps a peer name to what
    check_peer_sources returns or raises for it."""
    monkeypatch.setattr(peers, "get_peers", lambda: listed)
    asked: list = []

    def fake(peer, names, timeout=None):
        asked.append((peer["name"], list(names)))
        a = answers[peer["name"]]
        if isinstance(a, Exception):
            raise a
        return {"counts": {n: a.get(n, 0) for n in names}, "unsearchable": a.get("_broken", 0)}

    monkeypatch.setattr(peers, "check_peer_sources", fake, raising=False)
    return asked


ENG = {"id": "e", "name": "engineering", "url": "http://e.example", "enabled": True}
SUP = {"id": "s", "name": "support", "url": "http://s.example", "enabled": True}
OFF = {"id": "o", "name": "retired-peer", "url": "http://o.example", "enabled": False}


def test_fix_with_use_peers_a_source_in_an_enabled_peer_passes_and_is_named(hub, monkeypatch, capsys):
    asked = _peers(monkeypatch, [ENG, SUP, OFF],
                   {"engineering": {"engineering/runbook.md": 5}, "support": {}})
    qs = [_q("local:handbook/welcome.md"), _q("local:engineering/runbook.md")]
    assert ev.preflight(qs, use_peers=True) is True
    out = capsys.readouterr().out
    assert re.search(r"OK +engineering/runbook\.md +chunks=5 +peer=engineering", out), out
    assert "every expected source is visible, here or in an enabled peer." in out
    # only the enabled peers, asked only for what the hub lacks
    assert asked == [("engineering", ["engineering/runbook.md"]),
                     ("support", ["engineering/runbook.md"])]


def test_control_a_source_in_no_store_still_fails(hub, monkeypatch, capsys):
    _peers(monkeypatch, [ENG], {"engineering": {}})
    assert ev.preflight([_q("local:never-ingested.md")]) is False
    assert "MISSING never-ingested.md" in capsys.readouterr().out


def test_fix_with_use_peers_a_peer_that_cannot_be_read_fails_the_preflight(hub, monkeypatch, capsys):
    _peers(monkeypatch, [ENG, SUP], {
        "engineering": {"engineering/runbook.md": 5},
        "support": peers.PeerSourceCheckFailed("it does not serve the source check (HTTP 404): "
                                               "an older version, upgrade it")})
    assert ev.preflight([_q("local:engineering/runbook.md")], use_peers=True) is False
    out = capsys.readouterr().out
    assert "PEER    peer support: it does not serve the source check (HTTP 404)" in out
    assert "PRE-FLIGHT FAILED: 1 peer(s)" in out


def test_fix_with_use_peers_a_peer_that_cannot_search_fails_the_preflight(hub, monkeypatch, capsys):
    """Asked even when the hub holds every source: an answer pass run with
    --use-peers asks the peer either way, and a peer that cannot search drops
    out silently."""
    asked = _peers(monkeypatch, [ENG], {"engineering": {"_broken": 1}})
    assert ev.preflight([_q("local:handbook/welcome.md")], use_peers=True) is False
    assert "peer engineering: 1 collection(s) refuse a search" in capsys.readouterr().out
    assert asked == [("engineering", [])]


def test_control_with_no_peers_enabled_the_preflight_reads_the_hub_alone(hub, monkeypatch, capsys):
    asked = _peers(monkeypatch, [OFF], {})
    assert ev.preflight([_q("local:handbook/welcome.md")]) is True
    out = capsys.readouterr().out
    assert asked == [] and "enabled peer" not in out
    assert ev.preflight([_q("local:engineering/runbook.md")]) is False


# --- the pre-flight asks peers only when the answer pass does (--use-peers) ------------
# The script's answer pass asked no peer (run_answers left _run_eval_job's use_peers at
# False) while the pre-flight counted any enabled peer's copy, so a source only a peer
# held read OK and the run could not see it (found 2026-12-12 night, by the two twin
# ports). One flag now drives both: --use-peers, the in-app run's use_peers.

def test_fix_without_use_peers_a_source_only_a_peer_holds_is_missing(hub, monkeypatch, capsys):
    asked = _peers(monkeypatch, [ENG], {"engineering": {"engineering/runbook.md": 5}})
    assert ev.preflight([_q("local:engineering/runbook.md")]) is False
    assert "MISSING engineering/runbook.md" in capsys.readouterr().out
    assert asked == []


def test_fix_without_use_peers_the_failure_names_the_peers_not_asked(hub, monkeypatch, capsys):
    _peers(monkeypatch, [ENG, SUP, OFF], {"engineering": {}, "support": {}})
    assert ev.preflight([_q("local:engineering/runbook.md")]) is False
    assert "not asked: the 2 enabled peer(s)" in capsys.readouterr().out


def test_fix_without_use_peers_a_peer_that_cannot_search_is_not_asked(hub, monkeypatch, capsys):
    asked = _peers(monkeypatch, [ENG], {"engineering": {"_broken": 1}})
    assert ev.preflight([_q("local:handbook/welcome.md")]) is True
    out = capsys.readouterr().out
    assert asked == [] and "PEER" not in out
    assert "every expected source is visible." in out


def _main(monkeypatch, argv):
    """main() with its pre-flight and passes stubbed: what each was handed."""
    seen: dict = {}
    monkeypatch.setattr(sys, "argv", ["eval_retrieval.py", *argv])
    monkeypatch.setattr(ev, "fetch_questions", lambda: [_q("local:handbook/welcome.md")])

    def pre(qs, use_peers=False):
        seen["preflight"] = use_peers
        return True

    def answers(qs, n, label="", use_peers=False):
        seen["answers"] = use_peers
        return None

    monkeypatch.setattr(ev, "preflight", pre)
    monkeypatch.setattr(ev, "run_answers", answers)
    monkeypatch.setattr(ev, "run_cohort", lambda *a, **kw: seen.update(cohort=True))
    return ev.main(), seen


def test_fix_use_peers_reaches_the_preflight_and_the_answer_pass(monkeypatch):
    rc, seen = _main(monkeypatch, ["--answers", "--use-peers"])
    assert seen == {"preflight": True, "answers": True}
    assert rc == 2                                  # the stub pass returned nothing


def test_control_without_the_flag_both_read_this_instance_alone(monkeypatch):
    _, seen = _main(monkeypatch, ["--answers"])
    assert seen == {"preflight": False, "answers": False}


def test_fix_use_peers_without_answers_is_refused(monkeypatch, capsys):
    rc, seen = _main(monkeypatch, ["--use-peers"])
    assert rc == 2 and seen == {}
    assert "--use-peers applies to the answer pass" in capsys.readouterr().out


def test_fix_the_answer_pass_hands_use_peers_to_the_runner(monkeypatch):
    import app.config as cfg
    import app.eval_runner as er
    import app.providers as prov
    got: dict = {}

    class _Stop(Exception):
        pass

    def job(*a, **kw):
        got["use_peers"] = kw.get("use_peers", a[7] if len(a) > 7 else False)
        raise _Stop()

    monkeypatch.setattr(er, "_run_eval_job", job)
    monkeypatch.setattr(cfg, "get_config", lambda key, default=None: "")
    monkeypatch.setattr(prov, "_provider_for_model", lambda m: m)   # writer and judge differ
    q = type("Q", (), {"id": 1, "question": "q", "category": "c", "notes": "",
                       "expected_source": "local:a.md", "as_level": None, "holdout": 0})()
    for flag in (True, False):
        with pytest.raises(_Stop):
            ev.run_answers([q], 5, use_peers=flag)
        assert got["use_peers"] is flag


def test_fix_a_401_also_names_a_peer_older_than_the_check(monkeypatch, closed_circuit):
    """An older peer's key gate names /api/query-kb alone, so the new path meets its
    sign-in wall and answers 401: the reason must not blame the key alone."""
    _resolver(monkeypatch, {"peer.example.com": [PUBLIC]})
    _capture_sends(monkeypatch, route=lambda req: _response(status=401, payload={}))
    with pytest.raises(peers.PeerSourceCheckFailed) as e:
        peers.check_peer_sources(PEER, ["a.md"])
    assert "rejected this instance" in str(e.value)
    assert "predates the source check" in str(e.value)


def _drive_cohort_to_its_first_question(monkeypatch, listed):
    """Run the retrieval pass until its first retrieve, which reports an
    outage, so the pass prints what comes before its loop and aborts."""
    import app.rerank as rr
    from app.database import RetrievalUnavailable
    monkeypatch.setattr(peers, "get_peers", lambda: listed)
    monkeypatch.setattr(rr, "status", lambda: {"enabled": False, "loaded": False,
                                               "model": "m", "error": None})
    monkeypatch.setattr(rr, "rerank", rr.rerank)          # restored after the test

    def _down(*a, **kw):
        raise RetrievalUnavailable("fixture: the index is down")

    monkeypatch.setattr(ev, "retrieve", _down)
    q = type("Q", (), {"question": "q", "category": "c", "expected_source": "local:a.md"})()
    assert ev.run_cohort([q], top_k=5, misses_only=False) is None


def test_fix_the_retrieval_pass_says_it_reads_the_hub_alone(monkeypatch, capsys):
    """The NOTE comes before the RUN header, so a parser of the RUN section
    reads what it always read."""
    _drive_cohort_to_its_first_question(monkeypatch, [ENG, SUP, OFF])
    out = capsys.readouterr().out
    note = out.find("NOTE: this retrieval pass reads this instance's own store alone")
    assert note != -1, out
    assert "the 2 enabled peer(s) are not asked" in out
    assert note < out.find("=== RUN")


def test_control_with_no_peers_the_retrieval_pass_says_nothing_new(monkeypatch, capsys):
    _drive_cohort_to_its_first_question(monkeypatch, [OFF])
    out = capsys.readouterr().out
    assert "NOTE:" not in out and "=== RUN" in out
