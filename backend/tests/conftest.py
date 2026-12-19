import os
import tempfile

# -- Env vars BEFORE any app import ------------------------------------------
_fd, _db_path = tempfile.mkstemp(suffix=".db")
os.close(_fd)
os.environ["DATABASE_URL"] = f"sqlite:///{_db_path}"
os.environ["JWT_SECRET_KEY"] = "test-secret-key"
os.environ["ENABLE_AUTH"] = "false"
# Password policy pinned to permissive values so fixture passwords stay
# short; the shipped hardened defaults (12 chars, uppercase + special) are
# exercised explicitly in test_security_brick.py instead.
os.environ["MIN_PASSWORD_LENGTH"] = "8"
os.environ["REQUIRE_SPECIAL_CHARS"] = "false"
os.environ["REQUIRE_UPPERCASE"] = "false"
# Guest chat is double-gated (env AND admin config). The env half is opened
# here so guest-path tests can exercise it; the config half stays off unless
# a test patches it.
os.environ["ALLOW_GUEST_MODE"] = "true"
os.environ["ENABLE_AUDIT_LOG"] = "false"
os.environ["CORS_ORIGIN"] = "*"
# The instance's self-check timer (az_core/self_check.py) starts at boot, and the
# session-scoped client boots the app: off here, so a long suite never runs a
# probe pass mid-test. test_self_check.py drives the loop itself.
os.environ["SELF_CHECK_INTERVAL_SECONDS"] = "0"
# The eval hold (az_core.eval_hold, 2026-12-19): a pass waits for a quiet
# corpus, and many tests write rows and start a run in the same breath. No
# quiet window and no stamp throttle here; test_eval_hold_wiring.py sets the
# ones it pins. A writer that waits re-reads the hold every 20 ms.
os.environ.setdefault("EVAL_HOLD_QUIET_SECONDS", "0")
os.environ.setdefault("EVAL_HOLD_STAMP_EVERY_SECONDS", "0")
os.environ.setdefault("EVAL_HOLD_POLL_SECONDS", "0.02")
# Nor does the boot's background sync run (2026-10-29): the session client's
# startup launched it in executor threads - the SQL-only stages, the vector
# store's boot read, the knowledge and docs syncs with their orphan prunes, the help
# pages and system records, then the knowledge watcher - and they ran against
# whatever a test had monkeypatched at that moment, so the admin prune
# endpoint's dry-run test could see the boot's docs prune take its patched
# docs/GONE.md. Nothing the suite asserts depends on that boot: its eval seed
# sync is a no-op here (EVAL_SEED_PATH is unset), and every test that needs a
# sync calls it itself. A test that needs the boot sync opts in with
# monkeypatch.setenv. Pinned by test_boot_sync_in_suite.py.
os.environ["BOOT_BACKGROUND_SYNC"] = "false"
# Every path this app defaults under /app is a real directory on a
# workstation - C:/app on Windows - and the suite wrote there: each test boot
# into the boot history (which a later readiness check reads as a crash
# loop), a rotating 10 MB log, the help sync's state, a model cache. One temp
# root for all of them (2026-10-08); a value a run sets itself is kept. (The
# vector store's own folder was one of them until 2026-12-01: the store is a
# Postgres database now, mocked below, and keeps no files here.)
_TEST_APP_ROOT = tempfile.mkdtemp(prefix="test-app-")
for _sub in ("data", "logs", "models"):
    os.makedirs(os.path.join(_TEST_APP_ROOT, _sub), exist_ok=True)
_TEST_APP_PATHS = (("DATA_DIR", "data"), ("BACKUP_STATUS_DIR", "data"),
                   ("BOOT_HISTORY_DIR", "data"), ("HELP_SYNC_STATE_DIR", "data"),
                   ("EVIDENCE_STATUS_DIR", "data"),
                   ("HISTORY_DB_PATH", os.path.join("data", "history.db")),
                   ("LOG_DIR", "logs"), ("FASTEMBED_CACHE", "models"))
