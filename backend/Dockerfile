# 3.11: the proven runtime for chromadb 0.5.23's native stack - 3.12/Linux
# segfaults at interpreter teardown (harmless to data, noisy on every stop).
FROM python:3.11-slim
WORKDIR /app
# The base image's own packages, patched. A python:3.11-slim tag is rebuilt
# upstream on its own schedule, so a Debian security fix released since its
# last rebuild is missing from it until the next one; the upgrade takes every
# fix the archive holds when this image is built (the weekly image scan found
# zlib's that way, 2026-11-21). libgomp1: onnxruntime (fastembed's runtime)
# links against it.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Bake the cross-encoder reranker into the image so the first request never
# blocks on a download (and the app works even if the box has no outbound
# network at runtime).
RUN python -c "from fastembed.rerank.cross_encoder import TextCrossEncoder; TextCrossEncoder(model_name='Xenova/ms-marco-MiniLM-L-6-v2', cache_dir='/app/models')"
# INT8 variant, baked the same way. Registration constants mirror
# app/rerank.py's _CUSTOM_MODELS (this layer runs before COPY ./app, so it
# cannot import them). cache_dir is /app/models/custom, NOT /app/models: a
# same-repo custom model collides with the preset's HF snapshot in a shared
# cache (fastembed skips the download, the load dies on the missing quantized
# file). rerank.py loads custom models from the same subdir.
RUN python -c "from fastembed.rerank.cross_encoder import TextCrossEncoder; from fastembed.common.model_description import ModelSource; TextCrossEncoder.add_custom_model(model='Xenova/ms-marco-MiniLM-L-6-v2-int8', sources=ModelSource(hf='Xenova/ms-marco-MiniLM-L-6-v2'), model_file='onnx/model_quantized.onnx', size_in_gb=0.03); TextCrossEncoder(model_name='Xenova/ms-marco-MiniLM-L-6-v2-int8', cache_dir='/app/models/custom')"
# The shared modules (az_core): one released wheel, pinned by its sha256, so
# pip refuses any other bytes. On its own line and alone: hash-checking mode
# applies to every requirement in a file, and the package declares no
# dependencies (the pins above are the ones that apply). After the model
# layers, so a version bump does not download them again.
COPY requirements-core.txt .
RUN pip install --no-cache-dir --no-deps --require-hashes -r requirements-core.txt
COPY ./app ./app
COPY ./scripts ./scripts
COPY ./eval-questions.json ./eval-questions.json
# The extractor service's socket folder (app/text_extract.py). 1777 so the
# shared volume works whichever container mounts it first; the extractor
# image makes the same folder the same way.
RUN mkdir -p /run/extractor && chmod 1777 /run/extractor
# The backend runs as a user of its own, not root (2026-11-30; trivy's
# DS-0002). APP_UID / APP_GID are build arguments because the data folder
# arrives as a bind mount of a host folder and keeps that folder's owner: the
# user here must be one that owns it. 10001 by default; a host whose folders
# belong to another account builds with that account's ids (docs/runbook.md,
# "Upgrading to a non-root backend"). The folders the app writes inside the
# image are its own: /app/data (the mount point; the volume's owner wins when
# one is mounted) and /app/logs (the log file, which went quietly missing for
# a user that could not create the folder). It reaches the extractor through
# the extractor's group, which compose adds (group_add).
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --system --gid "$APP_GID" app \
    && useradd --system --uid "$APP_UID" --gid app --home-dir /home/app \
       --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data /app/logs \
    && chown app:app /app/data /app/logs
USER app
# Build identity - passed by whatever builds this image; the shipped compose
# file forwards `${GIT_SHA:-unknown}`. Surfaced at GET /api/version. Placed
# last so changing it only rebuilds this tiny layer, not pip install / COPYs.
ARG GIT_SHA=unknown
ENV GIT_SHA=$GIT_SHA
EXPOSE 8000
# --http h11 (2026-10-01): the server bounds the request head itself. Under
# the parser uvicorn[standard] installs and prefers (httptools) this port took
# a 50 MB Authorization header whole and handed it to the app. h11 refuses a
# head still incomplete past --h11-max-incomplete-event-size; 64 KiB sits above
# the largest head the shipped nginx forwards (about 32 KiB with its defaults)
# and far below what hurts. Measured: a 60 KB head passed sent whole or in 2 KB
# pieces, 200 KB and 2 MB were refused before the app saw a byte. Both parsers
# advertise the same ASGI spec version, so streaming and the client-gone path
# are unchanged. tests/test_header_bounds.py runs these exact flags.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--http", "h11", "--h11-max-incomplete-event-size", "65536"]
