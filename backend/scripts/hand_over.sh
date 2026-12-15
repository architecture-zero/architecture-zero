#!/usr/bin/env bash
# Hand the folders and named volumes a deployment's containers write to the
# user those containers run as (2026-12-15).
#
# Every container in this stack runs as a user of its own, never root
# (backend/Dockerfile says why), and a folder it writes arrives as a bind
# mount that keeps its owner on the host. A folder root made - an earlier
# version that ran as root, a backup unpacked as root, docker making a
# missing bind-mount source - cannot be written by that user, and the
# container stops at its first write. This hands each one over before the
# containers start. What to hand over is a list the deployment keeps beside
# its compose file (this repository's is hand-over.txt), so a deploy job and a
# restore by hand read the same list.
#
#   bash backend/scripts/hand_over.sh LIST [DIR]
#   bash "$AZ_CORE_SCRIPTS/hand_over.sh" hand-over.txt "$PWD"     # a deploy job
#   sudo HAND_OVER_TO=10001:10001 bash backend/scripts/hand_over.sh hand-over.txt
#
# DIR is the checkout (default: the current folder). LIST is relative to DIR
# or absolute, and so is every path in it. One entry per line; a blank line
# and a line whose first word starts with # are skipped, and a CR at the end
# of a line (a list saved on Windows) is dropped. Words are split on spaces,
# so a path holds none, and a comment takes a line of its own.
#
#   PATH             a folder: made if it is missing, then everything in it,
#                    itself included, that is not the owner's is handed over
#   PATH PATTERN...  only the regular files directly in PATH whose names match
#                    a pattern (find -name; write *.conf, not "*.conf"). PATH
#                    itself is neither made nor changed, and a PATH that is
#                    not a folder here is skipped, with a line saying so
#   volume:NAME      a docker named volume, made if it is missing (as
#                    `docker run -v NAME:...` makes it), then as a folder
#
# HAND_OVER_TO names the owner: a user name on this host, or UID:GID. Unset,
# the owner is the caller. Root is never the owner: uid 0 is refused, and so
# is a run as root with no HAND_OVER_TO.
#
# Two ways, by who runs it:
#   - As root, on the host: a restore onto a new host that cannot reach a
#     registry, and so has no image to run. install -d makes a missing folder
#     with the owner, and find and chown hand over the rest. A listed PATH
#     that is itself a symbolic link is refused here: say the folder it
#     points to.
#   - As anyone else, with docker: a deploy user who has no sudo. The same
#     commands run in ONE throwaway container, as root in it, with no network,
#     a read-only root, no capability but the two they need (CHOWN, and
#     DAC_READ_SEARCH to read folders of any owner), and each entry mounted at
#     its own /h/N. docker makes a missing folder as it mounts it, and the
#     hand-over takes it with the rest; it mounts what a listed link points
#     to, as compose does when it starts the stack. HAND_OVER_IMAGE names the
#     image; the default is the core's Python base, by the digest
#     backend/Dockerfile pins (backend/tests/test_hand_over.py holds the two
#     together). The container is removed on the way out, even when the run
#     is cut short.
#
# Either way every chown carries -h and find never follows a link (-P): a
# symbolic link inside a folder is handed over as the link, and what it
# points to, anywhere on the host, stays as it was. A `find ... -exec chown`
# run as root without -h follows each link and hands over its target. And
# chown runs inside the folder that holds each file (find -execdir), given
# the file's name alone, so a folder swapped for a link while the hand-over
# runs (by a container still writing there) cannot steer it elsewhere. find
# refuses -execdir when PATH holds a relative folder, so as root such a PATH
# is refused first; sudo's PATH holds none.
#
# Every entry is read and checked before anything is handed over, and a
# refusal names the line and the reason. Exit codes: 0 handed over; 1 a step
# failed while handing over (what came before it stays done); 2 refused, and
# nothing was handed over.
set -euo pipefail

refuse() {
    echo "::error::hand_over: $1 - nothing was handed over"
    exit 2
}

[ "$#" -ge 1 ] && [ "$#" -le 2 ] && [ -n "$1" ] || refuse "usage: hand_over.sh LIST [DIR]"
list="$1"
checkout="${2:-.}"
cd "$checkout" 2>/dev/null || refuse "the checkout $checkout is not a folder"
dir="$(pwd -P)"
[ -r "$list" ] && [ ! -d "$list" ] || refuse "the list $list is not a file that can be read (from $dir)"

