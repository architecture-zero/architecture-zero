# Contributing

This is maintained by one person, so here is the honest version rather than a
process that would not survive a busy week.

**Small fixes and clear bugs are welcome.** Open an issue or a PR. If it is
obvious and tested, it will probably land.

**Before building something large, open a discussion first.** Not because the
idea needs approval, but because the project has opinions about seams (see
[MODULES.md](MODULES.md)) and finding out afterwards that a feature belongs in a
different layer wastes your evening, not mine.

**Questions belong in
[Q&A](https://github.com/orgs/architecture-zero/discussions), not issues.** A
running instance can also answer questions about itself, which is often faster.

**Security vulnerabilities do not go in issues, PRs, or discussions.** Use
[private reporting](https://github.com/architecture-zero/architecture-zero/security/advisories/new).
[SECURITY.md](SECURITY.md) says what to expect and which failure classes are
most worth reporting.

## Running it

Prerequisites: Docker with the compose plugin, and [Ollama](https://ollama.com)
on the host with the embedding model pulled. On a Linux host, Ollama must
listen beyond loopback for the containers to reach it (`sudo systemctl edit
ollama`, add `[Service]` / `Environment="OLLAMA_HOST=0.0.0.0"`, restart) -
the README's Quickstart has the detail.

```bash
ollama pull nomic-embed-text          # required whichever provider answers chat
ollama pull qwen3:8b                  # optional, for local inference

git clone https://github.com/architecture-zero/architecture-zero
cd architecture-zero
cp .env.example .env                  # set JWT_SECRET_KEY and VECTOR_DB_PASSWORD
docker compose up -d --build
```

The backend is on `:8000`, the reference client on `:5173`. The claim code for
first-owner setup is printed to the backend logs at boot.

## Running the tests

Python 3.13, the version the images and CI run, so the pins resolve here as
they do there (the az-core package also supports 3.11, its floor, and CI
runs its tests on both).

```bash
cd backend
pip install -r requirements-dev.txt
pip install --no-deps -e ../packages/az-core   # the shared modules, from source
python -m pytest tests -q
```

```bash
cd frontend
npm ci && npm run test && npx tsc --noEmit && npm run build
```

The suite stands in for the vector store and the embedder, so it needs no
network and no keys. The tests whose point is what the store actually holds
(metadata that merges, a filter that matches, a row that survives a failed
write, a backup that restores) run against a real Postgres with pgvector when
`AZ_TEST_VECTOR_DATABASE_URL` names one, and skip without it. A throwaway
one, the image the compose file pins (copy its `image:` line):

```bash
docker run -d --rm --name az-pgvector-test -p 127.0.0.1:55432:5432 \
  -e POSTGRES_PASSWORD=<any> <the compose file's pgvector image>
export AZ_TEST_VECTOR_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres
export AZ_TEST_VECTOR_DB_PASSWORD=<the same>
python -m pytest tests -q                       # and packages/az-core/tests
docker rm -f az-pgvector-test
```

CI starts one for every run and sets `AZ_TEST_REQUIRE_VECTOR_DB=1`, so there
a missing database fails the run instead of skipping those tests.

## What CI runs

Eight jobs, all of which must pass:

| Job | What it does |
|---|---|
| private-residue guard | Greps the tree against `.github/residue-denylist.txt`. This template is derived from private deployments, and no term from that lineage may appear in it. |
| gitleaks | Full-history secret scan. |
| pip-audit | Dependency CVEs. Findings that cannot be fixed are answered in the workflow's `ignore-vulns` block, each with its reasoning and what would retire it, rather than muted. |
| bandit | SAST over `backend/app` at medium severity and confidence. |
| trivy | Vulnerabilities, secrets and misconfiguration across the tree, lockfiles and container definitions. Deferrals live in `.trivyignore` with their reasoning. |
| test suite | pytest, with a Postgres service container for the real-store tests, signed in as the role the compose file's database gives the backend. |
| frontend | Type-check, tests, build. |
| docker image builds | Both images. |

The workflow also runs daily on a schedule, because a new CVE against a pin
that has not moved does not arrive with a commit. On that scheduled run only
the three scanners and the test suite execute - the residue guard, gitleaks
and the frontend job are diff-triggered, since a tree that has not changed
has nothing new to tell them. GitHub disables a scheduled workflow after 60
days with no repository activity, so if the Actions tab says the schedule is
off, that is why.

## The bar for a change

These are the standards the codebase actually holds itself to. They are not
bureaucracy; each one is here because something got past its absence.

**A test that cannot fail is not a test.** If you add one, verify it by breaking
the thing it guards and confirming *that* test goes red. Several tests in this
repo were written, passed, and were later found incapable of failing. One of
them was a guard written to prevent exactly the class it failed to catch.

**Run it before you call it done.** The last three defects found before and
after `v0.1.0` came from executing the product, not from reading it - a default
that only worked on localhost, a proxy stripping a port from a forwarded header,
and a log field silently overwriting log severity that 592 passing tests were
blind to. Reviews read code. Running tests deployment. They find different bugs.

**Say why in the code, not just what.** This codebase carries long comments
explaining the reasoning behind non-obvious choices, including the defects that
motivated them. That is deliberate. If you change something subtle, leave the
next reader the reason.

**Do not silently narrow a guarantee.** If a change makes a stated guarantee
weaker - a control that fails open, a check that stops covering a path - say so
in the PR. A quiet narrowing is the failure mode this project spends most of its
review effort on.

**Route-level authorization is pinned by a two-sided test.** Adding a route
means the sweep in `backend/tests/test_route_authz_wiring.py` will fail until it
knows about it, including at what privilege level. That is intentional: guard
*removal* was already caught loudly, and guard *downgrade* was caught by nothing
until the sweep became level-aware.

**A column added to a model needs a line in `app/db.py`.** There is no
migration system here: `create_all()` builds a table that is missing and never
alters one that exists, so a new column reaches a new deployment by itself and
an upgraded one only through the ADD COLUMN list in `_run_migrations`. The
suite's own database is always new, which is why a forgotten line used to be
green everywhere except on an operator's box.
`backend/tests/test_upgrade_from_release.py` boots today's code on the schema
a release created and fails, naming the column or index, until the line is
there. It sees missing columns, indexes and tables, not a changed type or
constraint on a column that exists. When a release changes the schema, its
schema goes beside the others in `backend/tests/fixtures/` - the command is in
each fixture's header (v0.1.1 changed none, so v0.1.0's fixture stands for
both).

## Style

Match the surrounding code. There is no separate style guide, and a PR will not
be rejected over formatting.

Plain ASCII punctuation in code, comments, docs, and commit messages - regular
hyphens, straight quotes.
