"""Route-level auth on EVERY route, or a deliberate entry in the public list.

Middleware-only auth is the dangerous class: the suite runs ENABLE_AUTH=false,
so a route that relies on AuthMiddleware alone is invisible to tests - and an
instance deployed with auth off is an open house. Every route that is not
deliberately anonymous carries route-level auth (Depends(get_current_user)
directly, or via require_owner / require_permission); THIS test is what keeps
that true.

Two-sided on purpose: a new route without auth fails loudly (add the
dependency, or make the public choice explicit here), and a stale allowlist
entry fails too (a route that BECAME protected must leave the list, or the
list rots into fiction). Every entry below states why it is public.

That is only the first half of this file. The second half pins each route's
exact PRIVILEGE LEVEL, because the sweep above answers a yes/no question and
owner-only, scoped and any-authenticated all answer it identically - a guard
retyped at the wrong level during a refactor was invisible to every test in the
suite until REQUIRED_GUARD existed.
"""
from tests.route_table import api_routes

from app import jwt_auth as _ja
from app.jwt_auth import get_current_user, require_owner
from app.jwt_auth import require_any_permission as _real_require_any_permission
from app.jwt_auth import require_permission as _real_require_permission
from app.main import app
from app.routers.chat import optional_user
from app.routers.system import _metrics_auth

# (METHOD, path) pairs that are route-level anonymous BY DESIGN. Each carries
# its own gate where one is needed - stated per entry.
PUBLIC_BY_DESIGN = {
    # Auth bootstrap: no token exists yet by definition.
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/mfa/complete"),
    ("POST", "/api/auth/refresh"),
    ("GET", "/api/auth/needs-setup"),
    ("GET", "/api/auth/config"),
    ("POST", "/api/auth/setup"),          # refuses once an Owner exists
    # Peer federation serve: gated by X-Peer-Key middleware when
    # ECO_EXPOSE_KB=true, and the route itself 403s without a peer scope
    # stamp - sealed even with the middleware off (tested below). The POST
    # (2026-11-16) is the same door with the question in the body: the same
    # middleware gate, by path, and the same handler behind it.
    ("GET", "/api/query-kb"),
    ("POST", "/api/query-kb"),
    # The door's source check (2026-12-12, the eval pre-flight's question):
    # the same middleware gate (auth.PEER_DOOR_PATHS), the same fail-closed
    # 403 without the stamp (tested below), counted as one read.
    ("POST", "/api/query-kb/sources"),
    # Liveness + version: monitoring probes carry no JWT.
    ("GET", "/"),
    ("GET", "/api/version"),
    ("GET", "/api/health"),
    ("GET", "/api/health/ready"),
    ("GET", "/api/backup-status"),        # uptime checks probe it; body discloses only ok/age/reason
    # Chat: guest access is double-gated inside (ALLOW_GUEST_MODE env AND
    # admin config), resolved via optional_user - not get_current_user.
    ("POST", "/api/chat"),
    # In-product help's page read: the same double gate as chat, resolved via
    # optional_user (test_help_docs pins the 403 / 200 / 404).
    ("GET", "/api/help/page"),
    # Public trust panel: read-only, derived from stored eval rows - the
    # point is that visitors see it. The operator variant (/api/admin/trust)
    # authenticates route-level.
    ("GET", "/api/trust"),
}
# NOTE: /metrics sits in the middleware's EXCLUDED_PATHS but is NOT public -
# it carries route-level Depends(get_current_user), so it must never appear
# in this list (the stale-entry side below would catch it if it did).


def _dep_calls(dependant, acc):
    for d in dependant.dependencies:
        call = getattr(d, "call", None)
        if call is not None:
            acc.add(call)
        _dep_calls(d, acc)


