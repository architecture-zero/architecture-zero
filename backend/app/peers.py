"""Eco Mode peer queries - with per-peer health tracking + a circuit breaker.

A hub fans out to EVERY enabled peer on each eco-enabled chat, so a single
down peer adds its full timeout to every chat - once per down peer in the
worst case. The breaker skips a peer after _CB_THRESHOLD consecutive
failures and retries it after _CB_BACKOFF_SECONDS - failures degrade to
"that peer contributes nothing", never to a hung chat.
"""
import hashlib
import ipaddress
import json
import logging
import os
import socket
import time
from urllib.parse import urlparse
import requests as _req
from app.config import get_config, set_config
from app.env_flags import flag
from app.routing import _clip_for_a_peer
from az_core.env_num import env_int

log = logging.getLogger(__name__)

_PEER_API_KEY       = os.getenv("PEER_API_KEY", "")
_CB_THRESHOLD       = env_int("PEER_CIRCUIT_BREAKER_THRESHOLD", "3")
_CB_BACKOFF_SECONDS = env_int("PEER_CIRCUIT_BREAKER_BACKOFF", "300")

# The most a peer's answer may weigh, in bytes, and it is read no further
# (since 2026-09-30). Until then a response was read whole into memory with no
# ceiling, and the timeout
# is per socket read, not for the whole answer - so a registered peer could
# hand this instance a body of any size, slowly. Eight pieces come to about
# 12 KB; a megabyte is a ceiling, not a figure to tune toward. 0 switches it off.
PEER_MAX_RESPONSE_BYTES = env_int("PEER_MAX_RESPONSE_BYTES", str(1024 * 1024))

# How many pieces this instance asks each peer for, per question (2026-12-01):
# the chat lane and the eval lane both ask with this name, and it is
# query_peer_kb's default. 8 is what it always asked. query_peer_kb keeps no
# more than it asked for, whatever a peer sends, and a peer's door bounds what
# it will send.
PEER_QUERY_N = env_int("PEER_QUERY_N", "8")

# How long this instance waits on a peer, in seconds (2026-12-01): for the
# connection and for each read of the answer, and twice it for the whole
# answer (_pinned_request's deadline). 10 is what it always waited. A down
# peer costs every peer-enabled chat this long until its breaker opens, so it
# is the ceiling on that cost. At least 1: the HTTP client refuses a timeout
# of 0 or less, so a lower value would boot and then fail every peer request;
# it refuses the boot instead, by name, like a value that is not a number.
PEER_TIMEOUT_SECONDS = env_int("PEER_TIMEOUT_SECONDS", "10")
if PEER_TIMEOUT_SECONDS < 1:
    raise ValueError("PEER_TIMEOUT_SECONDS must be at least 1. "
                     "Fix it in .env (the default is 10) and restart.")

# The most of a question a peer is asked, and the most of one a peer reads
# (2026-11-16): PEER_QUERY_MAX_BYTES of its UTF-8, the head kept, cut back to a
# whole word. A chat prompt can be 200,000 characters, and it went to every
# peer whole - in a URL, where past nginx's 8k request line it was a 414 and
# enough of those opened the peer's breaker for every caller. The question
# rides a POST body now, which has room, but a peer question is a retrieval
# query, not a document: the asker clips before it sends, by either method,
# and the door clips what it is handed, by either method. A clamp, never a
# refusal - the door answers an oversized n the same way. The head, because
# a resolved follow-up puts its topic first (app/routing.py, peer_lane_query).
PEER_QUERY_MAX_BYTES = 8000

# An older peer is asked by URL (the 405 fallback in query_peer_kb), and an
# older peer sits behind an nginx whose request line holds 8k: a question of
# 8,000 bytes percent-encodes to as many as 24,000 characters, a 414, and
# three of those open that peer's breaker for every caller. On the GET the
# question is held to PEER_GET_QUERY_MAX_BYTES - at most 7,500 characters
# encoded, with room for the path and n (2026-11-16, the security read). The
# POST keeps PEER_QUERY_MAX_BYTES.
PEER_GET_QUERY_MAX_BYTES = 2500


