#!/bin/bash
# The images run as users of their own (2026-11-30, trivy's DS-0002), checked
# end to end as a deploy runs them: a data folder root made, handed to the
# backend's user the way a surface's deploy hands it over (since 2026-12-15
# backend/scripts/hand_over.sh, run as this job's user, who has Docker and no
# sudo, so it hands over in a container of its own), the extractor with
# its locks, the backend joined to the extractor's group, the frontend in front,
# and since 2026-12-01 the vector database (the image vectordb/Dockerfile
# builds, as its own postgres user with no capabilities, as compose runs it)
# that the backend signs in to as its own role. Docker volumes stand in for the host
# folders, so ownership behaves as it does on a Linux host. Every check prints
# PASS or FAIL; the exit code is the number of FAILs.
#
# Build the backend with a uid other than the extractor's (10001) - the CI
# step uses 1001:1002, as a deployment that runs the backend as its own
# deploy user does - so the backend reaches the
# socket through the extractor's group and not as its owner; with 10001 the
# group path is never exercised.
#
# Usage: APP_UID=<uid> APP_GID=<gid> bash .github/scripts/check_nonroot.sh \
#            <backend image> <frontend image> <extractor image> <vectordb image>
set -u
be="$1"; fe="$2"; ex="$3"; vdb_image="$4"
uid="${APP_UID:-10001}"; gid="${APP_GID:-10001}"
here="$(cd "$(dirname "$0")/../.." && pwd)"
net=nr-net; data=nr-data; sock=nr-sock; vdata=nr-vectordb-data
list="$(mktemp)"
fails=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; fails=$((fails + 1)); }
cleanup() {
  docker rm -f nr-backend nr-extractor nr-frontend nr-vectordb >/dev/null 2>&1
  docker volume rm "$data" "$sock" "$vdata" >/dev/null 2>&1
  docker network rm "$net" >/dev/null 2>&1
  rm -f "$list"
}
cleanup
trap cleanup EXIT
docker network create "$net" >/dev/null
docker volume create "$data" >/dev/null
docker volume create "$sock" >/dev/null
docker volume create "$vdata" >/dev/null
# A data folder made by root, as an existing deployment's is, with a link in
# it; then the hand-over, from a list naming that volume. The ownership scan
# below reads the link as itself, so a chown that followed it (no -h) leaves
# the link root's and fails there.
docker run --rm -v "$data:/d" alpine:3 sh -c 'echo old > /d/from-root.txt && ln -s from-root.txt /d/link-from-root'
printf 'volume:%s\n' "$data" > "$list"
if HAND_OVER_TO="$uid:$gid" bash "$here/backend/scripts/hand_over.sh" "$list"; then
  pass "hand_over.sh handed the data folder over"
else
  fail "hand_over.sh failed"
fi

docker run -d --name nr-extractor --network none --read-only --tmpfs /tmp:size=16m \
  --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges:true \
  -v "$sock:/run/extractor" "$ex" >/dev/null
# The vector database as compose runs it: its postgres user from the first
# start, no capabilities, the first-start script its image carries making the
# backend's role. A password made here, for this run only.
vpw=$(python3 -c "import secrets; print(secrets.token_hex(24))")
docker run -d --name nr-vectordb --network "$net" --network-alias vectordb --user postgres \
  --cap-drop ALL --security-opt no-new-privileges:true \
  -e POSTGRES_DB=az_vectors -e POSTGRES_PASSWORD="$vpw" -e VECTOR_DB_PASSWORD="$vpw" \
  -v "$vdata:/var/lib/postgresql" "$vdb_image" >/dev/null
vready=""
for _ in $(seq 1 60); do
  if docker exec nr-vectordb pg_isready -h 127.0.0.1 -p 5432 -d az_vectors >/dev/null 2>&1; then vready=1; break; fi
  sleep 2
done
[ -n "$vready" ] && pass "the vector database takes connections" || { fail "the vector database never took connections"; docker logs --tail 30 nr-vectordb 2>&1; }
key=$(python3 -c "import secrets; print(secrets.token_hex(32))")
docker run -d --name nr-backend --network "$net" --network-alias backend --group-add 10001 \
  -v "$data:/app/data" -v "$sock:/run/extractor" -v "$here/knowledge:/knowledge:ro" \
  -e KNOWLEDGE_DIR=/knowledge -e JWT_SECRET_KEY="$key" -e VECTOR_DB_PASSWORD="$vpw" "$be" >/dev/null

up=""
for _ in $(seq 1 90); do
  if docker exec nr-backend python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" >/dev/null 2>&1; then up=1; break; fi
  sleep 2
done
if [ -n "$up" ]; then pass "the backend answers /api/health"; else fail "the backend never answered /api/health"; docker logs --tail 30 nr-backend 2>&1; fi
sleep 20   # the boot's background stages: the vector store's read, the syncs, the help pages
vuid=$(docker exec nr-vectordb id -u)
case "$vuid" in
  ""|*[!0-9]*) fail "could not read the vector database's uid ($vuid)";;
  0) fail "the vector database runs as root";;
  *) pass "the vector database runs as uid $vuid";;
