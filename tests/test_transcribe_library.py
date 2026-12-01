"""worker/transcribe against faster-whisper ITSELF: is a chunked run what one pass gives?

Only where faster-whisper 1.2.1 is installed; skipped, by name, everywhere else (CI, the
pipeline's own environment). No model and no card: the network that writes the text is
replaced by one that makes words up from what it is shown, and it looks at all of it (the
features of every window, and which windows are in a batch together). So two runs give the
same words only if the model would have been asked the same questions. Everything else is
the library's own code, and the voice detection is its own network on the processor.

    TRANSCRIBE_TEST_PCM   raw 16 kHz mono s16 samples of a real book, at most 45 minutes of it
    TRANSCRIBE_TEST_TOKENIZER   a tokenizer.json of the model (else the model folder's)
"""

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
faster_whisper = pytest.importorskip("faster_whisper")
if faster_whisper.__version__ != "1.2.1":
    pytest.skip("these tests are about faster-whisper 1.2.1", allow_module_level=True)

from faster_whisper import transcribe as lib  # noqa: E402
from faster_whisper import vad  # noqa: E402

from worker.transcribe import audio, engine, settings, windows  # noqa: E402

RATE = 16000


def tokenizer_file() -> Path | None:
    named = os.getenv("TRANSCRIBE_TEST_TOKENIZER")
    folder = os.getenv("TRANSCRIBE_MODEL_DIR") or "/models/large-v3"
    for path in (named and Path(named), Path(folder) / "tokenizer.json"):
        if path and path.is_file():
            return path
    return None


needs_tokenizer = pytest.mark.skipif(tokenizer_file() is None, reason="no tokenizer.json on this machine")
BOOK = os.getenv("TRANSCRIBE_TEST_PCM")
needs_book = pytest.mark.skipif(not BOOK, reason="TRANSCRIBE_TEST_PCM names no book")


# ---------------------------------------------------------------------------
# Sounds
# ---------------------------------------------------------------------------


def sound(seconds: float, seed: int, extra: int = 0):
    """Bursts of noise of every length with pauses of every length, as s16 samples."""
    rng = np.random.default_rng(seed)
    total = int(seconds * RATE) // 512 * 512 + extra
    out, at = np.zeros(total, dtype=np.int16), 0
    while at < total:
        talk, rest = int(rng.gamma(1.2, 6.0) * RATE) + 800, int(rng.gamma(0.8, 0.7) * RATE)
        part = out[at:at + talk]
        part[:] = rng.integers(-6000, 6000, len(part))
        at += talk + rest
    return out


def reader(samples):
    def read(a, b):
        return samples[a:b].astype(np.float32) / 32768.0
    return read


class Loudness:
    """In place of the voice detection network: an answer from the sound, the 64 samples
    before it and the state, so a wrong block, past or state changes it."""

    def run(self, _, given):
        x, h, c = given["input"], given["h"], given["c"]
        loud, state, out = np.abs(x[:, 64:]).mean(1), float(h[0, 0, 0]), np.empty((len(x), 1), dtype="float32")
        edge = np.abs(x[:, :64]).sum(1)
        for i in range(len(x)):
            state = 0.8 * state + 0.2 * min(1.0, float(loud[i]) * 12 + float(edge[i]) / 500)
            out[i, 0] = state
        h = h.copy()
        h[0, 0, 0] = state
        return out, h, c


@pytest.fixture
def loudness(monkeypatch):
    model = vad.SileroVADModel.__new__(vad.SileroVADModel)
    model.session = Loudness()
    monkeypatch.setattr(vad, "get_vad_model", lambda: model)
    return model


OPTIONS = vad.VadOptions(max_speech_duration_s=30, min_silence_duration_ms=160)
# what is left over after the last whole step of 512: nothing, next to nothing, and padding
# around the 64 samples the library zeroes
ENDS = (0, 1, 447, 448, 449, 511)


