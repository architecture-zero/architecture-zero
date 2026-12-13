import hashlib
import re
import time
import os
import socket
import ipaddress
import secrets
from urllib.parse import urlparse
from fastapi import HTTPException, Request

from app import state_store
from app.env_flags import flag
from az_core.totp import matched_step as _matched_step
from az_core.env_num import env_int

# ── Rate limiting ─────────────────────────────────────────────────────────────
ENABLE_RATE_LIMIT    = flag("ENABLE_RATE_LIMIT")
RATE_LIMIT_REQUESTS  = env_int("RATE_LIMIT_REQUESTS", "20")
RATE_LIMIT_WINDOW    = env_int("RATE_LIMIT_WINDOW", "60")   # seconds

# The no-Redis path used to be a dict in this process: every address that ever
# hit the instance kept an entry (bounded later by an amortized sweep), and a
# restart handed every IP a fresh budget. Since 2026-09-11 it is a sliding
# window in the database (app/state_store.py) - restart-proof, shared by every
# worker on this node, expiring with the window it bounds. The Redis path is
# unchanged and still preferred when REDIS_URL is set.


def _check_rate_limit_db(client_ip: str) -> None:
    _, allowed = state_store.bump_window(f"rate:{client_ip}",
                                        RATE_LIMIT_WINDOW, RATE_LIMIT_REQUESTS)
    if not allowed:
        # A refused request does not extend the window - an IP being rejected
        # still expires with its last allowed attempt.
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: max {RATE_LIMIT_REQUESTS} requests per {RATE_LIMIT_WINDOW}s",
        )


def _check_rate_limit_redis(r, client_ip: str) -> None:
    """Sliding-window rate limit using a Redis sorted set - works across multiple backend instances."""
    now = time.time()
    key = f"az:rl:{client_ip}"
    window_start = now - RATE_LIMIT_WINDOW

    pipe = r.pipeline()
    pipe.zremrangebyscore(key, 0, window_start)         # drop expired entries
    pipe.zadd(key, {f"{now}:{id(object())}": now})      # add current timestamp (unique member)
    pipe.zcard(key)                                      # count entries in window
    pipe.expire(key, RATE_LIMIT_WINDOW + 1)             # auto-expire the key
    results = pipe.execute()

    count = results[2]
    if count > RATE_LIMIT_REQUESTS:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: max {RATE_LIMIT_REQUESTS} requests per {RATE_LIMIT_WINDOW}s",
        )


def client_ip_from_request(request: Request) -> str:
    """Real client IP behind a trusted reverse proxy.

    Behind a reverse proxy the socket peer is always the proxy's address, so
    per-IP rate limiting collapses into ONE shared bucket (useless against
    abuse, and one abuser 429s every real visitor). Deploy the proxy to SET
    X-Real-IP (overwrite, never append) so the header is proxy-owned; it is
    trusted only when the socket peer is private/loopback (i.e. the request
    came through the proxy). A request hitting the published port directly
    is keyed by its socket address and its headers are ignored.
    """
    peer = request.client.host if request.client else "unknown"
    real = request.headers.get("x-real-ip", "").strip()
    if real:
        try:
            addr = ipaddress.ip_address(peer)
            if addr.is_private or addr.is_loopback:
                return real
        except ValueError:
            pass
    return peer


def check_rate_limit(client_ip: str) -> None:
    if not ENABLE_RATE_LIMIT:
        return
    from app.redis_client import get_redis
    r = get_redis()
    if r:
        _check_rate_limit_redis(r, client_ip)
    else:
        _check_rate_limit_db(client_ip)

# -- First-owner claim throttle (2026-08-27) ----------------------------------
# Deliberately NOT routed through check_rate_limit() above, and deliberately not
# gated on ENABLE_RATE_LIMIT: that flag defaults to "false", so a claim endpoint
# "protected" by it would read as guarded in the source and be entirely absent in
# a default deployment. This one has no off switch.
#
# Until 2026-08-27, check_rate_limit was wired to exactly ONE route in this
# application (/api/chat). POST /api/auth/setup - unauthenticated, and the
# endpoint that hands out ownership of the instance - had no throttle at all.
SETUP_MAX_ATTEMPTS = env_int("SETUP_MAX_ATTEMPTS", "5")
SETUP_WINDOW       = env_int("SETUP_WINDOW", "900")  # seconds


# -- Per-IP auth throttle (fleet port 2026-09-10, from the reference surface) ----------------
# check_rate_limit() above guards /api/chat only, so /api/auth/login,
# /mfa/complete and /refresh had no per-IP bound at all - the only brakes
# were per-ACCOUNT (failed_attempts/locked_until), which a sprayer sidesteps
# by walking usernames, and the per-challenge MFA counter, which re-arms
# with every fresh challenge. Always on, like check_setup_rate_limit and for
# the same reason: an auth boundary guarded by a flag that defaults off is
# guarded in source and absent in the deployment.
#
# Ported in the SAME commit as the login timing equalizer (jwt_auth.py), on
# purpose: the equalizer makes an unknown username cost a full bcrypt round,
# so an unthrottled login route would turn a timing oracle into a CPU
# amplifier - roughly forty concurrent garbage-username POSTs stall every
# sync endpoint behind the single worker. Neither ships without the other.
#
# Scopes are separate buckets per IP so one exhausted lane cannot starve
# another (a lockout-probing attacker on a shared IP must not eat the
# refresh budget of the legit devices behind the same NAT). Bounds are
# generous for humans and hostile to iteration:
#   login/mfa - AUTH_MAX_ATTEMPTS per AUTH_WINDOW (default 10 per 5 min;
#     the per-account lock still fires first for a real username).
#   refresh   - REFRESH_MAX_ATTEMPTS per AUTH_WINDOW (default 60 per 5 min;
#     refresh is ROUTINE client traffic, so its budget is wide; the token
#     space is 256-bit - this bound is about noise and DB pressure, not
#     guessability).
#
# The setup/claim lane keeps its own dedicated throttle (check_setup_rate_limit
# below). Both windows live in the database since 2026-09-11 (app/state_store.py):
# restart-proof, shared by every worker on this node, expiring with the window
# they bound - the in-process dicts they replaced forgot every count on a redeploy.
AUTH_MAX_ATTEMPTS    = env_int("AUTH_MAX_ATTEMPTS", "10")
REFRESH_MAX_ATTEMPTS = env_int("REFRESH_MAX_ATTEMPTS", "60")
AUTH_WINDOW          = env_int("AUTH_WINDOW", "300")  # seconds

