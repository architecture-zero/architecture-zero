"""The peer lane's three host settings (2026-12-01): the count asked of each
peer, the wait on each peer, and a key per peer.

  - PEER_QUERY_N (default 8): how many pieces each peer is asked for. The chat
    lane and the eval lane both ask with it.
  - PEER_TIMEOUT_SECONDS (default 10): how long a peer is waited on - the
    connection and each read, and twice it for the whole answer.
  - key_env on a peer row: the PEER_KEY_<PEER> variable whose value is sent to
    that peer in place of the shared PEER_API_KEY. Only a name with the
    PEER_KEY_ prefix is ever read. Any other is refused by name, at the
    registry's door and at the read, and its value is never read or sent.

FIX (each fails on the code before this change):
  - both numbers come from the environment, and a request carries them; the
    whole answer is still waited on for twice the wait
  - a value that is not a number, or a wait under 1 second, refuses the boot
    by the variable's name and never quotes the value
  - a row's key_env is sent in place of the shared key; a name outside the
    prefix is never read and nothing is sent, and the log names it by name
    only; a PEER_KEY_ name that is unset sends nothing either
  - a peer that refuses the key is recorded as a key fault naming the variable
  - the registry's door stores a key_env and refuses one outside the prefix
    or not shaped like a variable's name
  - the chat lane and the eval lane ask with PEER_QUERY_N
  - after the branch's security read (the same day; these fail on its first
    commit): a key_env that is not a string is refused by its type and the
    request goes on with no key; the key fault names both sides (the key
    here, the peer's PEER_KEYS scope or serving switch there); a POST over a
    registered row keeps its key_env unless it says otherwise
CONTROL (true before and after):
  - unset, the count is 8 and the wait is 10, as always
  - a row without key_env carries the shared PEER_API_KEY, and none when the
    shared key is unset; a key_env of None is the shared key
"""
import importlib.util
import io
import json
import os
import re
import socket
import time
from unittest.mock import patch

import pytest
import requests
import requests.adapters

from app import peers

PUBLIC = "93.184.216.34"
OWNER_PW = "AdminPass1"          # conftest's Owner
PEER = {"id": "p1", "name": "Peer One", "url": "https://peer.example.com"}
# A value nobody would type, to prove a refusal does not quote what it read.
PROVIDER_VALUE = "zq-provider-value-7311"