def _route_protected(route) -> bool:
    acc = set()
    _dep_calls(route.dependant, acc)
    if get_current_user in acc:
        return True
    # /metrics guards itself through _metrics_auth, which calls get_current_user
    # from inside its body rather than declaring it - it has to, because it
    # accepts EITHER a session holding view_analytics or the METRICS_TOKEN
    # scrape credential, and a declared dependency would enforce the session
    # before the token is read.
    # So this sweep cannot see the guard, and it is right that it could not.
    #
    # The exception is not taken on trust: test_a_protected_route_actually_401s_
    # without_a_token below hits /metrics with no credentials and asserts 401,
    # and test_hardening.py pins the token behaviour in all three directions.
    # This route stays protected by assertion, not by this list.
    from app.routers.system import _metrics_auth
    return _metrics_auth in acc


def test_every_route_is_protected_or_deliberately_public():
    unprotected = set()
    for route in api_routes(app):
        if not _route_protected(route):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                unprotected.add((method, route.path))

    missing = unprotected - PUBLIC_BY_DESIGN
    stale = PUBLIC_BY_DESIGN - unprotected
    assert not missing, (
        "routes with NO route-level auth and no deliberate public entry "
        f"(add Depends(get_current_user) or an entry with a stated reason): {sorted(missing)}")
    assert not stale, (
        "PUBLIC_BY_DESIGN entries that are now protected or gone - prune so "
        f"the list stays true: {sorted(stale)}")


def test_a_protected_route_actually_401s_without_a_token(client):
    """The sweep's claim proven end-to-end on representatives across the
    surface - middleware is OFF in the suite, so any 401 here is the
    ROUTE-level dependency doing the work."""
    for path in ("/api/status", "/metrics", "/api/config", "/api/models",
                 "/api/sessions", "/api/analytics", "/api/users",
                 "/api/settings", "/api/peers", "/api/health/detailed",
                 "/api/admin/trust", "/api/history/default"):
        assert client.get(path).status_code == 401, path


def test_protected_routes_pass_with_auth(client, admin_headers):
    for path in ("/api/sessions", "/api/analytics", "/api/status",
                 "/api/config"):
        assert client.get(path, headers=admin_headers).status_code == 200, path


def test_query_kb_fails_closed_without_a_peer_scope(client):
    """The peer-serve route must be sealed at the ROUTE level too: with the
    peer-key middleware off (this suite's mode), no scope stamp exists and
    the route refuses - defense in depth, same posture as every other
    public-by-design entry documenting its own gate."""
    assert client.get("/api/query-kb", params={"q": "anything"}).status_code == 403
    assert client.post("/api/query-kb", json={"q": "anything"}).status_code == 403
    assert client.post("/api/query-kb/sources", json={"sources": ["a.md"]}).status_code == 403