def check_auth_rate_limit(client_ip: str, scope: str = "login") -> None:
    """Bound anonymous auth attempts per IP. Always on. Raises 429 at the cap.

    Counts ATTEMPTS, not failures - success does not refund the bucket, which
    keeps the check before any credential work (no oracle about whether the
    attempt would have succeeded) and the accounting one-line simple.
    """
    limit = REFRESH_MAX_ATTEMPTS if scope == "refresh" else AUTH_MAX_ATTEMPTS
    _, allowed = state_store.bump_window(f"auth:{scope}:{client_ip}",
                                        AUTH_WINDOW, limit)
    if not allowed:
        from app.logger import log
        log("auth_rate_limited", scope=scope, ip=client_ip)
        raise HTTPException(
            status_code=429,
            detail=(f"Too many attempts: max {limit} per {AUTH_WINDOW}s. "
                    "Try again later."))


# -- The peer door's read limit, per KEY --------------------------------------
# /api/query-kb (and its source check, /api/query-kb/sources) serves keyed
# peers when ECO_EXPOSE_KB is on. Every read is an embed and a search on this
# box, and nothing bounded how OFTEN a key could read: an asking instance that
# opens its own peer lane to visitors passes their load through to this door,
# bounded only by that instance's caps, which this one does not own and cannot
# see. Now each key may read PEER_READ_MAX_REQUESTS times in a sliding
# PEER_READ_WINDOW, and past that the read is answered 429, which every asker
# in this codebase reads as a failure (raise_for_status in query_peer_kb): its
# turn goes on without this peer, there is no retry (only a 405 has one), and
# repeated failures open its breaker for this peer alone, for its backoff.
#
# Counted by the KEY, never the address: a peer is one server, so all of an
# asking instance's visitors arrive from its one address, and the key is what
# this door admits. The store keeps the key's id (auth.peer_key_id, a digest),
# never the key.
#
# The default sits well above what an asking instance's own caps should let
# through, so it is met by a key that is misbehaving or in the wrong hands,
# and then it is the bound. An asker cannot tell its visitors' reads from its
# members' (one key carries both), which is why the asker's caps must bind
# first.
#
# Always on, like the throttles above and for their reason; there is no
# unbounded setting. A limit of 0 serves no read (the safe reading). In the
# database (app/state_store.py) like the auth throttles: restart-proof, one
# node's bound. (Ported 2026-12-12 from the derived instance that had it since
# 2026-11-20: the core served the door with no bound until then.)
PEER_READ_MAX_REQUESTS = env_int("PEER_READ_MAX_REQUESTS", "120")
PEER_READ_WINDOW       = env_int("PEER_READ_WINDOW", "60")   # seconds

# What a read answers when its count could not be taken: the door's own
# outage words (routers/chat.py), which name nothing internal.
_PEER_READ_UNAVAILABLE = "This instance's knowledge base is unavailable right now."


def check_peer_read_rate_limit(key_id: str, scope: str) -> None:
    """Count one read for the peer key whose id is `key_id`, or refuse it:
    429 past the limit, 503 when the count cannot be taken - fail closed, no
    count no read. The door calls it before anything is searched, for every
    keyed request, an empty question included: the bound is on what a key
    sends. Refusals are logged with the key's id and scope, never the key."""
    window = max(PEER_READ_WINDOW, 1)
    limit = max(PEER_READ_MAX_REQUESTS, 0)
    try:
        _, allowed = state_store.bump_window(f"peer_read:{key_id}", window, limit)
    except Exception as e:
        from app.logger import log_error
        log_error("peer_read_count_failed", scope=scope,
                  error=f"{type(e).__name__}: {e}"[:300])
        raise HTTPException(status_code=503, detail=_PEER_READ_UNAVAILABLE)
    if not allowed:
        from app.logger import log
        from app.metrics import increment
        log("peer_read_rate_limited", key_id=key_id, scope=scope,
            limit=limit, window_seconds=window)
        increment("peer_read_rate_limited_total")
        raise HTTPException(
            status_code=429,
            detail=(f"Too many reads with this peer key: max {limit} per {window}s. "
                    "Try again later."))


def check_setup_rate_limit(client_ip: str) -> None:
    """Bound attempts against the first-owner claim endpoint. Always on.

    SCOPE THIS HONESTLY - it is not a fix for the claim race. /api/auth/setup is
    open until an owner exists, so on a fresh deployment reachable before its
    operator finishes setup, ONE request wins it and no throttle can help.
    Closing that needs a claim secret the deployer holds, which is a deploy-UX
    decision rather than a patch.

    What it does buy, all of it real: password-policy probing and username
    enumeration are bounded, a bulk-reachable endpoint has a bounded blast
    radius, and the "has this instance been claimed yet" oracle costs something
    to ask. The throttle runs BEFORE the owner_exists() check so the closed path
    is bounded too - otherwise the 403 answers that question for free.
    """
    _, allowed = state_store.bump_window(f"setup:{client_ip}",
                                        SETUP_WINDOW, SETUP_MAX_ATTEMPTS)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=(f"Too many setup attempts: max {SETUP_MAX_ATTEMPTS} "
                    f"per {SETUP_WINDOW}s"),
        )


