#!/usr/bin/env bash
# Prove the extractor's locks, then read files through it with a surface's own
# client (2026-11-29).
#
# Every PDF and Word file an Architecture Zero surface reads is parsed in the
# extractor: a container with no network, no environment, no mount but its
# socket folder, a read-only root, no capabilities, a non-root user, and
# capped memory and processes (extractor/server.py says why). Those locks are
# container settings, so an edit to a compose file can drop one silently. This
# asks the box itself: check_locks.py, run inside it, checks each lock and
# exits with the number that failed. Then a throwaway container with no
# network, holding only the socket volume and two files read-only (the
# surface's own client, backend/app/text_extract.py, and the core's sample
# builder, extractor/tests/sample_files.py), reads through the socket the way
# the backend does:
#   - a one-page PDF and a one-paragraph docx come back as their text;
#   - a PDF with no text is ExtractError (the file's fault: "no text");
#   - bytes that are not a PDF are FileUnreadable (the file's fault);
#   - a socket that is not there is ReaderUnavailable, and parser_missing says
#     so (the server's fault, never "no text").
#
# Since az_core 1.2.0 the box is one image the core releases and each deployed
# surface pins by digest, so the extractor's own suite runs once, in the
# release. Each surface's client is its own file, though, and that suite was
# where it met a real server. This is that meeting, against the image the
# surface pins.
#
#   check_extractor.sh --container NAME [--compose FILE | --image REF] --client FILE
#       the box a deploy started, as compose set it up. With --compose or
#       --image, the box must also run that image (its digest is among the
#       running image's repository digests).
#   check_extractor.sh (--compose FILE | --image REF) --client FILE
#       a throwaway box from that image, started with every lock the compose
#       files set, checked the same way, then removed with its volume: a gate
#       before a deploy, the release before a push.
#
# --compose FILE reads the one az-extractor image FILE pins by digest; a file
# that pins none, or more than one, stops here. Every failure exits non-zero
# with one ::error:: line, and nothing is retried: red means the box is not
# what it should be.
#
# CHECK_EXTRACTOR_CLIENT_IMAGE names the image the client runs in. The
# default is the base the core's backend builds on, by the same digest
# (backend/Dockerfile; python:3.11-slim until 2026-12-01): a surface whose
# backend builds on another base names its own here.
set -euo pipefail

fail() { echo "::error::check_extractor: $*"; exit 1; }
usage() {
    echo "usage: check_extractor.sh [--container NAME] [--compose FILE | --image REF] --client FILE" >&2
    exit 2
}

container="" ref="" compose="" client=""
while [ $# -gt 0 ]; do
    [ $# -ge 2 ] || usage
    case "$1" in
        --container) [ -z "$container" ] || usage; container="$2" ;;
        --image)     [ -z "$ref$compose" ] || usage; ref="$2" ;;
        --compose)   [ -z "$ref$compose" ] || usage; compose="$2" ;;
        --client)    [ -z "$client" ] || usage; client="$2" ;;
        *) usage ;;
    esac
    shift 2
done
[ -n "$client" ] || usage
[ -n "$container$ref$compose" ] || usage

here="$(cd "$(dirname "$0")" && pwd)"
samples="$here/../../extractor/tests/sample_files.py"
[ -f "$samples" ] || fail "no sample builder at $samples (this is not a whole copy of the core)"
samples="$(cd "$(dirname "$samples")" && pwd)/sample_files.py"
[ -f "$client" ] || fail "the client $client is not a file"
client="$(cd "$(dirname "$client")" && pwd)/$(basename "$client")"

# The one az-extractor image the compose file pins by digest. A comment may
# name an image too, so the text after a # is not read.
if [ -n "$compose" ]; then
    [ -f "$compose" ] || fail "$compose is not a file"
    pattern='[a-z0-9][a-z0-9.-]*(/[a-z0-9._-]+)*/az-extractor@sha256:[0-9a-f]{64}'
    found=()
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%%#*}"
        if [[ $line =~ $pattern ]]; then
            seen=""
            for r in ${found[@]+"${found[@]}"}; do [ "$r" = "${BASH_REMATCH[0]}" ] && seen=1; done
            [ -n "$seen" ] || found+=("${BASH_REMATCH[0]}")
        fi
    done < "$compose"
    [ "${#found[@]}" -eq 1 ] || fail "$compose pins ${#found[@]} az-extractor images by digest, not one: ${found[*]:-none}"
    ref="${found[0]}"
fi