def _fresh_peers():
    """app/peers.py executed again as a module of its own, so the settings it
    reads at import are read from the environment as it is now - what a boot
    with that environment reads. app.peers itself is left alone: every other
    module holds its names."""
    spec = importlib.util.spec_from_file_location("peers_settings_probe", peers.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wire(monkeypatch, module, status=200, payload=None):
    """A resolvable public peer, the breaker closed and its recorders
    observed, and the HTTP adapter's send replaced one level down, so the
    pinned adapter's own logic runs and each request and its send arguments
    can be read. Returns (sent, successes, failures)."""
    monkeypatch.setattr(module, "_circuit_open", lambda peer_id: False)
    successes: list = []
    failures: list = []
    monkeypatch.setattr(module, "_record_success", lambda *a: successes.append(a))
    monkeypatch.setattr(module, "_record_failure", lambda *a: failures.append(a))
    monkeypatch.setattr(module.socket, "getaddrinfo",
                        lambda host, port, *a, **k: [(None, None, None, None, (PUBLIC, port))])
    sent: list = []

    def fake_send(self, request, **kwargs):
        sent.append((request, kwargs))
        resp = requests.Response()
        resp.status_code = status
        resp.headers["content-type"] = "application/json"
        body = payload if payload is not None else {"results": [{"text": "t", "source": "s.md"}]}
        resp.raw = io.BytesIO(json.dumps(body).encode())
        resp.url = request.url
        resp.request = request
        return resp

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    return sent, successes, failures


class _Log:
    """Stands in for a module's logger: every line, formatted, by level."""

    def __init__(self):
        self.lines: list = []

    def _say(self, level, msg, *args):
        self.lines.append((level, msg % args if args else msg))

    def error(self, msg, *args, **kw):
        self._say("error", msg, *args)

    def warning(self, msg, *args, **kw):
        self._say("warning", msg, *args)

    def info(self, msg, *args, **kw):
        self._say("info", msg, *args)


def _quotes(value: str, text: str) -> bool:
    """Whether `text` carries `value` as a token of its own (so "0" is not
    found inside "10")."""
    return re.search(r"(?<![0-9A-Za-z_-])" + re.escape(value) + r"(?![0-9A-Za-z_-])",
                     text) is not None


# -- the count and the wait ---------------------------------------------------

def test_control_unset_the_count_is_8_and_the_wait_is_10(monkeypatch):
    monkeypatch.delenv("PEER_QUERY_N", raising=False)
    monkeypatch.delenv("PEER_TIMEOUT_SECONDS", raising=False)
    module = _fresh_peers()
    sent, successes, _ = _wire(monkeypatch, module)
    assert len(module.query_peer_kb(PEER, "q")) == 1 and len(successes) == 1
    request, kwargs = sent[0]
    assert json.loads(request.body)["n"] == 8
    assert kwargs["timeout"] == 10


def test_fix_both_numbers_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("PEER_QUERY_N", "3")
    monkeypatch.setenv("PEER_TIMEOUT_SECONDS", "4")
    module = _fresh_peers()
    sent, successes, _ = _wire(monkeypatch, module)
    waits: list = []
    read_bounded = module._read_bounded

    def _timed(resp, max_bytes, deadline):
        waits.append(deadline - time.monotonic())
        return read_bounded(resp, max_bytes, deadline)
    monkeypatch.setattr(module, "_read_bounded", _timed)
    module.query_peer_kb(PEER, "q")
    request, kwargs = sent[0]
    assert json.loads(request.body)["n"] == 3
    assert kwargs["timeout"] == 4
    # The whole answer is waited on for twice the wait, as before.
    assert 7.0 < waits[0] <= 8.0
    assert len(successes) == 1
    assert module.PEER_QUERY_N == 3 and module.PEER_TIMEOUT_SECONDS == 4


@pytest.mark.parametrize("name, value", [
    ("PEER_QUERY_N", "pw-on-the-wrong-line"),
    ("PEER_TIMEOUT_SECONDS", "pw-on-the-wrong-line"),
    ("PEER_TIMEOUT_SECONDS", "2.5"),
    ("PEER_TIMEOUT_SECONDS", "0"),
    ("PEER_TIMEOUT_SECONDS", "-5"),
])
def test_fix_a_bad_value_refuses_the_boot_by_name(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError) as exc:
        _fresh_peers()
    message = str(exc.value)
    assert name in message
    assert not _quotes(value, message), message
    assert exc.value.__cause__ is None


# -- a key per peer -----------------------------------------------------------

def test_fix_a_row_naming_its_own_key_env_gets_that_key_and_not_the_shared_one(monkeypatch):
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.setenv("PEER_KEY_SALES", "sales-key")
    assert peers.peer_key_for({"id": "sales", "key_env": "PEER_KEY_SALES"}) == "sales-key"
    assert peers.peer_key_for({"id": "legacy"}) == "shared-key"     # no key_env: the shared key


def test_fix_a_name_outside_the_prefix_is_never_read_and_is_logged_by_name(monkeypatch):
    """`key_env: ANTHROPIC_API_KEY` with a URL of the operator's choosing would
    ship the provider key as X-Peer-Key. The read refuses it without reading
    it - no fallback to the shared key either - and says so by the name."""
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", PROVIDER_VALUE)
    read: list = []
    getenv = os.getenv

    def spy(key, default=None):
        read.append(key)
        return getenv(key, default)
    monkeypatch.setattr(peers.os, "getenv", spy)
    said = _Log()
    monkeypatch.setattr(peers, "log", said)
    row = {"id": "x", "name": "x", "url": "https://peer.example.com",
           "key_env": "ANTHROPIC_API_KEY"}
    assert peers.peer_key_for(row) == ""
    assert "ANTHROPIC_API_KEY" not in read
    assert [lvl for lvl, line in said.lines
            if "ANTHROPIC_API_KEY" in line and "refusing to read it" in line] == ["error"]
    assert not any(PROVIDER_VALUE in line for _, line in said.lines)


def test_fix_the_query_carries_the_peers_own_key(monkeypatch):
    sent, successes, failures = _wire(monkeypatch, peers)
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.setenv("PEER_KEY_SALES", "sales-key")
    out = peers.query_peer_kb({**PEER, "key_env": "PEER_KEY_SALES"}, "q")
    assert sent[0][0].headers["X-Peer-Key"] == "sales-key"
    assert len(out) == 1 and len(successes) == 1 and failures == []


def test_fix_a_refused_name_sends_no_key_at_all(monkeypatch):
    sent, _, _ = _wire(monkeypatch, peers)
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", PROVIDER_VALUE)
    monkeypatch.setattr(peers, "log", _Log())
    peers.query_peer_kb({**PEER, "key_env": "ANTHROPIC_API_KEY"}, "q")
    request = sent[0][0]
    assert "X-Peer-Key" not in request.headers
    assert PROVIDER_VALUE not in json.dumps(dict(request.headers))


def test_fix_an_unset_peer_key_sends_no_key(monkeypatch):
    """A named key that is not set is not the shared key: the row asked for
    its own credential, and the peer's 401 says it is missing."""
    sent, _, _ = _wire(monkeypatch, peers)
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.delenv("PEER_KEY_SUPPORT", raising=False)
    peers.query_peer_kb({**PEER, "key_env": "PEER_KEY_SUPPORT"}, "q")
    assert "X-Peer-Key" not in sent[0][0].headers


def test_control_a_row_without_key_env_carries_the_shared_key(monkeypatch):
    sent, _, _ = _wire(monkeypatch, peers)
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    peers.query_peer_kb(PEER, "q")
    assert sent[-1][0].headers["X-Peer-Key"] == "shared-key"
    monkeypatch.setattr(peers, "_PEER_API_KEY", "")
    peers.query_peer_kb(PEER, "q")
    assert "X-Peer-Key" not in sent[-1][0].headers


@pytest.mark.parametrize("raw", [["PEER_KEY_7311"], 7311])
def test_fix_a_key_env_that_is_not_a_name_is_refused_by_its_type(monkeypatch, raw):
    """A row the door never wrote (hand-edited, restored). It raised in the
    read, outside the request's try, so the breaker never learned of it. Now
    it is refused like a name outside the prefix - no key, never the shared
    one - the log names its type and not its value, and the request goes on."""
    sent, successes, failures = _wire(monkeypatch, peers)
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    monkeypatch.setenv("PEER_KEY_7311", PROVIDER_VALUE)
    said = _Log()
    monkeypatch.setattr(peers, "log", said)
    row = {**PEER, "key_env": raw}
    assert peers.peer_key_for(row) == ""
    out = peers.query_peer_kb(row, "q")
    assert len(out) == 1 and len(successes) == 1 and failures == []
    assert "X-Peer-Key" not in sent[0][0].headers
    refused = [(lvl, line) for lvl, line in said.lines if "not a name" in line]
    assert refused and all(lvl == "error" and type(raw).__name__ in line
                           for lvl, line in refused)
    assert not any(_quotes("7311", line) or "PEER_KEY_7311" in line for _, line in said.lines)


def test_control_a_key_env_of_none_is_the_shared_key(monkeypatch):
    monkeypatch.setattr(peers, "_PEER_API_KEY", "shared-key")
    assert peers.peer_key_for({**PEER, "key_env": None}) == "shared-key"


@pytest.mark.parametrize("status", [401, 403])
def test_fix_a_refused_key_is_recorded_as_a_key_fault_naming_the_variable(monkeypatch, status):
    _, successes, failures = _wire(monkeypatch, peers, status=status,
                                   payload={"detail": "Invalid peer key"})
    monkeypatch.setenv("PEER_KEY_SALES", "a-key-that-rotated")
    assert peers.query_peer_kb({**PEER, "key_env": "PEER_KEY_SALES"}, "q") == []
    assert successes == [] and len(failures) == 1
    recorded = failures[0][1]
    assert "rejected" in recorded and f"HTTP {status}" in recorded
    assert "PEER_KEY_SALES" in recorded and "a-key-that-rotated" not in recorded
    # A row on the shared key names the shared key.
    assert peers.query_peer_kb(PEER, "q") == []
    assert "PEER_API_KEY" in failures[1][1]


@pytest.mark.parametrize("status", [401, 403])
def test_fix_the_key_fault_names_both_sides(monkeypatch, status):
    """A peer that does not serve this caller (serving off, or this caller out
    of its PEER_KEYS scope) answers the same way as one that refused the key:
    the record names the key here and the peer's settings there. A key_env
    that is not a name is named by its type, never its value."""
    _, _, failures = _wire(monkeypatch, peers, status=status,
                           payload={"detail": "Invalid peer key"})
    monkeypatch.setattr(peers, "log", _Log())
    peers.query_peer_kb({**PEER, "key_env": "PEER_KEY_SALES"}, "q")
    recorded = failures[0][1]
    assert "PEER_KEY_SALES" in recorded
    assert "PEER_KEYS" in recorded and "ECO_EXPOSE_KB" in recorded
    peers.query_peer_kb({**PEER, "key_env": ["PEER_KEY_7311"]}, "q")
    assert "list" in failures[1][1] and "7311" not in failures[1][1]


# -- the registry's door ------------------------------------------------------

@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(peers.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 443))])


