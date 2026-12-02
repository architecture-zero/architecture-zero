# The file reader's locked box (server.py says what it is for). Only Python,
# the two parsers and cryptography - pypdf's AES provider, so a PDF encrypted
# with an empty user password (bank statements and invoices often are) reads
# as it did in the backend, which had it through python-jose. No brotli and
# no jbig2dec, so pypdf refuses those streams (dependency_missing) instead of
# handing them to native decoders.
# The locks themselves - no network, read-only, no capabilities, capped - are
# set where the container runs (docker-compose.yml's extractor service) and
# proven from inside it by check_locks.py.
#
# The base, pinned by digest: the one backend/Dockerfile builds on (it says
# what it is and how it moves; tests/test_python_base.py holds the two equal).
# Python 3.13 since 2026-12-01, 3.11 before.
FROM python:3.13.18-slim-trixie@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50
WORKDIR /extractor
# The base image's own packages, patched: the same upgrade, for the same
# reason, as backend/Dockerfile.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# The box keeps what it runs, and nothing in it installs a package after the
# line above. pip itself, removed (2026-12-01): it carries its own copies of
# urllib3, msgpack and setuptools' pkg_resources, which trail their fixes, and
# pip 26.2.2, the 3.13 base's, lists them in its metadata, so the image scan
# reads them (five fixed HIGH findings the day this base was pinned;
# backend/Dockerfile removes it the same way). No setuptools and no wheel to
# remove: the 3.11 base carried both (its setuptools 79.0.1 vendored
# jaraco.context and wheel releases with fixed HIGH CVEs, the weekly image
# scan, 2026-11-21) and a step here uninstalled them; the 3.13 base ships
# neither (Python's images stopped installing them at 3.12) and nothing above
# brings them.
RUN pip uninstall -y -q pip
COPY server.py worker.py check_locks.py ./
# A user with no shell and no home, and the socket folder it may write. 1777
# so the folder works whichever container first mounts the shared volume.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin extractor \
    && mkdir -p /run/extractor && chown 10001:10001 /run/extractor && chmod 1777 /run/extractor
USER 10001:10001
CMD ["python", "-I", "server.py"]
