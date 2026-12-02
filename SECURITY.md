# Security Policy

## Reporting a vulnerability

**Use GitHub's private vulnerability reporting:**
[Report a vulnerability](https://github.com/architecture-zero/architecture-zero/security/advisories/new)

That channel is enabled and monitored. Please use it rather than a public issue,
so a fix can land before the details are public.

If you would rather not use GitHub, open a public issue containing only "I have
a security report, please open a channel" and nothing else, and one will be
opened for you.

## What to expect

This is maintained by one person, so here is the honest version rather than an
SLA that would not survive contact with a busy week:

- **Acknowledgement:** within a few days.
- **Assessment:** you will get a straight answer about whether it is real, what
  the actual blast radius is, and whether it is being fixed. If a report turns
  out not to be a vulnerability, you will get the reasoning, not a brush-off.
- **Fix and disclosure:** fixes land with a commit message that says plainly
  what was wrong. Credit is given unless you ask otherwise.

## Scope

In scope: anything in this repository - the FastAPI backend, the retrieval and
ingestion path, the agent tool surface, auth/authorization, and the deployment
manifests.

Particularly interesting, because these are where the interesting failures live:

- **Authorization that holds on one surface but not another.** Access is enforced
  at retrieval, at the agent's file tools, at the answering endpoint, and on both
  sides of the Eco Mode federation seam. A path that reaches content through one
  of those while bypassing another is exactly the class worth reporting - v0.1.1
  fixed one: federation was missing from that list in the code as well as in this
  sentence, and a peer key scoped `all` served departments that fail closed to
  Owner everywhere else.
- **Anything that makes a control report success without acting.** Several fixes
  in this repo's history are precisely that: a write path that answered 200 and
  discarded the write, an editor that saved a row the server never read. A
  control that lies is worse than a missing one, because it stops the operator
  looking.
- **Ingest-time content that changes model behavior at answer time**
  (indirect prompt injection through the corpus).
- **Anything reachable before a deployment is claimed.** `POST /api/auth/setup`
  answers until the first Owner exists. Since 2026-08-27 it also requires a
  claim code minted at boot and printed to the container logs, so reaching the
  endpoint first is no longer enough to take the deployment - you also have to
  have read its logs. Attempts are throttled independently of
  `ENABLE_RATE_LIMIT`. Since 2026-10-07 the first Owner and a durable claim
  marker are written in one transaction with the Owner check repeated inside
  it, so two valid claims racing each other make one Owner, across workers and
  restarts. Reports that get past any of these are very much in scope.
- **The anonymous auth routes as an oracle or an amplifier.** Since
  2026-09-10 `/api/auth/login`, `/api/auth/mfa/complete` and
  `/api/auth/refresh` are throttled per source address independently of
  `ENABLE_RATE_LIMIT` (`AUTH_MAX_ATTEMPTS`, `REFRESH_MAX_ATTEMPTS`,
  `AUTH_WINDOW`), and a login against a username that does not exist pays the
  same bcrypt round a real one does, so account existence is not readable
  from response timing. A way to read existence anyway, or to make those
  routes cost the server more than the bound allows, is in scope.
- **Guessing an authenticator code.** Since 2026-10-02 re-keying an enrolled
  authenticator takes the current code as well as the password, code
  attempts are capped per account at every door that checks one, counted in
  one write before the code is read (`TOTP_MAX_FAILURES` per
  `TOTP_FAILURE_WINDOW`; only a right code or an operator's MFA reset clears
  the count, a correct password does not), and `POST /api/auth/mfa/enable`
  verifies a code against the seed a setup staged, never the account's live
  seed - with nothing staged it refuses before reading the code - and a
  staged seed may be confirmed for `MFA_PENDING_TTL` after its setup. A
  setup writes nothing to the account until that confirm (since
  2026-11-15), so a re-key in progress leaves the current authenticator in
  force at every door, and one never confirmed changes nothing. A code is accepted once per account:
  every route that takes one records the time step it accepted, in the
  write that accepts it, and refuses a code that is not newer. A way to
  test codes against an account's seed past that cap, or to have one code
  accepted twice, is in scope.
- **A replayed refresh token.** Rotation revokes the token it spends; a
  revoked refresh token presented again is treated as a stolen copy and every
  session in that family is revoked, with the same 401 a garbage token gets.
  Since 2026-10-07 the spend is one database update that only a live token
  passes, and only the request whose update changed the row gets a successor,
  so two requests racing one token get one successor and the loser counts as
  a replay. A replay that keeps a session alive, a race that yields two
  successors, or a response that distinguishes a once-real token from a
  never-real one, is in scope.

Out of scope: findings against a deployment's own configuration choices
(an operator opting into `CORS_ORIGIN=*`, disabling auth for local development,
or exposing a database directly) rather than against this code.

## Deploying this safely

Two settings matter more than the rest, and both default to the safe option:

- `ENABLE_AUTH=true` for anything reachable from a network.
- Leave `CORS_ORIGIN` at a specific origin. Setting it to `*` also disables the
  server-side origin check, so it is more permissive than it looks.
- Serving over plain HTTP by a host name? List that origin in `CORS_ORIGIN`. The
  chat routes trust a same-origin request on their own only over HTTPS or from
  an IP address or localhost, because a DNS-rebinding page can pose as a
  plain-HTTP host name (its own name pointed at your server). A request that
  turns this into an answer for an unlisted plain-HTTP name is in scope.

`ENABLE_AGENT_TOOLS` is off by default and should stay off unless you have read
what the tool surface does. The shell tool is a real shell. The `ENABLE_*` flags
gate what runs, not only what the model is offered, and the shell tool runs
for the Owner alone; a tool call that gets past either is in scope. The file
tools never read, list or write a secret file (`.env` and `.env.*` except
`.env.example`, `*.pem`, `*.key`, ssh private keys, `credentials*.json`) for
any caller, the Owner included; a file tool call that reaches one is in scope.
The shell tool can print any file it can reach and is not bounded by that
rule, so keep it off on a workspace that holds secrets. Its commands run with
a minimal allowlisted environment (`agent.COMMAND_ENV_ALLOWLIST`: the path,
the shell's own Windows variables, home, locale and temp directories), never
the server's own, so a command cannot print the server's keys; a variable of
the server's that reaches a command is in scope.

**The vector store's database.** Every document's text, metadata and vector
live in Postgres with the pgvector extension: the `vectordb` service in
`docker-compose.yml` (since 2026-12-01; an embedded chromadb before, whose three
unfixable CVEs, CVE-2026-45830, -45831 and -45833, left with it). As shipped:

- It publishes no port. It sits on a network of its own (`vectors`, internal:
  no route out) that only the backend joins, so neither the host nor the
  frontend container can reach it.
- `VECTOR_DB_PASSWORD` is required and has no default: unset, the database is
  never made and the backend never starts. It is passed to the driver apart
  from the connection URL, and no log line carries it. Only the backend and
  the database containers receive it; the frontend container is given its
  three display settings and nothing else from `.env`.
- The backend signs in as `az_app`, a role that is not a superuser, cannot
  create databases or roles, and owns one schema, its own. A query that went
  wrong reaches the vector tables and nothing else - not `COPY ... TO PROGRAM`,
  not another database. Every value the store sends is a bound parameter,
  collection names are checked against a fixed rule and filter keys against a
  fixed pattern before any SQL is built (`packages/az-core/src/az_core/vector_store.py`).
- The superuser has no password after the first start
  (`vectordb/initdb/10-app-role.sql`, its first statement), so it signs in
  only from inside the database's own container, never over the network. The
  database reads healthy only while the backend's role signs in over the
  network with `VECTOR_DB_PASSWORD` and no superuser has a password, and the
  backend does not start until it does.
- A backup archive holds the whole corpus as `vector-store.sql`, a dump of
  the store, beside the application database it always held. Treat archives
  as you would the databases themselves: encrypt any copy that leaves the
  machine.

Pointing `VECTOR_DATABASE_URL` at a Postgres of your own is supported; reach
one on another host with `sslmode=verify-full`. Giving the backend a superuser
there, publishing that database's port, or reaching it without TLS gives up
the containment above, and is a deployment choice rather than a finding
against this code. A way for a caller of the API to run SQL of their own
through the store, or to read another department's rows through a filter, is
in scope.

## A note on what "secure" means here

This project's claim is that trust should be measured rather than asserted, and
that applies to its own security posture. The repository history contains fixes
for defects the maintainer found, defects outside reviewers found, and at least
one case where an outside review's assessment was wrong in the reassuring
direction. Those are all written down on purpose.

So: treat the controls here as implemented and tested, not as audited. If you
find something, the response will be to fix it and say what it was.