# Named, so a test that runs a host script can hand it a host's environment.
_TEST_APP_PATH_VARS = tuple(var for var, _ in _TEST_APP_PATHS)
for _var, _rel in _TEST_APP_PATHS:
    os.environ.setdefault(_var, os.path.join(_TEST_APP_ROOT, _rel))

from unittest.mock import MagicMock, patch
import pytest

# -- Stand in for the vector store before app.database builds its client ------
# The suite's default store holds nothing and answers every call: a test whose
# point is what a store actually HOLDS uses the vector_store fixture below,
# a real Postgres with pgvector. The client is built lazily and connects to
# nothing, but the stand-in goes in first anyway, so no test can reach a
# database it did not ask for.
_mock_col = MagicMock()
_mock_col.count.return_value = 0
_mock_col.query.return_value = {"documents": [[]], "metadatas": [[]], "distances": [[]]}
_mock_col.get.return_value = {"ids": [], "metadatas": []}
_mock_col.upsert.return_value = None
_mock_col.delete.return_value = None

_mock_store_instance = MagicMock()
_mock_store_instance.get_or_create_collection.return_value = _mock_col
_mock_store_instance.list_collections.return_value = []
_mock_store_instance.summary.return_value = {}

# The real class first, for the vector_store fixture at the end of this file.
from az_core.vector_store import PgVectorClient as _REAL_PG_CLIENT  # noqa: E402
patch("az_core.vector_store.PgVectorClient", return_value=_mock_store_instance).start()

from fastapi.testclient import TestClient
from app.main import app  # triggers all module-level init (DB schema, config seed)

# -- Mock _embed after app.database is imported --------------------------------
# The real one is kept first, for tests that need the HTTP leg itself (the
# retrieval-lane probe, AZ-02): the real_embed fixture puts it back for one
# test, and that test answers requests.post itself.
import app.database as _database_module  # noqa: E402
_REAL_EMBED = _database_module._embed
patch("app.database._embed", return_value=[0.0] * 768).start()

# -- The embedder stamp's reads, closed (2026-12-01) --------------------------
# A document embed first makes the live embedder stamp when it has none
# (_warm_live_stamp: one more embed, of the probe), and every stamp asks the
# embed server its version with requests.get - which the socket block below
# does not cover, so on a workstation running an embed server a test would
# read that server's real version. Both are stood in for: no warm-up (a test
# that counts or reads the texts handed to _embed sees only its own), and no
# version (None, as a server that reports none). The reals are kept for the
# stamp's own tests (test_embedder_stamp_backend.py).
_REAL_WARM_LIVE_STAMP = _database_module._warm_live_stamp
_REAL_EMBED_SERVER_VERSION = _database_module._embed_server_version
patch("app.database._warm_live_stamp", return_value=None).start()
patch("app.database._embed_server_version", return_value=None).start()

# -- The BATCH leg's socket, closed -------------------------------------------
# The mock above covers `_embed` (the per-text leg) and leaves `_embed_batch`
# open, so every batched write opened a REAL HTTP connection before falling back
# to the mocked path. What that cost depended entirely on what was listening on
# the developer's machine, which is what makes it a bug rather than a slow test:
# in CI nothing listens, so it is an instant refusal and invisible; on a
# workstation running a live embedding server the suite stalls for minutes.
# Green either way, which is how it survived.
#
# Not mocking `_embed_batch` itself: real tests exercise it, and blanket-mocking
# would delete that coverage instead of isolating it. The SOCKET closes instead -
# requests.post inside app.database raises instantly, the batch leg fails the way
# it already knows how to fail, and its existing `[_embed(t) for t in texts]`
# fallback runs the mocked per-text path. The batch code path still executes.
#
# Scope, stated honestly: `app.database.requests` IS the shared requests module,
# so this patch rebinds requests.post PROCESS-WIDE, not just for app.database.
# That is intentional - no test may reach a real socket through requests.post -
# but the error message names embed because that is the leg it was built for.
def _no_outbound_embed(*args, **kwargs):
    import requests as _rq
    url = args[0] if args else kwargs.get("url", "?")
    raise _rq.exceptions.ConnectionError(
        f"conftest: outbound embed calls are blocked in tests ({url})")


