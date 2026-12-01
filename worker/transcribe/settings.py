"""What a transcript is made with. These are today's settings; changing one changes what
every later transcript is, so they are constants and not options."""

from __future__ import annotations

MODEL = "large-v3"
COMPUTE_TYPE = "float16"
DEVICE = "cuda"
SAMPLE_RATE = 16000
# Exactly what scripts/transcribe_audiobook.py passes; everything else is the library's
# default (tests/test_transcribe_worker.py compares the two).
OPTIONS = {"language": "en", "word_timestamps": True, "vad_filter": True}

DEFAULT_BATCH = 8           # for a 12 GB card; 16 is expected not to fit
MAX_BATCH = 64

# A chunk is whole batches of windows, as many as fit into this much of the book. It decides
# what a kill costs and how much is in memory, and nothing about the transcript.
MAX_CHUNK_S = 30 * 60

# What a job says it wants to be made with. A worker that would make something else says so.
MADE_WITH = {"model": MODEL, "compute_type": COMPUTE_TYPE, "language": OPTIONS["language"]}

MIN_SPAN_RATIO = 0.95       # the truncation rule, as today
INPUT_NAME = "book.m4b"
REPORT_NAME = "worker-report.json"
STDERR_MAX = 64 * 1024
