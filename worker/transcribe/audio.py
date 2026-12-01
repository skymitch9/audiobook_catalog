"""The book as sound: how long it is, its samples on disk, and where to cut it.

Decoded ONCE, whole, with today's ffmpeg arguments, to raw 16 kHz mono 16-bit samples.
A chunk is a range of samples in that file, so its place in the book is exact and needs
no seeking in the m4b, and only the chunk being worked on is in memory.
"""

from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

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


@dataclass(frozen=True)
class Chunk:
    """Audio ``start``..``end`` is transcribed; words whose middle is in ``own_from``..``own_to``
    are kept. The two differ only beside a cut that had to be made inside speech."""

    index: int
    start: int
    end: int
    own_from: int
    own_to: int

    def to_dict(self) -> dict:
        return asdict(self)


def gaps(speech: list[dict], total: int) -> list[tuple[int, int]]:
    """The stretches between the speech, the ones at both ends included."""
    out, at = [], 0
    for part in speech:
        if part["start"] > at:
            out.append((at, part["start"]))
        at = max(at, part["end"])
    if total > at:
        out.append((at, total))
    return out


def find_cut(lo: int, hi: int, load: Callable, speech: Callable) -> int | None:
    """A sample in ``lo``..``hi`` to cut at: the middle of the longest silence there.

    First with the padding the transcription itself uses, so the cut lies in a stretch
    the voice detection drops anyway; then without it; None when there is neither."""
    audio = load(lo, hi)
    for pad_ms, least_s in ((400, 0.2), (0, 0.3)):
        found = [g for g in gaps(speech(audio, pad_ms), hi - lo) if g[1] - g[0] >= least_s * S.SAMPLE_RATE]
        if found:
            a, b = max(found, key=lambda g: (g[1] - g[0], g[0]))
            return (lo + (a + b) // 2) // S.GRID * S.GRID
    return None


def plan(total: int, load: Callable, speech: Callable, max_s: float = S.MAX_CHUNK_S, search_s: float = S.SEARCH_S,
         overlap_s: float = S.OVERLAP_S) -> list[Chunk]:
    """Chunks that cover ``total`` samples from the first to the last, without a hole."""
    def grid(seconds: float) -> int:
        return int(seconds * S.SAMPLE_RATE) // S.GRID * S.GRID

    longest, search, overlap = grid(max_s), grid(search_s), grid(overlap_s)
    if not (search >= S.GRID and longest - search > 2 * overlap):
        raise JobError("plan", "the chunk length, search window and overlap do not fit together", usage=True)
    out: list[Chunk] = []
    start = own = 0
    while total - start > longest:
        limit = start + longest
        cut = find_cut(limit - search, limit, load, speech)
        if cut is not None:
            out.append(Chunk(len(out), start, cut, own, cut))
            start = own = cut
        else:
            cut = limit - overlap
            out.append(Chunk(len(out), start, limit, own, cut))
            start, own = cut - overlap, cut
    out.append(Chunk(len(out), start, total, own, total))
    return out
