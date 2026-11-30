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

Two more serve a repository's files and its CI rather than a running backend
(since 1.1.0). They import nothing from a host:

| Module | What it does |
|---|---|
| `scanned_images` | every image a stack pulls or builds, once each: what the weekly image scan reads (`python -m az_core.scanned_images --root . --json`), and the Dockerfile bases a build host pulls first (`--bases`, standard library only) |
| `advisory_floors` | version floors for advisories the dependency scan cannot see; a backend's tests run `problems()` on its own `requirements.txt` and `installed_problems()` in its image |

The deploy scripts every backend runs on its build host (`wait_backend_healthy.sh`,
`pull_bases.sh`) are not in the package: they are the core's
`backend/scripts/`, which the core-scripts action (`.github/actions/core-scripts`,
pinned by commit) puts in a workflow job's environment as `AZ_CORE_SCRIPTS`.

## The host contract

The first nine modules run inside a backend and use some of that backend's own modules
by name (its logger, metrics, alerting, settings and database).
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
   checks the tag names the version, runs the tests, builds the wheel and
   publishes it with its sha256 on the GitHub Release.
4. Bump each backend's `requirements-core.txt` to the new line.