esac
# The backend's boot read of the store (main.py): logged as vector_store when
# it answered, vector_store_unreachable when it did not.
if docker logs nr-backend 2>&1 | grep -q "vector_store_unreachable"; then
  fail "the backend could not reach the vector store"; docker logs nr-backend 2>&1 | grep "vector_store" | head -3
elif docker logs nr-backend 2>&1 | grep -q '"vector_store"'; then
  pass "the backend read the vector store at boot, as its own role"
else
  fail "the backend's boot read of the vector store is not in its log"
fi
super=$(docker exec nr-vectordb psql -U postgres -d az_vectors -tAc "select rolsuper from pg_roles where rolname = 'az_app'" 2>&1)
[ "$super" = "f" ] && pass "the backend's role is not a superuser" || fail "the backend's role: rolsuper=$super"
tables=$(docker exec nr-vectordb psql -U postgres -d az_vectors -tAc "select count(*) from pg_tables where schemaname = 'az_app' and tableowner = 'az_app'" 2>&1)
[ "$tables" = "2" ] && pass "the backend made the store's two tables in its own schema" || fail "tables in the backend's schema: $tables"

buid=$(docker exec nr-backend id -u); groups=$(docker exec nr-backend id -G)
[ "$buid" = "$uid" ] && pass "the backend runs as uid $uid" || fail "the backend runs as uid $buid"
case " $groups " in *" 10001 "*) pass "the backend is in the extractor's group ($groups)";; *) fail "not in the extractor's group ($groups)";; esac
# The scan's own exit is read first, so an error cannot pass as zero entries.
if others=$(docker run --rm -v "$data:/d" alpine:3 find /d ! -user "$uid"); then
  n=$(printf '%s' "$others" | grep -c . || true)
  [ "$n" = "0" ] && pass "everything in the data folder is the backend user's" || fail "$n entries belong to someone else: $others"
else
  fail "the ownership scan itself failed"
fi
written=$(docker run --rm -v "$data:/d" alpine:3 sh -c 'find /d -newer /d/from-root.txt -type f | wc -l')
[ "$written" -gt 0 ] && pass "the backend wrote $written file(s) in the data folder" || fail "the backend wrote nothing in the data folder"
docker exec nr-backend sh -c 'test -s /app/logs/app.log' && pass "the log file is written" || fail "no /app/logs/app.log"
denied=$(docker logs nr-backend 2>&1 | grep -ciE "permission denied|PermissionError|read-only file system" || true)
if [ "$denied" = "0" ]; then pass "no permission error in the backend's log"; else
  fail "$denied permission error line(s)"; docker logs nr-backend 2>&1 | grep -iE "permission denied|PermissionError|read-only file system" | head -5; fi

docker cp "$here/extractor/tests/sample_files.py" nr-backend:/tmp/sample_files.py >/dev/null || fail "could not copy the sample helper in"
read_back=$(docker exec -w /app nr-backend python -c "
import sys; sys.path.insert(0, '/tmp')
from sample_files import pdf
from app.text_extract import extract_text
print('read' if 'plain words here' in extract_text('a.pdf', pdf(['plain words here'])) else 'missing')" 2>&1 | tail -1)
[ "$read_back" = "read" ] && pass "the backend, as its own user, reads a PDF through the extractor's socket" || fail "the backend could not read through the socket: $read_back"

docker run -d --name nr-frontend --network "$net" -p 15173:5173 -e VITE_INSTANCE_NAME=NonRootCheck "$fe" >/dev/null
served=""
for _ in $(seq 1 30); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:15173/)" = "200" ] && { served=1; break; }
  sleep 1
done
fuid=$(docker exec nr-frontend id -u)
case "$fuid" in
  ""|*[!0-9]*) fail "could not read the frontend's uid ($fuid)";;
  0) fail "the frontend runs as root";;
  *) pass "the frontend runs as uid $fuid";;
esac
[ -n "$served" ] && pass "the frontend serves / (200)" || { fail "the frontend never served /"; docker logs --tail 20 nr-frontend 2>&1; }
docker logs nr-frontend 2>&1 | grep -q "\[inject-env\] applied" && pass "the start script rewrote the built files" || fail "the start script did not run"
left=$(docker exec nr-frontend sh -c 'grep -rl "__RT_VITE_INSTANCE_NAME__" /usr/share/nginx/html | wc -l')
[ "$left" = "0" ] && pass "no placeholder left in the served files" || fail "$left file(s) still hold the placeholder"
api=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:15173/api/health)
[ "$api" = "200" ] && pass "the frontend proxies /api/health to the backend (200)" || fail "the frontend's /api/health answered $api"

echo "FAILS: $fails"
exit "$fails"