# ── The privilege LEVEL, not just "is it protected" ──────────────────────────
#
# The sweep above answers a yes/no question: does get_current_user appear
# anywhere in the dependency tree? require_owner and require_permission(scope)
# BOTH declare `current_user: dict = Depends(get_current_user)`, so owner-only,
# scoped, and any-authenticated are one indistinguishable state to it - and the
# scope string lives in a closure cell, so even swapping "manage_system" for
# "chat" is invisible.
#
# That gap was measured, not supposed: downgrading /api/health/detailed from
# require_owner and /api/admin/trust from require_permission("view_analytics")
# to a bare get_current_user left the whole suite at its exact baseline, 447
# passed / 1 skipped, while any Member-role token could then read disk usage,
# DB latency, which provider keys are present, and drive outbound alert
# webhooks by polling.
#
# Guard REMOVAL was already caught loudly. Guard DOWNGRADE was caught by
# nothing - which matters because main.py is being split into routers and every
# one of these guards is being carried by hand from one file to another.
#
# Two-sided like PUBLIC_BY_DESIGN: a route that weakens fails, a route that
# strengthens fails until its pin is updated deliberately, a new route fails
# until it is pinned, and a stale pin fails. Regenerating this dict wholesale
# to make it pass defeats the point - change the line you meant to change.
REQUIRED_GUARD = {
    ("GET", "/"): "public",
    # STRENGTHENED, deliberately: the audit log now sits behind its own
    # view_audit_log scope instead of view_analytics. The role ladder already
    # declared view_audit_log owner-tier while these two routes accepted the
    # broader analytics scope, so an admin with usage-dashboard access could
    # read and export the audit trail - including the record of their own
    # actions. Separate scopes exist precisely so "can see usage" and "can read
    # the audit trail" are different answers.
    ("GET", "/api/admin/audit"): "require_permission:view_audit_log",
    ("GET", "/api/admin/audit/export"): "require_permission:view_audit_log",
    ("POST", "/api/admin/backup"): "require_owner",
    ("GET", "/api/admin/backup/status"): "require_owner",
    ("GET", "/api/admin/config"): "require_permission:manage_system",
    ("PATCH", "/api/admin/config"): "require_permission:manage_system",
    ("GET", "/api/admin/context"): "require_permission:manage_system",
    ("PATCH", "/api/admin/context"): "require_permission:manage_system",
    ("DELETE", "/api/admin/evals/questions"): "require_owner",
    ("GET", "/api/admin/evals/questions"): "require_owner",
    ("POST", "/api/admin/evals/questions"): "require_owner",
    ("POST", "/api/admin/evals/questions/seed"): "require_owner",
    ("POST", "/api/admin/evals/questions/sync"): "require_owner",
    ("DELETE", "/api/admin/evals/questions/{question_id}"): "require_owner",
    ("PATCH", "/api/admin/evals/questions/{question_id}"): "require_owner",
    ("GET", "/api/admin/evals/recall"): "require_owner",
    ("PATCH", "/api/admin/evals/results/{result_id}"): "require_owner",
    ("POST", "/api/admin/evals/run"): "require_owner",
    ("GET", "/api/admin/evals/run-status/{run_id}"): "require_owner",
    ("GET", "/api/admin/evals/runs"): "require_owner",
    ("GET", "/api/admin/evals/runs/{run_id}"): "require_owner",
    ("GET", "/api/admin/injection-sources"): "require_permission:manage_kb",
    ("GET", "/api/admin/jobs"): "require_permission:manage_kb",
    ("POST", "/api/admin/kb/prune-orphans"): "require_owner",
    # The declared guard is the scope; the read axis runs in the body since
    # 2026-09-23 - the list shows, and discard reaches, only rows whose
    # department the caller clears, and release stays Owner-only
    # in the body. Carried by test_read_axis_listings.py and
    # test_corpus_scan.py::test_quarantine_release_requires_owner.
    ("GET", "/api/admin/kb/quarantine"): "require_permission:manage_kb",
    ("DELETE", "/api/admin/kb/quarantine/{item_id}"): "require_permission:manage_kb",
    ("POST", "/api/admin/kb/quarantine/{item_id}/release"): "require_permission:manage_kb",
    ("GET", "/api/admin/kb/rerank-status"): "require_owner",
    ("GET", "/api/admin/model-config"): "require_permission:manage_system",
    ("PATCH", "/api/admin/model-config"): "require_permission:manage_system",
    ("GET", "/api/admin/models"): "require_permission:manage_system",
    ("GET", "/api/admin/permissions"): "require_permission:manage_users",
    ("GET", "/api/admin/pii-sources"): "require_permission:manage_kb",
    ("GET", "/api/admin/trust"): "require_permission:view_analytics",
    ("POST", "/api/admin/users/{user_id}/mfa-reset"): "require_permission:manage_users",
    ("POST", "/api/admin/users/{user_id}/unlock"): "require_permission:manage_users",
    ("GET", "/api/analytics"): "require_permission:view_analytics",
    ("GET", "/api/auth/config"): "public",
    ("POST", "/api/auth/login"): "public",
    ("POST", "/api/auth/logout"): "get_current_user",
    ("GET", "/api/auth/me"): "get_current_user",
    ("PATCH", "/api/auth/me/password"): "get_current_user",
    ("PATCH", "/api/auth/me/username"): "get_current_user",
    ("POST", "/api/auth/mfa/complete"): "public",
    ("POST", "/api/auth/mfa/enable"): "get_current_user",
    ("POST", "/api/auth/mfa/setup"): "get_current_user",
    ("GET", "/api/auth/needs-setup"): "public",
    ("POST", "/api/auth/refresh"): "public",
    ("DELETE", "/api/auth/sessions"): "get_current_user",
    ("GET", "/api/auth/sessions"): "get_current_user",
    ("DELETE", "/api/auth/sessions/{token_id}"): "get_current_user",
    ("POST", "/api/auth/setup"): "public",
    ("GET", "/api/backup-status"): "public",
    ("POST", "/api/chat"): "optional_user",
    # In-product help (2026-09-21): one help page for the citation chip,
    # gated in the body EXACTLY like chat (a signed-in account, or a guest
    # where the guest door is open) - test_help_docs pins the 403.
    ("GET", "/api/help/page"): "optional_user",
    ("GET", "/api/config"): "get_current_user",
    ("POST", "/api/feedback"): "get_current_user",
    ("GET", "/api/feedback/summary"): "require_permission:view_analytics",
    ("GET", "/api/health"): "public",
    ("GET", "/api/health/detailed"): "require_owner",
    ("GET", "/api/health/ready"): "public",
    # The scopes the taxonomy names for them (AZ-03, 2026-10-07): reading and
    # removing past conversations is view_history; the tail delete is the
    # chat's own regenerate step.
    ("DELETE", "/api/history/{session_id}"): "require_permission:view_history",
    ("GET", "/api/history/{session_id}"): "require_permission:view_history",
    ("DELETE", "/api/history/{session_id}/tail"): "require_permission:chat",
    ("POST", "/api/ingest"): "require_permission:manage_kb",
    # WIDENED, deliberately, for this one read (2026-10-30): the Users tab
    # assigns departments, but read their names through a manage_kb route, so
    # a manage_users holder got a 403 and a picker of `general`. Names only;
    # test_department_names_read.py carries the behaviour.
    ("GET", "/api/ingest/departments"): "require_any_permission:manage_kb|manage_users",
    # The path convertor since 2026-10-28: a source keyed by a subfolder path
    # holds a slash, which a one-segment parameter never matched. The pin
    # reads the route's registered path string, convertor included.
    ("DELETE", "/api/ingest/source/{source:path}"): "require_permission:manage_kb",
    # The four source listings (this one, kb/files, pii-sources and
    # injection-sources) omit entries above the caller's level in the body
    # since 2026-09-23 - test_read_axis_listings.py carries the claim.
    ("GET", "/api/ingest/sources"): "require_permission:manage_kb",
    ("POST", "/api/ingest/upload"): "require_permission:manage_kb",
    ("GET", "/api/kb/files"): "require_permission:manage_kb",
    ("POST", "/api/kb/sync"): "require_permission:manage_kb",
    ("GET", "/api/models"): "get_current_user",
    ("GET", "/api/overview/metrics"): "require_permission:manage_system",
    ("GET", "/api/peers"): "require_owner",
    ("POST", "/api/peers"): "require_owner",
    ("GET", "/api/peers/status"): "require_owner",
    ("DELETE", "/api/peers/{peer_id}"): "require_owner",
    ("PATCH", "/api/peers/{peer_id}"): "require_owner",
    ("POST", "/api/peers/{peer_id}/reset-breaker"): "require_owner",
    ("GET", "/api/query-kb"): "public",
    ("POST", "/api/query-kb"): "public",
    ("POST", "/api/query-kb/sources"): "public",
    ("GET", "/api/sessions"): "require_permission:view_analytics",
    # The caller's OWN sessions - deliberately a LOWER tier than the
    # all_users operator view above. The chat sidebar reads this one; a
    # personal history list on the view_analytics route is how members got
    # 403 and operators got other people's conversations.
    ("GET", "/api/sessions/mine"): "require_permission:view_history",
    ("POST", "/api/sessions"): "require_permission:chat",
    ("DELETE", "/api/sessions/{session_id}"): "require_permission:view_history",
    ("PATCH", "/api/sessions/{session_id}"): "require_permission:view_history",
    ("GET", "/api/settings"): "require_owner",
    ("PUT", "/api/settings"): "require_owner",
    ("GET", "/api/settings/test-ollama"): "require_owner",
    ("GET", "/api/status"): "get_current_user",
    ("GET", "/api/trust"): "public",
    ("GET", "/api/users"): "require_permission:manage_users",
    ("POST", "/api/users"): "require_permission:manage_users",
    ("DELETE", "/api/users/{user_id}"): "require_permission:manage_users",
    ("PATCH", "/api/users/{user_id}/department"): "require_permission:manage_users",
    ("PATCH", "/api/users/{user_id}/permissions"): "require_permission:manage_users",
    ("PATCH", "/api/users/{user_id}/role"): "require_permission:manage_users",
    ("GET", "/api/version"): "public",
    # _metrics_auth admits the METRICS_TOKEN scrape credential (a scraper
    # cannot hold a 30-minute session) or, since 2026-09-23, a session that
    # holds view_analytics. Unset (the default) the token half does nothing.
    # test_read_axis_listings.py::test_metrics_session_fallback_needs_view_analytics
    # carries the session half.
    ("GET", "/metrics"): "_metrics_auth",
}

