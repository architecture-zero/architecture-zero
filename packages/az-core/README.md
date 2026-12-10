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

1.7.1 changes no module here. It rebuilds the extractor image on its base as patched the day it was cut (2026-12-08: Debian's OpenSSL fix for two QUIC denial-of-service CVEs, which the box, having no network, never reaches), for a backend that runs 1.7.0 and has not yet moved to 1.8. Its tree also carries the accepted SQLAlchemy advisory (GHSA-r8f3-r58r-x62g, until the bump to 2.0.59) and its guard, as the 1.8 line does.

1.7.2 changes no module here. Its extractor image runs pypdf 7.3.1, past three of pypdf's repository advisories published 2026-12-08 (GHSA-q6rc-4jr6-xr5p, GHSA-qhwx-25gm-r8w7, GHSA-cqgj-xrgp-fjxw: unbounded memory on a crafted file's character maps, named destinations and outlines), which 7.2.0 sat in. The box's memory cap already held each to the one file that carried it. The 1.8 line takes the same pin as 1.8.2.

The deploy scripts every backend runs on its build host (`wait_backend_healthy.sh`,
`pull_bases.sh`, and since 1.2.0 `check_extractor.sh`) are not in the package:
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
   checks the tag names the version, runs the package's tests and the
   extractor's, builds the wheel and the image, checks and scans the image,
   pushes it, reads its digest back from the registry, and publishes the
   release: the wheel, and the three pins in its notes.
4. In each deployment, one commit: the `requirements-core.txt` line, the
   extractor's `image:` in each compose file, and every core-scripts `uses:`
   line, all from the release's notes.
