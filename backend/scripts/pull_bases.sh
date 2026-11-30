#!/usr/bin/env bash
# Pull every Dockerfile base by name before this host builds (2026-11-21).
#
# A build host keeps the bases it pulled first and builds on them from then
# on: a build without --pull takes the local tag, and a build's own --pull
# does not move that tag, so the next plain build is back on the old base. A
# host deployed that way still ran nginx 1.30.6 days after 1.30.7 fixed a TLS
# denial of service, and a zlib with a fixed heap overflow in every Python
# image. docker pull moves the tag, so every build after this one, test or
# deploy, starts from the base the registry holds now.
#
# The list is az_core's scanned_images --bases: every Dockerfile's FROM, read
# without a compose file or PyYAML. It runs as a file from the copy of the
# core this script sits in (packages/az-core/src), so a build host needs no
# install. A pull that fails warns and the build goes
# on from the cached copy: a registry outage must not stop a deploy whose code
# is fine, and the weekly image scan builds fresh either way. A listing that
# fails stops here: that is a broken reading, not an outage.
#
# A compose service on the same host must not run one of these tags as its own
# image: moving the tag recreates that container at its next `compose up -d`,
# dropping its open connections. Pin such a service to an exact version
# (each surface's test_image_scan_guards.py guards its default compose file).
#
#   bash backend/scripts/pull_bases.sh           # this repository, from anywhere
#   bash "$AZ_CORE_SCRIPTS/pull_bases.sh" DIR    # the checkout at DIR
#
# The second form is how every Architecture Zero surface runs it since
# 2026-11-29: the core-scripts action (.github/actions/core-scripts, pinned by
# commit) puts this folder, at that commit, in a job's environment, and the
# deploy passes the checkout it builds. With no DIR it reads the repository it
# sits in, as it always did.
#
# PULL_BASES_PYTHON names the interpreter (default python3); the tests set it.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
lister="$here/../../packages/az-core/src/az_core/scanned_images.py"
cd "${1:-$here/../..}"
python="${PULL_BASES_PYTHON:-python3}"
# -I: the lister's own folder (the package's other modules) and PYTHON*
# settings stay off its import path.
bases="$("$python" -I "$lister" --bases --root .)"
bases="${bases//$'\r'/}"   # a Python on Windows ends each line CRLF
for img in $bases; do
    if docker pull -q "$img" >/dev/null; then
        echo "base pulled: $img"
    else
        echo "::warning::could not pull base $img; this build uses the cached copy"
    fi
done
