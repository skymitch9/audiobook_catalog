# The audiobook pipeline as ONE container (Linux). Not the old Dockerfile.sync,
# which is stale: it bakes the repository in, runs as root and uploads at start.
#
# The repository is MOUNTED, not copied: the pipeline commits and pushes site/
# itself, so the checkout has to outlive the image. No credential is ever copied
# in. Build context is the repository root (see compose.homelab.yml); only
# requirements.txt is taken from it.
FROM node:22-trixie-slim AS node

FROM python:3.12-slim-trixie

# git + ssh: the pipeline publishes by pushing. ffmpeg: decrypt and remux.
# node + npm: STEPS 5.7, 5.75 and 5.8 upload through wrangler, which needs
# Node 22.12 or newer; Debian 13 ships 20, so Node comes from its own image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ca-certificates ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

# audible-cli is pinned: it is the version whose stored sign-ins and activation
# key the machine's profiles were made with. Do not upgrade it in the same step
# as a move.
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt "audible-cli==0.3.3" boto3

# The OCR lane's engine (app/core/book_ocr.py), owner "install ocr" 2026-12-17.
# requirements.txt leaves it commented on purpose (CI never runs OCR), so the
# image that DOES run the nightly ingest installs it here. Its opencv wheel
# needs libGL + glib at import time, which the slim base does not carry.
# OCR stays opt-in per book (`ingest_books --requeue-ocr`); installing the
# engine arms nothing by itself.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0t64 \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "rapidocr-onnxruntime==1.4.4"

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# npx --yes would otherwise fetch wrangler on the first upload.
ARG WRANGLER_VERSION
RUN test -n "$WRANGLER_VERSION" && npm install -g "wrangler@${WRANGLER_VERSION}" && npm cache clean --force

# A plain user. The named volumes take their owner from these folders the first
# time they are created, so the ids must match PIPELINE_UID/PIPELINE_GID.
ARG PIPELINE_UID=1000
ARG PIPELINE_GID=1000
RUN groupadd --gid "${PIPELINE_GID}" pipeline \
    && useradd --uid "${PIPELINE_UID}" --gid "${PIPELINE_GID}" --create-home --shell /usr/sbin/nologin pipeline \
    && mkdir -p /repo/output_files /repo/runtime /state /library /credentials \
    && chown -R pipeline:pipeline /repo /state /library /credentials
USER pipeline

ENV HOME=/home/pipeline \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /repo
# The checkout is owned by whoever cloned it on the host.
ENV GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0=safe.directory \
    GIT_CONFIG_VALUE_0=/repo

CMD ["python", "-m", "app.tools.homelab_scheduler"]
