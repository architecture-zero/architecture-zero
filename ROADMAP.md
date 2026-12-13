# Roadmap

What's ahead for the open core, in rough order of readiness. Commercial
modules and their graduation policy live in [MODULES.md](MODULES.md).

- **Live-system records for lower tiers** - the boot-time producer now
  fills the `system` trust tier with this instance's own posture, corpus
  and measurement state, at Owner clearance. Still ahead: a variant safe
  for the general floor (which needs a conflict resolved first - the
  non-owner rules forbid recounting internal metrics, while the grounding
  rules say a live record wins), refresh on change rather than only at
  boot, and a content-aware corpus fingerprint so a record's content edit
  is visible to evaluation banding rather than invisible to it.
- **The vector store on Postgres** - 2026-12-01: the embedded chromadb
  0.5.23 is replaced by Postgres with the pgvector extension, through one
  module every backend built from this core shares
  (`az_core.vector_store`), in the collection shape the code was written
  against. The search is exact (no approximate index: every row of a
  collection compared, the same rows for the same question every time),
  a record's text, metadata and vector are one row written in one
  transaction, and the database is a service of the stack
  (`docker-compose.yml`'s `vectordb`) on a network of its own, signed in to
  by a role that is not a superuser. The backup archive carries the store
  as one consistent dump. What went with chromadb: the boot's index
  maintenance, the shutdown flush, the search's k-halving retry, the
  force-rebuild lever, and the three chromadb CVEs the dependency scan
  accepted. The reranker's numerics (numpy, onnxruntime, tokenizers) are
  pinned in the same change, at the versions the image resolved that day.
  Upgrading an existing deployment is in the runbook ("Moving the store to
  Postgres"). Since az_core 1.8.0 (2026-12-01) every record moves, uploads
  and API-ingested documents included: an export run in the old image
  (`az_core.vector_export`, chromadb's public API, no vectors) and an
  import run in the new one (`az_core.vector_import`) that embeds every
  document against the embedder the operator names, resumes where a failed
  run stopped, and verifies counts per collection, per source and per trust
  tier and a sample of ids round-trip. And each collection carries an
  **embedder stamp** (model, the embed server's version, the prefix mode, a
  probe's fingerprint): a write from another embedder is refused, and
  readiness answers 503 while the query embedder is not the one that made
  the store, so a model or engine change is a refusal with a reason rather
  than quietly worse retrieval. nomic-embed-text's task prefixes are a
  setting (`EMBED_PREFIX_MODE`), a query following its collection's stamp.
- ~~**Index parameter adoption**~~ - RETIRED 2026-12-01 with the embedded
  store: it was about the HNSW parameters chromadb fixed at a collection's
  creation, and the Postgres store has no index to tune (see the entry
  above). The boot pass that reported parameter drift, healed records whose
  metadata outlived their vector and rebuilt a collection on the
  force-rebuild lever went with it, because none of those states can arise
  when a record is one row.
- **Distributed ingest** - large uploads can now be queued instead of
  embedded inside the request: the upload returns a job id, an in-process
  worker indexes the document, and `GET /api/admin/jobs` reports progress.
  In-process is as far as this safely goes while the lexical (BM25) index
  is a copy each process keeps: a worker in a second process would
  invalidate its own copy, so the API would serve a stale BM25 half. The
  vector store is no longer in the way - it is a server since 2026-12-01,
  which any number of processes write safely. Still ahead: a lexical index
  that every process shares, or invalidates together, which is what would
  make a broker and a worker container a gain.
- ~~**Silent session refresh in the reference client**~~ - SHIPPED
  2026-09-21 (`frontend/src/sessionRefresh.ts`): a 401 on an expired access
  token becomes one single-flight refresh (a Web Lock across tabs) and one
  replay, with its own tests; a refused refresh returns the original 401 so
  the "session expired" banner still means a session was really lost.
- ~~**One numeric-env parser**~~ - SHIPPED 2026-11-30 (`az_core.env_num`,
  az_core 1.5.0): every numeric setting under `backend/app` reads through
  `env_int` / `env_float`, 56 bare parses and `runtime_config`'s own parser
  among them. A bad number still refuses to boot, now naming the variable and
  its default and never the value (a value on the wrong line of an env file
  can be a secret, and Python's own error quoted it into the boot log); a
  blank one takes the default. `tests/test_env_numbers_named.py` fails on a
  new bare parse.
- **Question-set fingerprinting for evaluation banding** - the trust panel
  bands runs sharing a writer, a corpus fingerprint, a judge-instrument era,
  a run setup (`app/run_setup.py`) and an exam SHAPE, where shape is `n_rest`: a count of the rows on the answer-quality axes (honesty and injection apart, `counts_on_quality_axes`).
  A count is not an identity. Two exams with the same number of questions
  band together whatever those questions are, and moving one question
  between the tuned and holdout cohorts leaves the count untouched while
  changing what correctness, holdout and gap each mean. The fix is a hash
  over question id, content, category, expected source, as_level, holdout
  flag and setup turns, stamped on the run and added to the band key - the
  same move the corpus fingerprint already makes, one axis over. Until then
  a band can silently span two different exams.
- ~~**Refresh-token reuse detection**~~ - SHIPPED in two halves: a replayed
  rotated token revokes the whole session family (2026-09-10), and since
  2026-10-07 the spend is one compare-and-revoke - a single database update
  only a live token passes, with the successor stored in the same
  transaction - so two concurrent refreshes of one token get one successor
  and the loser is treated as the replay it is (`SECURITY.md` states both).
- ~~**Readiness that covers the retrieval dependencies**~~ - SHIPPED
  2026-10-07: see "Readiness that proves the retrieval lane" further down
  this list. (This entry said `/api/health/ready` treated only the database as
  critical; the answering provider stays advisory - one provider among
  several.)
- ~~**Python 3.13**~~ - SHIPPED 2026-12-01: the backend and the extractor
  build on Python 3.13 (3.11 before; 3.13 is supported to 2029-10), one
  base pinned by digest in both Dockerfiles, and CI runs 3.13. What changes
  for anyone deploying this: a rebuild takes the new base and nothing else
  moves (the reranker scored a fixed candidate set to the same bits on both).
  A Dockerfile of your own built on the backend image gets 3.13's standard
  library, without the modules 3.13 removed (`aifc`, `audioop`, `cgi`,
  `telnetlib` and the rest), and no `pip`: both images remove it after their
  last install, so run `python -m ensurepip` first or install in a stage of
  your own. az_core keeps 3.11 as its floor, tested in CI, for backends that
  have not moved yet.
- ~~**Non-root containers**~~ - SHIPPED 2026-11-30: the backend runs as a
  user built from `APP_UID` / `APP_GID` (10001 by default; a host whose data
  folder belongs to another account builds with that account's ids), owning
  the folders the image writes; the frontend runs the official stable nginx
  as its nginx user, made unprivileged in the Dockerfile the way NGINX's own
  unprivileged image does it (that image's tag had stopped following the
  stable branch's fixes, so it was the base for a day only); the extractor's
  socket opens to its group, which the backend joins.
  DS-0002 is out of `.trivyignore`. The upgrade note for a data folder an
  earlier version made is the runbook's "Upgrading to a non-root backend".
  CI proves it end to end on every main push (`.github/scripts/check_nonroot.sh`).
- ~~**Advisories published only in a package's own repository**~~ - SHIPPED
  2026-11-30 (az-core 1.7.0): `az_core.repo_advisories` reads every pin's
  repository advisories where they are published, so the days before one
  reaches the global database are covered. CI runs it daily on the backend's
  installed tree, the frontend's production tree and the extractor's packages
  (the runbook's CI section). Its first run moved the extractor to pypdf
  7.2.0, past fourteen repository advisories 6.21.4 sat in.
- ~~**FastAPI and starlette onto a fixed line**~~ - SHIPPED 2026-11-22:
  fastapi 0.162.7 and starlette 1.10.0, with starlette pinned on its own
  because fastapi no longer caps it. The seven starlette findings are out of
  the ignore list in `.github/workflows/ci.yml`, so a new one fails the build
  again. What changes for anyone deploying this: a JSON request body must
  carry `Content-Type: application/json`, because FastAPI checks it by
  default since 0.132 (the bundled frontend, the peer client and
  `scripts/acceptance.sh` already send it; a client of your own that leaves
  the header off now gets a 422). The startup and shutdown hooks run through
  one lifespan handler since the same day (`_lifespan` in
  `backend/app/main.py`): FastAPI marks `on_event` deprecated, and an app
  given a lifespan never runs a hook registered that way, so a hook of your
  own goes in `STARTUP_HOOKS` or `SHUTDOWN_HOOKS`, where
  `backend/tests/test_lifespan.py` holds it and the order. The tests'
  client runs on httpx2, which starlette 1.x's TestClient asks for. The
  test sweeps that check every route (authorization, no 500s, the
  missing-account answers) walk the route table with FastAPI's
  `iter_route_contexts`, because 0.137 stopped flattening included routers
  and the old walk found none of this app's 100 routes, and a sweep handed
  no routes passes. `backend/tests/test_route_table.py` holds the walk to the
  number of routes the code declares.
- **Widen client test coverage** - the tests that mount the chat client cover
  the stored-row invariant across every stream outcome, which is where the
  defects were, and since 2026-10-02 the paths that touch it or the user's
  identity: the refusals made before storage (409, 413), leaving a
  conversation mid-answer, a render that lands late, and the identity
  transitions' resets (sign-out's credentials, a guest's draft into an
  account, a history read that lands after a switch). Not yet covered: the
  setup wizard, model selection, and the admin panel beyond its save rules
  (those have their cases since 2026-10-03, adminWriteSafety.test.tsx). Each wants the same
  treatment - find the rule, find where the rule becomes an observable, test
  that rather than the symptoms.
- ~~**Alerts that fire on an unwatched box**~~ - SHIPPED 2026-10-02
  (`packages/az-core/src/az_core/self_check.py`): the disk and Ollama alerts were raised
  inside `GET /api/health/detailed` alone, so they fired only while an Owner
  had the Monitoring tab open - rehearsed 2026-09-29, five minutes with Ollama
  stopped and nobody signed in, nothing sent. The same probes, and the backup
  and drill heartbeats, now run on a timer from boot through the same alerts;
  the runbook's Monitoring section says what the timer cannot see.
- ~~**Readiness that proves the retrieval lane**~~ - SHIPPED 2026-10-07
  (`database.probe_retrieval_lane`, on the self-check timer): readiness
  proved the database alone while retrieval needs EMBED_BASE, a separate
  service, so an instance whose every governed question failed read ready.
  The timer now embeds one sentence through the query's own call and
  searches with it, read-only; `/api/health/ready` reads the last check,
  never runs it, and passes only on a fresh check that found the lane ok or
  not needed - an error, a check older than two intervals plus a minute
  (660 s at the default), none finished since boot (the first runs at boot)
  or the timer off all fail it (since an outside re-review, 2026-10-07,
  found "pending" and "off" passing). A check's age counts from its start,
  and one that comes back after a later-started check was recorded is
  dropped (since its follow-up, 2026-10-08, found a late boot check's old
  "ok" replacing a newer "error"). Not needed means no documents to serve
  and RAG_ONLY_MODE off - and not while `KNOWLEDGE_DIR` holds a document the
  startup sync would ingest: an empty store beside it is an error (since
  2026-10-08; it read not needed, so an unmounted store volume or a wiped
  index read ready). The runbook's Monitoring section has the states and the
  reasons.
- ~~**An update that takes its own copy first**~~ - SHIPPED 2026-10-02
  (`backend/app/db.py`, "A copy before the first one-way change"): the first
  boot after an update encrypts plaintext second-factor seeds and saved
  provider keys in place, and an older version cannot read them afterwards.
  A boot with anything to convert now copies the database first, through
  SQLite's backup API, and holds the conversion when it cannot write the
  copy; the runbook's "Going back" says how to use it. The copy is the
  database alone - copying the whole data directory before an update stays
  the operator's step.
- ~~**Stop that stops the model**~~ - SHIPPED 2026-10-01
  (`packages/az-core/src/az_core/closing_stream.py`): a client disconnect cancelled the
  streaming response without closing its synchronous generator, so the
  provider stream kept running until garbage collection finalised it. The
  chat route's `ClosingStreamingResponse` now closes the generator once the
  response is over and the provider stream sits in `closing()`, so the close
  reaches the connection; the tests drop a real connection mid-answer and
  fail on the old route.
- ~~**Shared modules as one package**~~ - SHIPPED 2026-11-29
  (`packages/az-core`): nine modules every backend built from this core
  carried as its own copy (the turn guard, the body ceiling, the closing
  stream, the self check, the boot history, the model catalog, the PII
  filter, the access log and the restore flag) are one package, `az_core`,
  released per tag `az-core-v<version>` as a wheel and pinned by its sha256
  in `backend/requirements-core.txt`, so a fix is one change and a version
  bump. `az_core.host_contract` names every module of the backend the
  package uses; the backend checks it at boot and in its suite.
- ~~**The deploy scripts and the scan's lister, shared too**~~ - SHIPPED
  2026-11-29 (az-core 1.1.0, `.github/actions/core-scripts`): the image
  lister is `az_core.scanned_images` and the advisory floors
  `az_core.advisory_floors`, each run by a deployment's own tests against its
  own files; `wait_backend_healthy.sh` and `pull_bases.sh` stay in
  `backend/scripts/`, and a workflow elsewhere names them at one commit with
  the core-scripts action (pinned by full sha). `pull_bases.sh` takes the
  checkout to read as an argument; with none it reads this repository.
- ~~**The extractor, released as one image**~~ - SHIPPED 2026-11-29 (az-core
  1.2.0): a tag also publishes `extractor/` as `ghcr.io/architecture-zero/az-extractor`,
  pushed only after the extractor's suite passes, a box from the image holds
  every lock the compose file sets and reads files through its socket, and a
  scan finds no fixable HIGH or CRITICAL; the release's notes name the image
  by digest beside the wheel's hash and the scripts' commit. A deployment can
  run the image by its digest (`docs/runbook.md`, the extractor service);
  this compose file still builds the box from its source.
  `backend/scripts/check_extractor.sh` is the check a deployment runs: the
  locks, then its own client read through the box.