# ---------------------------------------------------------------------------
# Finding the speech in blocks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", ENDS)
@pytest.mark.parametrize("seconds", [0.5, 30, 319.99, 320, 320.064, 700])
def test_the_real_network_answers_the_same_in_blocks_bit_for_bit(seconds, extra):
    samples = sound(seconds, 1, extra)
    floats = reader(samples)(0, len(samples))
    model = vad.get_vad_model()
    whole = model(np.pad(floats, (0, 512 - len(floats) % 512)))
    reads = []

    def read(a, b):
        reads.append(b - a)
        return reader(samples)(a, b)

    blocks = windows.speech_probs(model.session, read, len(samples))
    assert blocks.dtype == whole.dtype and blocks.shape == whole.shape and np.array_equal(blocks, whole)
    assert max(reads) <= windows.ANSWERS_PER_CALL * windows.STEP, "never more than 320 s in memory"


@pytest.mark.parametrize("extra", ENDS)
@pytest.mark.parametrize("seed", range(4))
def test_the_same_speech_is_found_as_with_the_whole_book_in_memory(loudness, seed, extra):
    samples = sound(900, seed, extra)
    want = vad.get_speech_timestamps(reader(samples)(0, len(samples)), OPTIONS)
    got = windows.find_speech(vad, OPTIONS, reader(samples), len(samples))
    assert got == [[s["start"], s["end"]] for s in want] and len(got) > 20
    assert vad.get_vad_model() is loudness, "the library is put back"


@pytest.mark.parametrize("samples", [np.zeros(0, np.int16), np.zeros(400, np.int16), np.zeros(RATE * 40, np.int16)])
def test_a_book_without_speech_has_none(loudness, samples):
    assert windows.find_speech(vad, OPTIONS, reader(samples), len(samples)) == []


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_the_windows_are_the_ones_the_library_builds(loudness, seed):
    samples = sound(900, seed)
    floats = reader(samples)(0, len(samples))
    speech = vad.get_speech_timestamps(floats, OPTIONS)
    sounds, about = vad.collect_chunks(floats, speech, max_duration=30)
    got = windows.pack(vad.collect_chunks, [[s["start"], s["end"]] for s in speech], 30)
    assert len(got) == len(sounds) > 5
    for w, want, meta in zip(got, sounds, about):
        mine = np.concatenate([floats[s["start"]:s["end"]] for s in speech[w.first:w.last]])
        assert np.array_equal(mine, want) and (w.offset, w.duration) == (meta["offset"], meta["duration"])
    assert [w.first for w in got] == [0] + [w.last for w in got[:-1]] and got[-1].last == len(speech)


@pytest.mark.parametrize("seed", range(6))
def test_packing_started_again_at_any_window_gives_the_same_windows(loudness, seed):
    """Greedy, as expected. Nothing relies on it: the packing is done once. It is why a
    chunk may be looked at by itself at all."""
    samples = sound(900, seed)
    speech = windows.find_speech(vad, OPTIONS, reader(samples), len(samples))
    whole = windows.pack(vad.collect_chunks, speech, 30)
    for n, w in enumerate(whole):
        again = windows.pack(vad.collect_chunks, speech[w.first:], 30)
        assert [(a.first + w.first, a.last + w.first, a.duration) for a in again] == [(a.first, a.last, a.duration) for a in whole[n:]]


# ---------------------------------------------------------------------------
# The whole pipeline
# ---------------------------------------------------------------------------