# The owner.
me="$(id -u)"
[[ $me =~ ^[0-9]+$ ]] || refuse "id -u answered '$me', not a number"
if [ -n "${HAND_OVER_TO+set}" ]; then
    to="$HAND_OVER_TO"
    if [ -z "$to" ]; then
        refuse "HAND_OVER_TO is set but empty: name a user, or UID:GID"
    elif [[ $to =~ ^([0-9]{1,10}):([0-9]{1,10})$ ]]; then
        uid="${BASH_REMATCH[1]}" gid="${BASH_REMATCH[2]}"
    elif [[ $to =~ ^[A-Za-z_][A-Za-z0-9_.-]{0,31}$ ]]; then
        uid="$(id -u "$to" 2>/dev/null)" && gid="$(id -g "$to" 2>/dev/null)" \
            || refuse "HAND_OVER_TO names $to, and there is no such user on this host"
    else
        refuse "HAND_OVER_TO is a user name or UID:GID, and '$to' is neither"
    fi
elif [ "$((10#$me))" -eq 0 ]; then
    refuse "run as root, HAND_OVER_TO must name the owner (a user name or UID:GID): root is never the owner"
else
    uid="$me" gid="$(id -g)"
fi
[[ $uid =~ ^[0-9]{1,10}$ && $gid =~ ^[0-9]{1,10}$ ]] || refuse "the owner's ids are not numbers ('$uid', '$gid')"
uid="$((10#$uid))" gid="$((10#$gid))"
[ "$uid" -ne 0 ] || refuse "the owner would be root (uid 0), and root is never the owner"
# 4294967295 is (uid_t)-1, which chown reads as "leave it as it is".
[ "$uid" -lt 4294967295 ] && [ "$gid" -lt 4294967295 ] || refuse "the owner's ids are past the largest a host can hold"
root=""
[ "$((10#$me))" -ne 0 ] || root=1
# find refuses -execdir under a PATH with a relative folder or an empty entry
# (the current folder), so as root that is refused here, before anything.
if [ -n "$root" ]; then
    case ":$PATH:" in
        *::* | *:[!/]*) refuse "PATH holds a relative folder or an empty entry, which find -execdir refuses: run it with absolute folders only (sudo's PATH is)" ;;
    esac
fi

