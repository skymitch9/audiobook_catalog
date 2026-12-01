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

# A chunk is at most MAX_CHUNK_S long and is cut in a silence found in its last
# SEARCH_S seconds. No silence there: a fixed cut with OVERLAP_S on both sides of it.
MAX_CHUNK_S = 30 * 60
SEARCH_S = 5 * 60
OVERLAP_S = 5
# A cut lands on a whole hundredth of a second, the grid the model's own word times
# are on, so adding a chunk's offset never produces a third decimal.
GRID = SAMPLE_RATE // 100

# What a job says it wants to be made with. A worker that would make something else says so.
MADE_WITH = {"model": MODEL, "compute_type": COMPUTE_TYPE, "language": OPTIONS["language"], "max_chunk_s": MAX_CHUNK_S}

MIN_SPAN_RATIO = 0.95       # the truncation rule, as today
INPUT_NAME = "book.m4b"
REPORT_NAME = "worker-report.json"
STDERR_MAX = 64 * 1024