def clip_peer_query(query: str, max_bytes: int = PEER_QUERY_MAX_BYTES) -> str:
    """`query` cut to `max_bytes` of UTF-8 at a word, the head kept:
    the one rule the asker (query_peer_kb) and the door both apply."""
    return _clip_for_a_peer(query, max_bytes)


class PeerResponseTooLarge(Exception):
    """A peer's answer went past PEER_MAX_RESPONSE_BYTES and was not read on."""


class PeerAnswerMalformed(Exception):
    """A peer answered 200 with something that is not a list of results. The
    message is written here and carries no URL."""


class PeerKeyRejected(Exception):
    """A peer answered 401 or 403 to the key this instance presented. The
    message is written here: it names the variable to check, never a value
    and never a URL."""


# Per-peer outbound keys (2026-12-01). A peer row may name the env var that
# holds the key THIS instance presents to THAT peer, so peers behind one hub
# each get a distinct credential - one leaked key opens one peer's KB, never
# all of them. The row carries the NAME, never the value: the registry lives
# in the config table and is read by the peer panel, and a value there would
# be a secret in a place that is listed, exported and backed up. The name is
# bounded to this prefix so a registered row cannot point the sender at an
# arbitrary variable - `key_env: ANTHROPIC_API_KEY` with a URL of the
# operator's choosing would otherwise ship the provider key as an X-Peer-Key
# header to whatever address the row names. The registry's write door refuses
# such a name too (routers/peers.py); this read refuses it whatever wrote the
# row. Rows without a key_env keep the shared PEER_API_KEY, so an existing
# federation is unchanged.
PEER_KEY_ENV_PREFIX = "PEER_KEY_"


def peer_key_for(peer: dict) -> str:
    """The key this instance presents to `peer` - its own, or the shared one."""
    raw = peer.get("key_env")
    if raw is not None and not isinstance(raw, str):
        # A row the door never wrote (hand-edited, restored): a key_env that is
        # not a name is refused like one outside the prefix - no key at all,
        # never the shared one - and named by its type, never its value. It
        # raised here before, outside the request's try, so the breaker never
        # learned of the row.
        log.error("peer %s has a key_env that is not a name (a %s) - refusing it",
                  peer.get("id") or peer.get("name"), type(raw).__name__)
        return ""
    name = (raw or "").strip()
    if name:
        if not name.startswith(PEER_KEY_ENV_PREFIX):
            log.error("peer %s names key_env %r outside the %s prefix - refusing to read it",
                      peer.get("id") or peer.get("name"), name, PEER_KEY_ENV_PREFIX)
            return ""
        return os.getenv(name, "")
    return _PEER_API_KEY


def _key_label(peer: dict) -> str:
    """The variable a refused key is checked in, as the record names it: the
    row's key_env, PEER_API_KEY for a row on the shared key, and a key_env
    that is not a name by its type - never a value."""
    raw = peer.get("key_env")
    if raw is not None and not isinstance(raw, str):
        return f"key_env (a {type(raw).__name__}, not a name)"
    return (raw or "").strip() or "PEER_API_KEY"

# A peer URL is an operator-supplied address the SERVER then fetches - the
# textbook SSRF shape. Without this the box is a proxy into anything it can
# reach: the cloud metadata service (169.254.169.254 hands out IAM
# credentials), loopback admin ports, the private subnets it sits inside.
# Owner-only configuration is not the control it looks like - it bounds who
# can aim the request, not what the request can reach, and an Owner session is
# exactly what an attacker who got that far already has.
#
# Escape hatch for the legitimate case: peers on a private LAN are a real
# deployment, so PEER_ALLOW_PRIVATE=true re-permits private ranges. Loopback
# and link-local stay refused either way - neither is ever a peer, and
# link-local is the metadata address.
_ALLOW_PRIVATE = flag("PEER_ALLOW_PRIVATE")


class PeerURLRefused(ValueError):
    """A configured peer URL failed the SSRF guard."""