# _metrics_auth ranks WITH require_permission (2): its session half admits
# only a caller holding view_analytics. The reason it needs an entry at all is
# worth stating: this sweep reads DECLARED dependencies, and _metrics_auth
# calls get_current_user from inside its own body rather than declaring it.
# Statically the route therefore looks unguarded, and the sweep said so -
# correctly, on the evidence it can see. It is not unguarded: with
# METRICS_TOKEN unset the route 401s exactly as before, and the token only ever
# opens /metrics.
#
# A name in this table is a claim the static scan cannot verify, so the claim is
# carried by BEHAVIOUR instead - test_hardening.py's three METRICS_TOKEN tests
# assert the 401 with no token, the 401 on a wrong or blank one, and that the
# token authenticates nothing but this endpoint; test_read_axis_listings.py
# asserts the scope on the session half. If those are ever deleted, this
# entry becomes an unbacked assertion and should go with them.
_RANK = {"require_owner": 3, "require_permission": 2, "get_current_user": 1,
         "_metrics_auth": 2, "optional_user": 0, "public": -1,
         # One of named scopes (2026-10-30): a scoped guard, pinned with
         # every scope it admits so a widening reads as a changed pin.
         "require_any_permission": 2}


def _rank(ident: str) -> int:
    return _RANK.get(ident.split(":", 1)[0], -1)