patch("app.database.requests.post", side_effect=_no_outbound_embed).start()

# -- The cross-encoder's download, closed (2026-10-21) --
# app.rerank._get_encoder imports fastembed's TextCrossEncoder when first asked
# and builds it against FASTEMBED_CACHE - the fresh, empty test dir above - so
# the first test to reach it would DOWNLOAD the model from the Hugging Face
# hub. No test reaches a real load today, which is luck: on a sibling
# deployment the same download hung under pytest in the deploy gate's
# production image on 2026-10-21 (three 25-minute runs, each at the same test,
# through the eval run route's reranker preflight - rerank.status(); the same
# download took 5 s outside pytest there, and the test passed in 2 s with
# HF_HUB_OFFLINE=1). The suite loads no model: this module's constructor
# raises, _get_encoder records the load error, status() answers 'not loaded' at
# once, and retrieval falls back to retriever order - the fallback the code
# already has for a failed load. A test that wants an encoder installs its own:
# the provider tests reach the module by attribute (import
# fastembed.rerank.cross_encoder as fce) and set TextCrossEncoder on it per
# test, so the stub hangs off the real, empty fastembed.rerank package too -
# both import paths see the one module. Pinned by test_reranker_never_loads.py.
import sys as _sys  # noqa: E402
import types as _types  # noqa: E402
import fastembed.rerank as _fastembed_rerank  # noqa: E402  (an empty package - no model)
_no_cross_encoder = _types.ModuleType("fastembed.rerank.cross_encoder")


def _no_reranker_model(*args, **kwargs):
    raise RuntimeError("conftest: the test suite loads no reranker model "
                       "(a real TextCrossEncoder is a network download)")


_no_cross_encoder.TextCrossEncoder = _no_reranker_model
_fastembed_rerank.cross_encoder = _no_cross_encoder
_sys.modules["fastembed.rerank.cross_encoder"] = _no_cross_encoder

# Nor does any test read Anthropic's live model list - a requests.get, which
# the block above does not cover. Every Anthropic request asks the catalog how
# much room its model needs (model_catalog.output_room, 2026-10-09), so a test
# of any call site would. The list comes only through a test's own stand-in
# for requests.get (the picker tests serve one); otherwise the catalog sees
# none and its fallbacks answer.
import requests as _requests  # noqa: E402
from az_core import model_catalog as _model_catalog  # noqa: E402

_real_fetch_list, _real_get = _model_catalog._fetch_list, _requests.get


def _model_list_offline():
    return _real_fetch_list() if _requests.get is not _real_get else []


patch("az_core.model_catalog._fetch_list", side_effect=_model_list_offline).start()


# (pytest_configure quieted chromadb's own pydantic deprecation warning, the
# only warning the suite printed, from 2026-11-22 until chromadb left on
# 2026-12-01 and took the warning with it. Nothing is filtered now.)


_ADMIN = {"username": "testadmin", "password": "AdminPass1"}


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        # The claim code is REQUIRED since 2026-08-27 - /api/auth/setup hands
        # out ownership of the deployment, so it now takes a secret minted at
        # boot and printed to the container logs. Read here rather than
        # hard-coded: the generated value is per-process by design, and a
        # fixture pinning a literal would be asserting the code is predictable,
        # which is the one property it must not have.
        from app import security
        c.post("/api/auth/setup",
               json={**_ADMIN, "claim_code": security.setup_claim_code()})
        yield c


@pytest.fixture
def chat_route_src() -> str:
    """The chat route's source as ONE text: chat() plus the two functions it
    was split into 2026-09-28 (one turn at a time - the guard sits between the
    gates and the answer). Every guard that used to inspect chat() alone reads
    this, so the split moved no guard's meaning, and a further split cannot."""
    import inspect
    from app.routers import chat as chat_mod
    return "\n".join(inspect.getsource(f)
                     for f in (chat_mod.chat, chat_mod._chat_gates, chat_mod._chat_answer))


