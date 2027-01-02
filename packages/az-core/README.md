# az-core

The modules every Architecture Zero backend shares, in one place. A backend
pins one released version instead of carrying its own copy, so a fix to one of
these modules is one change here and a version bump in each backend.

| Module | What it does |
|---|---|
| `turn_guard` | one chat turn at a time per caller and session |
| `body_limit` | the request-body ceiling, before any parser |
| `closing_stream` | a streaming response that closes its generator when the client leaves |
| `self_check` | the instance checks itself on a timer: disk, model server, backups |
| `boot_history` | the crash-loop signal behind readiness |
| `model_catalog` | model families that follow the newest release, pins that do not |
| `pii` | the PII patterns and the streaming answer filter |
| `access_log` | drops query strings from uvicorn's access log |
| `restore_flag` | a database a restore put back keeps no session |
| `eval_hold` | while an eval pass runs, the knowledge base holds still (since 1.9.0) |

Two more serve a repository's files and its CI rather than a running backend
(since 1.1.0). They import nothing from a host:

| Module | What it does |
|---|---|
| `scanned_images` | every image a stack pulls or builds, once each: what the weekly image scan reads (`python -m az_core.scanned_images --root . --json`), and the Dockerfile bases a build host pulls first (`--bases`, standard library only) |
| `advisory_floors` | version floors for advisories the dependency scan cannot see; a backend's tests run `problems()` on its own `requirements.txt` and `installed_problems()` in its image |

One more, since 1.3.0, also free of any host: `clock.utcnow()`, the value the deprecated `datetime.utcnow()` returned (naive UTC, the shape every stored timestamp holds), from the call that is not deprecated. A backend calls it wherever it stamped a stored time.

And since 1.4.0: `totp.matched_step(seed, code)`, the one check of an authenticator code's time step (the step before, the current one or the next, or None), which every door asks through the backend's `security.totp_code_refusal`; and `totp.now()`, the one clock it reads, which a test pins so the code it makes and the check that reads it share one moment. pyotp is the backend's.

And since 1.5.0: `env_num.env_int(name, default)` and `env_float(name, default)`, the one parser for a numeric setting read from the environment. An unset or blank variable takes the default; a value that is not a number refuses to boot with an error naming the variable and its default, never the value.

1.6.0 changes no module here. The release carries the extractor image whose socket opens to its group (0o660), which a backend that runs as a user of its own joins, and `check_extractor.sh` reading through it as such a user (the non-root containers, 2026-11-30). A surface takes 1.6.0 in the same commit that gives its backend that user.

And since 1.7.0: `repo_advisories`, each pinned package's own repository advisories. A project can publish an advisory in its own GitHub repository days before it reaches the global database pip-audit and npm audit read, and in that window those scans pass. This reads every pin's source repository from its registry, that repository's published advisories, and fails when a pin sits in a range not accepted with a reason. Standard library only, like `scanned_images`:

```
python -m az_core.repo_advisories --installed --package-lock frontend/package-lock.json \
    --accept-file backend/repo-advisories-accepted.txt
```

Run it in an environment that holds exactly the image's packages (`--installed` reads the transitive tree). Exit 1 is a pin in an unaccepted range, exit 2 a registry or repository it could not read (a scan that read nothing never passes). An acceptance that no longer holds a pin is named, and so is every gap: a package whose registry names no GitHub repository, or a range it cannot read. The release also carries the extractor on pypdf 7.2.0, past fourteen of pypdf's repository advisories its 6.21.4 sat in.

And since 1.8.0: `vector_store`, the vector store every backend searches: Postgres with the pgvector extension, in place of the embedded chromadb 0.5.23 each backend carried. `PgVectorClient(dsn, password=...)` hands out collections with the calls, filters and return shapes the backends were written against (`get`, `query`, `add`, `upsert`, `update`, `delete`, `count`; equality, `$and` and `$or` on metadata; metadata that merges on `upsert` and `update`; embeddings back as a numpy array; cosine distance), so a backend's call sites keep their shape. The search is exact: no approximate index, every row of a collection compared, the same rows for the same question every time. Every value is a bound parameter; collection names keep chromadb's rule and filter keys are checked before any SQL. `dump(file)` writes the whole store as one consistent snapshot, a psql script that puts it back, and `check_records(ids, metadatas, documents)` asks the store's refusals without a database, for a caller that drops a stored row before it writes its replacement. A connection failure is raised with the driver's reason and never the password, in any form it was given. It is the one module with dependencies of its own, psycopg 3 and numpy, named as an extra (`pip install "az-core[pgvector]"`) so the other modules still install nothing; a backend pins both itself. It reads nothing from the backend, so it is not part of the host contract. The same release moves `restore_flag`'s one read of the host from `app.database._CHROMA_PATH` to `app.runtime_config._DATA_DIR` (the same folder; the vector store no longer keeps files there): a backend takes this version in the same commit that moves its own store.

