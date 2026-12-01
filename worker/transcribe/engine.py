"""The model. The only module that knows faster-whisper, and it imports it late: everything
else, tests included, runs on a machine that does not have it.

⚠️ It reaches into the library: it replaces two of its functions during a call and hands one
of its variables from chunk to chunk. That is tied to ONE version, and another is refused.
tests/test_transcribe_library.py compares it with the library itself.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Callable

from . import settings as S
from .errors import JobError
from .files import sha256_file
from .windows import Chunk, Plan, find_speech, pack, replaced

NEEDED = ("config.json", "model.bin", "tokenizer.json", "preprocessor_config.json")
LIBRARY = "1.2.1"


def check_model(model_dir: Path) -> str:
    """The SHA-256 of the weights. What is wrong with the folder is this machine's fault and not
    the book's, so it is "try again": a job must not be used up by a disk that is not mounted."""
    missing = [n for n in NEEDED if not (model_dir / n).is_file()]
    if missing:
        # Without tokenizer.json the library would go to the network for one, and
        # without preprocessor_config.json it would use the wrong number of mel bands.
        raise JobError("model", f"the model folder lacks {', '.join(missing)}", retryable=True)
    want = os.environ.get("TRANSCRIBE_MODEL_SHA256", "").strip().lower()
    got = sha256_file(model_dir / "model.bin")
    if want and got != want:
        raise JobError("model", f"model.bin is {got}, not the model TRANSCRIBE_MODEL_SHA256 names", retryable=True)
    return got


class Pipe:
    """The library's batched pipeline, for one chunk of a planned book at a time."""

    def __init__(self, library, whisper):
        self.lib = library          # the module faster_whisper.transcribe
        self.carry = 0.0            # last_speech_timestamp after the chunk that was read last
        self.pipe = library.BatchedInferencePipeline(model=whisper)
        forward = self.pipe.forward

        def remembering(*args, **kwargs):
            out = forward(*args, **kwargs)
            # The library sets it back to 0 when a transcription ends, so it is read here.
            self.carry = self.pipe.last_speech_timestamp
            return out

        self.pipe.forward = remembering

    def plan(self, vad, read: Callable, total: int, tell: Callable) -> Plan:
        """What ``transcribe(whole book, vad_filter=True)`` would make windows of. The options
        are the ones it passes itself: it is called, and stopped before it does anything."""
        t0 = time.monotonic()
        asked: list = []

        def note_options(sound, options):
            asked.append(options)
            return []

        def note_length(sound, speech, max_duration):
            asked.append(max_duration)
            return [], []

        import numpy as np

        with replaced(self.lib, get_speech_timestamps=note_options, collect_chunks=note_length):
            self.pipe.transcribe(np.zeros(1, dtype="float32"), batch_size=1, **S.OPTIONS)
        options, max_duration = asked
        speech = find_speech(vad, options, read, total, tell)
        windows = pack(self.lib.collect_chunks, speech, max_duration) if speech else []
        return Plan(speech, windows, round(time.monotonic() - t0, 3))

    def transcribe(self, plan: Plan, chunk: Chunk, read: Callable, batch_size: int, carry: float):
        """The segments of one chunk, in the book's time, as one pass would have given them.

        The library is given the whole book's speech list (to turn its times back into the
        book's) and the chunk's windows with the offsets they have in the whole book: the
        offsets are cut to hundredths of a second inside, so a chunk that counted from its
        own beginning would round differently."""
        import numpy as np

        mine = plan.windows[chunk.first:chunk.last]
        sounds = [np.concatenate([np.array([], dtype=np.float32), *(read(a, b) for a, b in plan.speech[w.first:w.last])]) for w in mine]
        about = [{"offset": w.offset, "duration": w.duration, "segments": []} for w in mine]
        with replaced(self.lib, get_speech_timestamps=lambda sound, options: [{"start": a, "end": b} for a, b in plan.speech],
                      collect_chunks=lambda sound, speech, max_duration: (sounds, about)):
            # Silence as long as the book, in no memory: only its length is looked at.
            book = np.broadcast_to(np.float32(0), (plan.speech[-1][1],))
            segments, _ = self.pipe.transcribe(book, batch_size=batch_size, **S.OPTIONS)
        # Set after the call and before the first segment is asked for: nothing has run yet.
        self.pipe.last_speech_timestamp = self.carry = carry
        return segments


class FasterWhisper:
    """What the job needs from a model."""

    def __init__(self, model_dir: Path):
        self.weights = check_model(model_dir)
        os.environ["HF_HUB_OFFLINE"] = "1"
        try:
            import ctranslate2
            import faster_whisper
            from faster_whisper import transcribe, vad

            if faster_whisper.__version__ != LIBRARY:
                raise JobError("model", f"faster-whisper is {faster_whisper.__version__}, and this was written for {LIBRARY}", retryable=True)
            self.version = f"faster-whisper {faster_whisper.__version__}, ctranslate2 {ctranslate2.__version__}"
            self._vad = vad
            whisper = transcribe.WhisperModel(str(model_dir), device=S.DEVICE, compute_type=S.COMPUTE_TYPE, local_files_only=True)
            self._pipe = Pipe(transcribe, whisper)
        except (RuntimeError, OSError, ImportError, ValueError) as e:
            # No card, no driver, not enough memory on it. Bounded by the job's attempts.
            raise JobError("model", f"the model could not be loaded: {type(e).__name__}: {e}", retryable=True) from e

    def plan(self, read: Callable, total: int, tell: Callable = lambda samples: None) -> Plan:
        return self._pipe.plan(self._vad, read, total, tell)

    def transcribe(self, plan: Plan, chunk: Chunk, read: Callable, batch_size: int, carry: float):
        return self._pipe.transcribe(plan, chunk, read, batch_size, carry)

    @property
    def carry(self) -> float:
        return float(self._pipe.carry)


def run_chunk(engine, plan: Plan, chunk: Chunk, read: Callable, batch_size: int, carry: float,
              on_segment: Callable = lambda end_s: None) -> tuple[list[dict], float, float]:
    """A chunk's segments in the book's time, what the next chunk needs to know, and the
    seconds inference took."""
    t0 = time.monotonic()
    out = []
    try:
        for s in engine.transcribe(plan, chunk, read, batch_size, carry):
            words = [{"w": w.word, "s": round(w.start, 3), "e": round(w.end, 3), "p": round(w.probability, 3)}
                     for w in (s.words or [])]
            out.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text, "words": words,
                        "avg_logprob": round(s.avg_logprob, 4), "no_speech_prob": round(s.no_speech_prob, 4),
                        "compression_ratio": round(s.compression_ratio, 3)})
            on_segment(s.end)
    except RuntimeError as e:
        # ctranslate2 reports every card trouble, out of memory too, as a RuntimeError.
        hint = f"; batch {batch_size} may be too large for this card" if "out of memory" in str(e).lower() else ""
        raise JobError("inference", f"inference failed: {e}{hint}", retryable=True) from e
    return out, float(engine.carry), time.monotonic() - t0


def gpu_name(run=subprocess.run) -> str:
    """As today's transcripts spell it, "NVIDIA GeForce RTX 3080 (12 GB)", but asked, not assumed."""
    try:
        proc = run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                   capture_output=True, text=True, timeout=30)
        name, _, mb = proc.stdout.strip().splitlines()[0].rpartition(",")
        return f"{name.strip()} ({round(int(mb) / 1024)} GB)" if proc.returncode == 0 and name.strip() else "unknown"
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return "unknown"
