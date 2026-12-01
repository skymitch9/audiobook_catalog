"""A model without a model, for tests/test_transcribe_worker.py and the job runner beside it.

The sound IS the text: a word is a run of one constant sample value, silence is zero. The
fake reads the words back from the samples it is given, so its output depends only on what
was said and when. That is what lets a test ask whether chunks, put together, give the same
transcript as one pass over the whole, instead of whether the code ran.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

RATE = 16000


def samples(words: list[tuple[int, float, float]], total_s: float):
    """``(word number 1.., start, end)`` as int16 samples."""
    import numpy as np

    out = np.zeros(int(round(total_s * RATE)), dtype=np.int16)
    for value, start, end in words:
        out[int(round(start * RATE)):int(round(end * RATE))] = value
    return out


def talk(total_s: float, *, word_s: float = 0.2, gap_s: float = 0.05, sentence: int = 5, pause_s: float = 1.2):
    """Words without end: ``sentence`` of them, a pause, and again. ``pause_s`` below half a
    second is talk with no silence to cut in."""
    words, at, n = [], 0.1, 1
    while at + word_s <= total_s - 0.1:
        words.append((n, round(at, 2), round(at + word_s, 2)))
        at = round(at + word_s + (pause_s if n % sentence == 0 else gap_s), 2)
        n += 1
    return words


def runs(audio) -> list[tuple[int, int, int]]:
    """``(value, start, end)`` of every run of one value that is not silence."""
    import numpy as np

    ints = np.rint(np.asarray(audio) * 32768).astype(int)
    if not len(ints):
        return []
    edges = np.flatnonzero(np.diff(ints)) + 1
    starts, ends = np.concatenate(([0], edges)), np.concatenate((edges, [len(ints)]))
    return [(int(ints[a]), int(a), int(b)) for a, b in zip(starts, ends) if ints[a] != 0]


class FakeModel:
    """Like worker.transcribe.engine.FasterWhisper, with the calls it was given on record."""

    version = "fake 1"

    def __init__(self, model_dir=None):
        self.heard: list[int] = []
        self.batches: list[int] = []

    def speech(self, audio, pad_ms: int) -> list[dict]:
        out: list[dict] = []
        for _, a, b in runs(audio):
            if out and a - out[-1]["end"] < 0.16 * RATE:
                out[-1]["end"] = b
            else:
                out.append({"start": a, "end": b})
        pad = pad_ms * RATE // 1000
        padded = [{"start": max(0, p["start"] - pad), "end": min(len(audio), p["end"] + pad)} for p in out]
        for left, right in zip(padded, padded[1:]):
            if left["end"] > right["start"]:
                left["end"] = right["start"] = (left["end"] + right["start"]) // 2
        return padded

    def transcribe(self, audio, batch_size: int):
        self.heard.append(len(audio))
        self.batches.append(batch_size)
        groups: list[list] = []
        for run in runs(audio):
            if groups and run[1] - groups[-1][-1][2] < 0.5 * RATE and len(groups[-1]) < 40:
                groups[-1].append(run)
            else:
                groups.append([run])
        for number, group in enumerate(groups, 1):
            words = [SimpleNamespace(word=f" w{v}", start=round(a / RATE, 2), end=round(b / RATE, 2), probability=0.5 + v % 7 / 100)
                     for v, a, b in group]
            yield SimpleNamespace(id=number, start=words[0].start, end=words[-1].end, text="".join(w.word for w in words),
                                  words=words, avg_logprob=-0.1 - len(group) / 1000, no_speech_prob=0.01,
                                  compression_ratio=1.0 + len(group) / 100)


def job_main(argv: list[str]) -> int:
    """The real command with the model, ffmpeg and ffprobe replaced. The book is raw samples.

    FAKE_HANG=<chunk>,<segments>  say so in FAKE_MARK in the middle of that chunk, and hang
    FAKE_SLOW=<seconds>           per segment
    FAKE_RAISE=<text>             the card fails
    """
    from worker.transcribe import audio, cli, settings

    audio.probe_duration = lambda path: Path(path).stat().st_size / 2 / RATE
    audio.decode = lambda src, pcm: (shutil.copyfile(src, pcm), "fake ffmpeg: one warning\n")[1]
    for name in ("MAX_CHUNK_S", "SEARCH_S", "OVERLAP_S"):
        setattr(settings, name, float(os.environ[f"FAKE_{name}"]))
    hang = [int(x) for x in os.environ.get("FAKE_HANG", "-1,0").split(",")]

    class Hanging(FakeModel):
        def transcribe(self, audio_, batch_size):
            mine = len(self.heard)
            for n, seg in enumerate(super().transcribe(audio_, batch_size)):
                if os.environ.get("FAKE_RAISE"):
                    raise RuntimeError(os.environ["FAKE_RAISE"])
                if [mine, n] == hang:
                    Path(os.environ["FAKE_MARK"]).write_text("here", encoding="utf-8")
                    time.sleep(60)
                time.sleep(float(os.environ.get("FAKE_SLOW", 0)))
                yield seg

    from dataclasses import replace
    real = cli.make_job
    cli.make_job = lambda argv_: replace(real(argv_), max_chunk_s=settings.MAX_CHUNK_S, search_s=settings.SEARCH_S,
                                         overlap_s=settings.OVERLAP_S)
    return cli.main(argv, Hanging)


def job_file(folder: Path, *, sha256: str, size: int, stem: str = "a_book", source: str = "Some Author/A Book.m4b") -> Path:
    from worker.transcribe import settings

    path = folder / "job.txt"
    path.write_text(json.dumps({
        "id": "j" + "0" * 24, "kind": "audiobook.transcribe", "args": ["--batch-size", "8"],
        "inputs": [{"name": "book.m4b", "sha256": sha256, "bytes": size, "source": {"root": "audiobooks", "path": source}}],
        "payload": {"stem": stem, "source": source, **settings.MADE_WITH}}), encoding="utf-8")
    return path


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(job_main(sys.argv[1:]))