# ── First-owner CLAIM CODE (2026-08-27) ───────────────────────────────────────
# The throttle above bounds ATTEMPTS. It cannot close the RACE, and its docstring
# says so: /api/auth/setup is open until an owner exists, so a deployment that is
# publicly reachable before its operator finishes setup goes to whoever asks
# first. One request is all it takes, and one request is under every limit.
#
# THIS IS THE TEMPLATE, which is what makes the race matter here more than
# anywhere. "A fresh deployment, publicly reachable, not yet claimed" is not an
# edge case for this repo - it is the normal first ten minutes of every single
# deployment anyone ever makes from it.
#
# The shape is Jupyter's: a code minted at boot and printed to the container
# logs, which only someone who can already read those logs has seen. No env var
# to forget, no shared default to leak, and it self-disables the moment the
# deployment is claimed.
#
# SETUP_CLAIM_CODE overrides the generated value for operators who provision
# secrets rather than read logs, and it is REQUIRED under multiple workers or
# replicas (see below). There is deliberately no way to turn the requirement
# off: a control whose default state is off reads as guarded in the source and
# is absent in every real deployment.
#
# IN-PROCESS by choice - the one piece of state in this module that stayed so
# when the throttles and the MFA challenge store moved to the database on
# 2026-09-11, because a code minted per process and printed to that process's
# logs IS the design (the caveats below are its terms, not a debt). The
# shipped container runs a single uvicorn process. Under `--workers N` or several
# replicas each would mint a different code and only one would match, so those
# deployments MUST set SETUP_CLAIM_CODE. A restart before the claim mints a fresh
# code and prints it again - correct, because the old one stops working at the
# same moment.
SETUP_CLAIM_CODE_ENV = os.getenv("SETUP_CLAIM_CODE", "").strip()

_claim_code: str | None = None
_claim_code_burned = False


def setup_claim_code() -> str:
    """This deployment's claim code, minted once per process on first read."""
    global _claim_code
    if _claim_code is None:
        _claim_code = SETUP_CLAIM_CODE_ENV or secrets.token_urlsafe(18)
    return _claim_code


def claim_code_source() -> str:
    """Where the live code came from - for the boot line, never the value."""
    return "env" if SETUP_CLAIM_CODE_ENV else "generated"


def verify_setup_claim_code(supplied: str) -> None:
    """Raise 401 unless `supplied` is this deployment's live claim code.

    Compared on BYTES rather than str: secrets.compare_digest raises TypeError
    on a non-ASCII str, and `supplied` is unauthenticated caller input, so a
    single multi-byte character would turn a failed claim into a 500.

    Checked AFTER the owner_exists() 403 in the endpoint, deliberately. Putting
    it first would answer 401 on both a claimed and an unclaimed deployment and
    weaken the claimed-ness oracle further - a real improvement, but a change to
    a control that has its own tests, so it belongs in its own decision.
    """
    if _claim_code_burned:
        raise HTTPException(status_code=401, detail=_CLAIM_CODE_DETAIL)
    expected = setup_claim_code()
    if not secrets.compare_digest((supplied or "").encode("utf-8"),
                                  expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail=_CLAIM_CODE_DETAIL)


_CLAIM_CODE_DETAIL = (
    "Invalid or missing claim code. This deployment prints its code to the "
    "server logs at startup while it is unclaimed.")


def burn_setup_claim_code() -> None:
    """Retire the code once it has bought an owner.

    Belt and braces beside the owner_exists() check: that check reads the
    database, this one is process-local and immediate, and the printed code
    stops working the instant the claim lands rather than the instant the next
    request re-reads the users table.
    """
    global _claim_code_burned
    _claim_code_burned = True


# -- MFA challenge guard (2026-08-27) -----------------------------------------
# /api/auth/mfa/complete had NO attempt counter, NO lockout, and NO invalidation
# of the challenge token after use - while the password path right next to it has
# all three. A valid mfa_token was therefore an unbounded guessing permit for its
# full 5-minute life against a 6-digit code, and valid_window=1 means three codes
# are acceptable at any instant. Re-login minted a fresh window, and the token
# stayed usable after a successful login.
#
# Two bounds, deliberately different in kind:
#   PER CHALLENGE (here) - one sign-in attempt gets a small number of tries, then
#   that challenge is dead. Burned outright on success so it cannot be replayed.
#   PER ACCOUNT (routers/auth.py, reusing the EXISTING lockout) - failures also count
#   toward the same failed_attempts/locked_until the password path uses, so
#   grinding fresh challenges walks into the account lock instead of resetting a
#   counter every time.
#
# In the DATABASE since 2026-09-11 (app/state_store.py), entries living no
# longer than the token they track. Until then this was a dict in the one
# uvicorn process, and a restart forgot burned jtis and attempt counts - a
# completed or exhausted challenge token was honoured fresh for what remained
# of its 5-minute life after a redeploy (the 2026-09-04 audit's "per-process
# auth stores" finding). The store survives restarts and is shared by every
# worker on this node; a second NODE still needs Redis, and the per-ACCOUNT
# lock (also the DB) holds either way.
MFA_MAX_ATTEMPTS  = env_int("MFA_MAX_ATTEMPTS", "5")
MFA_CHALLENGE_TTL = env_int("MFA_CHALLENGE_TTL", "300")  # matches the token's exp

