"""Is this a transcript? ONE rule, asked twice: by the worker before it says the job is
done, and by the pipeline before it believes that. Standard library only.

The limits come from the 1,159 transcripts that state their length, read 2026-12-01: words
per hour of audio 1,768 to 13,661 (median 9,225), span 99.5% to 100.01% of the container.
They are set well outside that, because a wrong refusal costs a book and a person's time.
"""

from __future__ import annotations

import math
import re
from typing import Iterable

from . import settings as S

META_KEYS = ("source_m4b", "model", "compute_type", "batch_size", "device", "gpu", "vad_filter", "word_timestamps",
             "initial_prompt", "container_duration_s", "audio_duration_s", "transcribed_span_s", "wall_clock_s",
             "realtime_factor", "n_segments", "n_words", "run_utc")
SEGMENT_KEYS = ("id", "start", "end", "text", "words", "avg_logprob", "no_speech_prob", "compression_ratio")
MIN_WORDS_PER_HOUR, MAX_WORDS_PER_HOUR = 500, 20000
# Inside a segment the words rise, without exception in all 1,160 transcripts.
TIME_SLACK_S = 0.1
# Between segments they do not have to: a window's last word may be given an end, and the
# next window's first word a start, that overlap. In 255 of 1,160 they do, by at most 0.83 s;
# six even start before the segment before them starts, so that is not asked.
SEGMENT_SLACK_S = 1.0


class BadTranscript(ValueError):
    """Not a transcript that may be used. The text says why."""


def render_txt(segments: Iterable[dict]) -> str:
    """The ``.txt`` beside the json. A copy of app/core/ingest_transcripts.render_txt, which
    this folder may not import; a test holds the two together. Must not be tidied."""
    out = []
    for s in segments:
        start = s["start"]
        out.append("[%02d:%02d:%06.3f] %s\n" % (
            start // 3600, start % 3600 // 60, start % 60, s["text"].strip()))
    return "".join(out)


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _need(ok: bool, why: str) -> None:
    if not ok:
        raise BadTranscript(why)


def is_relative_source(source) -> bool:
    """A place in the library, never a place on a machine."""
    return (isinstance(source, str) and bool(source) and not source.startswith("/") and "\\" not in source
            and not re.match(r"[A-Za-z]:", source) and ".." not in source.split("/"))


def _check_meta(meta) -> None:
    _need(isinstance(meta, dict) and tuple(meta) == META_KEYS, "meta does not have today's fields in today's order")
    made = {"model": S.MODEL, "compute_type": S.COMPUTE_TYPE, "device": S.DEVICE, "vad_filter": S.OPTIONS["vad_filter"],
            "word_timestamps": S.OPTIONS["word_timestamps"], "initial_prompt": None}
    for key, want in made.items():
        _need(meta[key] == want, f"meta.{key} is {meta[key]!r}, not {want!r}")
    _need(is_relative_source(meta["source_m4b"]), "meta.source_m4b is not a library-relative path")
    _need(isinstance(meta["batch_size"], int) and 1 <= meta["batch_size"] <= S.MAX_BATCH, "meta.batch_size is not a batch size")
    _need(isinstance(meta["gpu"], str) and bool(meta["gpu"]), "meta.gpu is empty")
    for key in ("container_duration_s", "audio_duration_s", "transcribed_span_s", "wall_clock_s", "realtime_factor"):
        _need(_number(meta[key]) and meta[key] >= 0, f"meta.{key} is not a number")
    _need(meta["container_duration_s"] > 0, "meta.container_duration_s is zero")
    _need(isinstance(meta["run_utc"], str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", meta["run_utc"]) is not None,
          "meta.run_utc is not a time")


def _check_words(seg: dict, number: int) -> None:
    _need(isinstance(seg["words"], list), f"segment {number} has no word list")
    last = -math.inf
    for w in seg["words"]:
        _need(isinstance(w, dict) and set(w) == {"w", "s", "e", "p"} and isinstance(w["w"], str)
              and all(_number(w[k]) for k in "sep"), f"segment {number} has a malformed word")
        _need(w["s"] >= last - TIME_SLACK_S and w["e"] >= w["s"] - TIME_SLACK_S, f"the word times of segment {number} do not rise")
        last = w["s"]


def _check_segments(segments) -> int:
    _need(isinstance(segments, list) and bool(segments), "there are no segments")
    words, end = 0, 0.0
    for number, seg in enumerate(segments, 1):
        _need(isinstance(seg, dict) and tuple(seg) == SEGMENT_KEYS, f"segment {number} does not have today's fields")
        _need(seg["id"] == number, f"segment {number} carries the id {seg['id']!r}")
        _need(isinstance(seg["text"], str) and all(_number(seg[k]) for k in SEGMENT_KEYS[1:3] + SEGMENT_KEYS[5:]),
              f"segment {number} is malformed")
        _need(seg["start"] >= end - SEGMENT_SLACK_S and seg["end"] >= seg["start"], f"the times do not rise at segment {number}")
        _check_words(seg, number)
        words, end = words + len(seg["words"]), seg["end"]
    return words


def check(doc, container_s: float | None = None) -> None:
    """Raises BadTranscript. ``container_s`` is the caller's own measurement of the book."""
    _need(isinstance(doc, dict) and tuple(doc) == ("meta", "segments"), "this is not {meta, segments}")
    meta, segments = doc["meta"], doc["segments"]
    _check_meta(meta)
    words = _check_segments(segments)
    length, span = meta["container_duration_s"], meta["transcribed_span_s"]
    if container_s is not None:
        _need(abs(length - container_s) <= max(1.0, container_s * 0.001),
              f"meta says the book is {length:.0f} s long, it is {container_s:.0f} s")
    _need(meta["n_segments"] == len(segments) and meta["n_words"] == words, "meta counts other segments or words than there are")
    _need(abs(span - segments[-1]["end"]) < 0.001, "meta.transcribed_span_s is not the end of the last segment")
    _need(span >= S.MIN_SPAN_RATIO * length, f"truncated: {span:.0f} s of {length:.0f} s")
    _need(span <= length * 1.02 + 10, f"the transcript is longer than the book: {span:.0f} s of {length:.0f} s")
    rate = words / (length / 3600)
    _need(MIN_WORDS_PER_HOUR <= rate <= MAX_WORDS_PER_HOUR, f"{words} words in {length:.0f} s is not plausible ({rate:.0f} per hour)")


def check_coverage(report, meta: dict) -> None:
    """Were all windows transcribed, from the first to the last? A missing hour in the
    middle leaves the span and the rising times intact."""
    chunks = report.get("chunks") if isinstance(report, dict) else None
    _need(isinstance(chunks, list) and bool(chunks), "the worker report lists no chunks")
    at = 0
    for c in chunks:
        _need(isinstance(c, dict) and all(isinstance(c.get(k), int) for k in ("first", "last", "segments")),
              "the worker report has a malformed chunk")
        _need(c["first"] == at and c["last"] > at, f"the chunks leave a hole or overlap at window {at}")
        at = c["last"]
    _need(at == report.get("windows"), "the chunks do not end where the book's windows end")
    _need(sum(c["segments"] for c in chunks) == meta["n_segments"], "the chunks hold other segments than the transcript")
    total = report.get("total_samples")
    _need(_number(total) and abs(total / S.SAMPLE_RATE - meta["audio_duration_s"]) < 0.01, "the report is of other audio")
