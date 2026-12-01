"""The model. The only module that knows faster-whisper, and it imports it late: everything
else, tests included, runs on a machine that does not have it.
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

NEEDED = ("config.json", "model.bin", "tokenizer.json", "preprocessor_config.json")


def check_model(model_dir: Path) -> None:
    missing = [n for n in NEEDED if not (model_dir / n).is_file()]
    if missing:
        # Without tokenizer.json the library would go to the network for one, and
        # without preprocessor_config.json it would use the wrong number of mel bands.
        raise JobError("model", f"the model folder lacks {', '.join(missing)}", usage=True)
    want = os.environ.get("TRANSCRIBE_MODEL_SHA256", "").strip().lower()
    if want and sha256_file(model_dir / "model.bin") != want:
        raise JobError("model", "model.bin is not the model TRANSCRIBE_MODEL_SHA256 names", usage=True)


class FasterWhisper:
    """What the job needs from a model: speech(), transcribe(), and its version."""

    def __init__(self, model_dir: Path):
        check_model(model_dir)
        os.environ["HF_HUB_OFFLINE"] = "1"
        try:
            import ctranslate2
            import faster_whisper
            from faster_whisper import BatchedInferencePipeline, WhisperModel, vad

            self.version = f"faster-whisper {faster_whisper.__version__}, ctranslate2 {ctranslate2.__version__}"
            self._vad = vad
            model = WhisperModel(str(model_dir), device=S.DEVICE, compute_type=S.COMPUTE_TYPE, local_files_only=True)
        except (RuntimeError, OSError, ImportError, ValueError) as e:
            # No card, no driver, not enough memory on it. Bounded by the job's attempts.
            raise JobError("model", f"the model could not be loaded: {type(e).__name__}: {e}", retryable=True) from e
        self._pipe = BatchedInferencePipeline(model=model)

    def speech(self, audio, pad_ms: int) -> list[dict]:
        """Where somebody speaks, by the voice detection the transcription uses, with its settings."""
        options = self._vad.VadOptions(max_speech_duration_s=30, min_silence_duration_ms=160, speech_pad_ms=pad_ms)
        return self._vad.get_speech_timestamps(audio, options)

    def transcribe(self, audio, batch_size: int):
        segments, _ = self._pipe.transcribe(audio, batch_size=batch_size, **S.OPTIONS)
        return segments


def run_chunk(engine, audio, batch_size: int, on_segment: Callable = lambda end_s: None) -> tuple[list[dict], float]:
    """One chunk's segments, in the chunk's own time, and the seconds inference took."""
    t0 = time.monotonic()
    out = []
    try:
        for s in engine.transcribe(audio, batch_size):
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
    return out, time.monotonic() - t0


def gpu_name(run=subprocess.run) -> str:
    """As today's transcripts spell it, "NVIDIA GeForce RTX 3080 (12 GB)", but asked, not assumed."""
    try:
        proc = run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                   capture_output=True, text=True, timeout=30)
        name, _, mb = proc.stdout.strip().splitlines()[0].rpartition(",")
        return f"{name.strip()} ({round(int(mb) / 1024)} GB)" if proc.returncode == 0 and name.strip() else "unknown"
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return "unknown"