def _row(client, admin_headers, peer_id):
    rows = client.get("/api/peers", headers=admin_headers).json()["peers"]
    return next((p for p in rows if p.get("id") == peer_id), None)


def test_fix_the_registry_stores_a_key_env_and_refuses_one_outside_the_prefix(
        client, admin_headers, public_dns):
    base = {"id": "ks-peer", "name": "Key settings peer", "url": "https://peer.example.com",
            "current_password": OWNER_PW}
    try:
        r = client.post("/api/peers", headers=admin_headers,
                        json={**base, "key_env": "ANTHROPIC_API_KEY"})
        assert r.status_code == 400 and "PEER_KEY_" in r.json()["detail"]
        assert _row(client, admin_headers, "ks-peer") is None, "the refused row was written"
        r = client.post("/api/peers", headers=admin_headers,
                        json={**base, "key_env": "PEER_KEY_sales-x"})
        assert r.status_code == 400 and "env var name" in r.json()["detail"]
        assert _row(client, admin_headers, "ks-peer") is None

        r = client.post("/api/peers", headers=admin_headers,
                        json={**base, "key_env": " PEER_KEY_SALES "})
        assert r.status_code == 200, r.text
        assert _row(client, admin_headers, "ks-peer")["key_env"] == "PEER_KEY_SALES"

        r = client.patch("/api/peers/ks-peer", headers=admin_headers,
                         json={"key_env": "OPENAI_API_KEY", "current_password": OWNER_PW})
        assert r.status_code == 400 and "PEER_KEY_" in r.json()["detail"]
        assert _row(client, admin_headers, "ks-peer")["key_env"] == "PEER_KEY_SALES"

        r = client.patch("/api/peers/ks-peer", headers=admin_headers,
                         json={"key_env": "", "current_password": OWNER_PW})
        assert r.status_code == 200, r.text
        assert _row(client, admin_headers, "ks-peer")["key_env"] == ""   # the shared key again
    finally:
        client.delete("/api/peers/ks-peer", headers=admin_headers)