# The list, every line read and checked before anything changes.
kinds=() paths=() labels=() patterns=()
lineno=0
while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"
    words=()
    read -r -a words <<<"$line" || true
    [ "${#words[@]}" -gt 0 ] || continue
    case "${words[0]}" in "#"*) continue ;; esac
    for w in "${words[@]}"; do
        case "$w" in *[[:cntrl:]]*) refuse "line $lineno: a control character in an entry" ;; esac
    done
    at="line $lineno (${words[*]})"
    # A comment after an entry would read as its patterns, and turn a folder
    # into a few files by name.
    for w in "${words[@]:1}"; do
        case "$w" in "#"*) refuse "$at: a comment takes a line of its own" ;; esac
    done
    first="${words[0]}"
    case "$first" in
        volume:*)
            name="${first#volume:}"
            [ -n "$name" ] || refuse "$at: a volume with no name"
            [[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_.-]+$ ]] || refuse "$at: $name is not a docker volume name"
            [ "${#words[@]}" -eq 1 ] || refuse "$at: a volume takes no patterns"
            kinds+=(v) paths+=("$name") patterns+=("")
            ;;
        *)
            case "$first" in
                -*) refuse "$at: a path does not start with a dash" ;;
                *:*) refuse "$at: a path holds no colon (docker reads it as the mount's separator)" ;;
            esac
            if [[ $first =~ ^/+$ ]]; then
                refuse "$at: the root folder is never handed over"
            fi
            for w in "${words[@]:1}"; do
                case "$w" in */*) refuse "$at: a pattern names files directly in the folder, so it holds no slash" ;; esac
            done
            if [ -n "$root" ] && [ -L "$first" ]; then
                refuse "$at: $first is a symbolic link; list the folder it points to"
            fi
            if [ "${#words[@]}" -eq 1 ]; then
                kinds+=(d) patterns+=("")
            else
                kinds+=(f) patterns+=("${words[*]:1}")
            fi
            paths+=("$first")
            ;;
    esac
    labels+=("${words[*]}")
done < "$list"
[ "${#kinds[@]}" -gt 0 ] || refuse "the list $list names nothing to hand over"

if [ -z "$root" ] || [[ " ${kinds[*]} " == *" v "* ]]; then
    command -v docker >/dev/null 2>&1 || refuse "docker is not on PATH (the hand-over needs it as uid $me, or for a volume)"
fi

# As root, each volume's folder on this host, the volume made first when it is
# missing. A folder this host cannot see (a daemon on another machine, a
# driver that keeps it elsewhere) is refused before anything is handed over.
where=()
for i in "${!kinds[@]}"; do
    where+=("")
    [ -n "$root" ] && [ "${kinds[$i]}" = v ] || continue
    name="${paths[$i]}"
    if ! mp="$(docker volume inspect -f '{{.Mountpoint}}' "$name" 2>/dev/null)"; then
        docker volume create "$name" >/dev/null || refuse "volume:$name: docker could not make it"
        mp="$(docker volume inspect -f '{{.Mountpoint}}' "$name")" || refuse "volume:$name: docker made it but cannot name its folder"
    fi
    mp="${mp//$'\r'/}"
    case "$mp" in /*) ;; *) refuse "volume:$name: docker names its folder '$mp', which is not a path" ;; esac
    [ -d "$mp" ] && [ ! -L "$mp" ] || refuse "volume:$name: its folder $mp is not a folder on this host"
    where[$i]="$mp"
done

# The hand-over itself: one program, which sh runs on the host as root or in
# the container. Its arguments, entry by entry: d LABEL PATH for a folder, and
# f LABEL PATH COUNT PATTERN... for files by name. U and G are in its
# environment. It prints one line per entry, with how many it handed over.
HAND_OVER='set -eu
lines() { if [ -z "$1" ]; then echo 0; else printf "%s\n" "$1" | wc -l; fi; }
while [ "$#" -gt 0 ]; do
    kind=$1 label=$2 at=$3
    shift 3
    made="" n=0
    if [ "$kind" = d ]; then
        if [ ! -e "$at" ] && [ ! -L "$at" ]; then
            install -d -o "$U" -g "$G" "$at" || { echo "hand_over: $label: could not make the folder"; exit 1; }
            made="made, "
        fi
        out=$(find -P "$at" ! -user "$U" -execdir chown -h "$U:$G" {} + -print) \
            || { echo "hand_over: $label: the hand-over failed (the lines above say where)"; exit 1; }
        n=$(lines "$out")
    else
        k=$1
        shift
        while [ "$k" -gt 0 ]; do
            out=$(find -P "$at" -mindepth 1 -maxdepth 1 -type f -name "$1" ! -user "$U" -execdir chown -h "$U:$G" {} + -print) \
                || { echo "hand_over: $label: the hand-over failed (the lines above say where)"; exit 1; }
            n=$((n + $(lines "$out")))
            shift
            k=$((k - 1))
        done
    fi
    echo "hand_over: $label: ${made}$((n)) handed over to $U:$G"
done'

image="${HAND_OVER_IMAGE:-python:3.13.18-slim-trixie@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50}"
if [ -n "$root" ]; then
    echo "hand_over: as root on this host, to $uid:$gid"
else
    echo "hand_over: in one container of $image, to $uid:$gid"
fi

args=() mounts=() n=0
for i in "${!kinds[@]}"; do
    p="${paths[$i]}"
    if [ "${kinds[$i]}" = f ] && [ ! -d "$p" ]; then
        echo "hand_over: ${labels[$i]}: $p is not a folder here, skipped"
        continue
    fi
    n=$((n + 1))
    case "${kinds[$i]}" in
        v) src="$p" ;;
        *) case "$p" in /*) src="$p" ;; *) src="$dir/$p" ;; esac ;;
    esac
    if [ -n "$root" ]; then
        at="${where[$i]:-$src}"
    else
        at="/h/$n"
        mounts+=(-v "$src:$at")
    fi
    if [ "${kinds[$i]}" = f ]; then
        read -r -a pats <<<"${patterns[$i]}"
        args+=(f "${labels[$i]}" "$at" "${#pats[@]}" "${pats[@]}")
    else
        args+=(d "${labels[$i]}" "$at")
    fi
done
if [ "${#args[@]}" -eq 0 ]; then
    echo "hand_over: nothing in $list is here to hand over"
    exit 0
fi

if [ -n "$root" ]; then
    U="$uid" G="$gid" sh -c "$HAND_OVER" hand_over "${args[@]}" \
        || { echo "::error::hand_over: a step failed (the lines above say where); the entries it finished stay handed over"; exit 1; }
    exit 0
fi

name="hand-over-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-0}-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run --rm --name "$name" --network none --user 0:0 --read-only \
    --cap-drop ALL --cap-add CHOWN --cap-add DAC_READ_SEARCH \
    --security-opt no-new-privileges:true \
    -e "U=$uid" -e "G=$gid" "${mounts[@]}" \
    "$image" sh -c "$HAND_OVER" hand_over "${args[@]}" \
    || { echo "::error::hand_over: the container failed (the lines above say where); the entries it finished stay handed over"; exit 1; }