class MadeUp:
    """In place of the network that writes: words and times made up from all it is shown."""

    is_multilingual, device, device_index = True, "cpu", [0]

    def __init__(self):
        self.batches = []

    @staticmethod
    def rng(*what):
        return np.random.default_rng(int.from_bytes(hashlib.sha256(b"".join(what)).digest()[:8], "little"))

    def generate(self, shown, prompts, **options):
        self.batches.append(len(shown))
        together = hashlib.sha256(shown.tobytes()).digest() + repr(sorted(options.items(), key=str)).encode() + repr(prompts).encode()
        out = []
        for one in shown:
            rng = self.rng(one.tobytes(), together)
            tokens = [int(t) for t in rng.integers(300, 50000, rng.integers(1, 60))]
            out.append(SimpleNamespace(sequences_ids=[tokens], scores=[-float(rng.random())], no_speech_prob=float(rng.random())))
        return out

    def align(self, shown, sot, texts, frames, median_filter_width):
        out = []
        for one, tokens, n in zip(shown, texts, frames):
            rng = self.rng(one.tobytes(), repr((tokens, n, sot)).encode())
            # some words much too long and some pauses: what the library's "hacks" look for
            steps = np.cumsum(rng.choice([0, 1, 5, 20, 120], len(tokens) + 1, p=[.1, .4, .3, .15, .05]))
            at = np.minimum(steps, max(n // 2 - 1, 0))
            out.append(SimpleNamespace(text_token_probs=[float(x) for x in rng.random(len(tokens))],
                                       alignments=[(i, int(t)) for i, t in enumerate(at)]))
        return out


def whisper():
    import tokenizers

    w = lib.WhisperModel.__new__(lib.WhisperModel)
    w.logger, w.model = lib.get_logger(), MadeUp()
    w.hf_tokenizer = tokenizers.Tokenizer.from_file(str(tokenizer_file()))
    w.feature_extractor = lib.FeatureExtractor(feature_size=128)
    w.input_stride, w.frames_per_second, w.tokens_per_second, w.time_precision, w.max_length = 2, 100, 50, 0.02, 448
    w.encode = lambda features: features
    return w


def flat(segments):
    return [(s.start, s.end, s.text, s.avg_logprob, s.no_speech_prob, s.compression_ratio, s.seek, s.tokens,
             [(w.word, w.start, w.end, w.probability) for w in s.words]) for s in segments]


def one_pass(samples, batch=8):
    """Today: the library, given the whole book."""
    segments, _ = lib.BatchedInferencePipeline(model=whisper()).transcribe(
        reader(samples)(0, len(samples)), batch_size=batch, **settings.OPTIONS)
    return flat(segments)


def in_chunks(read, total, max_s, batch=8, *, keep_carry=True, fresh=True):
    """This worker: every chunk by a pipeline that has seen nothing of the others."""
    pipe = engine.Pipe(lib, whisper())
    plan = pipe.plan(vad, read, total, lambda n: None)
    chunks = windows.cut(plan, batch, int(max_s * RATE))
    out, carry = [], 0.0
    for chunk in chunks:
        if fresh:
            pipe = engine.Pipe(lib, whisper())
        out += flat(pipe.transcribe(plan, chunk, read, batch, carry if keep_carry else 0.0))
        carry = float(pipe.carry)
        assert set(pipe.pipe.model.model.batches[:-1]) <= {batch}
    return out, plan, chunks


@needs_tokenizer
@pytest.mark.parametrize("extra", (0, 449))
@pytest.mark.parametrize("seed", range(3))
def test_chunks_give_exactly_what_one_pass_gives(loudness, seed, extra):
    samples = sound(1200, seed, extra)
    want = one_pass(samples, 4)
    for max_s in (1, 200, 450, 10 ** 6):
        got, _, chunks = in_chunks(reader(samples), len(samples), max_s, 4)
        assert got == want and len(got) > 20
        assert (len(chunks) == 1) == (max_s == 10 ** 6) and (len(chunks) >= 5 or max_s > 1)


@needs_tokenizer
def test_one_pipeline_for_all_chunks_gives_the_same_as_a_new_one_for_each(loudness):
    samples = sound(1200, 1)
    assert in_chunks(reader(samples), len(samples), 1, 4, fresh=False)[0] == one_pass(samples, 4)


@needs_tokenizer
def test_these_tests_would_notice(loudness, monkeypatch):
    """Each thing that has to be carried over, left out once: the comparison must fail."""
    samples = sound(1200, 1)
    want = one_pass(samples, 4)
    assert in_chunks(reader(samples), len(samples), 1, 4, keep_carry=False)[0] != want, "last_speech_timestamp"
    real = windows.cut
    monkeypatch.setattr(windows, "cut", lambda plan, batch, n: real(plan, 3, n))
    assert in_chunks(reader(samples), len(samples), 1, 4)[0] != want, "windows that are not batched as in one pass"
    monkeypatch.setattr(windows, "cut", real)
    other = windows.Window
    monkeypatch.setattr(windows, "Window", lambda first, last, offset, duration: other(first, last, round(offset, 2) + 0.01, duration))
    assert in_chunks(reader(samples), len(samples), 1, 4)[0] != want, "offsets"


@needs_tokenizer
def test_the_options_the_library_uses_itself_are_the_ones_the_speech_is_found_with(loudness, monkeypatch):
    seen = []
    real = vad.get_speech_timestamps
    monkeypatch.setattr(lib, "get_speech_timestamps", lambda sound_, options: (seen.append(options), real(sound_, options))[1])
    one_pass(sound(40, 1))
    monkeypatch.setattr(vad, "get_speech_timestamps", lambda sound_, options: (seen.append(options), real(sound_, options))[1])
    engine.Pipe(lib, whisper()).plan(vad, reader(sound(40, 1)), len(sound(40, 1)), lambda n: None)
    assert len(seen) == 2 and seen[0] == seen[1]


@needs_tokenizer
def test_the_library_is_put_back_also_when_a_call_fails(loudness):
    before = (lib.get_speech_timestamps, lib.collect_chunks, vad.get_vad_model)

    def broken(a, b):
        raise OSError("disk")

    pipe = engine.Pipe(lib, whisper())
    with pytest.raises(OSError):
        pipe.plan(vad, broken, RATE * 60, lambda n: None)
    with pytest.raises(OSError):
        pipe.transcribe(windows.Plan([[0, 100]], [windows.Window(0, 1, 0.0, 0.1)], 0.0), windows.Chunk(0, 0, 1, 0, 100), broken, 8, 0.0)
    assert (lib.get_speech_timestamps, lib.collect_chunks, vad.get_vad_model) == before


# ---------------------------------------------------------------------------
# A real book
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def book():
    pcm = Path(BOOK)
    samples = np.fromfile(pcm, dtype=np.int16, count=45 * 60 * RATE)
    return samples, (lambda a, b: audio.read_samples(pcm, a, b))


@needs_book
def test_a_real_books_speech_is_found_the_same_in_blocks(book):
    samples, read = book
    model = vad.get_vad_model()
    floats = reader(samples)(0, len(samples))
    whole = model(np.pad(floats, (0, 512 - len(floats) % 512)))
    assert np.array_equal(windows.speech_probs(model.session, read, len(samples)), whole)
    want = vad.get_speech_timestamps(floats, OPTIONS)
    assert windows.find_speech(vad, OPTIONS, read, len(samples)) == [[s["start"], s["end"]] for s in want]


@needs_book
@needs_tokenizer
@pytest.mark.parametrize("max_s, least", [(1800, 1), (480, 5), (1, 8)])
def test_a_real_book_in_chunks_is_the_book_in_one_pass(book, max_s, least):
    samples, read = book
    got, plan, chunks = in_chunks(read, len(samples), max_s)
    print("\n", len(plan.speech), "stretches of speech,", len(plan.windows), "windows,", len(chunks), "chunks,", len(got), "segments,",
          sum(len(s[8]) for s in got), "words, voice detection", plan.seconds, "s for", round(len(samples) / RATE), "s")
    assert len(chunks) >= least and got == one_pass(samples)


@needs_book
def test_a_real_books_samples_are_what_the_library_would_read_from_todays_wav(book, tmp_path):
    import wave

    samples, read = book
    part = samples[:20 * 60 * RATE]
    with wave.open(str(tmp_path / "t.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(part.tobytes())
    assert np.array_equal(faster_whisper.decode_audio(str(tmp_path / "t.wav")), read(0, len(part)))
