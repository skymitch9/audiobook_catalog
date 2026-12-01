"""Chunks back into the transcript that one pass would have made."""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import settings as S
from .check import BadTranscript, check, check_coverage, render_txt
from .errors import JobError
from .files import TMP, write_atomic
from .windows import Plan


def build(plan: Plan, results: list[dict], *, source: str, batch_size: int, gpu: str, container_s: float, total_samples: int) -> dict:
    """The chunks' times are the book's already; only the numbers of the segments are not."""
    segments: list[dict] = []
    for result in results:
        for seg in result["segments"]:
            segments.append({"id": len(segments) + 1, **seg})
    # Today's figure begins before the voice detection, so it has its part here too.
    wall = plan.seconds + sum(r["wall_s"] for r in results)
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
