# The transcription worker's job command, for a Linux host with an NVIDIA card and the
# NVIDIA container runtime. The build context is THIS folder:
#
#   docker build -t audiobook-transcribe worker/transcribe
#
# No model, no book and no credential is in the image. The model folder is mounted
# read-only at /models/large-v3; at run time the container needs no network:
#
#   docker run --rm --gpus all --network none --read-only --cap-drop ALL \
#     --mount type=bind,src=<model folder>,dst=/models/large-v3,readonly \
#     --mount type=volume,dst=/work ... audiobook-transcribe --batch-size 8
#
# By digest: the same base for every build (3.12.16-slim-trixie, the index of 2026-11-24).
FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# ffmpeg and ffprobe only. --no-install-recommends keeps the display drivers out.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --only-binary :all: --require-hashes -r /tmp/requirements.txt && pip check

# The loader reads this when a process starts, so it must be set before python is.
ENV CUDA_WHEELS=/usr/local/lib/python3.12/site-packages/nvidia
ENV LD_LIBRARY_PATH=${CUDA_WHEELS}/cublas/lib:${CUDA_WHEELS}/cudnn/lib:${CUDA_WHEELS}/cuda_nvrtc/lib
# Fail the build, not the first book, if a wheel changes its layout.
RUN for d in cublas cudnn cuda_nvrtc; do test -d "${CUDA_WHEELS}/$d/lib" || exit 1; done
RUN python -c "import faster_whisper, ctranslate2, onnxruntime, av, tokenizers; assert faster_whisper.__version__ == '1.2.1'"

COPY *.py /opt/worker/transcribe/
# A .pth file and not PYTHONPATH: the ready worker passes none of its own environment to a
# job command, so nothing this image needs may depend on a variable. (The library path is
# not lost either: without it the command starts itself again with it, see libs.py.)
#
# chmod, because COPY keeps the modes of the checkout: from one made with a tight umask the
# image could not read its own files.
RUN echo /opt/worker > /usr/local/lib/python3.12/site-packages/transcription_worker.pth \
    && chmod -R a+rX /opt/worker && chmod a+r /usr/local/lib/python3.12/site-packages/transcription_worker.pth \
    && cd / && env -i PATH=/usr/local/bin:/usr/bin:/bin python -c "import transcribe.cli"

# Whoever runs the job writes into mounted folders; the ids are the ready worker's to choose.
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin worker \
    && mkdir -p /work /models && chown worker:worker /work
USER worker

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    TRANSCRIBE_MODEL_DIR=/models/large-v3 \
    TRANSCRIBE_WORK_DIR=/work
VOLUME /work

ENTRYPOINT ["python", "-m", "transcribe"]