# The guard callables THEMSELVES, keyed by identity (2026-09-23) -
# the objects the app imports, so a route's dependency is matched only if it
# IS one of them. _RANK above keeps the names for the pinned strings;
# this map is what _guard_identity reads. require_permission's closures are
# recognised by their shared inner code object, the one thing a look-alike
# factory defined elsewhere cannot have.
_GUARD_RANK = {
    require_owner: ("require_owner", 3),
    _metrics_auth: ("_metrics_auth", 2),
    get_current_user: ("get_current_user", 1),
    optional_user: ("optional_user", 0),
}
# Bound at import, like the map: the app's closures were made by the factory
# imported with the app, and a reload elsewhere in the suite must not move
# this reference off them.
_PERMISSION_CHECK_CODE = _real_require_permission("__pin_probe__").__code__
_ANY_PERMISSION_CHECK_CODE = _real_require_any_permission("__pin_probe__").__code__


def _dep_callables(dependant, acc):
    for d in dependant.dependencies:
        call = getattr(d, "call", None)
        if call is not None:
            acc.append(call)
        _dep_callables(d, acc)


def _permission_scope(fn, cell_name="scope"):
    """require_permission(scope) returns a closure; the scope is only reachable
    through its cell, which is exactly why the yes/no sweep cannot see it.
    require_any_permission's cell is `scopes`, a tuple."""
    code, cells = getattr(fn, "__code__", None), getattr(fn, "__closure__", None)
    if not code or not cells:
        return None
    for name, cell in zip(code.co_freevars, cells):
        if name == cell_name:
            return cell.cell_contents
    return None