def test_fix_a_post_over_a_registered_row_keeps_its_key_unless_it_says_otherwise(
        client, admin_headers, public_dns):
    """A POST with a registered id replaces the row. Leaving key_env out used
    to reset it to "", so the shared PEER_API_KEY quietly went to that peer;
    the row's own is kept now, and an explicit "" still clears it."""
    base = {"id": "ks-again", "name": "Re-posted peer", "url": "https://peer.example.com",
            "current_password": OWNER_PW}
    try:
        r = client.post("/api/peers", headers=admin_headers,
                        json={**base, "key_env": "PEER_KEY_SALES"})
        assert r.status_code == 200, r.text
        r = client.post("/api/peers", headers=admin_headers,
                        json={**base, "name": "Renamed peer"})
        assert r.status_code == 200, r.text
        row = _row(client, admin_headers, "ks-again")
        assert row["name"] == "Renamed peer" and row["key_env"] == "PEER_KEY_SALES"
        r = client.post("/api/peers", headers=admin_headers, json={**base, "key_env": ""})
        assert r.status_code == 200, r.text
        assert _row(client, admin_headers, "ks-again")["key_env"] == ""
    finally:
        client.delete("/api/peers/ks-again", headers=admin_headers)


def test_control_a_row_written_without_key_env_keeps_the_shared_key(
        client, admin_headers, public_dns):
    try:
        r = client.post("/api/peers", headers=admin_headers, json={
            "id": "ks-plain", "name": "Plain peer", "url": "https://peer.example.com",
            "current_password": OWNER_PW})
        assert r.status_code == 200, r.text
        assert not _row(client, admin_headers, "ks-plain").get("key_env")
    finally:
        client.delete("/api/peers/ks-plain", headers=admin_headers)