def _refuse_addr(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    if ip.is_loopback:
        return "loopback address"
    if ip.is_link_local:
        # 169.254.0.0/16 - the cloud metadata service lives here.
        return "link-local address"
    if ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return "reserved address"
    if ip.is_private and not _ALLOW_PRIVATE:
        return "private address (set PEER_ALLOW_PRIVATE=true for LAN peers)"
    return None


def resolve_peer_url(url: str, require_resolution: bool = True) -> tuple[str, str | None]:
    """Return (normalized peer URL, the ONE public address to connect to), or
    raise PeerURLRefused.

    Resolution happens here rather than trusting the hostname string: a name
    that looks external can resolve straight back to 169.254.169.254. Every
    address the name resolves to must pass, and the address returned is the
    one the caller MUST connect to (_pinned_request) - never the name again.
    Until 2026-09-13 this check handed the NAME back to requests, which
    resolved it a second time: a DNS-rebinding window in which a hostile
    resolver answers "public" to the check and the metadata address to the
    connect (hardening item 6, the rider on audit-tail entry 5). The address
    chosen is the first IPv4 (this host's egress is IPv4), else the first
    IPv6.

    require_resolution splits the two callers. At CONFIG time a name that does
    not resolve is refused, so the operator finds out at the panel instead of
    through silent per-chat failures. On the FETCH path it is not: a host with
    no address cannot reach anything, so there is nothing to protect against,
    and treating it as a security refusal would relabel every ordinary DNS
    outage - and every peer that is simply down - as an attack. Those belong to
    the circuit breaker, which is why the address comes back as None there and
    the caller records an ordinary failure without touching the network.
    """
    raw = (url or "").strip().rstrip("/")
    if not raw:
        raise PeerURLRefused("Peer URL is empty")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise PeerURLRefused(f"Peer URL scheme must be http or https, got '{parsed.scheme or raw}'")
    host = parsed.hostname
    if not host:
        raise PeerURLRefused("Peer URL has no host")
    if parsed.username or parsed.password:
        raise PeerURLRefused("Peer URL must not carry credentials")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        if require_resolution:
            # The refusal is this code's sentence (2026-10-31): the peer
            # routes answer it, and it carried the resolver's words. They go
            # to the log, bounded.
            log.warning("peer host %r does not resolve: %s", host[:100],
                        f"{type(e).__name__}: {e}"[:300])
            raise PeerURLRefused(f"Peer host '{host}' does not resolve")
        return raw, None
    ips: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        if ip_str not in ips:
            ips.append(ip_str)
    if not ips:
        if require_resolution:
            raise PeerURLRefused(f"Peer host '{host}' resolves to no address")
        return raw, None
    for ip_str in ips:
        reason = _refuse_addr(ipaddress.ip_address(ip_str))
        if reason:
            raise PeerURLRefused(f"Peer host '{host}' resolves to a {reason} ({ip_str}) - refused")
    for ip_str in ips:
        if ":" not in ip_str:
            return raw, ip_str
    return raw, ips[0]


def validate_peer_url(url: str, require_resolution: bool = True) -> str:
    """The config-time entry point: the normalized URL, or PeerURLRefused.
    The fetch paths use resolve_peer_url and connect to the address it
    returns; this wrapper exists for the panel and for callers that only
    need the verdict."""
    return resolve_peer_url(url, require_resolution)[0]


# -- Pinned connection (the guard's verdict is the address we connect to) -----

class _PinnedHostAdapter(_req.adapters.HTTPAdapter):
    """Send to the IP literal in the URL while presenting and verifying the
    REAL hostname: the Host header names it, and for https the same name is
    the TLS server name (SNI) and the name the certificate must match. An
    https URL with a bare IP would otherwise send no SNI and be handed a
    default certificate (or refused) - which is why "fetch the IP" is not by
    itself a safe pinning. urllib3 keys its pools on both settings, so a
    fresh Session per request never mixes hostnames. The same adapter as
    upstream's web-fetch pinning (2026-09-11), on the peer lane 2026-09-13."""

    def __init__(self, hostname: str, **kwargs):
        self._hostname = hostname
        super().__init__(**kwargs)

    def send(self, request, **kwargs):
        pool_kw = self.poolmanager.connection_pool_kw
        if (request.url or "").lower().startswith("https://"):
            pool_kw["server_hostname"] = self._hostname
            pool_kw["assert_hostname"] = self._hostname
        else:
            pool_kw.pop("server_hostname", None)
            pool_kw.pop("assert_hostname", None)
        return super().send(request, **kwargs)


def _read_bounded(resp, max_bytes: int, deadline: float) -> None:
    """Read a streamed response's body up to `max_bytes` and no later than
    `deadline` (time.monotonic), then hand it to the response so `.json()`
    and `.text` read what was taken. Past either bound the read stops and
    raises: the body is a peer's, and this side decides how much of it to hold
    and how long to wait for all of it - the socket timeout alone is per
    read, and a peer that sends a byte a second never trips it."""
    body = bytearray()
    for chunk in resp.iter_content(chunk_size=65536):
        body.extend(chunk)
        if max_bytes > 0 and len(body) > max_bytes:
            raise PeerResponseTooLarge(
                f"peer answered with more than {max_bytes} bytes - not read further")
        if time.monotonic() > deadline:
            raise _req.exceptions.Timeout("peer did not finish answering in time")
    resp._content = bytes(body)
    resp._content_consumed = True


def _pinned_request(method: str, url: str, ip: str | None, *, timeout: float,
                    headers: dict | None = None, params: dict | None = None,
                    json_body: dict | None = None, max_bytes: int | None = None):
    """Send `method url` over a connection to `ip` - the address
    resolve_peer_url validated for its hostname - with no second DNS lookup
    anywhere: the URL sent down the socket carries the IP literal, the Host
    header (and, for https, the TLS server name via _PinnedHostAdapter)
    carries the hostname, so the peer sees the request it expects and its
    certificate is still verified against the real name. Redirects are never
    followed: a hop to a NAME would be a second, unpinned resolution. Refuses
    to run without an address - a request this module did not pin is a
    request this module does not make. The caller closes the response with
    _release (the Session behind it owns the pooled connection).

    `json_body` (2026-11-16) is sent as the request's JSON body - the peer
    question rides there, not in the URL (query_peer_kb). The pinning, the
    no-redirect rule and the bounded read are the same for it.

    The body is read HERE, bounded (since 2026-09-30): at most `max_bytes`
    (PEER_MAX_RESPONSE_BYTES by default)
    and within twice the timeout in all. Past either the request fails like
    any other, and the caller's breaker learns it."""
    if not ip:
        raise PeerURLRefused("refusing an unpinned peer request (no validated address)")
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port
    literal = f"[{ip}]" if ":" in ip else ip
    netloc = f"{literal}:{port}" if port else literal
    pinned = parsed._replace(netloc=netloc).geturl()
    hdrs = dict(headers or {})
    hdrs["Host"] = f"{host}:{port}" if port else host
    session = _req.Session()
    adapter = _PinnedHostAdapter(host)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    cap = PEER_MAX_RESPONSE_BYTES if max_bytes is None else max_bytes
    deadline = time.monotonic() + max(float(timeout), 1.0) * 2
    resp = None
    try:
        resp = session.request(method, pinned, headers=hdrs, params=params, json=json_body,
                               timeout=timeout, allow_redirects=False, stream=True)
        _read_bounded(resp, cap, deadline)
    except Exception:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        session.close()
        raise
    setattr(resp, "_pinned_session", session)
    return resp


def _release(resp) -> None:
    """Close a response from _pinned_request and the session behind it."""
    try:
        resp.close()
    except Exception:
        pass
    session = getattr(resp, "_pinned_session", None)
    if session is not None:
        try:
            session.close()
        except Exception:
            pass


# -- Peer list ----------------------------------------------------------------

def get_peers() -> list[dict]:
    raw = get_config("ai_peers", "[]")
    try:
        return json.loads(raw)
    except Exception:
        return []


def save_peers(peers: list[dict]):
    set_config("ai_peers", json.dumps(peers))


# -- Health tracking ----------------------------------------------------------

def _health_key(peer_id: str) -> str:
    return f"peer_health:{peer_id}"


def get_peer_health(peer_id: str) -> dict:
    raw = get_config(_health_key(peer_id), "{}")
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _save_peer_health(peer_id: str, data: dict):
    set_config(_health_key(peer_id), json.dumps(data))


def reset_peer_circuit_breaker(peer_id: str):
    h = get_peer_health(peer_id)
    h["consecutive_failures"] = 0
    h["circuit_open"] = False
    _save_peer_health(peer_id, h)


def _record_success(peer_id: str, latency_ms: int, chunk_count: int):
    h = get_peer_health(peer_id)
    h["last_seen"]            = time.time()
    h["last_latency_ms"]      = latency_ms
    h["consecutive_failures"] = 0
    h["circuit_open"]         = False
    h["total_queries"]        = h.get("total_queries", 0) + 1
    h["total_chunks"]         = h.get("total_chunks", 0) + chunk_count
    _save_peer_health(peer_id, h)


def _record_failure(peer_id: str, error: str):
    h = get_peer_health(peer_id)
    failures = h.get("consecutive_failures", 0) + 1
    h["consecutive_failures"] = failures
    h["last_failure_at"]      = time.time()
    # Bounded at the one writer (2026-10-31): the peer panel serves it.
    h["last_error"]           = (error or "")[:300]
    h["total_queries"]        = h.get("total_queries", 0) + 1
    h["total_errors"]         = h.get("total_errors", 0) + 1
    if failures >= _CB_THRESHOLD:
        h["circuit_open"] = True
        log.warning("circuit-break %s - %d consecutive failures, skipping for %ds",
                    peer_id, failures, _CB_BACKOFF_SECONDS)
    _save_peer_health(peer_id, h)


def _circuit_open(peer_id: str) -> bool:
    h = get_peer_health(peer_id)
    if not h.get("circuit_open"):
        return False
    last_failure = h.get("last_failure_at", 0)
    if time.time() - last_failure > _CB_BACKOFF_SECONDS:
        log.info("circuit-break backoff expired for %s - retrying", peer_id)
        return False
    return True


# -- Health check -------------------------------------------------------------

def check_peer_health(url: str, timeout: int = 5) -> bool:
    try:
        # Re-validated on the fetch path, not only at config time: a stored row
        # predating the guard, or a name that re-resolves inward after it was
        # saved, both arrive here. The address it returns is the one we connect
        # to (pinned) - the name is never resolved a second time.
        safe, ip = resolve_peer_url(url, require_resolution=False)
        if ip is None:
            return False
        r = _pinned_request("GET", f"{safe}/api/health", ip, timeout=timeout)
        try:
            return r.status_code == 200
        finally:
            _release(r)
    except PeerURLRefused as e:
        log.warning("peer health check refused: %s", f"{type(e).__name__}: {e}"[:300])
        return False
    except Exception:
        return False


def get_peers_with_health() -> list[dict]:
    peers = get_peers()
    result = []
    for p in peers:
        h = get_peer_health(p.get("id") or p.get("name", "?"))
        merged = dict(p)
        merged["last_seen"]            = h.get("last_seen")
        merged["last_latency_ms"]      = h.get("last_latency_ms")
        merged["consecutive_failures"] = h.get("consecutive_failures", 0)
        merged["circuit_open"]         = h.get("circuit_open", False)
        merged["total_queries"]        = h.get("total_queries", 0)
        merged["total_errors"]         = h.get("total_errors", 0)
        merged["last_error"]           = h.get("last_error")
        result.append(merged)
    return result


# -- Query --------------------------------------------------------------------

def query_peer_kb(peer: dict, query: str, n_results: int = PEER_QUERY_N,
                  timeout: int = PEER_TIMEOUT_SECONDS) -> list[dict]:
    """Query a remote peer's knowledge base directly - returns raw chunks, no
    AI call. A peer with an open circuit is skipped instantly (no network
    call, no timeout). The count and the wait default to the host's settings
    (PEER_QUERY_N, PEER_TIMEOUT_SECONDS); a caller may name its own."""
    peer_id = peer.get("id") or peer.get("name", peer.get("url", "?"))
    url     = peer["url"].rstrip("/")
    name    = peer.get("name", url)

    if _circuit_open(peer_id):
        log.info("skipping peer '%s' (circuit open)", name)
        return []

    try:
        url, ip = resolve_peer_url(url, require_resolution=False)
    except PeerURLRefused as e:
        # Counts as a peer failure so the breaker opens on a row that will
        # never be fetchable, instead of re-resolving it on every chat.
        log.warning("peer '%s' refused: %s", name, f"{type(e).__name__}: {e}"[:300])
        _record_failure(peer_id, f"{type(e).__name__}: {e}"[:300])
        return []
    if ip is None:
        # An ordinary outage, not a security refusal: nothing to connect to,
        # so nothing is connected to - the breaker learns it like any other.
        _record_failure(peer_id, "host does not resolve")
        log.warning("Peer '%s' host does not resolve", name)
        return []

    key = peer_key_for(peer)
    headers = {"X-Peer-Key": key} if key else {}
    # THE QUESTION STAYS OUT OF EVERY LOG LINE AND FAILURE RECORD HERE
    # (2026-10-02). On the GET below it rides in the URL as `q`, and a failed
    # connection's message quotes that URL - so a failure records the KIND of
    # error and the status where there was one, never the library's own
    # message. The breaker's last_error is shown on the admin's peer panel;
    # this line used to log the first 80 characters of every question at INFO
    # as well.
    log.info("Querying peer '%s' at %s/api/query-kb (n=%d)", name, url, n_results)
    # THE QUESTION RIDES A POST BODY (2026-11-16), not the URL: every hop that
    # logs a request line - the peer's server, every proxy in front of it, and
    # a proxy's error log, which quotes the line on every upstream failure -
    # kept the question when it was `?q=`. An older peer serves GET only and
    # answers a keyed POST with 405 (its key check admits the path, its router
    # has no POST): that peer, and only on a 405, is asked once more by GET,
    # and the 405 is not a failure - the retry's outcome is what the breaker
    # records. Nothing else falls back: a 401, a 403, a 5xx or a timeout is
    # that peer's answer. Upgrade every peer to keep questions out of URLs.
    asked = {"q": clip_peer_query(query), "n": n_results}
    t0 = time.monotonic()
    resp = None
    try:
        resp = _pinned_request("POST", f"{url}/api/query-kb", ip,
                               json_body=asked, headers=headers, timeout=timeout)
        if resp.status_code == 405:
            _release(resp)
            resp = None
            log.info("Peer '%s' does not take a POST (405) - asking it by GET, an older peer",
                     name)
            by_url = dict(asked, q=clip_peer_query(asked["q"], PEER_GET_QUERY_MAX_BYTES))
            resp = _pinned_request("GET", f"{url}/api/query-kb", ip,
                                   params=by_url, headers=headers, timeout=timeout)
        if 300 <= resp.status_code < 400:
            # Never followed: a redirect to a NAME would be a second, unpinned
            # resolution. The operator registers the final URL instead.
            raise _req.exceptions.HTTPError(
                f"peer redirected ({resp.status_code}) - register the final URL",
                response=resp)
        if resp.status_code in (401, 403):
            # A refused key is a configuration fault, not an empty answer
            # (2026-12-01, with the per-peer keys): "no results" and "wrong
            # key" must not read alike. An unreachable peer is an outage, a
            # rejected one is a key that was never set or has rotated - and
            # with a key per peer, the breaker's last_error, the peer panel
            # and the log say which variable to check. Both sides are named:
            # a peer that does not serve this caller answers the same way.
            raise PeerKeyRejected(
                f"peer rejected this instance (HTTP {resp.status_code}): the key here "
                f"({_key_label(peer)}) is unset or wrong, or the peer does not serve this "
                f"caller (its PEER_KEYS scope or ECO_EXPOSE_KB)")
        resp.raise_for_status()
        chunks = resp.json().get("results", [])
        if not isinstance(chunks, list):
            raise PeerAnswerMalformed("peer answered with results that are not a list")
        # What was asked for, and no more (with the peer-pool rank,
        # 2026-10-02): `n` is a request the peer is free to ignore, and every
        # piece kept is scanned and ranked on this side.
        chunks = chunks[:max(1, int(n_results))]
        latency_ms = int((time.monotonic() - t0) * 1000)
        _record_success(peer_id, latency_ms, len(chunks))
        log.info("Peer '%s' returned %d chunks in %dms", name, len(chunks), latency_ms)
        for chunk in chunks:
            if isinstance(chunk, dict):     # what is not a piece, the boundary drops
                chunk["peer"] = name
        return chunks
    except _req.exceptions.Timeout:
        _record_failure(peer_id, f"timeout after {timeout}s")
        log.warning("Peer '%s' timed out after %ds", name, timeout)
        return []
    except _req.exceptions.ConnectionError as exc:
        what = f"connection error: {type(exc).__name__}"
        _record_failure(peer_id, what)
        log.warning("Peer '%s' %s", name, what)
        return []
    except _req.exceptions.HTTPError as exc:
        # The status alone: a peer's error body can echo the request it
        # refused, the question included (a validation error lists its input).
        status = getattr(exc.response, "status_code", "?")
        _record_failure(peer_id, f"HTTP {status}")
        log.warning("Peer '%s' HTTP %s", name, status)
        return []
    except PeerKeyRejected as exc:
        # This module's own sentence: a status and a variable's name.
        what = str(exc)[:300]
        _record_failure(peer_id, what)
        log.warning("Peer '%s' %s", name, what)
        return []
    except Exception as exc:
        # Messages this module wrote itself carry no URL; anything else is
        # named by its kind.
        what = (str(exc) if isinstance(exc, (PeerResponseTooLarge, PeerURLRefused,
                                             PeerAnswerMalformed))
                else type(exc).__name__)
        _record_failure(peer_id, what)
        log.error("Peer '%s' unexpected error: %s", name, what)
        return []
    finally:
        if resp is not None:
            _release(resp)


# -- The eval pre-flight's source check (2026-12-12) ---------------------------

class PeerSourceCheckFailed(Exception):
    """The pre-flight could not read a peer's sources. The message is written
    here: a status, a kind of error or a variable's name, never a URL and
    never a source name."""


def check_peer_sources(peer: dict, names: list[str],
                       timeout: int = PEER_TIMEOUT_SECONDS) -> dict:
    """Ask a peer how many chunks it holds for each of `names`, read from what
    this instance's key may query there (its door's /api/query-kb/sources),
    and how many of those collections refuse a search. Returns
    {"counts": {name: int}, "unsearchable": int, "corpus": str | None}, the
    counts for exactly the names asked; `corpus` is the fingerprint of what
    the key may read there (2026-12-13), None when the peer sends none (it
    predates it) or sends one of any other shape.

    For the eval script's pre-flight, which must not count a run whose
    expected sources it cannot see: every failure RAISES PeerSourceCheckFailed
    with its reason, where query_peer_kb answers [] - "could not ask" read as
    "nothing there" would fail the pre-flight on the wrong grounds or, worse,
    pass it. A peer whose circuit is open fails here too: the answer pass
    would skip it, so its sources are not visible to the run.

    The breaker is read, never written: a pre-flight is a measurement of the
    chat lane's state, not traffic in it. Pinned, bounded and redirect-free
    like every request this module makes."""
    url = peer["url"].rstrip("/")
    peer_id = peer.get("id") or peer.get("name", url)
    if _circuit_open(peer_id):
        raise PeerSourceCheckFailed(
            "its circuit is open, so the answer pass would skip it (reset the breaker "
            "once the peer is healthy)")
    try:
        url, ip = resolve_peer_url(url, require_resolution=False)
    except PeerURLRefused as e:
        raise PeerSourceCheckFailed(f"refused: {type(e).__name__}") from None
    if ip is None:
        raise PeerSourceCheckFailed("its host does not resolve")
    key = peer_key_for(peer)
    headers = {"X-Peer-Key": key} if key else {}
    resp = None
    try:
        resp = _pinned_request("POST", f"{url}/api/query-kb/sources", ip,
                               json_body={"sources": list(names)}, headers=headers,
                               timeout=timeout)
        status = resp.status_code
        if status in (401, 403):
            raise PeerSourceCheckFailed(
                f"it rejected this instance (HTTP {status}): the key here ({_key_label(peer)}) "
                f"is unset or wrong, it does not serve this caller, or it predates the source "
                f"check (an older peer's key gate names /api/query-kb alone, so this path meets "
                f"its sign-in wall; upgrade it)")
        if status in (404, 405):
            raise PeerSourceCheckFailed(
                f"it does not serve the source check (HTTP {status}): an older version, "
                f"upgrade it")
        if status != 200:
            raise PeerSourceCheckFailed(f"HTTP {status}")
        body = resp.json()
        counts = body.get("counts") if isinstance(body, dict) else None
        unsearchable = body.get("unsearchable") if isinstance(body, dict) else None
        if (not isinstance(counts, dict) or not isinstance(unsearchable, int)
                or isinstance(unsearchable, bool)):
            raise PeerSourceCheckFailed("it answered in a shape this instance does not read")
        got = {}
        for n in names:
            c = counts.get(n, 0)
            got[n] = c if isinstance(c, int) and not isinstance(c, bool) and c > 0 else 0
        from app.database import FINGERPRINT_SHAPE
        corpus = body.get("corpus")
        corpus = (corpus if isinstance(corpus, str) and FINGERPRINT_SHAPE.match(corpus)
                  else None)
        return {"counts": got, "unsearchable": unsearchable, "corpus": corpus}
    except PeerSourceCheckFailed:
        raise
    except _req.exceptions.Timeout:
        raise PeerSourceCheckFailed(f"timed out after {timeout}s") from None
    except _req.exceptions.ConnectionError as exc:
        raise PeerSourceCheckFailed(f"connection error: {type(exc).__name__}") from None
    except (PeerResponseTooLarge, PeerURLRefused) as exc:
        raise PeerSourceCheckFailed(str(exc)[:300]) from None
    except Exception as exc:
        raise PeerSourceCheckFailed(type(exc).__name__) from None
    finally:
        if resp is not None:
            _release(resp)


def federated_corpus_fingerprint(local_fp: str, peers: list[dict]) -> str:
    """The corpus stamp of a run whose answer pass asks `peers` (2026-12-13):
    this instance's fingerprint folded together with each peer's, as its
    source check reports it for this instance's key.

    Why: on an instance whose departments live in its peers, the run's stamp
    read this store alone, so a peer's corpus could change while two runs
    read as one corpus and banded together. Now any peer's change moves it.

    The shape stays the one every reader parses (src=N;chunks=N;sha=hex):
    the counts are the sums, the digest is over this instance's digest and
    each peer's, by peer id in a sorted order. A run that cannot say what a
    peer held is a run that cannot identify its corpus, and it must not look
    like one that can: a peer that cannot be asked, or that reports no
    fingerprint (an older version), makes the stamp "unavailable:<why>",
    and so does a local stamp that is already unavailable. Never raises -
    the stamp is diagnostic, it never fails a run. The peer is named in
    this log only, with the reason; never a URL."""
    from app.database import FINGERPRINT_SHAPE
    if not peers:
        return local_fp
    m = FINGERPRINT_SHAPE.match(local_fp or "")
    if not m:
        return local_fp
    src, chunks = int(m.group(1)), int(m.group(2))
    parts = []
    for p in sorted(peers, key=lambda p: str(p.get("id") or p.get("name") or "")):
        pid = str(p.get("id") or p.get("name") or "a peer")
        try:
            fp = check_peer_sources(p, [])["corpus"]
        except Exception as e:
            reason = str(e)[:200] if isinstance(e, PeerSourceCheckFailed) else type(e).__name__
            log.warning("eval corpus stamp: peer %s could not be read: %s", pid, reason)
            return "unavailable:PeerSourceCheckFailed"
        pm = FINGERPRINT_SHAPE.match(fp or "")
        if not pm:
            log.warning("eval corpus stamp: peer %s reports no corpus fingerprint "
                        "(a version older than 2026-12-13)", pid)
            return "unavailable:PeerCorpusUnreported"
        src += int(pm.group(1))
        chunks += int(pm.group(2))
        parts.append([pid, pm.group(3)])
    digest = hashlib.sha256(json.dumps([m.group(3), parts], separators=(",", ":"))
                            .encode("utf-8")).hexdigest()[:12]
    return f"src={src};chunks={chunks};sha={digest}"