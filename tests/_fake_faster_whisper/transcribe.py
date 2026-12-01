from types import SimpleNamespace

import numpy as np

from .vad import VadOptions, collect_chunks, get_speech_timestamps

LOADS = []


class WhisperModel:
    def __init__(self, *args, **kwargs):
        LOADS.append((args, kwargs))


def runs(sound):
    """``(value, start, end)`` of every run of one value that is not silence."""
    ints = np.rint(np.asarray(sound, dtype=np.float64) * 32768).astype(int)
    if not len(ints):
        return []
    edges = np.flatnonzero(np.diff(ints)) + 1
    starts, ends = np.concatenate(([0], edges)), np.concatenate((edges, [len(ints)]))
    return [(int(ints[a]), int(a), int(b)) for a, b in zip(starts, ends) if ints[a] != 0]


class BatchedInferencePipeline:
    def __init__(self, model):
        self.last_speech_timestamp = 0.0

    def forward(self, sounds, about):
        out, together = [], sum(len(s) for s in sounds) % 997
        for sound, meta in zip(sounds, about):
            at = int(meta["offset"] * 100) / 100
            words = []
            for value, a, b in runs(sound):
                word = SimpleNamespace(word=f" w{value}", start=round(at + a / 16000, 2), end=round(at + b / 16000, 2),
                                       probability=0.5 + value % 7 / 100)
                if not words:
                    word.probability += min(word.start - self.last_speech_timestamp, 3) / 100
                words.append(word)
            if words:
                self.last_speech_timestamp = words[-1].end
            out.append(SimpleNamespace(start=at, end=at + meta["duration"], text="".join(w.word for w in words), words=words,
                                       avg_logprob=-0.1 - together / 10000, no_speech_prob=0.01, compression_ratio=1.0 + len(words) / 100))
        return out

    def transcribe(self, audio, language=None, batch_size=8, word_timestamps=False, vad_filter=True):
        if not isinstance(audio, np.ndarray):
            audio = np.fromfile(audio, dtype=np.int16).astype(np.float32) / 32768.0
        length = audio.shape[0] / 16000
        assert (language, word_timestamps, vad_filter) == ("en", True, True)
        speech = get_speech_timestamps(audio, VadOptions(max_speech_duration_s=30, min_silence_duration_ms=160))
        sounds, about = collect_chunks(audio, speech, max_duration=30)
        spoken = sum(s["end"] - s["start"] for s in speech) / 16000
        assert length >= spoken
        sounds = sounds if spoken else []
        return restore(self._generate(sounds, about, batch_size), speech), SimpleNamespace(duration=length)

    def _generate(self, sounds, about, batch_size):
        n = 0
        for i in range(0, len(sounds), batch_size):
            for s in self.forward(sounds[i:i + batch_size], about[i:i + batch_size]):
                n += 1
                s.id = n
                yield s
        self.last_speech_timestamp = 0.0


def restore(segments, speech):
    """Times in speech back to times in the book: a word by the stretch its middle is in."""
    ends, quiet, gone, before = [], [], 0, 0
    for s in speech:
        gone += s["start"] - before
        before = s["end"]
        ends.append(s["end"] - gone)
        quiet.append(gone / 16000)

    def shift(middle):
        return quiet[min(int(np.searchsorted(ends, int(middle * 16000), side="right")), len(ends) - 1)]

    for seg in segments:
        for w in seg.words:
            by = shift((w.start + w.end) / 2)
            w.start, w.end = round(w.start + by, 2), round(w.end + by, 2)
        if seg.words:
            seg.start, seg.end = seg.words[0].start, seg.words[-1].end
        else:
            seg.start, seg.end = round(seg.start + shift(seg.start), 2), round(seg.end + shift(seg.end), 2)
        yield seg
