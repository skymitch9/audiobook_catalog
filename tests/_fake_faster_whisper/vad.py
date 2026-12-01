from dataclasses import dataclass

import numpy as np

CALL = 10000


@dataclass
class VadOptions:
    max_speech_duration_s: float = float("inf")
    min_silence_duration_ms: int = 2000
    speech_pad_ms: int = 400


class Session:
    """Somebody speaks when a step holds a sound; a little memory, like a recurrent network."""

    def run(self, _, given):
        x, h, c = given["input"], given["h"].copy(), given["c"]
        assert x.dtype == np.float32 and x.shape[1] == 576
        out, state, keep, take = np.empty((len(x), 1), dtype="float32"), h[0, 0, 0], np.float32(0.4), np.float32(0.6)
        for i, loud in enumerate(np.abs(x).max(1) > 0):
            state = keep * state + take * np.float32(loud)
            out[i, 0] = state
        h[0, 0, 0] = state
        return out, h, c


class Model:
    def __init__(self):
        self.session = Session()

    def __call__(self, sound):
        steps = sound.reshape(-1, 512).copy()
        steps[-1, -64:] = 0
        before = np.roll(steps[:, -64:], 1, 0)
        x, h, c, out = np.concatenate([before, steps], 1), np.zeros((1, 1, 128), "float32"), np.zeros((1, 1, 128), "float32"), []
        for i in range(0, len(x), CALL):
            o, h, c = self.session.run(None, {"input": x[i:i + CALL], "h": h, "c": c})
            out.append(o)
        return np.concatenate(out, axis=0)


_MODEL = Model()


def get_vad_model():
    return _MODEL


def get_speech_timestamps(sound, options):
    total = len(sound)
    answers = get_vad_model()(np.pad(sound, (0, 512 - sound.shape[0] % 512)))
    longest = options.max_speech_duration_s * 16000 - 512 - 2 * options.speech_pad_ms * 16
    parts, start, quiet = [], None, 0
    for i, p in enumerate(answers):
        at = i * 512
        if start is None:
            if p >= 0.5:
                start, quiet = at, 0
            continue
        quiet = 0 if p >= 0.5 else quiet or at
        if at - start > longest:
            parts.append([start, at])
            start = None
        elif quiet and at - quiet >= options.min_silence_duration_ms * 16:
            parts.append([start, quiet])
            start = None
    if start is not None:
        parts.append([start, total])
    pad = options.speech_pad_ms * 16
    for n, part in enumerate(parts):
        if n == 0:
            part[0] = max(0, part[0] - pad)
        room = (parts[n + 1][0] if n + 1 < len(parts) else total + 2 * pad) - part[1]
        half = min(pad, room // 2)
        part[1] = min(total, part[1] + half)
        if n + 1 < len(parts):
            parts[n + 1][0] -= half
    return [{"start": a, "end": b} for a, b in parts]


def collect_chunks(sound, speech, max_duration=float("inf")):
    if not speech:
        return [np.array([], dtype=np.float32)], [{"offset": 0, "duration": 0, "segments": []}]
    sounds, about, now, length, before = [], [], [], 0, 0
    for s in speech:
        n = s["end"] - s["start"]
        if now and length + n > max_duration * 16000:
            sounds.append(np.concatenate(now))
            about.append({"offset": before / 16000, "duration": length / 16000, "segments": []})
            before, now, length = before + length, [], 0
        now.append(sound[s["start"]:s["end"]])
        length += n
    sounds.append(np.concatenate(now))
    about.append({"offset": before / 16000, "duration": length / 16000, "segments": []})
    return sounds, about
