"""Chunks back into one transcript, as if it had been made in one pass."""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import settings as S
from .audio import Chunk
from .check import BadTranscript, check, check_coverage, render_txt
from .errors import JobError
from .files import TMP, write_atomic


def _shift(seg: dict, offset: float) -> dict:
    """A copy in the book's own time."""
    return {**seg, "start": round(seg["start"] + offset, 3), "end": round(seg["end"] + offset, 3),
            "words": [{**w, "s": round(w["s"] + offset, 3), "e": round(w["e"] + offset, 3)} for w in seg["words"]]}


def _trim(seg: dict, lo: float, hi: float, shared_lo: bool, shared_hi: bool) -> dict | None:
    """What this chunk keeps of a segment; None when nothing. At an edge another chunk also
    heard, a word counts by its middle. At every other edge nobody else has the word, so a
    time past the edge is pulled back and nothing is dropped."""
    def mine(start: float, end: float) -> bool:
        middle = (start + end) / 2
        return (middle >= lo or not shared_lo) and (middle < hi or not shared_hi)

    def inside(t: float) -> float:
        t = t if shared_lo else max(t, lo)
        return t if shared_hi else min(t, hi)

    words = [{**w, "s": inside(w["s"]), "e": inside(w["e"])} for w in seg["words"] if mine(w["s"], w["e"])]
    if len(words) == len(seg["words"]):
        # All of it, or a segment that has no words to judge by.
        whole = bool(words) or mine(seg["start"], seg["end"])
        return {**seg, "words": words, "start": inside(seg["start"]), "end": inside(seg["end"])} if whole else None
    if not words:
        return None
    return {**seg, "words": words, "start": words[0]["s"], "end": words[-1]["e"], "text": "".join(w["w"] for w in words)}


def _after(seg: dict, end: float) -> dict:
    """The segment, beginning no earlier than the one before it ended: two passes over the
    same second may place it a little differently."""
    def late(t: float) -> float:
        return max(t, end)

    return {**seg, "start": late(seg["start"]), "end": late(seg["end"]),
            "words": [{**w, "s": late(w["s"]), "e": late(w["e"])} for w in seg["words"]]}


def merge(chunks: list[Chunk], results: list[dict]) -> list[dict]:
    """All segments with ids from 1, in the book's time.

    A cut inside a silence needs no choosing: each side has its own words. Beside a fixed
    cut both chunks heard the same seconds, and a word belongs to the one on whose side of
    the cut its middle is. The first and last edge of the book change nothing, as today."""
    out: list[dict] = []
    for chunk, result in zip(chunks, results, strict=True):
        offset = chunk.start / S.SAMPLE_RATE
        lo = chunk.own_from / S.SAMPLE_RATE if chunk.index else float("-inf")
        hi = chunk.own_to / S.SAMPLE_RATE if chunk.index < len(chunks) - 1 else float("inf")
        seam = out[-1]["end"] if out else float("-inf")
        for seg in result["segments"]:
            kept = _trim(_shift(seg, offset), lo, hi, chunk.start < chunk.own_from, chunk.end > chunk.own_to)
            if kept is not None:
                out.append({"id": len(out) + 1, **_after(kept, seam)})
    return out


def build(chunks: list[Chunk], results: list[dict], *, source: str, batch_size: int, gpu: str, container_s: float,
          total_samples: int) -> dict:
    segments = merge(chunks, results)
    wall = sum(r["wall_s"] for r in results)
    span = segments[-1]["end"] if segments else 0
    meta = {"source_m4b": source, "model": S.MODEL, "compute_type": S.COMPUTE_TYPE, "batch_size": batch_size,
            "device": S.DEVICE, "gpu": gpu, "vad_filter": S.OPTIONS["vad_filter"],
            "word_timestamps": S.OPTIONS["word_timestamps"], "initial_prompt": None,
            "container_duration_s": float(f"{container_s:.3f}"), "audio_duration_s": total_samples / S.SAMPLE_RATE,
            "transcribed_span_s": span, "wall_clock_s": round(wall, 1),
            "realtime_factor": round(span / wall, 1) if wall else 0, "n_segments": len(segments),
            "n_words": sum(len(s["words"]) for s in segments),
            "run_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return {"meta": meta, "segments": segments}


def write(out: Path, stem: str, doc: dict, report: dict, container_s: float) -> None:
    """Check first, write after: a bad result leaves nothing that looks like one."""
    data = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    try:
        # What is checked is what will be written, not the object it was made from.
        check(json.loads(data), container_s)
        check_coverage(report, doc["meta"])
    except BadTranscript as e:
        raise JobError("bad_result", f"the transcript was refused: {e}")
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*" + TMP):
        old.unlink(missing_ok=True)
    # Bytes, so that a Windows run cannot turn the line ends into \r\n.
    write_atomic(out / f"{stem}.txt", render_txt(doc["segments"]).encode("utf-8"))
    write_atomic(out / S.REPORT_NAME, json.dumps(report, ensure_ascii=False, indent=1).encode("utf-8"))
    write_atomic(out / f"{stem}.json", data)