def _guard_identity(route) -> str:
    """The STRONGEST guard on the route, rendered as a comparable string.

    Matched by IDENTITY since 2026-09-23: the
    callable in the dependency tree must BE the guard the ladder names - the
    object the app itself imports - or, for require_permission's closures,
    share that factory's inner code object. Until then the match read
    __name__ / __qualname__, so a local look-alike named like the apex guard,
    or a local require_permission factory, that checked nothing pinned as the
    real thing and passed every test in this file (reproduced on a downstream
    instance 2026-09-22). test_the_guard_match_is_by_identity_not_name carries
    the proof."""
    acc = []
    _dep_callables(route.dependant, acc)
    best, best_rank = "public", -1
    for fn in acc:
        if getattr(fn, "__code__", None) is _PERMISSION_CHECK_CODE:
            ident, r = f"require_permission:{_permission_scope(fn)}", _RANK["require_permission"]
        elif getattr(fn, "__code__", None) is _ANY_PERMISSION_CHECK_CODE:
            scopes = "|".join(sorted(_permission_scope(fn, "scopes") or ()))
            ident, r = f"require_any_permission:{scopes}", _RANK["require_any_permission"]
        elif fn in _GUARD_RANK:
            ident, r = _GUARD_RANK[fn]
        else:
            continue
        if r > best_rank:
            best, best_rank = ident, r
    return best


def _actual_guards():
    """(METHOD, path) -> the strongest declared guard, FIRST registration
    wins. Starlette matches routes in registration order, so when two routes
    share a method and path the first one answers every request and the
    second is dead code. setdefault mirrors the router (this assigned with
    `=` until 2026-09-23, so the LAST registration described the pair);
    test_no_two_routes_share_a_method_and_path refuses the duplicate itself."""
    out = {}
    for route in api_routes(app):
        for method in route.methods - {"HEAD", "OPTIONS"}:
            out.setdefault((method, route.path), _guard_identity(route))
    return out


def _registrations():
    """Every (METHOD, path) registration, duplicates included."""
    seen = []
    for route in api_routes(app):
        for method in route.methods - {"HEAD", "OPTIONS"}:
            seen.append((method, route.path))
    return seen


def test_no_route_silently_drops_to_a_weaker_privilege_level():
    """The one this exists for. A guard retyped at the wrong level during a
    route move is the most likely way authz breaks in a refactor, and it is
    invisible to every other test in the suite."""
    actual = _actual_guards()
    weakened = [
        (key, REQUIRED_GUARD[key], got)
        for key, got in actual.items()
        if key in REQUIRED_GUARD and got != REQUIRED_GUARD[key]
        and _rank(got) < _rank(REQUIRED_GUARD[key])
    ]
    assert not weakened, (
        "PRIVILEGE DOWNGRADE - these routes now accept a weaker caller than "
        "pinned. If deliberate, change the pin in the same commit and say why:\n"
        + "\n".join(f"  {m} {p}: pinned {want!r}, got {got!r}"
                     for (m, p), want, got in weakened))


def test_no_route_silently_changes_privilege_level_at_all():
    """The other three directions: a strengthened guard, a swapped permission
    scope, a new unpinned route, a stale pin. None is dangerous the way a
    downgrade is, but each means the pin no longer describes the app."""
    actual = _actual_guards()
    changed = [(k, REQUIRED_GUARD[k], v) for k, v in actual.items()
               if k in REQUIRED_GUARD and v != REQUIRED_GUARD[k]]
    unpinned = sorted(set(actual) - set(REQUIRED_GUARD))
    stale = sorted(set(REQUIRED_GUARD) - set(actual))
    assert not changed, (
        "guard level changed without updating its pin:\n"
        + "\n".join(f"  {m} {p}: pinned {want!r}, got {got!r}"
                     for (m, p), want, got in changed))
    assert not unpinned, f"routes with no REQUIRED_GUARD pin: {unpinned}"
    assert not stale, f"REQUIRED_GUARD pins for routes that no longer exist: {stale}"


