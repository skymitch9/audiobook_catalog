"""The windows of one pass over the whole book, found once, and chunks that are runs of them.

The library transcribes a book as a list of windows: it finds where somebody speaks, packs
those stretches into windows of at most 30 s, and gives the windows to the model a batch at
a time. A window is ~30 s of SPEECH, so where the first one starts decides where every later
one does. Cutting the sound and finding the speech again in each piece moves all of them:
measured 2026-12-01, 1.8% of the words of a book changed after one cut.

So nothing is found twice and nothing is packed twice. The library's own functions run once
over the whole book and the result is kept; a chunk is a run of the resulting windows. And
of whole BATCHES of them: what the model computes for a window may depend, in its last bits,
on which windows it was computed together with.

Nothing here is a copy of the library's rules. Both of its functions are run as they are,
on stand-ins that let them work on a book of any length in little memory:

* the voice detection network is given the same blocks of samples, with the same state
  carried from block to block, that it would be given with the whole book in memory;
* the code that turns its answers into stretches of speech asks its input only for a length;
* the code that packs windows joins pieces of sound without looking at them, so it is given
  numbers instead: what it joins says which stretches are in which window.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Callable

# The voice detection network's, see faster_whisper/vad.py: samples per answer, samples of
# the past before them, and answers per call. The last one is part of "the same blocks".
STEP, PAST, ANSWERS_PER_CALL = 512, 64, 10000


@dataclass(frozen=True)
class Window:
    """Stretches ``first`` up to (not including) ``last`` of the speech list. ``offset`` and
    ``duration`` are the library's own numbers, in seconds of speech."""

    first: int
    last: int
    offset: float
    duration: float


@dataclass(frozen=True)
class Chunk:
    """Windows ``first`` up to (not including) ``last``. ``start`` and ``end`` are where its
    speech begins and ends in the book, in samples: for people and for progress."""

    index: int
    first: int
    last: int
    start: int
    end: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Plan:
    """One pass over the book: its speech, and how the library packs it."""

    speech: list[list[int]]
    windows: list[Window]
    seconds: float              # what finding it took, part of the transcription's time

    def to_dict(self) -> dict:
        return {"speech": self.speech, "windows": [list(asdict(w).values()) for w in self.windows], "seconds": self.seconds}

    @classmethod
    def from_dict(cls, d: dict) -> "Plan":
        return cls(d["speech"], [Window(*w) for w in d["windows"]], d["seconds"])


# ---------------------------------------------------------------------------
# Finding the speech
# ---------------------------------------------------------------------------


def speech_probs(session, read: Callable, total: int, tell: Callable = lambda samples: None):
    """The voice detection network's answers for the whole book.

    ``read(a, b)`` gives samples as float32. What the library does with all of it in memory:
    pad with zeros to the NEXT multiple of 512 (a whole step when it already is one), put
    the last 64 samples of each step in front of the next one, zeros in front of the first,
    and zero the last 64 samples of the last step. That last one is how the library gets its
    zeros for the first step; when the padding is shorter than 64 it costs real samples, and
    the answer for the last step depends on it, so it is done here too."""
    import numpy as np

    steps = total // STEP + 1
    h, c = (np.zeros((1, 1, 128), dtype="float32") for _ in range(2))
    past, out = np.zeros(PAST, dtype="float32"), []
    for first in range(0, steps, ANSWERS_PER_CALL):
        n = min(ANSWERS_PER_CALL, steps - first)
        sound = read(first * STEP, min((first + n) * STEP, total))
        block = np.zeros(n * STEP, dtype="float32")
        block[:len(sound)] = sound
        if first + n == steps:
            block[-PAST:] = 0
        block = block.reshape(n, STEP)
        before = np.concatenate([past[None, :], block[:-1, -PAST:]])
        past = block[-1, -PAST:].copy()
        answers, h, c = session.run(None, {"input": np.concatenate([before, block], 1), "h": h, "c": c})
        out.append(answers)
        tell(min((first + n) * STEP, total))
    return np.concatenate(out, axis=0)


class Length:
    """Stands in for the samples of a whole book where only their number is asked for. numpy
    functions called on it (the padding) give it back: the network that would look at the
    result has already answered."""

    def __init__(self, n: int):
        self.shape, self.ndim = (n,), 1

    def __len__(self) -> int:
        return self.shape[0]

    def __array_function__(self, func, types, args, kwargs):
        return self


@contextmanager
def replaced(module, **new):
    """The library's functions, for the time of one call into it."""
    old = {name: getattr(module, name) for name in new}
    try:
        for name, value in new.items():
            setattr(module, name, value)
        yield
    finally:
        for name, value in old.items():
            setattr(module, name, value)


def find_speech(vad, options, read: Callable, total: int, tell: Callable = lambda samples: None) -> list[list[int]]:
    """``vad.get_speech_timestamps(whole book, options)`` without the whole book in memory."""
    probs = speech_probs(vad.get_vad_model().session, read, total, tell)
    with replaced(vad, get_vad_model=lambda: lambda sound: probs):
        return [[int(s["start"]), int(s["end"])] for s in vad.get_speech_timestamps(Length(total), options)]


# ---------------------------------------------------------------------------
# Windows and chunks
# ---------------------------------------------------------------------------


class _Numbered:
    """A sound whose every stretch is one number: which stretch of the speech list it is."""

    def __init__(self, speech: list[list[int]]):
        self.number = {tuple(s): n for n, s in enumerate(speech)}

    def __getitem__(self, part: slice):
        import numpy as np

        return np.array([self.number[(part.start, part.stop)]], dtype=np.int64)


def pack(collect: Callable, speech: list[list[int]], max_duration: float) -> list[Window]:
    """The windows ``collect(whole book, speech, max_duration=...)`` builds."""
    sounds, about = collect(_Numbered(speech), [{"start": a, "end": b} for a, b in speech], max_duration=max_duration)
    out, at = [], 0
    for numbers, meta in zip(sounds, about, strict=True):
        members = [int(n) for n in numbers]
        if members != list(range(at, at + len(members))):
            raise ValueError("the library packs windows in a way this code does not know")
        out.append(Window(at, at + len(members), float(meta["offset"]), float(meta["duration"])))
        at += len(members)
    if at != len(speech):
        raise ValueError("the library packs windows in a way this code does not know")
    return out


def cut(plan: Plan, batch_size: int, max_samples: int) -> list[Chunk]:
    """Whole batches of windows, as many as fit; a batch that is longer is a chunk by itself."""
    def span(first: int, last: int) -> tuple[int, int]:
        inside = plan.speech[plan.windows[first].first:plan.windows[last - 1].last]
        return (inside[0][0], inside[-1][1]) if inside else (0, 0)

    out: list[Chunk] = []
    first, n = 0, len(plan.windows)
    while first < n:
        last = min(first + batch_size, n)
        while last < n:
            more = min(last + batch_size, n)
            start, end = span(first, more)
            if end - start > max_samples:
                break
            last = more
        out.append(Chunk(len(out), first, last, *span(first, last)))
        first = last
    return out
