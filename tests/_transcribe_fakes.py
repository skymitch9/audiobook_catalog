"""A model without a model, for tests/test_transcribe_worker.py and the job runner beside it.

The sound IS the text: a word is a run of one constant sample value, silence is zero. The
fake library (_fake_faster_whisper) reads the words back from the samples it is given, so its
output depends on what was said and when. That is what lets a test ask whether a chunked run
gives the transcript of one pass, instead of whether the code ran.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))     # as a script; a test has it already

from worker.transcribe.engine import FasterWhisper, Pipe  # noqa: E402

RATE = 16000
WEIGHTS = "e" * 64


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


def install() -> tuple:
    """The fake library in place of faster-whisper, in this process: ``(transcribe, vad)``."""
    from tests._fake_faster_whisper import transcribe, vad
    import tests._fake_faster_whisper as package

    sys.modules.update({"faster_whisper": package, "faster_whisper.transcribe": transcribe, "faster_whisper.vad": vad,
                        "ctranslate2": SimpleNamespace(__version__="4.8.1")})
    return transcribe, vad


def library() -> tuple:
    from tests._fake_faster_whisper import transcribe, vad

    return transcribe, vad


class FakeModel(FasterWhisper):
    """The real engine on the fake library, with the chunks it was asked for on record."""

    def __init__(self, model_dir=None):
        lib, self._vad = library()
        self._pipe = Pipe(lib, None)
        self.version, self.weights, self.heard, self.batches = "fake 1", os.environ.get("FAKE_WEIGHTS", WEIGHTS), [], []

    def transcribe(self, plan, chunk, read, batch_size, carry):
        self.heard.append(chunk.index)
        self.batches.append(batch_size)
        yield from super().transcribe(plan, chunk, read, batch_size, carry)


def job_main(argv: list[str]) -> int:
    """The real command with the model, ffmpeg and ffprobe replaced. The book is raw samples.

    FAKE_HANG=<chunk>,<segments>  say so in FAKE_MARK in the middle of that chunk, and hang
    FAKE_SLOW=<seconds>           per segment
    FAKE_RAISE=<text>             the card fails
    """
    from worker.transcribe import audio, cli

    audio.probe_duration = lambda path: Path(path).stat().st_size / 2 / RATE
    audio.decode = lambda src, pcm: (shutil.copyfile(src, pcm), "fake ffmpeg: one warning\n")[1]
    hang = [int(x) for x in os.environ.get("FAKE_HANG", "-1,0").split(",")]

    class Hanging(FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            for n, seg in enumerate(super().transcribe(plan, chunk, read, batch_size, carry)):
                if os.environ.get("FAKE_RAISE"):
                    raise RuntimeError(os.environ["FAKE_RAISE"])
                if [chunk.index, n] == hang:
                    Path(os.environ["FAKE_MARK"]).write_text("here", encoding="utf-8")
                    time.sleep(60)
                time.sleep(float(os.environ.get("FAKE_SLOW", 0)))
                yield seg

    return cli.main(argv, Hanging)


def job_file(folder: Path, *, sha256: str, size: int, stem: str = "a_book", source: str = "Some Author/A Book.m4b") -> Path:
    from worker.transcribe import settings

    path = folder / "job.txt"
    path.write_text(json.dumps({
        "id": "j" + "0" * 24, "kind": "audiobook.transcribe", "args": ["--batch-size", "8"],
        "inputs": [{"name": "book.m4b", "sha256": sha256, "bytes": size, "source": {"root": "audiobooks", "path": source}}],
        "payload": {"stem": stem, "source": source, "model_sha256": WEIGHTS, **settings.MADE_WITH}}), encoding="utf-8")
    return path


if __name__ == "__main__":
    sys.exit(job_main(sys.argv[1:]))