1.8.0 also carries the embedder stamp and the tool that moves a store, the two things that make the move safe to run:

- `embedder_stamp`: which embedder made a collection's vectors - the model, the embed server's reported version (Ollama's `/api/version`), the prefix mode (`none`, or `nomic`: nomic-embed-text's `search_document: ` / `search_query: ` task prefixes) and a probe's fingerprint (a fixed public sentence embedded, scaled to unit length, rounded, hashed; the unit vector kept beside it). `make`, `check`, `differences(stored, live, min_cosine)` (each differing field named with both values, never a vector; two probes match on equal hashes or a cosine of at least 0.9999, the same model and version on a GPU and a CPU), `label` and `accepts` (an operator's acknowledgment names exactly one embedder), `prefixed(text, mode, kind)`. Standard library only.
- In `vector_store`, each collection's stamp in an `embedder` column of its own (added to a table made before it; carried by `dump`, format 2): `Collection.embedder`, `read_embedder()`, `set_embedder(stamp, replace=False)`, `check_embedder()`, and `PgVectorClient.embedder_stamps()`. A client built with `stamp_provider` (the live embedder's stamp, from memory) stamps a collection at its first write of vectors and refuses, with `EmbedderMismatchError`, a write from another embedder (`stamp_check` decides; `differences` by default). `create_schema=False` makes a client that never creates the tables, for a dry run.
- `vector_export` (the export half; runs as a lone file in the image that ran chromadb, nothing but the standard library at its top): every collection's ids, documents and metadata through chromadb's public API, no vectors, into one JSONL file - created new, 0600, never inside a git working tree or the store's own folder, removed if the export fails part way - with an end line the import requires. `--from-database` reads a Postgres store into the same file, for the next change of embedder.
- `vector_import` (the other half; `python -m az_core.vector_import`, in the new image): checks the whole export first, stamps the embedder the operator names (`--embed-base`, `--embed-model`, `--prefix-mode`), plans against the store (a row already there with the same text and metadata is kept, which is the resume point; a store holding other ids, unstamped rows or another embedder's stamp is refused before anything is written), embeds in batches with retries and a growing pause, writes ids, text and metadata verbatim, then verifies: counts per collection, per `source`, per `trust` value and per trust tier, the vectors' width, and a sample of ids whose text, metadata and vector round-trip. `--dry-run` embeds and writes nothing; `--verify-only` writes nothing. The embed base URL is checked (http or https, no credentials, no query), no redirect is followed and no proxy taken from the environment, and a header's value comes from the environment, over https only. Exit 0 verified, 1 failed part way or a difference found, 2 refused with nothing written.

1.8.1 changes no module here. The release carries the extractor image on Python 3.13 (the core moved from 3.11, 2026-12-01): the base both the core's images build on, pinned by digest, with no setuptools or wheel in the box. Its socket, its wire and its locks are as they were. The package still installs on 3.11 and later, and its tests run on 3.11 and 3.13, so a surface still on 3.11 can take it; the extractor is a box of its own behind the same wire, so a backend on either Python reads through it. `check_extractor.sh` now runs the client in the core's 3.13 base by default: a surface whose backend still builds on 3.11 names its own base in `CHECK_EXTRACTOR_CLIENT_IMAGE`, or moves in the same commit.

1.8.2 changes no module here. Its extractor image runs pypdf 7.3.1, past three of pypdf's repository advisories published 2026-12-08 (GHSA-q6rc-4jr6-xr5p, GHSA-qhwx-25gm-r8w7, GHSA-cqgj-xrgp-fjxw: unbounded memory on a crafted file's character maps, named destinations and outlines), which 7.2.0 sat in. The box's memory cap already held each to the one file that carried it. 1.7.2 carries the same pin for a backend still on the 1.7 line.