# -- the lanes that ask -------------------------------------------------------

def test_fix_the_chat_lane_asks_each_peer_with_the_setting(client, admin_headers, monkeypatch):
    import app.routers.chat as chat_router
    monkeypatch.setattr(chat_router, "PEER_QUERY_N", 5, raising=False)
    asked: list = []

    def _ask(peer, query, n_results=8, timeout=10):
        asked.append(n_results)
        return []

    def _stream(messages, model, tools=None, system_prompt="", max_tokens=1024):
        yield {"type": "text", "text": "ok"}

    two = [{"id": "p1", "name": "peer-one", "url": "http://peer-one.test", "enabled": True},
           {"id": "p2", "name": "peer-two", "url": "http://peer-two.test", "enabled": True}]
    with patch("app.routers.chat.get_peers", return_value=two), \
         patch("app.routers.chat.query_peer_kb", side_effect=_ask), \
         patch("app.rerank.retrieve", return_value=[]), \
         patch("app.routers.chat.stream_chat_events", side_effect=_stream), \
         patch("app.routers.chat.save_message"):
        r = client.post("/api/chat", headers=admin_headers, json={
            "prompt": "what is staged?", "use_peers": True, "use_rag": True,
            "session_id": "peer-settings-depth", "history": []})
    assert r.status_code == 200, r.text
    assert asked == [5, 5]


def test_fix_the_eval_lane_asks_each_peer_with_the_setting(monkeypatch):
    from app import eval_runner
    monkeypatch.setattr(peers, "PEER_QUERY_N", 5, raising=False)
    monkeypatch.setattr(peers, "get_peers",
                        lambda: [{"id": "p1", "name": "peer-one", "url": "http://peer-one.test",
                                  "enabled": True}])
    asked: list = []

    def _ask(peer, query, n_results=8, timeout=10):
        asked.append(n_results)
        return []
    monkeypatch.setattr(peers, "query_peer_kb", _ask)
    assert eval_runner._peer_pieces("what is staged?", None) == []
    assert asked == [5]