def test_the_pin_covers_every_route():
    """Cheap canary: the split moves routes between files, and a router that
    silently fails to register would shrink this number with nothing else in
    the suite noticing."""
    # 99 since 2026-09-21: GET /api/help/page, the in-product help's page read.
    # 100 since 2026-11-16: POST /api/query-kb, the peer question in a body.
    # 101 since 2026-12-12: POST /api/query-kb/sources, the pre-flight's source check.
    assert len(_actual_guards()) == 101, (
        f"expected 101 routes, found {len(_actual_guards())} - a router failed "
        "to register, or routes were added without updating this count")


def test_no_two_routes_share_a_method_and_path():
    """A second registration of one (METHOD, path) is dead code with a guard
    nobody runs - Starlette answers from the first - and a pin that read the
    LAST one could describe a live route by its shadow's guard. Refused
    outright: there is no legitimate duplicate."""
    regs = _registrations()
    dupes = sorted({r for r in regs if regs.count(r) > 1})
    assert not dupes, f"(method, path) registered more than once: {dupes}"


def test_the_pin_literal_has_no_duplicate_keys():
    """The other half of last-write-wins: a Python dict literal keeps the LAST
    of two equal keys silently, so a pin edited in two places would read as
    whichever line came later. Read from the source, not the dict."""
    import ast
    from pathlib import Path
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    literal = next(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "REQUIRED_GUARD" for t in node.targets))
    keys = [ast.literal_eval(k) for k in literal.keys]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    assert not dupes, f"REQUIRED_GUARD pins the same route twice: {dupes}"
    assert len(keys) == len(REQUIRED_GUARD)


def test_the_guard_match_is_by_identity_not_name():
    """A local look-alike named like a real guard checks nothing and must not
    read as that guard: until 2026-09-23 the match read __name__ and
    __qualname__, so both forgeries below pinned as the real thing and passed
    every test in this file (found downstream 2026-09-22). Two forgeries - a bare
    function named like the apex guard, and a local require_permission factory
    whose closure carries the real one's qualname and a `scope` cell - and the
    real apex guard as the control. Built on a scratch app, so the live pin is
    untouched."""
    from fastapi import APIRouter, Depends, FastAPI

    async def require_owner():        # the name, none of the check
        return {"role": "forged"}

    def require_permission(scope):    # the qualname and the cell, no check
        async def _check():
            return {"role": "forged", "scope": scope}
        return _check

    router = APIRouter()

    @router.get("/pin-probe/forged-apex")
    async def forged_apex(_u: dict = Depends(require_owner)):
        return {}

    @router.get("/pin-probe/forged-scope")
    async def forged_scope(_u: dict = Depends(require_permission("manage_system"))):
        return {}

    # The controls are the IMPORT-TIME bindings - the map's own key and the
    # factory imported by name - not _ja.<guard> read now: test_security_brick
    # reloads app.jwt_auth earlier in the suite, after which the module attribute is a new object
    # while the app's routes and this map still hold the one imported with the
    # app. The pin describes the app as imported; so does this control.
    real_apex = next(fn for fn, (ident, _) in _GUARD_RANK.items() if ident == "require_owner")

    @router.get("/pin-probe/real-apex")
    async def real_apex_route(_u: dict = Depends(real_apex)):
        return {}

    @router.get("/pin-probe/real-scope")
    async def real_scope(_u: dict = Depends(_real_require_permission("manage_system"))):
        return {}

    probe = FastAPI()
    probe.include_router(router)
    got = {r.path: _guard_identity(r) for r in api_routes(probe)}
    assert got["/pin-probe/forged-apex"] == "public", got
    assert got["/pin-probe/forged-scope"] == "public", got
    assert got["/pin-probe/real-apex"] == "require_owner", got
    assert got["/pin-probe/real-scope"] == "require_permission:manage_system", got