1.8.3 adds no module. `self_check.ollama_can_chat(model)` is the one rule for which of Ollama's models a model picker may offer (each backend's model route carried its own copy since 2026-12-11): `capabilities` decide when Ollama sends them, the name when it does not. `vector_store.FILTER_KEY_MAX` names the longest key a filter may take (64, unchanged), for a backend that builds keys from outside names and used to copy the number. And `vector_import` names its client on every request (`az-core-vector-import/<version>`): common bot rules in front of an embedding server refuse Python's default User-Agent, and a `--header-env User-Agent` still wins.

1.8.4 changes no module here. Its extractor image runs pypdf 7.4.0, past two of pypdf's repository advisories published 2026-12-14 (GHSA-rvrg-hgq3-7xhv, GHSA-897p-rv66-3vvf: large memory use on a crafted file's decoded streams and article threads), which 7.3.1 sat in. The box's memory cap already held each to the one file that carried it.

1.8.5 changes no module here. The release carries `hand_over.sh` in the core's scripts (below), with `hand-over.txt`, the core's own list: one way for a deploy job and a restore by hand to hand a deployment's folders and volumes to the user its containers run as. Run as root it works on the host, with no image; otherwise in one throwaway container. Either way it never follows a symbolic link (every `chown` carries `-h`). A surface that takes this release keeps its own list and calls the script where its deploy handed over inline.

1.8.6 changes no module here. Its extractor image runs pypdf 7.4.1, past two of pypdf's repository advisories (GHSA-rvrg-hgq3-7xhv, published 2026-12-14, whose range moved past 7.4.0 after 1.8.4 shipped it, and GHSA-rv89-cpj4-746j, published 2026-12-17: large memory use on a crafted file's decoded streams and ASCII85 data), and the image is rebuilt on its pinned base, so its operating-system upgrade takes Debian's shadow 1:4.17.5-0+deb13u1 (CVE-2026-150246, a privilege escalation through AccountsService, which the box does not run). The box's memory cap already held each to the file that carried it.