@pytest.fixture
def admin_headers(client):
    r = client.post("/api/auth/login", json=_ADMIN)
    assert r.status_code == 200, f"Admin login failed: {r.text}"
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def real_embed(monkeypatch):
    """Puts the unpatched _embed back for one test (AZ-02's lane probe; see
    the note above the _embed patch). The test answers requests.post itself."""
    import app.database
    monkeypatch.setattr(app.database, "_embed", _REAL_EMBED)


@pytest.fixture(autouse=True)
def _extractor_stub(monkeypatch):
    """The extractor service's stand-in, for every test (2026-11-01). PDF and
    Word files go to that service over a Unix socket and the suite runs none,
    so app.text_extract's one call to it is answered by tests/extractor_stub.py
    instead; a test sets STUB.answer_with to put the service in another state.
    The client's own wire handling is tested in test_text_extract.py with a
    fake socket, and the service itself in extractor/tests/."""
    from app import text_extract
    from tests.extractor_stub import STUB
    STUB.answer_with = None
    STUB.calls.clear()
    # raising=False: on code from before the service the attribute does not
    # exist, and test_extraction_one_door.py must fail there for its own
    # reasons, not here.
    monkeypatch.setattr(text_extract, "_ask_extractor", STUB, raising=False)
    yield STUB


@pytest.fixture(autouse=True)
def _reset_setup_throttle():
    """Clear the always-on auth-abuse counters between tests (2026-08-27).

    The throttles (claim, auth, chat), the MFA challenge guard and the guest
    budget keep their state in one database-backed store since 2026-09-11
    (app/state_store.py - restart-proof by design, which also means it is
    shared by every test in this session), and several test files post to
    /api/auth/setup - without this reset the later ones start colliding with
    the limit as the suite grows. Isolation, not a weakened control.
    """
    from app import state_store
    state_store.clear()
    yield
    state_store.clear()


# -- A real vector store, for the tests whose point is what it holds ----------
# The suite's default store is the stand-in above, which stores nothing. A test
# about the rows a store actually keeps - metadata that merges, a filter that
# matches, a row that survives a failed write - asks for this fixture: a real
# Postgres with pgvector at AZ_TEST_VECTOR_DATABASE_URL (and
# AZ_TEST_VECTOR_DB_PASSWORD when the URL carries none), its tables emptied
# before and after. CI starts one from the image docker-compose.yml pins and
# sets AZ_TEST_REQUIRE_VECTOR_DB=1, so a missing database FAILS there; on a
# workstation without one these tests skip and say so (packages/az-core/tests/
# test_vector_store.py's docstring has the one docker command that starts one).
# It replaces the in-memory chromadb these tests ran against until 2026-12-01.

def _real_store_or_skip():
    dsn = os.getenv("AZ_TEST_VECTOR_DATABASE_URL", "")
    if not dsn:
        if os.getenv("AZ_TEST_REQUIRE_VECTOR_DB") == "1":
            pytest.fail("AZ_TEST_REQUIRE_VECTOR_DB=1 and no AZ_TEST_VECTOR_DATABASE_URL: "
                        "the real-store tests must run here, not skip")
        pytest.skip("no AZ_TEST_VECTOR_DATABASE_URL: this test needs a real Postgres "
                    "with pgvector")
    # The real class, not the stand-in conftest patched over the name.
    return _REAL_PG_CLIENT(dsn, password=os.getenv("AZ_TEST_VECTOR_DB_PASSWORD") or None,
                           pool_size=4)


@pytest.fixture
def vector_store():
    store = _real_store_or_skip()
    store.list_collections()          # the tables exist from here

    def wipe():
        with store._cursor() as cur:
            cur.execute("TRUNCATE az_vector_records, az_vector_collections")

    wipe()
    yield store
    wipe()
    store.close()

