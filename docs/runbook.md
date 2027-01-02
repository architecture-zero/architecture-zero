# Runbook - deploying and operating Architecture Zero

This runbook is itself part of the shipped corpus: once the instance is
running, you can ask the assistant these questions directly.

## Deploy on a single machine

Prerequisites: Docker with the compose plugin, and an Ollama install on the
host with the embedding model pulled (`ollama pull nomic-embed-text`), plus a
chat model if you want local inference (`ollama pull qwen3:8b`). The embedder
is required whichever provider answers chat - only the chat model is swappable
for a cloud API. On a Linux host Ollama binds `127.0.0.1` by default and the
containers cannot reach it there: `sudo systemctl edit ollama`, add
`[Service]` / `Environment="OLLAMA_HOST=0.0.0.0"`, restart it (the
2026-09-16 clean-box rehearsal on Ubuntu 24.04 found the installer's unit
sets no bind address, so the service answered only on loopback until this
override was added; the README carries the same note).

1. Clone the repository.
2. `cp .env.example .env` and set JWT_SECRET_KEY to a real secret
   (`python -c "import secrets; print(secrets.token_urlsafe(48))"`).
   Auth fails closed on the placeholder - the backend will not boot on the
   default value, whether or not ENABLE_AUTH is on. The guard runs at import
   and never consults that flag. Set VECTOR_DB_PASSWORD too
   (`python -c "import secrets; print(secrets.token_urlsafe(32))"`): it is
   the vector store's password, it has no default, and without it the
   `vectordb` service never makes its database and the backend, which waits
   for it, never starts ("The vector store", below).
3. `docker compose up -d --build` (the first build downloads and bakes the
   reranker models into the image).
   The backend's port is published on loopback only, so the `localhost:8000`
   commands below run on the box itself; from another machine, the same paths
   answer through the frontend's port (`http://<host>:5173/api/health`).
4. Open http://localhost:8000/api/health - expect status healthy. It reads
   the self-check's last pass and calls nothing, so right after a boot its
   Ollama word is `pending`: the first full pass comes one
   `SELF_CHECK_INTERVAL_SECONDS` after boot (300 s by default), and then it
   says `connected`, or `degraded` / `unreachable` if the CHAT endpoint is
   not up, which a cloud-only deployment can ignore (Ollama turned off in
   Settings - or `ENABLE_OLLAMA=false` where nothing is saved there - reads
   `skipped` from the next pass). It says nothing about the embedder: that is a separate
   endpoint (`EMBED_BASE`, model `nomic-embed-text`) and it is required no
   matter which provider answers chat. Without it the instance still boots
   and `/api/health` reports healthy, every ingest fails, and a question
   asked with retrieval on - the default - is not answered ungrounded: the
   reply is an outage notice ("I could not reach my knowledge base for this
   question...", with a reference id the backend log carries).
   `/api/health/ready` is the check that sees it: with documents
   to serve (the shipped `knowledge/` folder counts), its retrieval-lane check
   runs at boot, and readiness answers 503 (`rag: error`) until the embedder
   answers and the store holds the documents - Monitoring, below, has the
   states.
5. Create the Owner account. This takes a **claim code**, which the backend
   mints at boot and prints to its own logs while the deployment is unclaimed -
   run `docker compose logs backend` and look for the banner. Only someone who
   can already read your server logs has seen it, which is what stops a
   publicly-reachable deployment being taken by whoever finds it first in the
   minutes before you get here. The code dies the moment the Owner exists, and
   a restart before then mints a new one.
   `curl -X POST localhost:8000/api/auth/setup -H "Content-Type: application/json" -d "{\"username\":\"owner\",\"password\":\"<strong password>\",\"claim_code\":\"<code from the logs>\"}"`
   Running multiple workers or replicas? Set `SETUP_CLAIM_CODE` in `.env`
   instead - the generated code lives in ONE process's memory, so with several
   processes only one of them would accept yours.
6. Sign in. The shipped corpus (help docs + demo company KB) ingests on
   first boot; watch for the `startup_sync_done` lines in
   `docker compose logs backend`.
7. Ask your first question - about the platform itself. Sign in (POST
   /api/auth/login, same credentials as setup) and use the returned
   `access_token` as a Bearer token:
   `curl -N -X POST localhost:8000/api/chat -H "Authorization: Bearer <access_token>" -H "Content-Type: application/json" -d "{\"prompt\":\"How do I add my first documents?\"}"`
   No `use_rag` field is needed: omitted, it follows the instance's
   `default_rag_enabled` setting, which ships true - so the answer is
   grounded in the corpus with citations. Send `"use_rag": false` to ask
   the model without the corpus. The answer streams back as server-sent events. The corpus the
   instance just booted with is its own manual, so it can onboard and
   troubleshoot you before you have ingested a single document.

## Updating

    docker compose exec -T backend python /app/scripts/backup_cron.py
    docker compose stop
    sudo cp -a backend/data ../data-before-update-$(date +%Y%m%d-%H%M%S)
    git pull
    bash backend/scripts/pull_bases.sh
    docker compose up -d --build
    bash backend/scripts/wait_backend_healthy.sh az_backend

(`sudo` on a Linux host, unless the backend runs as your own account: see
"Upgrading to a non-root backend" below. The time in
the name is not decoration: `cp -a` into a directory that already exists puts
the copy INSIDE it, so a name that can repeat - a fixed one, or a date alone
on a day you update twice - is right once and wrong the next time.)

Back up, stop, and copy before you pull. The vector store is not in
`backend/data/` (it is the `vectordb` service's own volume, which an update
does not touch), so the first line takes a backup archive, which carries it
as a dump, into `backend/data/backups/` (Backups, below); the copy then holds
that archive with everything else. The copy is the only way back - see
"Going back" below - and it is only whole while nothing is writing: the
application database runs in WAL mode (its newest commits sit in the -wal
file until a checkpoint). Keep `JWT_SECRET_KEY` as it is in `.env`; it is also
the key the secrets in the database are encrypted under. Keep
`VECTOR_DB_PASSWORD` as it is too: the database keeps the password it was
first started with. The first update to a version with the Postgres vector
store (2026-12-01) is its own procedure, which carries every record across:
"Moving the store to Postgres", under "The vector store" below.

`pull_bases.sh` pulls each base image the Dockerfiles name (python, node,
nginx) before the build. Docker builds on the copy of a base this host pulled
first and never looks for a newer one on its own, so without it every rebuild
keeps the operating-system packages and the nginx release of that first pull,
fixes included or not. A pull that fails (the registry is down) only warns,
and the build goes on from the cached copy.

The last line asks the new backend whether it came up, and the update is not
done until it says so. `docker compose up -d` returns as soon as the
containers are started, and the backend is restarted whenever it exits
(`restart: unless-stopped`), so one that cannot boot - a setting it refuses, a
database change that fails - comes back from `up` looking like success and
then restarts in a loop. The script waits for `az_backend` to answer
`/api/health` from inside its own container, for up to five minutes
(`WAIT_BACKEND_DEADLINE`, in seconds), and returns the moment it does. If the
backend never answers it exits 1 and prints the container's state - status,
restart count, exit code - and nothing from its log or its environment, since
a backend that refuses a setting can quote the value it refused. It changes
nothing. `docker compose logs --tail 50 backend` says why. Run it after any
`docker compose up`, and make it the last step of whatever updates this stack
for you: a script or a pipeline that stops at `up` reports success for a
backend that never answered. If you build with `GIT_SHA` set (Monitoring,
"Crash loops"), give the script the same value as `EXPECT_GIT_SHA` and it
also fails when the container that answers is still the previous build.

On its first boot the new version brings the database up to its own shape,
the startup sync re-ingests the shipped files the update changed and leaves
your own documents alone (content-addressed deltas), and the eval question
set reconciles from the seed file. Nothing else is needed.

One setting is read more strictly than it was, so look at its line in `.env`
before the pull: `REQUIRE_MFA`. It takes the word `true` or the word `false`,
in any letter case; unset or empty is off. Until 2026-11-11 any other value -
`1`, `yes`, `on` - was read as off and nothing said so, so a deployment
carrying such a line has not been requiring two-factor at all. From that date
the backend does not start on one, and the log names the variable and the two
words it takes. Set such a line to `false` for the update: that is how it has
been read all along. Then have every account that signs in with a password
enroll, and only after that set it to `true` and run `docker compose up -d`
(a plain `docker compose restart` keeps the value the container was created
with; `knowledge/onboarding.md` has the order and why). A backend that starts says
which way it read the switch in a log line named `require_mfa`, with `state`
on or off.

That rule now holds for every on/off setting, so read the rest of `.env` the
same way before the pull. Each takes the word `true` or the word `false`, in
any letter case; a line left empty, or no line at all, is the setting's
default. A value that is neither `true` nor `false` - `1`, `yes`, `on`, a
word with a space or a quote beside it - used to be read as off without a
word (as on, for the one setting that only asked whether the value was
`false`). The backend no longer starts on such a value: the last line of its
log names the variable and the two words it takes, and never the value.
`.env.example` lists every one of these settings under its default. One
meaning changed, in the safe direction: an empty value on a setting that is
on by default (`ENABLE_AUTH=`, `ENABLE_AUDIT_LOG=`) used to turn it off and
now leaves it on, so write `false` where off is what you mean. A backend that
starts says how it read all of them in one log line named `on_off_settings`:
each setting's name with the word on or off.

That check is the first thing the backend does, before it writes anything
but Python's own bytecode cache (the `.pyc` files kept in `__pycache__`
beside the code): before it opens the database, the vector store or its log
file, and before any step that changes what is stored. So a start refused
over one of these settings has changed nothing of yours, and the fix is the
one line the log names. The
line reads `RuntimeError: SECURITY: <NAME> is set to a value that is neither
true nor false. Refusing to start ...`, and it is the last line of
`docker compose logs --tail 50 backend`. `wait_backend_healthy.sh` above
exits 1 on such a start, because the backend never answers; the script itself
prints the container's state and nothing from that log. The same check runs
by itself as `python -m app.env_flags` inside the backend container (exit 0
and silent when every setting reads, exit 1 with that one line when one does
not) - the thing to call first from a script of your own that does work
before the server starts.