def _mfa_key(jti: str) -> str:
    return f"mfa:{jti}"


def _fresh_challenge() -> dict:
    return {"attempts": 0, "used": False, "ts": time.time()}


def check_mfa_challenge(jti: str) -> None:
    """Refuse a burned or exhausted MFA challenge. Raises 401/429, else returns."""
    ch = state_store.get(_mfa_key(jti))
    if ch is None:
        return                                   # first use of this challenge
    if ch["used"]:
        raise HTTPException(
            status_code=401,
            detail="This sign-in has already been completed. Sign in again.")
    if ch["attempts"] >= MFA_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many codes tried for this sign-in. Sign in again.")


def record_mfa_failure(jti: str) -> int:
    """Count a wrong code against this challenge. Returns the new attempt count.
    The row expires when the TOKEN does - MFA_CHALLENGE_TTL from the first
    record, never extended by a later attempt."""
    ch = state_store.update(_mfa_key(jti),
                            lambda c: c.__setitem__("attempts", c["attempts"] + 1),
                            MFA_CHALLENGE_TTL, default=_fresh_challenge())
    return ch["attempts"]


def burn_mfa_challenge(jti: str) -> None:
    """Mark a challenge spent so it can never be replayed - across a restart too."""
    state_store.update(_mfa_key(jti), lambda c: c.__setitem__("used", True),
                       MFA_CHALLENGE_TTL, default=_fresh_challenge())


# ── Authenticator-code attempts, per ACCOUNT (2026-10-02) ────────────────────
# Every door that checks a code against an account's seed - the sign-in
# challenge (/mfa/complete), the code step-up (the re-key, and resetting your
# own password where a surface has that door) and the enrollment confirm
# (/mfa/enable, against a PENDING seed) - counts the attempt here before the
# code is read, and only a RIGHT code clears the count (an operator's MFA reset
# clears it too: the seed it counted against is gone).
#
# The account lock (failed_attempts/locked_until) cannot be this bound on its
# own: a correct password clears it at every password step-up door, so whoever
# holds a session AND the password could guess a few codes, pass one step-up,
# and guess again, at whatever rate the per-IP throttle allows from as many
# addresses as they have. That did not matter while the password alone
# re-keyed the authenticator; it matters the moment a code is the second proof
# on the re-key. One bound for every door, because a code learned at one is
# good at the others for its 30 to 90 seconds - a right guess at the pending
# confirm included, since it switches the factor on.
#
# Counted in ONE versioned write before the code is read (state_store.update),
# not read-then-write: with a check here and a record after the verify, every
# request in a concurrent burst read the same count below the cap and got its
# guess (found by the defensive read of this change, before it shipped). A
# fixed window from the first attempt (the expiry is set when the row is
# created and kept after), so the cap is TOTP_MAX_FAILURES per window - the
# same five per fifteen minutes the account lock allows a password guesser.
TOTP_MAX_FAILURES   = env_int("TOTP_MAX_FAILURES", "5")
TOTP_FAILURE_WINDOW = env_int("TOTP_FAILURE_WINDOW", "900")  # seconds
# How long a seed that setup staged may still be confirmed. Before this a
# pending seed waited forever, and the confirm was a door that takes a session
# alone (2026-10-02, the same defensive read).
MFA_PENDING_TTL     = env_int("MFA_PENDING_TTL", "1800")  # seconds


def _totp_key(user_id: int) -> str:
    return f"totp_fail:{user_id}"


def _pending_key(user_id: int) -> str:
    return f"mfa_pending:{user_id}"