run="${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-0}-$$"
reader="ci-extractor-client-$run"
throwaway=""
cleanup() {
    docker rm -f "$reader" >/dev/null 2>&1 || true
    if [ -n "$throwaway" ]; then
        docker rm -f "$box" >/dev/null 2>&1 || true
        docker volume rm "$volume" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

if [ -n "$container" ]; then
    box="$container"
    if [ -n "$ref" ]; then
        # The box must run the pinned image: its repository digests, read off
        # the image the container was created from, hold the pin.
        image_id="$(docker inspect --format '{{.Image}}' "$box")" || fail "there is no container $box"
        digests="$(docker image inspect --format '{{range .RepoDigests}}{{.}} {{end}}' "$image_id")" \
            || fail "cannot read the image $box runs"
        case " $digests " in
            *" $ref "*) echo "check_extractor: $box runs $ref" ;;
            *) fail "$box does not run $ref (its image's digests: ${digests:-none})" ;;
        esac
    fi
else
    throwaway=1
    box="ci-extractor-box-$run"
    volume="ci-extractor-socket-$run"
    docker volume create "$volume" >/dev/null || fail "could not create the volume $volume"
    # Every lock the surfaces' compose files set on their extractor service.
    docker run -d --name "$box" --network none --read-only --tmpfs /tmp:size=16m \
        --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges:true \
        --memory 640m --cpus 1.0 --pids-limit 64 \
        -v "$volume:/run/extractor" "$ref" >/dev/null || fail "could not start a box from $ref"
fi

up=""
for _ in {1..30}; do
    if docker exec "$box" python -I -c "import socket; s = socket.socket(socket.AF_UNIX); s.connect('/run/extractor/extractor.sock')" >/dev/null 2>&1; then
        up=1
        break
    fi
    sleep 1
done
if [ -z "$up" ]; then
    docker logs --tail 20 "$box" 2>&1 || true
    fail "$box never answered on its socket in 30 s"
fi

docker exec "$box" python -I check_locks.py || fail "a lock does not hold in $box (the FAIL lines above)"

socket_volume="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/run/extractor"}}{{.Name}}{{end}}{{end}}' "$box")" \
    || fail "cannot read $box's mounts"
[ -n "$socket_volume" ] || fail "$box has no volume at /run/extractor"

probe=$(cat <<'PY'
import importlib.util
import sys

sys.path.insert(0, "/check")
from sample_files import pdf, plain_docx

spec = importlib.util.spec_from_file_location("client", "/check/text_extract.py")
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
WORDS = "Refunds within thirty days"


def refused(name, data, kind):
    try:
        client.extract_text(name, data)
    except kind as e:
        return e
    except Exception as e:
        raise SystemExit("%s: %s, not %s (%s)" % (name, type(e).__name__, kind.__name__, e))
    raise SystemExit("%s: read as text, not %s" % (name, kind.__name__))


assert WORDS in client.extract_text("policy.pdf", pdf([WORDS])), "the PDF's text did not come back"
assert WORDS in client.extract_text("policy.docx", plain_docx([WORDS])), "the docx's text did not come back"
e = refused("blank.pdf", pdf([None]), client.ExtractError)
assert not client.parser_missing(e), "a PDF with no text read as the server's fault"
refused("scan.pdf", b"%PDF-1.4\nnot a pdf at all\n", client.FileUnreadable)
client.EXTRACTOR_SOCKET = "/run/extractor/no-such.sock"
e = refused("policy.pdf", pdf([WORDS]), client.ReaderUnavailable)
assert client.parser_missing(e), "a missing socket did not read as the server's fault"
print("client: a PDF and a docx read; no text, not a PDF and no socket each refused as they should be")
PY
)

# The reader runs as a user that is neither root nor the box's, joined to the
# box's group (10001), as every backend runs since 2026-11-30 (compose's
# group_add): it reads through only because the socket opens to that group. A
# reader as root would connect whatever the socket's mode, and prove nothing.
docker run --rm --name "$reader" --network none \
    --user 10002:10002 --group-add 10001 \
    -v "$socket_volume:/run/extractor" \
    -v "$client:/check/text_extract.py:ro" \
    -v "$samples:/check/sample_files.py:ro" \
    -w /check "${CHECK_EXTRACTOR_CLIENT_IMAGE:-python:3.13.18-slim-trixie@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50}" python -I -c "$probe" \
    || { docker logs --tail 20 "$box" 2>&1 || true; fail "the client did not read through $box as it should (the lines above)"; }

docker logs --tail 5 "$box" 2>&1 || true
echo "check_extractor: $box's locks hold, and $client read through it"
