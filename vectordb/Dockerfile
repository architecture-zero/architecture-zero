# The vector store's database (2026-12-01): Postgres 18 with the pgvector
# extension, where every document's text, metadata and vector live
# (packages/az-core/src/az_core/vector_store.py). docker-compose.yml's
# vectordb service builds it; the locks it runs with (its own postgres user,
# no capabilities, no published port, a network only the backend joins) are
# set there.
#
# The base, pinned by digest: pgvector 0.8.7 on Postgres 18.7, Debian 13, the
# tag pushed 2026-11-12, past the week's hold when it was pinned. A bump is a
# new tag and digest here, read past the same hold. A move to another Postgres
# MAJOR version is not a bump: the data volume of one major does not open in
# another (docs/runbook.md, "The vector store").
FROM pgvector/pgvector:0.8.7-pg18-trixie@sha256:ab49524d18df7200b74ac9a475e1db6297fc1eb57da4c214c63d10ecc4b754fa

USER root
# The base image's operating-system packages, patched, as backend/Dockerfile
# patches its own base: the image is rebuilt upstream on its own schedule, and
# the weekly image scan read fixed HIGH findings in it the day it was pinned
# (Kerberos, zstd and zlib libraries). Postgres itself is held at the version
# the digest names (the server, its client, its common files and libpq), so a
# build patches what is under the database and never moves the database; a
# Postgres fix arrives as a new digest above. pgvector is built into the base,
# not a package, so nothing here touches it.
RUN apt-mark hold $(dpkg-query -W -f '${db:Status-Abbrev} ${Package}\n' 'postgresql*' 'libpq*' \
        | awk '$1 == "ii" {print $2}') \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
# gosu, removed. The image's entrypoint uses it for one thing: to step down
# from root to postgres when the container starts as root. This one never
# starts as root (USER below, and the compose service's own user:), so gosu
# never runs here - and the Go runtime it was built with carried fixed HIGH
# and CRITICAL findings into every scan. The box keeps what it runs.
RUN rm -f /usr/local/bin/gosu
# The first start's script: the backend's role, the extension, and the
# superuser's password taken away (initdb/10-app-role.sql says why). Run once,
# on the first start of an empty volume.
COPY initdb/ /docker-entrypoint-initdb.d/
USER postgres