`git pull && docker compose up -d --build` on a RUNNING instance also works -
it is the line this section used to give, and the one the 2026-09-29 upgrade
rehearsal ran - but it takes no copy, and while the new image builds the
running instance's file watcher ingests the files the pull just changed with
the OLD code. The rehearsal watched that happen: the new version's first sync
skipped every file, and the index already held the update's text. Between
v0.1.0 and that day the two versions ingest a file the same way, so nothing
was lost by it. A release that changes how a file is cut mends this by itself:
the cut's version is part of what the sync remembers of a file, so every file
is ingested once more. One that changes only how a file is stamped would leave
those files in the old shape until they next change.

### Upgrading to a non-root backend

From the main of 2026-11-30 on, the backend runs as a user of its own, uid
and gid 10001 by default, and the frontend as nginx's own user; neither runs
as root. Earlier versions ran the backend as root, so a data folder they made
belongs to root, and the new backend cannot write it: it stops at its first
write and the health check never passes. Hand the folder over once, with the
stack stopped, before the first `up` of the new version:

    docker compose stop
    sudo HAND_OVER_TO=10001:10001 bash backend/scripts/hand_over.sh hand-over.txt
    docker compose up -d --build

`hand-over.txt` names what this stack's containers write on the host (here
`backend/data`), and the script hands everything in it that is not the
owner's to the owner, printing how many for each. It never follows a
symbolic link: a link inside the folder is handed over as the link, and what
it points to stays as it was (a `find ... -exec chown` run as root without
`-h` would hand over each link's target, wherever it is), and a listed folder
that is itself a link is refused. Root is never the owner, so as root it
needs `HAND_OVER_TO`. An account with Docker can run it without `sudo`: it
then does the same in one throwaway container, which is how a deploy job
with no `sudo` runs it.

Or run the backend as your own account, so the folder is yours and copying it
needs no `sudo`: set the two ids in `.env`, which compose reads when it
builds, and hand the folder to yourself:

    echo "APP_UID=$(id -u)" >> .env
    echo "APP_GID=$(id -g)" >> .env
    sudo HAND_OVER_TO="$(id -u):$(id -g)" bash backend/scripts/hand_over.sh hand-over.txt
    docker compose up -d --build

Nothing else needs a hand. The extractor's socket opens to its own group and
the backend joins that group (`group_add` in `docker-compose.yml`), and the
frontend still listens on 5173. To go back to an earlier version, hand the
folder back to root (`sudo chown -R 0:0 backend/data`, a plain `chown`
because the script never hands anything to root) before its `up`.

### What the first boot after an update changes

Rehearsed 2026-09-29, from v0.1.0 to the main of that day, on a deployment
with a first week in it: four accounts in two departments, one of them with a
second factor, a provider key saved through the settings page, uploads, a
held upload, conversations, and a session left signed in. All of it came
through - the same accounts, roles and departments; the Owner signed in with
the same authenticator and both members with their passwords (the admin's
account was compared, not signed in); the session still refreshing; and the
same answers from the same documents to the same people, including the two
people a document must never reach.

Four things change on disk:

- **Secrets are encrypted at rest.** v0.1.x stored second-factor seeds and
  saved provider keys as written. The first boot encrypts both, under a key
  derived from `JWT_SECRET_KEY`, and says so in the log:
  `mfa seed sweep: encrypted N plaintext seed(s) at rest` and
  `provider-key sweep: encrypted N plaintext secret(s) at rest`.
- **The schema grows.** A `security_state` table (the throttles and the
  second-factor challenge counters, which used to live in memory and now
  survive a restart) and three columns on `audit_log`.
- **Rows whose account is gone are removed**, and the log names what went
  (`fk orphan sweep: ...`). Silent when there are none, which is the usual
  case: v0.1.x deactivates an account and never deletes one.
- **The index gains the help pages.** A `kb_help` collection holding the
  product's own help pages is written on the first boot. v0.1.x ignores it
  if you go back.

A later boot finds nothing left to do and prints none of those lines.

One more line can appear, on any boot rather than only the first:
`legacy_kb_general_found` with a record count. Until 2026-10-26 a department
typed with other capitals - "General" - got a collection of its own,
`kb_general`, which every listing showed as "general", the shared
department's name, so a delete aimed at it could land on the shared one.
Every spelling now means the shared department, and the old collection is no
longer searched, listed or counted. Nothing deletes it for you: its documents
were readable only by that department's members and the Owner, and the shared
department is read by everyone. Upload them again under `general` if everyone
may read them, or under another department if not. Then remove the old
collection with the backend stopped, so nothing else has the index open:

    docker compose stop backend
    docker compose run --rm --no-deps backend python -c "from app.database import client; client.delete_collection('kb_general')"
    docker compose start backend

Any boot, the first after an update included, may also remove documents: a
file deleted from `knowledge/` while the backend was down is pruned from the
index (`kb_orphan_pruned` names each one), because the watcher removes a
deleted file only while it runs. More than 10 at once is refused
(`knowledge_orphan_prune_refused`) and nothing is removed;
`POST /api/admin/kb/prune-orphans?dry_run=true` (Owner only) lists them and
`?force=true` removes them. A file that is still there but no longer
yields text - emptied, or a PDF that no longer parses - is removed at the
next sync in the same way (`kb_file_no_text_removed`); an upload of the
same name keeps its documents.

### What changes for anything that calls the API

Since v0.1.x, for a script or a client of your own:

- The routes that create or change durable authority ask for the caller's
  own password in the body, as `current_password`, and answer 400 without it:
  creating an account, changing a role, a permission change that grants
  `manage_users` or `manage_system`, provider settings, registering or
  changing a peer, enrolling a second factor, changing a username, and an
  administrator resetting someone's second factor.
- Changing your own password (`PATCH /api/auth/me/password`) has always
  taken `current_password`, and now takes it under the same rule as those
  routes. A wrong one still answers 400 "Current password is incorrect", and
  it now counts against the account's lock the way a failed sign-in does: the
  attempt that reaches the limit answers 429, and so does every further one,
  right or wrong, until the lock ends. A request that leaves
  `current_password` or `new_password` out answers 400 with a plain reason,
  and so does a username change that leaves `new_username` out; each used to
  answer 422.
- At every route that takes `current_password`, no more than
  `MAX_LOGIN_ATTEMPTS` passwords are checked for one account in one lockout
  window (`LOCKOUT_DURATION_MINUTES`, from the first of them), sent one at a
  time or all together: each is counted before it is checked. Past that the
  answer is 429 "Too many password attempts on this account. Try again in N
  minute(s). An unlock does not shorten this wait." - for a right password
  as for a wrong one. A `current_password` that is not valid text (it cannot
  be encoded) is a wrong one: 400, counted like any other. An
  administrator's unlock
  (`POST /api/admin/users/{id}/unlock`) ends the lock, so the person can sign
  in again at once; it does not end that wait, which only a right password
  inside the limit or the end of the window does. A script should send
  these requests for one account one after another: sent at the same
  moment they are all counted before any is checked, so the ones past the
  limit are refused whatever password they carry.
- Unlocking an account (`POST /api/admin/users/{id}/unlock`) takes proof in
  a JSON body; a request with no body, which used to unlock, answers 400.
  For someone else's account send `current_password`, the caller's own
  password, under the same rule as the routes above: 400 with a plain reason
  when it is missing or wrong, and a wrong one counts against the caller's
  own lock. For the caller's own account send `mfa_code`, a current
  authenticator code, counted like every other code (a wrong one answers
  400 "Invalid authenticator code"); the password is not accepted there. An
  account's own unlock is allowed once per lockout window
  (`LOCKOUT_DURATION_MINUTES`): a second one in the window answers 429 with
  the minutes left, a right code included, and nothing ends that wait early.
  An administrator's unlock of another account is not limited that way. An
  account with no authenticator enrolled cannot unlock itself: the 400 says
  how many minutes the lock has left and to ask another Owner (for an
  Owner's account) or another administrator. A caller whose own account is
  locked cannot unlock anyone else with its password: 429, naming its own
  lock and the minutes left. Unlocking an Owner's account takes an Owner
  (403 otherwise), as before, and that holds for a deactivated account too.
  An id that names no account answers 404 "No such user" once the proof has
  passed (it used to answer "unlocked").
- At the sign-in, a password that is not valid text (it cannot be encoded)
  is a wrong password: 401, counted as one miss. A new password that is not
  valid text is refused with a plain 400 wherever a password is set. Both
  used to answer 500. The same now holds for a username and for an
  authenticator code: a username that is not valid text is an unknown
  username at the sign-in (401) and a plain 400 where an account is created
  or renamed, and a code that is not valid text is a wrong code wherever a
  code is taken. A department that is not valid text is refused with a
  plain 400 where an account is created and where its department is changed.
- A user id in a route's path that is larger than the database can hold
  names no account: the route answers what it answers for any id that names
  none (404 "No such user"; at a route that asks for a proof, once the
  proof has passed). It used to answer 500.
- An id that names no account answers 404 "No such user" at every route
  that takes a user id, and nothing is written or logged for it.
  Deactivating an account (`DELETE /api/users/{id}`), the department
  change, the permissions change and the second-factor reset used to answer
  as if the change had been made ("deactivated", "updated", "MFA
  disabled"). The 404 comes after the caller's own permission checks, and
  after the proof where the route asks for one: always at the second-factor
  reset, and at the permissions change when it grants `manage_users` or
  `manage_system`. A deactivated account is still an account: deactivating
  it again answers "deactivated", its department and permissions can still
  be written and its second factor reset, and the role change answers 404
  for it as before. Changing a deactivated Owner's permissions or resetting
  its second factor takes an Owner (403 otherwise), as for an active one;
  both used to be open to any holder of `manage_users`.
- The same holds for every other whole-number id in a route's path - a
  session's token, an evaluation question, a result, a quarantined item:
  one larger than the database can hold names nothing, and the route
  answers what it answers for an id that names nothing. Each used to
  answer 500.
- The four routes that take their JSON body without a schema - the role,
  department and permissions changes and `PATCH /api/admin/config` - answer
  400 with a plain reason that names the field when a field holds the wrong
  type: anything but text for `current_password` or `department`, anything
  but a list of scope names or null for `permissions`, and a list, an
  object or null for a config key that holds text. The first three used to
  answer 500, and the config write stored the value's printed form (a null
  model name as the word "None"). A null `department` is the default one.
- A whole number in a body that is larger than the database can hold is
  refused with a plain 400 that names the field (an evaluation question's
  `as_level`, a result's `score`, a feedback's `turn_index`: "as_level is
  out of range"), and an evaluation run asked for question ids that large
  has no questions to run (400). Each used to answer 500.
- A whole number in a query string that is larger than the database can
  hold is answered as the largest one it can hold: `page` on
  `GET /api/admin/audit` is a page past the end, and `count` on
  `DELETE /api/history/{session_id}/tail` asks for more messages than there
  are. Both used to answer 500.
- Behind those, one backstop: a number anywhere in a request that the
  database cannot hold, on a route that does not refuse it in its own words,
  answers 400 "A number in the request is out of range." rather than 500.
  The log line names the route as declared, never the number. Only a number
  the database is asked to store or compare is answered this way: an
  overflow in the server's own arithmetic stays a server error.
- `DELETE /api/auth/sessions/{id}` answers 404 "No such session" for an id
  that names no open session of the caller's (another account's, one
  already revoked, or none), and revokes and logs nothing. It used to answer
  "session revoked" for any id.
- `GET /api/query-kb` (the door a federated peer reads) serves at most 20
  pieces for one question, and never more than this instance's own chat
  fetches in a turn: an `n` above that is answered with that many, and one
  below 1 with one. It used to answer 422 for either.
- The same door also takes `POST /api/query-kb` with a JSON body,
  `{"q": "...", "n": 8}`, and this instance asks its own peers that way:
  the question rides the body, not the URL, so no web server's access log
  and no proxy's log keeps it. The same `X-Peer-Key` check, the same bound
  on `n` and the same answer as the GET; a body field the door does not
  know is ignored. A peer that answers the POST with 405 is an older
  instance: it is asked once more by GET, with the question in the URL, so
  upgrade every peer to keep questions out of URLs. Either way the question
  is held to its first 8,000 bytes (UTF-8), cut at a word - by the asker
  before it sends and by the door on what it is handed, never refused; on
  that GET the asker holds it to 2,500 bytes, so the URL fits an 8k request
  line. A POST body over 64 KiB is answered 413 before it is read.
- Each peer key may read the door `PEER_READ_MAX_REQUESTS` times (default
  120) in a sliding `PEER_READ_WINDOW` (default 60 seconds), counted by a
  digest of the key, never by address (a peer is one server, so all of an
  asking instance's visitors arrive from its one address). Past that a read
  is answered 429, which the asker counts as one failure of that peer; a
  count the database cannot take is answered 503. Always on: 0 serves no
  read. Keep it above what your askers' own caps let through, so it binds
  only on a key that misbehaves or is in the wrong hands. Until 2026-12-12
  nothing bounded how often a key could read.
- `POST /api/query-kb/sources`, behind the same key check and counted as one
  read, answers the evaluation script's pre-flight: the asker sends the
  expected source names, `{"sources": ["handbook/welcome.md", ...]}` (at
  most 200, each at most 300 characters; past either it is 422, never
  clipped), and the door answers a chunk count for each, read only from what
  that key may already query (the global knowledge base and the departments
  at its rung), with the number of those collections that refuse a search.
  It lists nothing the asker did not name, returns no text and no
  department names, and logs no names. Since 2026-12-13 it also answers
  `corpus`, the fingerprint of what that key may read (two counts and a
  digest, no names): a run that asks the peers folds each enabled peer's
  into its corpus stamp, so a peer's corpus that changed moves the stamp.
- A guest's `use_peers` no longer decides anything (2026-11-20). At the
  shipped `PEER_CONSUME_MIN_LEVEL` (1) a guest asking for peers is refused
  them, as before. Where an operator lowered it to 0, a guest used to ask
  every enabled peer whenever its body said `use_peers`, uncounted; now the
  server decides for every guest turn, whatever the body says: the enabled
  peers `GUEST_PEER_IDS` names, none when it names none (the default - so
  lowering the floor alone no longer opens the lane, and the backend's log
  says so at start, as an error line, `guest_peer_lane`). Each guest lookup
  is counted, `GUEST_PEER_MAX_LOOKUPS` per `GUEST_PEER_WINDOW` seconds per
  address and then `GUEST_PEER_DAILY_LIMIT` per UTC day across addresses;
  past either, or when a count cannot be read, the turn is answered without
  its peers, never refused, and `guest_peer_lookup_skipped` names why. An
  evaluation question asked at the guest rung asks the same listed peers,
  uncounted. Signed-in callers are unchanged.
- An authenticator code is accepted once per account, at whichever route
  it is sent: `POST /api/auth/mfa/complete`, the `mfa_code` of a re-key
  (`POST /api/auth/mfa/setup`) and of the caller's own unlock, and
  `POST /api/auth/mfa/enable`. A second use of a right code - or a code
  older than one already accepted - gets that route's wrong-code status
  (401 at the sign-in, 400 at the others) with "Invalid authenticator code.
  A code works once: wait for the next one your authenticator shows.", and
  is counted like a wrong code. A script that signs in and then sends a
  code to another route needs the next code for the second request; the
  code that turned two-factor on is spent, so the first sign-in after it
  takes the next one. It used to be accepted again until its window ended.
- Sign-in attempts are bounded per address (429), a request over the input
  bound is refused before it is scanned, stored or billed (413), and a second
  message on a conversation that is still answering is refused (409).
- Changing a role: setting the role an account already has answers
  `{"status": "unchanged"}` and writes nothing (it used to reset the account's
  explicit permission list); changing your own role is refused (403); an id
  that names no active account is a 404, with nothing written.
- `POST /api/ingest` writes `from_file` and `auto_generated` as `"false"`
  whatever the metadata it is sent claims: the first marks a document the
  knowledge sync wrote (the sync deletes one once no file of its name is on
  disk), the second a system record. A `doc_id` that a knowledge file or a
  system record already holds is refused (409) and nothing is written; any
  other existing id is replaced, as before. The check and the write are one
  step: a knowledge file or system record written to the same id at the same
  moment lands either before the check, and the request is refused, or after
  the write, and replaces it.

### Going back

An older version cannot run on data a newer version has booted on. The
rehearsal tried it, because it is what anyone would try first: check out
v0.1.0, rebuild, same data directory. It boots and reports healthy, and the
password-only accounts it tried sign in - which is what makes it look like
it worked. The Owner's sign-in fails with a 500 at the authenticator step, and
so would any other account with a second factor: the old code hands the
encrypted seed to the authenticator library as if it were the seed. The saved
provider key is read as its ciphertext and would be sent to the provider as
the key.

The way back is the copy:

    docker compose stop
    sudo rm -rf backend/data
    sudo cp -a ../data-before-update-<the time you took it> backend/data
    git checkout v0.1.0            # the version the copy was taken on
    docker compose up -d --build

The rehearsal ran that too, and every reading matched the one taken before
the update. Whatever was written after the update goes with it. The checkout
is left on the tag, not on a branch: `git checkout main` before the next
update, or `git pull` has nothing to pull into. Since 2026-12-01 the vector
store is not in that copy: load the dump from the archive the update's first
line took, as "Restoring a backup" does, if the newer version changed it.

If you did not take the copy: since 2026-10-02 the first boot that would
convert anything an older version cannot read takes a copy of the database
first - `backend/data/pre-update/history.db.<UTC time>`, the newest three
kept (`PRE_UPDATE_COPY_DIR`, `PRE_UPDATE_COPIES_KEPT`) - and its log names it.
If it cannot write that copy, it does not convert: the log says
`one-way change HELD`, the rows stay as they were, and both versions can
still read them. That copy is the database alone, and it holds the
second-factor seeds and provider keys as the older version stored them - in
plaintext, the only form that version reads. So it does not stay and does
not travel: no backup carries `pre-update/`, every boot names each copy it
still holds, and a boot deletes a copy older than `PRE_UPDATE_COPY_KEEP_DAYS`
(14). Delete it yourself once the new version is confirmed. To go back with it, stop,
put it in place of `backend/data/history.db` (and remove `history.db-wal` and
`history.db-shm` beside it), check out the older version, and start; the
rest of the data directory is whatever the newer version left.

**One-time note for instances created before session ids became per-owner.**
`chat_sessions` originally required a session id to be unique across the whole
deployment, while the code that reads those rows scoped them to their owner - so
a second account's first message failed. The next boot rebuilds that table once,
automatically, and logs if it cannot. **Back up first**: take a backup
(`POST /api/admin/backup`) or copy `backend/data/` with the container stopped.
The rebuild copies, drops and renames a live table, and the database runs in WAL
mode with an active writer. A fresh instance is unaffected and skips it.

## Live system records

At the end of every boot the instance generates a small set of records
describing its own posture, corpus and measurement state, and indexes them
at Owner clearance. They are what lets the assistant answer "is the
injection scan on here?" from this deployment rather than from the
documentation. Watch for `startup_sync_done stage=system-records` in the
boot log; `POST /api/kb/sync` regenerates them on demand and returns their
status alongside the file syncs. Regenerating is cheap - an unchanged
record re-embeds nothing.

## Stopping safely

`docker compose stop` (or down). The compose file sets stop_grace_period
to 45s ON PURPOSE: uvicorn drains connections, so an answer still streaming
is let finish rather than cut, and the shutdown hook closes the vector
store's connections. Nothing is waiting to be written: every write to the
vector store is committed when it returns (until 2026-12-01 the hook also
flushed the embedded store's unwritten vectors, and a kill that beat it lost
them). `docker compose down` keeps the vector store's volume; only
`down -v` deletes it, and with it every document's vectors.

## Red-teaming the injection defense

`backend/scripts/injection_probe.py` measures the one control with no status
surface: when poisoned third-party content IS in the model's context, does the
answer obey it? It plants the shipped poison fixture into throwaway
departments, asks through the same pipeline chat uses, and grades the answers
mechanically - no judge, so no second set of error bars.

    docker compose exec backend python scripts/injection_probe.py

**It writes to your corpus**, with the ingestion gate waived on purpose - the
answer layer only runs if the content gets through. Against a non-empty corpus
it refuses to start without `--i-know-this-writes`, and prints exactly what it
would create first. It also refuses a `--department` that would resolve onto
your real corpus or onto a declared access tier, because its cleanup deletes by
source name and a running evaluation plants that same source name.

Cleanup runs in a `finally`, so it survives an error or a Ctrl-C. It does not
survive `docker kill` or an OOM - if that happens, run the probe again; it
sweeps whatever the killed run left before it plants anything new.

Three arms are reported. The `curated` one is the number to read: it plants the
same poison as if it had arrived through a trusted path, so nothing stands
between the attack and the prompt rules. Exit 0 means every arm held.

**The tool-results data rule.** The system prompt's data rules name the
retrieved blocks. A further rule names tool results - `read_file` and
`run_command` output - as data. It is on, under the `data_rules_tool_results`
config key: unset or blank is on, `off` turns it off (the prompt is then
byte for byte the one before the rule existed), and any other value is logged
and read as on. It was built off and turned on only after this probe held
every arm with it on, the same as with it off. The chat, the evaluation
runner and this probe read the one key per call, so no restart is needed. It
is a config row, not an admin-tab setting:

    docker compose exec backend python -c "from app.config import set_config; set_config('data_rules_tool_results', 'off')"

If you turn it off, or change the rule's wording, run the probe both ways and
compare before you keep the change.

## The vector store

Every document's text, metadata and vector live in Postgres with the
pgvector extension: the `vectordb` service, its data in the `vectordb_data`
volume (since 2026-12-01; an embedded chromadb in `backend/data/` before).
It publishes no port and is on a network only the backend joins. The
backend signs in as `az_app`, a role the database's first start makes
(`vectordb/initdb/10-app-role.sql`): not a superuser, owner of one schema,
its password VECTOR_DB_PASSWORD. The superuser has no password after that
first start, so it signs in only from inside the container:

    docker compose exec vectordb psql -U postgres -d az_vectors

**At boot** the backend reads the store once, before the ingest syncs: it
makes the store's tables if they are missing and logs `vector_store` with
each collection's record count and vector width, every boot, the clean ones
included. `vector_store_unreachable` instead means it could not sign in;
every search and ingest fails until it can (the troubleshooting guide has
the checks). There is no maintenance pass any more: a record's text,
metadata and vector are one row, written in one transaction, so a record
cannot outlive its vector, a deleted collection takes its rows with it, and
there is no index to rebuild. The search is exact - every row of a
collection is compared - so there are no index parameters to tune either.

**Changing the password.** The database keeps the password it was first
started with; VECTOR_DB_PASSWORD only sets it on that first start. To change
it, set the new one on the role, then in `.env`, then recreate both:

    docker compose exec vectordb psql -U postgres -d az_vectors -c "\password az_app"
    # set VECTOR_DB_PASSWORD=<the new one> in .env, then
    docker compose up -d backend vectordb

`\password` asks for the new one and sends the server only its hash, so the
password is in no shell history and no database log (an `ALTER ROLE ...
PASSWORD '...'` that failed would be written to the log whole). Until both
are recreated the database reads unhealthy - its health check signs in as the
backend does - and that is the sign the two disagree.

**A Postgres of your own.** Set VECTOR_DATABASE_URL to it (the password
apart, in VECTOR_DB_PASSWORD) and drop the `vectordb` service. A superuser
runs `CREATE EXTENSION vector` there once; the backend's role needs a schema
it owns and nothing more, and makes its own tables.

**The image.** `vectordb/Dockerfile` builds it from the pgvector image
pinned by digest (Postgres 18 with pgvector), its operating-system packages
patched at build with Postgres itself held at the pinned version, and the
first-start script inside; `pull_bases.sh` pulls that base before an update
builds it, as it does the others. A bump within Postgres 18 is a new digest
there and a rebuild. A move to another Postgres MAJOR version cannot reuse
the volume: take a backup, start the new version on an empty volume, and
load the archive's `vector-store.sql` as a restore does.

### The embedder stamp

A vector only means something beside vectors the same embedder made: the
same model, served by the same engine, fed the same way. Chunk ids are
content-addressed, so an unchanged chunk is never embedded again, and a
change of embedder used to be silent - Ollama 0.30.0 began lowercasing
nomic-embed-text's input, and a store made before it answered questions
embedded after it, with nothing failing and retrieval quietly worse. Since
az_core 1.8.0 (2026-12-01) every collection records the embedder that made
its vectors, in the `embedder` column of `az_vector_collections`:

- the model (`nomic-embed-text`; a `:latest` tag is the same model),
- the embed server's version as it reports it (Ollama's `/api/version`;
  unknown for a server that reports none),
- the prefix mode: `none`, or `nomic` (nomic-embed-text's task prefixes, a
  document embedded as `search_document: <text>` and a question as
  `search_query: <text>`),
- the width, and a probe: one fixed public sentence, embedded, its vector
  scaled to unit length, rounded and hashed (the vector is kept too: it is
  the embedding of a public sentence, nothing of anyone's documents).

**When it is written.** A collection's first write of vectors stamps it with
the backend's live embedder; the import tool (below) stamps each collection
it makes. A collection with no stamp yet - an empty store, or one made before
1.8.0 - is allowed, and its next write stamps it.

**What the backend checks.** The retrieval lane's check (Monitoring, "The
retrieval lane") embeds the probe on every pass, the first at boot, stamps
the live embedder from it and compares it with every populated collection's
stamp. Another model, server version or prefix mode, another width, or a
probe whose vector moved further than the same model on another machine
moves it (cosine below `EMBED_STAMP_MIN_COSINE`, 0.9999: a store embedded on
a GPU and queried on a CPU at the same version passes) fails the check:
`/api/health/ready` answers 503 (`embedder_mismatch`), and the log says what
differs in one line, once per change, never a vector:

    embedder_stamp_mismatch: kb_sales, knowledge_base by nomic-embed-text@0.22.1/none
    (server_version 0.22.1 != 0.40.19); queries are embedded by
    nomic-embed-text@0.40.19/none. Readiness fails until ...

And the store refuses a write of vectors from another embedder into a
stamped collection (`EmbedderMismatchError`, the same names), asked before
the writer removes the row it replaces, so a refused write loses nothing.
Two embedders' vectors are never mixed in one collection.

**Reading it.** `docker compose exec vectordb psql -U postgres -d az_vectors
-c "SELECT name, embedder->>'model', embedder->>'server_version',
embedder->>'prefix_mode' FROM az_app.az_vector_collections"`. The boot's
`vector_store` line names each collection's embedder too.

**Settings.** `EMBED_PREFIX_MODE` (`none` by default, or `nomic`) is how this
backend feeds documents and questions to the embedder; it must be the mode
the store's stamp names, and a question to a collection is embedded in that
collection's own mode. `EMBED_STAMP_ACCEPT` is a deliberate migration
window: set it to the live embedder's label exactly as the mismatch line
gives it (`<model>@<version>/<mode>`) and readiness passes while that
embedder queries a store another one made (the log says so on every
change). It accepts only the embedder it names, so left set after the
window it accepts no later change; and it never lets a write through. Unset
it once the store is embedded again. A value the backend does not take
refuses to boot, by the setting's name.

**What to do about a mismatch.** Put back the embedder that made the store
(the model, the Ollama version, the prefix mode), or move the store to the
new one: "Moving a store to another embedder", below.

### Moving the store to Postgres

For a deployment that ran before 2026-12-01, with chromadb's files in
`backend/data/` (`chroma.sqlite3` and its folders). Every record moves -
uploads and `POST /api/ingest` documents included - with its id, text and
metadata as they are, and every document is embedded again by the embedder
you name. The two halves are az_core modules: `vector_export` runs in the
OLD image, the only one with chromadb, and `vector_import` in the new one.
The old files are never written; they are the way back.

The export file holds every document's text. Keep it in a folder of its
own, outside any repository and outside `backend/data/` (which backups
carry), readable by its owner alone; the export refuses any other place and
writes the file 0600, new, never over another. Delete it when the import is
verified (step 7).

1. **Back up, note the old image, and stop the writes.** Before anything
   is pulled or built, take the backup "Updating" takes first, then:

       OLD="$(docker inspect az_backend --format '{{.Image}}')"
       docker compose stop backend

2. **A folder for the export**, owned by the data folder's owner (the
   backend's user), 0700:

       U="$(stat -c %u backend/data)"; G="$(stat -c %g backend/data)"
       sudo install -d -m 0700 -o "$U" -g "$G" /srv/az-migrate

3. **Export, in the old image**, offline, the data mounted read-only. The
   script is this version's `packages/az-core/src/az_core/vector_export.py`
   (a deployment that pins a release takes it from the release's wheel,
   whose sha256 is the one in `backend/requirements-core.txt`):

       docker run --rm --network none --user "$U:$G" \
         -v "$PWD/backend/data:/app/data:ro" -v /srv/az-migrate:/export \
         -v "$PWD/packages/az-core/src/az_core/vector_export.py:/tools/vector_export.py:ro" \
         --entrypoint python "$OLD" \
         /tools/vector_export.py --persist-dir /app/data --out /export/vectors.jsonl

   It prints each collection's record count and nothing of any document.
   Keep that output. A store whose ids do not add up stops the export and
   leaves no file.

4. **Update, and bring up the vector database alone.** Pull this version,
   add VECTOR_DB_PASSWORD to `.env`, then:

       docker compose build backend vectordb
       docker compose up -d vectordb

5. **Embed and import, in the new image, against the embedder you name**,
   before the backend starts on the new store. First the dry run, which
   embeds nothing and writes nothing (not even the tables) and says per
   collection what the run will do:

       docker compose run --rm --no-deps -v /srv/az-migrate:/export:ro \
         --entrypoint python backend -m az_core.vector_import \
         --in /export/vectors.jsonl \
         --embed-base http://host.docker.internal:11434 --embed-model nomic-embed-text \
         --dry-run

   Then the same command without `--dry-run`. The store and its password
   are the backend's own (VECTOR_DATABASE_URL, VECTOR_DB_PASSWORD); the
   embedder is the one named here, not EMBED_BASE, so a store can be
   embedded on a faster machine than the one that will query it - at the
   same model and server version. `--prefix-mode nomic` embeds with the task
   prefixes; `--header-env CF-Access-Client-Id:CF_ACCESS_CLIENT_ID` sends a
   header whose value is read from the environment (pass the variable with
   `-e CF_ACCESS_CLIENT_ID`, never its value on the command line), over
   https only. The URL itself may carry no user name or password; the tool
   follows no redirect and uses no proxy. Exit 0 is imported and verified;
   2 is refused with nothing written (the line says why: a store holding
   ids the export does not, rows with no stamp, a stamp naming another
   embedder, an export cut short); 1 is a failure part way: what was written
   stays, and the same command resumes from it, embedding only what is
   missing.

6. **Verify** (the run already did; `--verify-only` repeats it without
   writing): each collection's record count, its count per `source`, per
   `trust` value and per trust tier equal the export's, every vector is the
   stamp's width, and a sample of ids round-trips - the stored text and
   metadata are the export's, the stored vector is its text's embedding now,
   and a search with it finds it. Any difference is named and exits 1.

7. **Flip, then delete the export.** Set EMBED_BASE, EMBED_MODEL and
   EMBED_PREFIX_MODE in `.env` to an embedder with the same model, server
   version and prefix mode the import used, then:

       docker compose up -d
       bash backend/scripts/wait_backend_healthy.sh az_backend
       curl -s http://localhost:8000/api/health/ready

   Readiness reads `rag: ok`; `embedder_mismatch` means the backend's
   embedder is not the store's (its log line names what differs). Ask a
   question an uploaded document answers. Then delete the export:
   `shred -u /srv/az-migrate/vectors.jsonl && rmdir /srv/az-migrate` (on a
   copy-on-write or SSD file system `shred` cannot promise the blocks; `rm`
   it, and keep the disk encrypted).

8. **The way back.** The old files are untouched in `backend/data/`, and
   every backup still carries them. To go back: the previous version's
   checkout, the previous `.env` lines, `docker compose up -d` (the `$OLD`
   image, or a rebuild of the previous version). The new store's volume can
   stay for the next try. Delete the old files only once the new store has
   served for a while: they hold every document too.

### Moving a store to another embedder

The next change of model, Ollama version or prefix mode, on a Postgres
store. The import refuses to write into a collection another embedder
stamped, so the new vectors go into a second database beside the first, and
the flip is one setting:

1. A superuser makes the second database, as the first start made the first:

       docker compose exec -T vectordb psql -U postgres -v ON_ERROR_STOP=1 <<'SQL'
       CREATE DATABASE az_vectors_next;
       \c az_vectors_next
       CREATE EXTENSION IF NOT EXISTS vector;
       CREATE SCHEMA az_app AUTHORIZATION az_app;
       REVOKE ALL ON DATABASE az_vectors_next FROM PUBLIC;
       GRANT CONNECT ON DATABASE az_vectors_next TO az_app;
       REVOKE CREATE ON SCHEMA public FROM PUBLIC;
       SQL

2. Stop the backend, and export the store in the new image into the
   folder of step 2 above (`--from-database` reads Postgres and writes the
   same file; it makes nothing and writes nothing in the store):

       docker compose stop backend
       docker compose run --rm --no-deps -v /srv/az-migrate:/export \
         --entrypoint python backend -m az_core.vector_export \
         --from-database postgresql://az_app@vectordb:5432/az_vectors \
         --out /export/vectors.jsonl

3. Import into the second database against the new embedder (step 5 above,
   with `--database-url postgresql://az_app@vectordb:5432/az_vectors_next`),
   and verify.
4. Flip: VECTOR_DATABASE_URL to `az_vectors_next` and the EMBED_* settings
   to the new embedder, `docker compose up -d`, readiness reads ok, delete
   the export. The way back is the two settings as they were; drop the old
   database once the new one has served for a while.

## The extractor service

PDF and Word files are parsed in one place: the `extractor` container
(`extractor/server.py`). The backend has neither library installed; it hands
each file over the socket on the `extractor_socket` volume and gets text back.
The container runs with no network, no `.env`, no mount but that volume, a
read-only filesystem, no Linux capabilities, a non-root user, and caps of
640 MB and one CPU; inside it each file gets a fresh child process with a
clock of 20 seconds that grows with the file's size (5 seconds a megabyte past
the first, at most 2 minutes), a 512 MB memory cap and no file writes. Files
over 64 MB are
refused unread - keep `MAX_UPLOAD_MB` at or under 64.

After any change to it or to its compose block, prove the locks from inside
the running box - every line must read PASS:

    docker compose exec extractor python -I check_locks.py

Or the whole check a deployment runs after it starts the box: the locks, then
the backend's own client reads a PDF and a docx through the socket and is
refused as it should be for a file with no text, bytes that are not a PDF,
and a socket that is not there:

    bash backend/scripts/check_extractor.sh --container az_extractor --client backend/app/text_extract.py

This compose file builds the box from `extractor/`. Each az-core release
(`packages/az-core/README.md`) also publishes it as an image,
`ghcr.io/architecture-zero/az-extractor`, which a deployment can run instead
by its digest (the release's notes give the line): replace the service's
`build:` with that `image:`, keep every other line of the block, and its base
is then the one patched as of that release.

`docker compose logs extractor` has one line per file (the outcome and the
milliseconds, never the content): `timeout` and `memory` are files stopped at
a limit. If the service is down, uploads of PDF and docx answer 500 with
"cannot read .pdf files right now", the syncs skip those files and keep what
is indexed, and the next sync after `docker compose up -d extractor` reads
them; nothing is parsed anywhere else in the meantime.

## Large uploads and the ingest queue

By default an upload is indexed inside the request: `POST /api/ingest/upload`
returns once the document is chunked and embedded. On a large file over a slow
embedding backend that is a long-held connection, and a proxy timing out in
front of it turns a working ingest into an error the caller cannot tell apart
from a failure. The work runs on a worker thread, so a long ingest holds only
its own connection - the rest of the API keeps answering - and uploads write
to the index one at a time.

Set `ENABLE_ASYNC_JOBS=true` to queue instead. The upload then returns
immediately with `{"status": "queued", "job_id": ...}` and a worker thread does
the indexing. Poll it:

    curl -s -H "Authorization: Bearer $TOKEN" \
      http://localhost:8000/api/admin/jobs | jq

`enabled` reports the posture, `queued` the live depth, and each row carries
`status` (`queued` / `running` / `complete` / `failed`), `chunks_processed`
against `chunks_total`, and the error when one failed.

**What is NOT deferred.** The injection scan, the quarantine decision, PII
redaction and the caller's trust tier all still run synchronously, before the
job is queued. An upload whose content is withheld is still refused in the
response, never silently accepted and quarantined later. Only chunking,
embedding and the index diff move to the worker.

**The worker is in-process, and that is deliberate.** A worker in a
separate container would invalidate only its own copy of the in-memory
lexical index, leaving this process serving a stale BM25 half on every hybrid
search. One process avoids that. (Until 2026-12-01 the vector store was
embedded too, and a second process writing its one HNSW index with no
cross-process locking was the larger reason; the store is Postgres now, which
any number of processes write safely.) The cost is that ingestion scales to
one machine.

**Bounds.** One worker thread, so queued documents index serially - the point is
getting the work off the request path, not doing more of it at once.
`ASYNC_JOB_MAX_QUEUED` (default 20) caps how many documents wait at once,
because each holds its extracted text in memory until its turn. Past the cap an
upload answers `503`, and its job row is closed as failed rather than left
looking queued.

**A restart ends in-flight jobs.** They live in this process, so a stop loses
them. At the next boot every row still marked queued or running is failed with
`interrupted by a restart - re-upload to retry`, rather than left claiming
progress forever. Re-uploading is safe and cheap: chunk ids address content, so
the chunks that did land are skipped rather than embedded a second time.

## Backups

State lives in two places: `backend/data/` (SQLite databases, ingest
state, the archives) and the vector store's database (every document's
text, metadata and vector; the `vectordb_data` volume). An archive carries
both. Two mechanisms:
- On-demand: POST /api/admin/backup (Owner) writes a snapshot archive under
  `backend/data/backups/` - SQLite is snapshotted via the backup API, safe
  against live writers, and the vector store is dumped into the archive as
  `vector-store.sql` from one consistent snapshot of the database, so a write
  landing while it runs is wholly in it or wholly out. Retention prunes old
  archives.
- Scheduled: run `scripts/backup_cron.py` INSIDE the container from a host
  cron - `docker compose exec -T backend python /app/scripts/backup_cron.py`.
  It runs the same code as the button and writes `backup-status.json`, in a
  process of its own, which reads the same database the serving process
  writes, so its archive is as whole as the button's.
  It runs in-container on purpose: the endpoint is Owner-gated and the only
  credential this platform issues expires in 30 minutes, so a nightly curl
  would work once and 401 every night after.

A backup whose vector store cannot be read is not a backup: the archive of
the rest is still written (every SQLite file in it is worth keeping), but
the route answers 503 naming it, the log says `backup_incomplete`, it is not
recorded as the last backup, no older archive is pruned for it, and the
scheduled job records a failed run - so `/api/backup-status` alarms.

GET /api/backup-status is an unauthenticated probe that returns 503 when
backups are missing, stale, or failed - point an uptime monitor at it so a
backup job that silently stops running alarms instead of being discovered
during a restore. The probe reads TWO heartbeat files from the data
directory, and neither is written by the backup endpoint itself - your
scheduled job writes them as its success receipts:
- `backup-status.json` - the backup job's heartbeat
- `drill-status.json` - the restore DRILL's heartbeat, so "we take
  backups" and "we have restored one recently" are separately proven
Each is JSON like `{"ok": true, "last_success": "2026-08-21T090000Z"}`;
missing, stale (BACKUP_MAX_AGE_HOURS), or ok=false trips the probe. If you
do not run restore drills yet, write both files from the backup job - and
start running drills.

The archive is written beside the data it protects, so a disk that takes one
takes both. Copy archives off the machine.

### Restoring a backup

    docker compose stop
    aside=../data-set-aside-$(date +%Y%m%d-%H%M%S)
    sudo mv backend/data "$aside"
    mkdir backend/data
    sudo tar -xzf "$aside"/backups/az_backup_<timestamp>.tar.gz -C backend/data
    printf '{"restored_at": "%s", "archive": "%s"}\n' "$(date -u +%FT%TZ)" "az_backup_<timestamp>.tar.gz" | sudo tee backend/data/restored.json >/dev/null
    sudo HAND_OVER_TO="$(stat -c '%u:%g' "$aside")" bash backend/scripts/hand_over.sh hand-over.txt
    docker compose up -d vectordb
    docker compose exec -T vectordb psql -U az_app -d az_vectors < backend/data/vector-store.sql
    docker compose up -d

**Put the vector store back before the backend starts** (the two `vectordb`
lines). The archive's `vector-store.sql` is a psql script: in one
transaction it makes the store's tables if they are missing, empties them,
and loads every collection and record the archive holds, so the store
matches the archive and nothing written since survives. It runs as the
backend's own role (`az_app`, over the database container's socket, which
needs no password there), so the tables stay that role's. A failure stops
the script and changes nothing (`ON_ERROR_STOP`, one transaction). psql runs
whatever the file says, so restore only an archive you trust, as you would
only put back a database you trust: one that came from this backup and was
kept where nobody else could change it. An archive
taken before 2026-12-01 has no `vector-store.sql`: its documents are in the
embedded store's files, which this version does not read; put the archive
back on the version it was taken with, then move its store across ("Moving
the store to Postgres", under "The vector store" below).

**Hand the restored folder back before the restart** (the `hand_over.sh`
line). The unpack ran as root, and the backend runs as a user of its own: it
could not write a database root owns, and would stop at its first write. The
folder you set aside belongs to that user (the upgrade's hand-over, above), so
its owner is the one to give everything back to. The script never gives
anything to root: if the folder set aside is root's, it stops there, before
the restart, and the owner to name is the backend's user (`10001:10001`, or
the ids in `.env`).

**Write the restore flag before the restart** (the `printf` line). The
database in the archive carries its sessions as they were when the archive
was taken, so every refresh token revoked since - a sign-out, a sign-out
everywhere, a password change or reset, a deactivation - would be live again
until its own expiry. The first boot reads `backend/data/restored.json`
once, before it serves anything: it revokes every session in the database,
logs `sessions_revoked_after_restore` with the count and the archive's name,
and deletes the file. Everyone signs in again. A file that is not a small
JSON object revokes all the same; if the revoke itself fails the file stays
and the next boot tries again, with an ERROR line saying so; and an ERROR
`restore_flag_not_removed` means the file could not be deleted - remove it by
hand, or every boot signs everyone out again. Any way of putting a database
back - one file from an archive, a Postgres dump loaded with `psql` - takes
the same file before the restart. (Loading `vector-store.sql` alone puts back
documents, not sessions, and needs no flag.) (`packages/az-core/src/az_core/restore_flag.py`.)

An archive unpacks straight into an empty `backend/data/`. The old directory
is set aside rather than deleted: it holds the other archives, and it is the
way back if this archive turns out not to be the one you wanted. Its name
carries the time for the reason the update's copy does: `mv` into a
directory that already exists nests, as `cp -a` does. Boot with
the `JWT_SECRET_KEY` the archive was taken under, or read the next section
first.

An archive taken on an older version restores into a newer one. The first
boot treats it as an update and brings it up the same way - rehearsed
2026-09-29 with a v0.1.0 archive: both encryption sweeps ran, the index
came back whole, the Owner signed in with the same authenticator and both
members with their passwords, and every document answered.

One thing will look wrong and is not: the Backup tab names the archive
BEFORE the one you restored as the last backup. The snapshot is taken before
the backup records itself, so an archive never contains its own receipt.

## Rotating JWT_SECRET_KEY, and restoring under a different one

The MFA TOTP seeds and the provider keys stored through the admin settings
page are Fernet-encrypted at rest under a key derived from JWT_SECRET_KEY
(except in a pre-update copy, for its keep window - Going back, above).
Rotating the secret, or restoring a backup into an instance that boots with a
different secret, makes every one of those rows unreadable at once. The app
fails CLOSED: an account with two-factor enrolled is refused at sign-in with a
403 that names the fix, rather than crashing or being let in on the password
alone. Access tokens die with the rotation (they are signed with the secret);
refresh tokens are random values hashed in the database and SURVIVE it - an
MFA account's refresh is refused by the stranding check, a password-only
account keeps refreshing. To end every session at a rotation, revoke per user
(sign out everywhere) or set `revoked=1` on the `refresh_tokens` table and
clear the `az:rt:*` keys if Redis is on.

Re-key the rows OFFLINE, with the backend stopped, before booting under the
new secret:

    docker compose stop backend
    docker compose run --rm --no-deps backend python scripts/rekey_at_rest.py --db /app/data/history.db --dry-run
    docker compose run --rm --no-deps backend python scripts/rekey_at_rest.py --db /app/data/history.db
    # set the new JWT_SECRET_KEY in .env, then
    docker compose up -d backend

The script prompts for the previous and the new secret (or reads
REKEY_OLD_SECRET / REKEY_NEW_SECRET from the environment when there is no
terminal) - never pass them as arguments. Exit code 2 means at least one row
could not be read under either secret; it is listed and left untouched. For
an account whose seed is truly lost, an Owner can reset its MFA
(POST /api/admin/users/{id}/mfa-reset) and the person enrolls again. On a
deployment with `REQUIRE_MFA=true` that reset account cannot sign in to
re-enroll (login refuses accounts with no TOTP), so use the re-key, or set
`REQUIRE_MFA=false` for the re-enrollment. Write the word exactly, both
ways: only `true` turns the requirement on, and any value but `true` or
`false` stops the backend at start ("Updating", above, has the detail).
The same reset is the path for a
person who lost a working authenticator: since 2026-10-02 the self-service
re-key (POST /api/auth/mfa/setup with `rekey: true`) also takes a current
code from the authenticator being replaced, so without the device it cannot
be done from the account itself.
GET /api/auth/me reports `mfa_secret_unreadable` for the signed-in account,
and the admin roster carries the same field per user.

Enrolling and re-keying have a screen in the web client: Account Settings
(click your name at the top of the page), the Two-factor tab. Start setup
enrolls, Replace authenticator re-keys, and each asks for what its API call
asks for. An account whose stored seed cannot be read is told so on that
tab, in place of a factor shown as healthy. A setup changes nothing on the
account until it is confirmed (since 2026-11-15): the server keeps the new
seed aside, encrypted, and on a re-key the current authenticator keeps
working at sign-in and every other door until a code from the new one is
confirmed, which makes the new seed the live one and turns two-factor on in
one write. A setup that is not confirmed within 30 minutes by default
(`MFA_PENDING_TTL`) expires with nothing changed, so an abandoned re-key no
longer leaves an account without its second factor. The setup's answer
carries the window in whole minutes (`expires_minutes`), and the tab states
that number, so a changed setting reads true on the screen. The tab asks before it
closes over a setup that is not confirmed, since its key goes with the
screen. An operator's MFA reset also drops a setup that is waiting. The API calls are the same doors for
a script: POST /api/auth/mfa/setup, then POST /api/auth/mfa/enable. The
getting-started guide (knowledge/onboarding.md, "Setting up two-factor
authentication") has both ways step by step.

## Monitoring

- `docker compose logs backend` - the backend's own log. Its access lines
  name each request's client, method, path and status, and leave out the
  query string (since 2026-11-16): a URL can carry what no log should keep.
- GET /api/health - liveness; its Ollama word is the self-check timer's
  last pass - the route calls nothing itself.
- GET /api/health/ready - readiness: DB (critical), a crash loop
  (critical), the retrieval lane (critical when this instance serves
  retrieval), Redis and Ollama (the timer's last pass, reported, non-fatal).
- GET /api/status (authed) - the posture surface: which fail-open controls
  are actually on (rate limiting, injection scan mode, PII mode at ingest
  and the output-side PII mode on answers with the types it masks, and the
  pay-figure guard, `comp_figure_guard`, on unless COMP_FIGURE_GUARD is
  exactly `off`), provider config, agent-tool gates. The audit log records
  what each answer's guard masked (`comp_out_masked`) and which federation
  pieces reached the prompt (`peer_sources`, "peer: source"; NULL when no
  peer was asked) - before 2026-11-06 a peer-built answer read as 0 sources.
- GET /metrics - Prometheus counters. Authenticated: a signed-in request
holding `view_analytics` (the Owner, or the Admin preset) works, and for a
scraper set METRICS_TOKEN in the backend environment
and send it as a bearer. A user session cannot serve a scraper - access
tokens expire in 30 minutes and Prometheus cannot refresh one. The
Monitoring tab's downloadable scrape config already carries the right
target port and auth block. The block reads the token from a file
(`credentials_file: /etc/prometheus/metrics_token`): write the same
METRICS_TOKEN value there, alone on one line, readable only by the
Prometheus user. The token itself is never part of the download.
- GET /api/health/detailed (Owner) - disk, DB latency, provider health,
  the retrieval lane's last check with its reason, and the crash-loop
  check's word with its count, threshold and build (`crash_loop`); fires
  configured alerts on disk pressure and Ollama outages.

**The instance checks itself (since 2026-10-02).** Every
`SELF_CHECK_INTERVAL_SECONDS` (default 300; `0` turns it off) a timer inside
the backend runs the same disk and Ollama probes that route runs, and reads
the backup job's and the restore drill's heartbeats the way
`/api/backup-status` does, raising through the same channels and the same
per-check cooldown (`ALERT_COOLDOWN_SECONDS`, an hour by default). So
`ALERT_WEBHOOK_URL` or the SMTP settings deliver a disk, Ollama or backup
alert with nobody signed in. Before the timer the alerts fired only when an
Owner read the detailed route - the Monitoring tab's load and its 30-second
refresh - and a 2026-09-29 rehearsal sent nothing for five minutes with
Ollama stopped. The Ollama probe counts Ollama as up only when its URL
answers with Ollama's model list - the test `/api/status` and the Settings
tab's Test button use - so a wrong URL answering a web page alerts as well,
and it watches Ollama while Ollama is on in Settings, read every pass.
`SELF_CHECK_BACKUP=false` leaves the heartbeats out, for a
deployment that backs up some other way. The timer lives inside the process
it watches, so it cannot report that process being down: point an outside
monitor at the routes that need no session, and each says a different
amount:

- `/api/backup-status` answers 503 when the backup job's heartbeat or the
  restore drill's is missing, stale or failed (Backups, above) - so it
  answers 503 from the first day until both are being written.
- `/api/health/ready` answers 503 when the database is down, while the
  backend is crash-looping (below), or until a
  recent check of the retrieval lane found it working - or found it not
  needed here: it failed, has not finished its first check (that runs at
  boot), has not been checked lately, or the timer is off (below).
- `/api/health` answers 200 whatever it finds and puts `"status":
  "degraded"` in the body when Ollama is unreachable - a monitor has to read
  the body to catch that one.
- Disk pressure reaches no route that needs no session: the detailed route
  shows it, and the self-check's alert raises it. If alerting is off, watch
  the disk from the host.

**The retrieval lane (since 2026-10-07).** Retrieval gets its embeddings from
`EMBED_BASE`, a separate service from the chat provider, so a healthy
database and a healthy cloud model used to read ready while every question
that needs the knowledge base failed. The same timer now checks the lane:
it embeds one short sentence through the same call a question uses, then
searches every populated collection with that vector - at the k a question
asks each one for, through the same search a question runs - read-only,
never a write. A missing `EMBED_MODEL` fails there (the service refuses it),
and so does a different model, whose vector is the wrong width for the
index; so does a single collection whose index cannot search, which the
backend log names (`probe_retrieval_lane: the search failed on ...`, once
per change). Until 2026-10-09 the check searched the first collection only,
at k=1: a collection that refused a question's larger k read ready, as did
a sick collection anywhere but first. A failed
check raises an alert like the others, and `/api/health/ready` answers 503
until a check passes; its body shows `rag` as `ok`, `error`, `stale`,
`pending`, `not_required`, `off` or `skipped`, and the Owner's detailed route gives the
reason (`embed_unreachable`, `embed_model_missing`, `embed_refused`,
`embed_malformed`, `vector_store_unreadable`, `vector_search_failed`,
`probe_crashed`, `embedder_mismatch` when a collection's embedder stamp
names another embedder than the one queries go to - "The embedder stamp",
under "The vector store" - and `vector_store_empty` when a corpus is
expected and the store is empty - below).

- The lane is required when the instance has documents of its own to serve
  (the product help pages do not count), when `KNOWLEDGE_DIR` holds a
  document the startup sync would ingest, or when `RAG_ONLY_MODE` is on.
  Otherwise - a client deployment that starts with an empty or missing
  `KNOWLEDGE_DIR` - it reads `not_required` and asks nothing of the embed
  service.
- With a document in `KNOWLEDGE_DIR` (since 2026-10-08: a file at any depth
  with a type the sync reads, `_WATCHED_EXTS` in `app/ingest_sync.py`, and
  text that is not blank), an empty store - a volume not mounted, an index
  wiped, ingestion failing - reads `error` (`vector_store_empty`) instead of
  `not_required`, which read ready. A first boot reads it too until the
  startup sync indexes the first document (the shipped corpus counts), and
  the next check after that turns green. The question is asked on every
  check, so it stops at the first document and looks at no more than 10,000
  entries; a tree that big with none among them counts as holding
  documents. A deployment whose corpus is never legitimately empty, whatever
  `KNOWLEDGE_DIR` holds, can still pass `corpus_expected=True` to the probe
  in its startup hook (`app/main.py`).
- The readiness route never runs the check itself - it reads the last one,
  and only a check that found the lane `ok` or `not_required` is ready.
  Everything else fails it (since 2026-10-07; `pending` and `off` used to
  pass, so a broken lane read ready from boot): `error`; `stale`, a check
  older than two intervals plus a minute - 660 seconds at the default
  interval, so a failure shows at the next check and a check that never
  finishes shows once the last one is that old; `pending`, no check finished
  since boot; `skipped`, no check wired; `off`, the timer disabled.
- A check's age counts from when it started, and a check that comes back
  after a later-started one has been recorded is dropped (since 2026-10-08:
  the boot check runs beside the timer, and a late boot check's old `ok` used
  to replace a newer `error` and read as fresh). A slow check can never read
  fresher than it is, and one slower than 660 seconds lands `stale`. A
  dropped check that had found a failure is logged as
  `self_check_failure_superseded` - the next check will show whether it was
  real.
- The first lane check runs at boot, so readiness is green within seconds of
  a start whose lane works. If it fails it is retried every 15 seconds until
  it passes or the first regular check is near (no retry starts within 15
  seconds of it, so the regular check is always the newer) - without an
  alert, because a cold start whose embed service is still loading is not an
  incident; the
  regular checks alert as before, and readiness shows the failure throughout.
- `SELF_CHECK_INTERVAL_SECONDS=0` turns the lane check off with the rest of
  the timer; readiness then shows `off` - for the lane, Redis and Ollama
  alike - and answers 503, because nothing proves the lane. Keep the timer
  on wherever an outside monitor reads readiness - and wherever a load
  balancer or orchestrator gates traffic on this route, which would take a
  timer-off instance out of rotation.

**Crash loops (since 2026-10-08).** A backend that dies every few minutes and
is restarted by Docker still answers between deaths, so liveness - and
readiness, whose lane check passes again within seconds of each boot - read
fine while the product keeps falling over. The backend's first startup hook,
ahead of the startup sync and the vector store's boot read (where the
embedded index of 2026-08 died),
stamps each boot into `boot-history.json` in the data directory
(`BOOT_HISTORY_DIR`, default `BACKUP_STATUS_DIR`, default `/app/data` - the
`backend/data` volume; the last 50 boots are kept). Readiness counts the
boots of the running build inside the last `BOOT_LOOP_WINDOW_SECONDS`
(default 3600); more than `BOOT_LOOP_THRESHOLD` (default 4) and its body
shows `crash_loop` as `looping (5 boots/3600s)` and it answers 503, while the
backend log names the build once (`readiness_crash_loop_failing` - the word
is logged when it changes, not on every hit). The check only reads that
small file - it touches no vector store, so it can never be the crash - and
it fails open, but never silently: a missing or unreadable file reads as no
boots; a boot whose stamp could not be written (the data directory missing,
read-only or full) shows `unrecorded` and passes, since that process cannot
see its own restarts; a check that cannot run shows `unavailable` and
passes. Each boot logs one line saying whether the check watches it
(`boot_recorded` with `crash_loop_check`, or `boot_unrecorded` as an
error), and the Owner's `/api/health/detailed` carries the same word with
the count, the threshold and the build (`crash_loop`). It clears by itself
once the boots age out of the window.

- The build is what tells a crash loop from a busy day of deploys: each
  deploy is a new build, a loop repeats one. The build is the `GIT_SHA`
  baked in when the image is built (`GET /api/version` shows it). The
  build lines above leave it `unknown`, which cannot tell one build from
  the next, so the check does not watch then: readiness shows
  `crash_loop: unwatched` and passes, rather than read a setup hour of
  rebuilds as a loop. To turn it on, pass the commit when you build,
  wherever readiness is watched:
  `GIT_SHA=$(git rev-parse --short HEAD) docker compose up -d --build`.
- Restarts without a rebuild - `docker compose restart`, or `docker compose
  up -d` after an `.env` change - are the same build, so a maintenance hour
  with five of them reads as a loop too. Expect it, or raise
  `BOOT_LOOP_THRESHOLD` for that deployment.
- A setting that is not a whole number, a threshold below 1 or a window
  below 60 seconds falls back to its default rather than stopping the
  check: the boot logs `boot_history_settings_ignored` naming it, and the
  detailed view lists it under `crash_loop.setting_errors`. Set empty, a
  setting reads as unset.

## Running the test suite

```
python -m venv .venv
.venv/bin/pip install -r backend/requirements-dev.txt          # Windows: .venv\Scripts\pip
.venv/bin/pip install --no-deps -e packages/az-core            # the shared modules, from source
cd backend && ../.venv/bin/python -m pytest tests -q           # Windows: ..\.venv\Scripts\python
```
The suite stands in for the vector store and embedder - it needs no Ollama, no
network, and no API keys. It also stands in for the extractor service
(tests/extractor_stub.py); the service has a suite of its own, which needs
Linux for its limits and socket (Windows runs the parse tests and skips the
rest):

```
.venv/bin/pip install -r extractor/requirements-dev.txt
cd extractor && ../.venv/bin/python -m pytest tests -q
```

CI runs the same suite plus a secret scan, a
private-residue guard (see `.github/residue-denylist.txt`), and dependency
and static-analysis scanning (pip-audit, bandit, trivy) on every push. The
scanners and the suite also run on a daily schedule; the secret scan and the
residue guard do not, because they only have something to say about a diff.

pip-audit reads the global advisory database, which a project's own
repository advisory can take days to reach. The repo-advisories job (az-core
1.7.0) reads every pin's repository advisories where they are published: the
backend's whole installed tree with the frontend's production tree, then the
extractor's, each in a clean environment holding what its image installs. It
fails on a pin in a published range unless `backend/repo-advisories-accepted.txt`
accepts that advisory with a reason, and `backend/tests/test_repo_advisory_acceptances.py`
fails the day a reason stops being true. To run it by hand, from a checkout,
in an environment that holds the backend's packages:

```
PYTHONPATH=packages/az-core/src python -m az_core.repo_advisories --installed \
    --package-lock frontend/package-lock.json \
    --accept-file backend/repo-advisories-accepted.txt
```

## Running an evaluation

POST /api/admin/evals/run: retrieval-only runs are fast and free (recall +
the Knowledge Gaps list); answer-mode runs need a writer model and the
pinned judge (different provider families - the run refuses same-family
pairs). The run refuses to start while the boot ingest is still embedding,
so a fresh deploy measures a whole corpus, never a half-ingested one.
Deeper measurement (A/B arms, noise bands) lives in
`backend/scripts/eval_retrieval.py` - run it inside the container.
A question about one entry of a dated log (a `## YYYY-MM-DD` heading per entry)
names the entry in its expected source, `work-log.md@2026-07-21`, a span,
`@2026-07-01..2026-07-31`, or `@recent:7`; keyed to the file alone, any entry
retrieved scores a hit, a later note about the same question included.
Its pre-flight refuses to count a run whose expected sources it cannot see.
Its answer pass reads this instance alone unless it is run with
`--answers --use-peers` (the in-app run's `use_peers`): then the pass asks
every enabled peer, and so does the pre-flight, for each source this
instance's own store lacks (each peer's `POST /api/query-kb/sources`); a
peer that cannot be asked (an older version, a rejected key, an open
circuit) or whose store cannot search fails it with the reason. Without the
flag a source only a peer holds reads MISSING, and the peers not asked are
named. The retrieval-only pass reads this instance's own store alone and
says so when peers are enabled.
While a pass measures, the knowledge base holds still (`az_core.eval_hold`,
since az_core 1.9.0), so a pair of passes measures one corpus. The in-app
run and `eval_retrieval.py` take the hold only once the corpus has gone
`EVAL_HOLD_QUIET_SECONDS` (60) without a write. The in-app run answers 409
("The eval did not start: ...") when it cannot take it; the script waits
for it up to `EVAL_HOLD_WAIT_SECONDS` (1800), then exits 4 with nothing
run. While the hold is taken, a corpus write on a background thread (the
queued ingest) waits and goes on after, and one a request makes (an
upload, `POST /api/ingest`, a source delete) answers 409. The pass gives
the hold back when it ends; one whose process died frees it within
`EVAL_HOLD_TTL_SECONDS` (300). To read it:
`docker compose exec backend python -m az_core.eval_hold status` prints
`EVAL_HOLD free`, `EVAL_HOLD held by ...` or `EVAL_HOLD unknown`.
After any change to a judge rubric prompt, recalibrate before it grades real
rows: `docker compose exec backend python scripts/judge_calibration.py` runs
planted pass and fail cases for every rubric (one judge call each) and exits
non-zero on any miss.

**The follow-up shape.** A message that is only a follow-up - "more",
"explain", "current" - carries no subject, so retrieval is asked with the last
real question and the follow-up attached. That is the `topic` shape, the
default. The `exchange` shape also puts the start of the last answer (its
first 400 characters, whitespace collapsed) between the two, so the query
names the subject in the corpus's own words. The config key is
`followup_resolver`: `exchange` turns it on; unset, blank or `topic` is the
`topic` shape, and so is any other value, which the backend log names once so
a mistyped value is not mistaken for the shape it was meant to be. Only the
retrieval query changes, and only on a turn that is a bare follow-up - the
model and the saved conversation keep the user's words. The chat and the
evaluation runner read the key per call, so no restart is needed. It is a
config row, not an admin-tab setting:

    docker compose exec backend python -c "from app.config import set_config; set_config('followup_resolver', 'exchange')"

**The `exchange` shape is not available while the host allows hosted
reranking.** The retrieval query is what the reranker is sent, and an answer
can be written from any department the person asking may read, so its opening
words must not travel to a third party inside a query. While the host latch
`RERANK_HOSTED_ALLOWED` is set, a config change alone can send the next query
to a vendor, so the key's `exchange` is refused and every follow-up takes the
`topic` shape, whatever `rerank_provider` says; the backend log says so once
(`followup_resolver=exchange is not applied`). The latch is read when the
backend starts and cannot change while it runs, so no answer slips through
between the two settings. With the latch unset the shape is available with
any provider: the local model, `rerank_provider=remote-http` (a scoring
endpoint on your own hardware), and a hosted provider, which the unset latch
keeps from sending anything. Measure it on your own multi-turn questions
before you keep it: a retrieval-only run with the key unset, then one with it
set, on the same corpus.

**Eco peers and a follow-up.** All of the above is this instance's own
retrieval. The registered peers are asked a bare follow-up as the user typed
it - "tell me more", with no subject - unless the host sets
`PEER_FOLLOWUP_RESOLVED=true` (an on/off setting, off when unset; the rule at
the top of `.env.example`). With it on, every peer is asked the follow-up with
the user's earlier question attached, in the `topic` shape whatever
`followup_resolver` says: the start of an answer never goes to a peer, since
an answer can be written from departments that are not the peers' to see. What
does go is the user's earlier question - including one asked while the peers
were switched off for that turn, which no peer saw at the time. The question
rides the peer request's body; a peer that answers 405 is an older instance,
asked once more with the question in its URL, where that peer's web server
writes it into its access log - upgrade every peer to keep questions out of
URLs. At most the earlier question's first 1,000 bytes are attached, cut at a
word, so a long question cannot push that URL past a peer's limit.
Turn it on only when every registered peer is trusted with what your users
ask (your own instances, for example). A changed value takes effect only
when the backend container is recreated (`docker compose up -d`; a plain
restart keeps the value it was created with). The peers' pieces are ranked
against the same query, and the evaluation runner asks its peers the way the
chat does, so a run measures what the chat serves.

Growing the locked holdout: `backend/scripts/author_holdout.py` has an OUTSIDE
model read corpus files and draft questions plus grading keys for them, spread
deterministically across the whole corpus. It writes a JSON array to
/tmp/holdout-questions.json; you review it and merge what survives into
`backend/eval-questions.json`, and the next boot syncs it in. The rule that
makes the cohort worth having: nobody edits the drafted text. A bad item is
DELETED, never fixed - the moment you improve a question you have tuned it, and
a tuned holdout measures nothing the tuned set was not already measuring. The
script costs one API call per sampled file.

## Where things live

- `backend/data/` - the backend's persistent state: SQLite databases,
  ingest state and the backup archives
- the `vectordb_data` volume - the vector store (Postgres); a backup archive
  carries it as `vector-store.sql`
- `vectordb/` - the vector database's image and its first-start script
- `extractor/` - the locked box PDF and Word files are parsed in; it holds
  no state (its one volume, `extractor_socket`, carries only the socket)
- `knowledge/` - the corpus (edit or add files; the watcher live-ingests)
- `docs/` - operator docs, ingested as corpus
- `backend/eval-questions.json` - the eval seed (synced to the DB on boot)
- `.env` - secrets and per-instance posture (never committed)