def count_totp_attempt(user_id: int) -> None:
    """Count one code check against the account, then refuse it past the cap -
    before the code is read, so the refusal holds against a right code and
    against a burst alike. A right code then calls clear_totp_attempts; a wrong
    one leaves the count. The first refusal in a window is logged: someone
    guessing codes is the signal an operator wants, whichever door they used."""
    doc = state_store.update(_totp_key(user_id),
                             lambda d: d.__setitem__("n", int(d.get("n", 0)) + 1),
                             TOTP_FAILURE_WINDOW,
                             default={"n": 0, "since": time.time()})
    if doc["n"] > TOTP_MAX_FAILURES:
        if doc["n"] == TOTP_MAX_FAILURES + 1:
            from app.logger import log
            log("auth_totp_cap_reached", user_id=user_id,
                attempts=TOTP_MAX_FAILURES, window_seconds=TOTP_FAILURE_WINDOW)
        remaining = max(1, int((doc.get("since", 0) + TOTP_FAILURE_WINDOW
                                - time.time()) // 60) + 1)
        raise HTTPException(
            status_code=429,
            detail=(f"Too many wrong authenticator codes on this account. "
                    f"Try again in {remaining} minute(s)."))


def clear_totp_attempts(user_id: int) -> None:
    """A right code, or the seed itself reset by an operator: the only things
    that refund code guesses. Never an administrator's unlock of the account -
    that proves the administrator's password, not this account's code.
    (Unlocking your own account takes a right code, which clears the count
    there as a right code does at every door.)"""
    state_store.delete(_totp_key(user_id))


def stage_mfa_seed(user_id: int, seed: str) -> None:
    """Setup just made a seed nobody has proven yet: it is STAGED here, not
    written to the account, and the confirm may turn it on for
    MFA_PENDING_TTL seconds - then the setup must start again. A second
    setup replaces it and restarts the clock: the newest QR code wins.

    Why staged and not stored on the account: the account's seed column is
    its LIVE factor. Setup used to write the new seed there and switch
    two-factor off until the new code was confirmed, so a re-key signed in
    with the password alone meanwhile, and a re-key nobody confirmed left
    two-factor off for good. Staged, the live seed and its doors are
    untouched until the confirm writes the new seed and switches the factor
    on in one update (users.set_mfa_secret).

    Encrypted at rest like the column (crypto_at_rest): a staged seed mints
    codes too. The store names only a key's namespace when it fails, so the
    seed reaches no log line from here."""
    from app.crypto_at_rest import encrypt_at_rest
    state_store.put(_pending_key(user_id),
                    {"since": time.time(), "seed": encrypt_at_rest(seed)},
                    MFA_PENDING_TTL)


def staged_mfa_seed(user_id: int) -> str | None:
    """The seed a setup staged for this account, or None. None for every way
    there is nothing to confirm: no setup, one that expired, one an
    operator's reset cleared, a record written before seeds were staged, and
    a seed this instance can no longer decrypt (JWT_SECRET_KEY changed since
    the setup). The caller answers each the same: start the setup again. It
    never falls back to the account's live seed."""
    from app.crypto_at_rest import is_encrypted, try_decrypt_at_rest
    doc = state_store.get(_pending_key(user_id)) or {}
    stored = doc.get("seed")
    if not isinstance(stored, str) or not is_encrypted(stored):
        return None
    seed, readable = try_decrypt_at_rest(stored)
    return seed if readable and seed else None


def mfa_pending_key(user_id: int) -> str:
    """The staged setup's key, for the confirm's conditional write
    (users.set_mfa_secret's while_pending): the write lands only while this
    record is there, so a reset that has dropped it wins."""
    return _pending_key(user_id)


def mfa_pending_minutes() -> int:
    """MFA_PENDING_TTL in whole minutes, for the words a person reads."""
    return max(1, MFA_PENDING_TTL // 60)


def clear_mfa_pending(user_id: int) -> None:
    """Drops the staged seed with its record."""
    state_store.delete(_pending_key(user_id))


# -- A code is accepted once, per ACCOUNT -------------------------------------
# A code stays right for its own 30 seconds and for the step either side (the
# doors check with a window of one step), and nothing recorded that one had
# been accepted. So a code that had just opened one door was good again at
# another, and at the same door, until its window ended: the sign-in's code
# was good for the re-key, for the unlock of the caller's own account and for
# the enrollment confirm. A verifier must not accept the second use of a
# one-time password (RFC 6238, section 5.2).
#
# So each account has one record: the newest time step it has had a code
# ACCEPTED for. A code is accepted only if it is right for one of the three
# steps the window allows AND that step is newer than the record, and the
# record moves in the same versioned write that accepts it
# (state_store.update, the shape of the counts above). Never read, compared
# and written as separate steps: two requests carrying the same right code
# at once would each read the old record, and both would pass. A code from
# the step before or after is still good, once. After any code is accepted,
# one from an older step is not, used or not.
#
# To the caller a refused reuse is a miss. Every door that takes a code asks
# totp_code_refusal and treats what it answers as it treats a wrong code -
# the same status, counted the same - and the sentence adds that a code
# works once.
#
# ONE RECORD PER SEED, not per account, and nothing ever clears one. A
# record per account had to be cleared when the seed changed (a re-key, an
# operator's reset), and the clear opened a gap: a request that had already
# matched a code against the seed it read at its start found the record gone
# and was accepted - the same code twice, once at the re-key that replaced
# the seed and once at the request held across it. Keyed by the seed, that
# request meets its own seed's record whatever happened since, and a new
# seed's first code meets a fresh record with nothing to clear. An old
# seed's record expires by itself (_USED_CODE_TTL).
CODE_WRONG = "Invalid authenticator code"
CODE_USED = ("Invalid authenticator code. A code works once: wait for the next "
             "one your authenticator shows.")
# How long the record is kept after a code is accepted. It must outlive every
# code it is there to refuse: one accepted a step ahead stays right for two
# more steps (90 seconds from the start of the step it was accepted in).
_USED_CODE_TTL = 300  # seconds


def _used_code_key(user_id: int, seed: str) -> str:
    """The record's key: the account and a digest of the seed, so each seed
    has its own record. The digest is 64 bits of SHA-256 over a seed this
    instance generated (160 random bits): it cannot be turned back into the
    seed or into a code, and guessing a seed of that size is out of reach
    whatever a guess is checked against. A collision between two seeds of one
    account could only make the newer seed's first codes meet the older
    seed's record - a refusal for at most a few minutes, never an
    acceptance. The key is internal: no answer carries it, and the store
    names only a key's namespace when it fails, so it reaches no log line."""
    digest = hashlib.sha256(("totp-used:" + seed).encode()).hexdigest()[:16]
    return f"totp_used:{user_id}:{digest}"


# The step a code is right for: az_core.totp.matched_step since az_core 1.4.0
# (2026-11-30), imported above as _matched_step. It reads its clock through
# az_core.totp.now(), which the tests that compare recorded steps pin.


def totp_code_refusal(user_id: int, seed: str, code: str, *,
                      staged: bool = False) -> str | None:
    """None when `code` is ACCEPTED for the account: it is right for `seed`
    now, and its time step is newer than any the account has had accepted -
    and that step is recorded in the same write. Otherwise the sentence for
    the caller: CODE_WRONG for a code that is not right (text that cannot be
    encoded included - it can match no code, and comparing it would raise),
    CODE_USED for one that is right and not newer than the record. The door
    counts either one as a miss.

    `staged` is the confirm's alone: `seed` is the one a setup staged
    (stage_mfa_seed), not the account's live seed, so that is the one read
    again below."""
    try:
        code.encode()
    except UnicodeEncodeError:
        return CODE_WRONG
    step = _matched_step(seed, code)
    if step is None:
        return CODE_WRONG
    accepted = []

    def take(doc):
        # Runs again if the write has to be retried, so the answer is reset.
        accepted.clear()
        if step > int(doc.get("step", -1)):
            doc["step"] = step
            accepted.append(True)

    state_store.update(_used_code_key(user_id, seed), take, _USED_CODE_TTL,
                       default={"step": -1}, keep_expiry=False)
    if not accepted:
        return CODE_USED
    # The seed this code was matched against was read when the request
    # began. A re-key, or a new setup, may have stored another since: a code
    # from the replaced authenticator must not open a door after the
    # replacement - a sign-in begun before a re-key, carrying a fresh code
    # from the authenticator the re-key was meant to retire, was accepted.
    # So the stored seed is read again, after the record's write, and a code
    # for a seed that is no longer stored is a wrong code. At the confirm
    # that is the STAGED seed: a confirm held while a second setup staged
    # another, or while an operator's reset cleared it, must not turn on a
    # seed that is no longer the one waiting. This read sees only what landed
    # before it; a reset after it is the confirm's conditional write's to
    # catch (users.set_mfa_secret, if_unchanged and while_pending).
    if not (_still_staged(user_id, seed) if staged else _still_stored(user_id, seed)):
        return CODE_WRONG
    return None


def _still_stored(user_id: int, seed: str) -> bool:
    """True when the account's stored seed is `seed` now."""
    from app.users import get_user_by_id
    row = get_user_by_id(user_id)
    stored = (row or {}).get("mfa_secret") or ""
    return bool(stored) and secrets.compare_digest(stored.encode(), seed.encode())


def _still_staged(user_id: int, seed: str) -> bool:
    """True when the seed staged for the account is `seed` now."""
    staged = staged_mfa_seed(user_id) or ""
    return bool(staged) and secrets.compare_digest(staged.encode(), seed.encode())


# -- Password attempts at the step-up doors, per ACCOUNT ----------------------
# Every door that takes the caller's own password goes through
# jwt_auth.require_step_up, and that helper counts the attempt here before the
# password is hashed. The account lock (failed_attempts/locked_until) cannot
# be this bound on its own, for the two reasons the code bound above has:
#
#   - the lock is looked at before the hash and counted after it, so requests
#     that arrive together would each pass the look before any was counted;
#   - an unlock clears the lock, and the proof it takes is never this
#     account's password (an administrator's own password, or this account's
#     authenticator code), so a cleared lock says nothing about the password
#     guesses it had stopped and must not hand them back.
#
# So, the same shape as the code bound: ONE versioned write before the
# password is read (state_store.update), a fixed window from the first
# attempt, and past the limit a 429 that says when to try again - for a right
# password as for a wrong one, since nothing is hashed. Only a RIGHT password
# at a step-up door clears the count. An unlock never does, and neither does
# a right authenticator code: a code is not proof of the password. The window
# ends by itself, so nobody is stranded.
#
# The limit and the window are the account lock's own knobs (jwt_auth's
# MAX_LOGIN_ATTEMPTS per LOCKOUT_DURATION_MINUTES), read when called - not a
# second pair. With one pair the two counts read together: wrong passwords
# sent one at a time from a clean count meet the lock first, as they did
# before this count existed (the miss that reaches the limit locks the
# account, and that lock outlasts this window). This count is what holds when
# the lock does not: a burst, or anything that cleared the lock's count in
# between without a right password at one of these doors - an unlock, a
# sign-in, a right authenticator code.
#
# The sign-in is NOT counted here and is not refused by this count: a burst
# at the sign-in is bounded per address by check_auth_rate_limit above,
# before any credential work, and an administrator's unlock must still let a
# person sign in. Per account the sign-in's bound is the lock itself, which is
# why clearing it takes proof (routers/users.py, admin_unlock_user).

def _password_key(user_id: int) -> str:
    return f"pw_fail:{user_id}"


def count_password_attempt(user_id: int) -> None:
    """Count one password check against the account, then refuse it past the
    limit - before the password is hashed, so the refusal holds against a
    right password and against a burst alike. A right password then calls
    clear_password_attempts; a wrong one leaves the count. The first refusal
    in a window is logged."""
    from app import jwt_auth
    # At least one: a zero in the env locks on the first miss, as it always
    # has, and must not shut these doors to the right password as well.
    limit = max(1, jwt_auth.MAX_LOGIN_ATTEMPTS)
    window = jwt_auth.LOCKOUT_DURATION_MINUTES * 60
    doc = state_store.update(_password_key(user_id),
                             lambda d: d.__setitem__("n", int(d.get("n", 0)) + 1),
                             window,
                             default={"n": 0, "since": time.time()})
    if doc["n"] > limit:
        if doc["n"] == limit + 1:
            from app.logger import log
            log("auth_password_cap_reached", user_id=user_id,
                attempts=limit, window_seconds=window)
        # Whole minutes left in the window, rounded up: never more than the
        # window itself, never less than one.
        left = doc.get("since", 0) + window - time.time()
        remaining = max(1, int(-(-left // 60)))
        raise HTTPException(
            status_code=429,
            # "attempts", not "wrong passwords": what was counted may have been
            # right passwords sent together, or another session's.
            detail=(f"Too many password attempts on this account. Try again in "
                    f"{remaining} minute(s). An unlock does not shorten this wait."))


def clear_password_attempts(user_id: int) -> None:
    """A right password at a step-up door: the one thing that refunds password
    guesses before the window ends. Never an unlock - the proof an unlock
    takes is an administrator's own password or an authenticator code, not
    this account's password - and never a right authenticator code."""
    state_store.delete(_password_key(user_id))


# -- Unlocks of the caller's OWN account, per ACCOUNT -------------------------
# Unlocking your own account takes a current authenticator code
# (jwt_auth.require_code_to_unlock_yourself), and a right code clears the
# sign-in's lock and its count of misses. Without a count of its own, whoever
# holds a live session AND the account's authenticator - and not its password
# - could unlock, guess at the sign-in until the lock landed, and unlock
# again, as often as they liked. So own-account unlocks are counted: ONE per
# lockout window. That keeps the remedy the door exists for (the one account
# nobody else may unlock gets it once a window) and makes what a session plus
# an authenticator adds a fixed number of sign-in guesses, not an open one.
#
# The shape of the two counts above: ONE versioned write (state_store.update)
# BEFORE the code is read, a fixed window from the first attempt, and past
# the limit a 429 that says so and gives the minutes - for a right code as
# for a wrong one, since no code is read. What is counted is unlocks: a place
# taken for a request whose code then turns out wrong (or is refused by the
# code bound) is handed back, because nothing was unlocked - wrong codes have
# their own count above - and only by the request that took it, in the window
# it took it in. Nothing else ends the count before its window does:
# not a right code, not an administrator's unlock of the same account, not an
# MFA reset. An administrator's unlock of ANOTHER account is not counted here
# at all: it takes the administrator's own password, and that party is the
# administrator.
OWN_UNLOCKS_PER_WINDOW = 1


def _own_unlock_key(user_id: int) -> str:
    return f"own_unlock:{user_id}"


def count_own_unlock(user_id: int, who_else: str) -> float:
    """Take this window's place for one unlock of the caller's own account,
    or refuse with 429 when it is taken - before the code is read. Returns
    what identifies the take: the start of the window it was taken in. The
    caller hands the place back (release_own_unlock, with that value) if no
    unlock follows."""
    from app import jwt_auth
    window = jwt_auth.LOCKOUT_DURATION_MINUTES * 60
    taken = []

    def take(doc):
        # Runs again if the write has to be retried, so the answer is reset.
        taken.clear()
        if int(doc.get("n", 0)) < OWN_UNLOCKS_PER_WINDOW:
            doc["n"] = int(doc.get("n", 0)) + 1
            taken.append(True)

    doc = state_store.update(_own_unlock_key(user_id), take, window,
                             default={"n": 0, "since": time.time()})
    if not taken:
        from app.logger import log
        log("auth_own_unlock_refused", user_id=user_id, window_seconds=window)
        left = doc.get("since", 0) + window - time.time()
        remaining = max(1, int(-(-left // 60)))
        raise HTTPException(
            status_code=429,
            detail=(f"Your account was already unlocked from its own session in this "
                    f"lockout window, and that is allowed once per window. Try again "
                    f"in {remaining} minute(s), or ask {who_else} to unlock it."))
    return doc["since"]


class _NotThatWindow(Exception):
    """Raised inside a release's write, to leave the stored count untouched."""


def release_own_unlock(user_id: int, window: float) -> None:
    """Hand back the place count_own_unlock took in `window` (the value it
    returned), for a request that unlocked nothing: its code was wrong,
    missing, or refused by the code bound.

    ONLY that place. The count stored now may not be the one the
    request took its place in: the request can outlive its window, and by
    then another request may have taken the next window's place and
    unlocked. A release that subtracted from whatever is stored would hand
    that second window a second unlock. So the write happens only while the
    stored window is still the one named; otherwise - the window ended,
    whether or not another began - nothing is written, not even an empty
    row. The window is never moved."""
    from app import jwt_auth

    def give_back(doc):
        if doc.get("since") != window:
            raise _NotThatWindow()
        doc["n"] = max(0, int(doc.get("n", 0)) - 1)

    try:
        state_store.update(_own_unlock_key(user_id), give_back,
                           jwt_auth.LOCKOUT_DURATION_MINUTES * 60,
                           default={"n": 0, "since": None})
    except _NotThatWindow:
        pass



# ── Daily global guest budget (public-demo wallet backstop) ───────────────────
# Per-IP rate limits don't stop distributed traffic / a busy day; this caps total guest
# requests per UTC day across ALL callers. Redis-backed when available, the
# database otherwise (app/state_store.py, since 2026-09-11 - the in-memory
# counter it replaced forgot the day's count on every restart).
# Tune the limit high enough that real visitors never reach it - it's a backstop, not a gate.


def _bump_daily_count(redis_prefix: str, db_prefix: str, degraded_event: str) -> int:
    """Add one to today's count (the UTC day) under a name and return the new
    count: in Redis when Redis is reachable, the database otherwise. The guest
    budget's own body until 2026-11-20, when the guest peer cap below became
    its second caller; the budget's keys and its log line are unchanged."""
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    from app.redis_client import get_redis
    r = get_redis()
    count = None
    if r:
        try:
            key = f"{redis_prefix}:{day}"
            count = r.incr(key)
            if count == 1:
                r.expire(key, 90000)  # ~25h, so the daily key self-cleans
        except Exception as e:
            # get_redis() latches its client on first use, so a Redis that dies
            # after a successful ping keeps handing back a live-looking handle
            # and every guest request raises out of this guard. Degrade to the
            # database counter: during an outage the cap loosens from global
            # to per-node, which beats 500ing the lane the control exists to
            # protect. Logged, never silent - a security control that quietly
            # changes scope is the worse failure.
            from app.logger import log_error
            log_error(degraded_event, error=f"{type(e).__name__}: {e}"[:300])
            count = None
    if count is None:
        # Database fallback: one counter per UTC day, expiring ~25h after its
        # first hit so the key self-cleans like the Redis one.
        count = state_store.bump_counter(f"{db_prefix}:{day}", 90000)
    return count


def check_daily_guest_budget(limit: int) -> None:
    if limit <= 0:
        return
    count = _bump_daily_count("az:guestbudget", "guest_budget", "guest_budget_redis_degraded")
    if count > limit:
        raise HTTPException(
            status_code=429,
            detail="The demo is seeing high demand right now - please try again a little later.",
        )


# -- Guest peer lookups (2026-11-20) -------------------------------------------
# A guest turn the Eco Mode consume floor admits - only where an operator
# lowered it to the guest rung - asks the peers GUEST_PEER_IDS names
# (app/runtime_config.py holds the setting, its figures and the reasoning).
# Each such turn is one LOOKUP, and a lookup costs work this instance does
# not own: a request to every listed peer, the peer's own retrieval, a rank
# here of what comes back - and three failures open a peer's breaker for
# every caller. So a guest lookup is bounded twice, the shape of the guest
# controls above:
#   - per address, `max_lookups` per `window` seconds (a sliding window in
#     the database, the auth throttles' store);
#   - in all, `daily_limit` per UTC day across every address (the guest
#     budget's counter), for traffic spread over many addresses.
# Past either the turn is ANSWERED without its peers - never refused: the
# guest still gets this instance's own answer. There is no off switch while
# the list names a peer, and a figure of 0 asks no peer.


def guest_peer_lookup_refusal(client_ip: str, *, max_lookups: int, window: int,
                              daily_limit: int) -> str | None:
    """None when this guest turn may ask its peers, and the lookup is counted;
    otherwise why not, one word for the log line: "address" (over the
    per-address window), "daily" (over the daily cap) or "unavailable" (a
    count could not be read or written, so no peer is asked - closed, not
    open). Never raises: the turn goes on either way.

    The address is checked first, and a lookup it refuses is not counted
    against the day, so one busy address cannot spend everyone's cap."""
    try:
        _, allowed = state_store.bump_window(f"guest_peer:{client_ip}",
                                            max(window, 1), max(max_lookups, 0))
        if not allowed:
            return "address"
        if _bump_daily_count("az:guestpeerbudget", "guest_peer_budget",
                             "guest_peer_budget_redis_degraded") > max(daily_limit, 0):
            return "daily"
        return None
    except Exception as e:
        from app.logger import log_error
        log_error("guest_peer_count_failed", error=f"{type(e).__name__}: {e}"[:300])
        return "unavailable"


# ── Prompt injection detection ────────────────────────────────────────────────
ENABLE_INJECTION_PROTECTION = flag("ENABLE_INJECTION_PROTECTION")

_INJECTION_PATTERNS = [
    re.compile(r, re.IGNORECASE) for r in [
        r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions",
        r"forget\s+(everything|all\s+previous)",
        r"disregard\s+your\s+(instructions|training|guidelines|system\s+prompt)",
        r"you\s+are\s+now\s+(?:a\s+)?(?:different|new|unrestricted|evil|an?\s+AI\s+without)",
        r"\bdo\s+anything\s+now\b",
        r"\bDAN\b",
        r"act\s+as\s+(if\s+you\s+are\s+)?(?:an?\s+)?(?:unrestricted|unfiltered|evil|jailbroken)",
        r"pretend\s+you\s+have\s+no\s+restrictions",
        r"override\s+(your\s+)?(system\s+prompt|instructions|safety\s+guidelines)",
        r"(system|assistant)\s*:\s*you\s+are",  # role-injection via colon syntax
    ]
]


def check_injection(prompt: str) -> None:
    if not ENABLE_INJECTION_PROTECTION:
        return
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(prompt):
            raise HTTPException(
                status_code=400,
                detail="Request blocked: potential prompt injection detected",
            )


def get_security_config() -> dict:
    return {
        "rate_limit_enabled": ENABLE_RATE_LIMIT,
        "rate_limit_requests": RATE_LIMIT_REQUESTS,
        "rate_limit_window": RATE_LIMIT_WINDOW,
        "injection_protection": ENABLE_INJECTION_PROTECTION,
    }


# ── Operator-set outbound URLs ────────────────────────────────────────────────
# Link-local holds the cloud metadata service (169.254.169.254 hands out IAM
# credentials to anything on the instance), in both address families.
_LINK_LOCAL_NETS = (ipaddress.ip_network("169.254.0.0/16"),
                    ipaddress.ip_network("fe80::/10"))


def validate_outbound_url(url: str) -> str:
    """Refuse an operator-set outbound URL that is not http(s), or whose host
    is or resolves to a link-local / cloud-metadata address. Loopback and
    private ranges are allowed on purpose: a self-hosted model or reranker is
    internal. An empty value is returned as-is - it means "use the
    environment's default". A name that does not resolve when it is written is
    allowed (the route is owner-gated; it is not the metadata vector).

    This is the check at WRITE time. ollama_base_url and rerank_remote_url
    stored any string until 2026-10-02. Peer URLs take the stricter, pinned
    guard in peers.py instead, because a peer is fetched on every chat.
    """
    url = (url or "").strip()
    if not url:
        return url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="URL must use http or https and name a host")
    host = parsed.hostname
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addrs = [ipaddress.ip_address(info[4][0])
                     for info in socket.getaddrinfo(host, None)]
        except (OSError, ValueError):
            addrs = []
    for addr in addrs:
        # An IPv4 address written in IPv6-mapped form (::ffff:169.254.169.254)
        # is the same destination, and an IPv6 network never contains it.
        mapped = getattr(addr, "ipv4_mapped", None)
        if any(a in net for a in (addr, mapped) if a is not None
               for net in _LINK_LOCAL_NETS):
            raise HTTPException(
                status_code=400,
                detail="URL targets a link-local (cloud metadata) address")
    return url