1.9.0 adds `eval_hold`: while an eval pass runs, the knowledge base holds still, so a pair of passes measures one corpus. Until then nothing held ingestion during a pass, and a pair was lost to a sync that ingested two small edits during its first pass (two corpus fingerprints). A pass takes the hold (`take`, or `hold()` around a script's whole run, which can wait for a busy corpus) only once the corpus has gone `EVAL_HOLD_QUIET_SECONDS` (60) without a write, so it never starts in the middle of a sync, and gives it back when it ends. The hold is one row in the backend's own state store, so the backend's threads, a script run beside it and a deploy step (`python -m az_core.eval_hold status`) read one answer. A backend runs every corpus write inside `corpus_write()`, and enters it before any lock it takes around a write. The outermost one on a thread asks the hold: a writer on a background thread waits there, holding no lock, while a pass holds the corpus and goes on after, nothing dropped. One inside another never waits (its thread may hold a lock the pass needs) but stamps the write time, so a long write keeps the corpus from reading quiet; a request thread or the event loop is refused with `EvalHoldActive`, which the backend answers 409, and a route that writes asks `refuse_writes()` before it starts. The pass's own thread is `exempt()`. A writer stamps before it reads the hold a second time and the take reads the stamp after it lands the hold, so a write and a take never both miss each other. A dead pass frees the corpus by itself: the holder beats, the row expires `EVAL_HOLD_TTL_SECONDS` (300) after its last beat, and a hold whose process is gone is cleared on the next read. Writers fail open on a store they cannot read (logged); a take fails closed. The module reads the backend's `app.state_store` (`get`, `put`, `put_if_absent`, `update`), which the host contract now lists. Its extractor image runs pypdf 7.4.2: GHSA-rv89-cpj4-746j's range moved past 7.4.1 on 2026-12-19, after 1.8.6 shipped it (7.4.1's upper limit for ASCII85 data had a typo), and the box's memory cap held it to the file that carried it.

1.10.0 adds `chunking`, the one splitter a document is cut with, moved here from the core's backend: `chunk_markdown_sections(text)` for any document (one piece per `## ` section, its heading kept with it and carried again on each piece of an oversized one, plain windows for text with no sections), `chunk_dated_markdown(text)` for a log, `chunk_plain(text)` for windows alone. Every backend had cut an upload into blind 1000-character windows of its own, which could leave a table in one piece and the heading that names it in another; only a file sync cut by section. It reads nothing of a host's. Its extractor image still runs pypdf 7.4.2: GHSA-rvrg-hgq3-7xhv's range moved past it (7.5.0 is named as the fix and is not on PyPI, read 2026-12-31), and the box's memory cap holds it to the file that carries it (`extractor/repo-advisories-accepted.txt`).

1.11.0 changes how `chunking` cuts a section too long for one piece. It went by character count alone, so a long table was cut in the middle of a row and every piece after the first held values with no column names. Now the cut goes at a deeper heading first (short neighbours kept together), then at the end of a table's row, and only then at the character count with its overlap. What a piece would lose is put in front of it: the headings above it, the table's header row, and the first cell of a row that is itself longer than a piece. A last piece that only repeated the end of the one before it is gone, and a heading longer than half a piece is no longer copied onto every piece (one such heading could store an upload two hundred times over). Prose is cut as it was. `CHUNKER_VERSION` is 4, so a backend that keeps it in a file's fingerprint cuts every file again once by itself; one that does not sends its files again. `chunk_plain` is unchanged. Its extractor image is as in 1.10.0.

The deploy scripts every backend runs on its build host (`wait_backend_healthy.sh`,
`pull_bases.sh`, since 1.2.0 `check_extractor.sh`, and since 1.8.5
`hand_over.sh`, which hands the folders and volumes a deployment's containers
write to the user they run as, from a list the deployment keeps) are not in the package:
they are the core's `backend/scripts/`, which the core-scripts action
(`.github/actions/core-scripts`, pinned by commit) puts in a workflow job's
environment as `AZ_CORE_SCRIPTS`.

## What a release carries

A tag `az-core-v<version>` is one version of everything a deployment takes
from the core, and its GitHub Release names all three pins:

| What | Where it comes from | How a deployment pins it |
|---|---|---|
| this package | the wheel on the release | its sha256, in `backend/requirements-core.txt` |
| the extractor (since 1.2.0) | the image `ghcr.io/architecture-zero/az-extractor`, built from `extractor/` at the tag | its digest, as the extractor service's `image:` in each compose file |
| the deploy scripts | `backend/scripts/` at the tagged commit | the commit, in each `uses: architecture-zero/architecture-zero/.github/actions/core-scripts@<sha>` |

The image is pushed only after the extractor's suite passes, a box from it
runs with every lock the compose files set and reads files through its socket
(`check_extractor.sh`), and a scan finds no HIGH or CRITICAL finding with a
fix. Its base is patched as of the release, and no later: a base fix reaches a
deployment with the next release. The core itself builds the extractor from
`extractor/`, its source, as anyone running the core from a clone does.

## The host contract

The first nine modules, and `eval_hold` since 1.9.0, run inside a backend and use some of that
backend's own modules by name (its logger, metrics, alerting, settings, database and state store).
`az_core/host_contract.py` lists every one. A backend calls
`az_core.host_contract.check()` at startup and in its tests; it raises, naming
each missing entry, when the backend does not offer one. The package's own
tests keep the list exact.

The package declares no dependencies on purpose: the backend's own pins
(fastapi, starlette, anyio, requests, SQLAlchemy, redis) are the ones that
apply.

## Pinning a release

A backend's `backend/requirements-core.txt` holds one line, the release's
wheel and its sha256:

```
az-core @ https://github.com/architecture-zero/architecture-zero/releases/download/az-core-v1.0.0/az_core-1.0.0-py3-none-any.whl --hash=sha256:<the release's sha256>
```

and its Dockerfile installs it on its own:

```
pip install --no-cache-dir --no-deps --require-hashes -r requirements-core.txt
```

pip refuses a wheel whose hash differs, so nothing changes under a backend
without a commit in that backend.

## Making a release

1. Change the code here, and the version in `pyproject.toml` and
   `src/az_core/__init__.py` (the tests hold them equal).
2. Push. CI runs this package's tests and the backend's whole suite against
   this source.
3. Tag the commit `az-core-v<version>` and push the tag. The release workflow
   checks the tag names the version, runs the package's tests and the
   extractor's, builds the wheel and the image, checks and scans the image,
   pushes it, reads its digest back from the registry, and publishes the
   release: the wheel, and the three pins in its notes.
4. In each deployment, one commit: the `requirements-core.txt` line, the
   extractor's `image:` in each compose file, and every core-scripts `uses:`
   line, all from the release's notes.
