"""The book as sound: how long it is, and its samples on disk.

Decoded ONCE, whole, with today's ffmpeg arguments, to raw 16 kHz mono 16-bit samples.
A stretch of the book is a range of samples in that file, so its place is exact and needs
no seeking in the m4b, and only what is being worked on is in memory.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import settings as S
from .errors import Bounded, JobError

SAMPLE_BYTES = 2


def probe_duration(path: Path) -> float:
    try:
        proc = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                               "default=nw=1:nk=1", str(path)], capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise JobError("ffprobe", f"ffprobe could not be run: {type(e).__name__}: {e}", retryable=True)
    err = proc.stderr.decode("utf-8", "replace")
    try:
        seconds = float(proc.stdout.decode("ascii", "replace").strip())
    except ValueError:
        seconds = 0.0
    if proc.returncode != 0 or not 0 < seconds < 10 ** 7:
        raise JobError("ffprobe", f"ffprobe gave no duration (rc {proc.returncode})", detail=err)
    return seconds


def decode(src: Path, pcm: Path, popen=subprocess.Popen) -> str:
    """m4b to raw samples. Returns what ffmpeg said on stderr, bounded."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-y", "-i", str(src),
           "-ac", "1", "-ar", str(S.SAMPLE_RATE), "-vn", "-c:a", "pcm_s16le", "-f", "s16le", str(pcm)]
    said = Bounded(S.STDERR_MAX)
    try:
        proc = popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as e:
        raise JobError("ffmpeg", f"ffmpeg could not be started: {e}", retryable=True)
    try:
        while block := proc.stderr.read1(65536):
            said.add(block)
        rc = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stderr.close()
    text = said.text()
    if rc != 0:
        # Killed from outside, or no room on the disk: not the book's fault.
        outside = rc < 0 or "No space left on device" in text
        raise JobError("ffmpeg", f"ffmpeg ended with rc {rc} while decoding the book", retryable=outside, detail=text)
    return text


def sample_count(pcm: Path) -> int:
    return pcm.stat().st_size // SAMPLE_BYTES


def read_samples(pcm: Path, start: int, end: int):
    """Samples ``start`` to ``end`` as float32, exactly as faster-whisper's own decode_audio
    would hand them on (s16 / 32768)."""
    import numpy as np

    with open(pcm, "rb") as fh:
        fh.seek(start * SAMPLE_BYTES)
        raw = fh.read((end - start) * SAMPLE_BYTES)
    if len(raw) != (end - start) * SAMPLE_BYTES:
        raise JobError("pcm", "the decoded audio is shorter than it was", retryable=True)
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
