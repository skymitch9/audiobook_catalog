"""The transcription job command, worker/transcribe. No GPU, no model, no network.

Most of it runs on a fake model that reads words out of the samples (see
_transcribe_fakes), so "the chunks together give what one pass gives" is a comparison
of two transcripts. The tests that need ffmpeg make an m4b with a lossless codec, so the
words survive it; they are skipped, by name, where there is no ffmpeg (CI has none).
"""

import ast
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import types
import wave
from pathlib import Path

import pytest

from tests import _transcribe_fakes as fakes
from app.core import ingest_transcripts
from worker.transcribe import assemble, audio, check, cli, engine, errors, files, job as jobmod, libs, settings, windows
from worker.transcribe.checkpoint import COMMIT, Checkpoint, chunk_name
from worker.transcribe.errors import JobError

np = pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "worker" / "transcribe"
RATE = fakes.RATE
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="no ffmpeg on this machine")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


BATCH = 1     # of windows of 30 s of speech, so that a book of a few minutes has several chunks


def floats_of(pcm):
    return pcm.astype(np.float32) / 32768.0


def flat(segments):
    return [engine_segment(s) for s in segments]


def engine_segment(s):
    return {"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text,
            "words": [{"w": w.word, "s": round(w.start, 3), "e": round(w.end, 3), "p": round(w.probability, 3)} for w in s.words],
            "avg_logprob": round(s.avg_logprob, 4), "no_speech_prob": round(s.no_speech_prob, 4), "compression_ratio": round(s.compression_ratio, 3)}


def one_pass(pcm, batch=BATCH):
    """The library itself, given the whole book: what a transcript has to be."""
    lib, _ = fakes.library()
    segments, _ = lib.BatchedInferencePipeline(None).transcribe(floats_of(pcm), batch_size=batch, **settings.OPTIONS)
    return assemble.build(windows.Plan([], [], 1.0), [{"segments": flat(segments), "wall_s": 1.0}], source="A/B.m4b", batch_size=batch,
                          gpu="unknown", container_s=len(pcm) / RATE, total_samples=len(pcm))


def words_of(doc):
    return [(w["w"], w["s"], w["e"], w["p"]) for s in doc["segments"] for w in s["words"]]


def in_chunks(pcm, batch, max_s):
    floats = floats_of(pcm)

    def read(a, b):
        return floats[a:b]

    model = fakes.FakeModel()
    plan = model.plan(read, len(pcm))
    chunks, out, carry = windows.cut(plan, batch, int(max_s * RATE)), [], 0.0
    for chunk in chunks:
        segments, carry, _ = engine.run_chunk(fakes.FakeModel(), plan, chunk, read, batch, carry)
        out += segments
    return chunks, [{"id": n, **s} for n, s in enumerate(out, 1)]


@pytest.fixture
def book(tmp_path, monkeypatch):
    """A job on a 200 s "book" of raw samples: six windows, six chunks."""
    pcm = fakes.samples(fakes.talk(200), 200)
    src = tmp_path / "in" / "book.m4b"
    src.parent.mkdir()
    src.write_bytes(pcm.tobytes())
    monkeypatch.setattr(audio, "probe_duration", lambda p: len(pcm) / RATE)
    monkeypatch.setattr(audio, "decode", lambda s, d: (shutil.copyfile(s, d), "ffmpeg said this")[1])
    monkeypatch.setattr(engine, "gpu_name", lambda: "NVIDIA GeForce RTX 3080 (12 GB)")
    return jobmod.Job(input=src, sha256=files.sha256_file(src), stem="a_book", source="Some Author/A Book.m4b",
                      out=tmp_path / "out", ckpt=tmp_path / "ckpt", work=tmp_path / "work", model_dir=tmp_path,
                      batch_size=BATCH, max_chunk_s=50)


def result(job):
    return json.loads((job.out / f"{job.stem}.json").read_text(encoding="utf-8"))


def timeless(doc):
    """Without what differs from one run to the next."""
    return {**doc, "meta": {k: v for k, v in doc["meta"].items() if k not in ("wall_clock_s", "realtime_factor", "run_utc")}}


# ---------------------------------------------------------------------------
# Today's settings and today's shape
# ---------------------------------------------------------------------------


def todays_worker() -> str:
    tree = ast.parse((ROOT / "scripts" / "transcribe_audiobook.py").read_text(encoding="utf-8"))
    return next(n.value.value for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "_WORKER")


def test_the_options_are_exactly_the_ones_todays_worker_passes():
    call = next(n for n in ast.walk(ast.parse(todays_worker()))
                if isinstance(n, ast.Call) and ast.unparse(n.func) == "pipe.transcribe")
    today = {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg != "batch_size"}
    assert settings.OPTIONS == today
    src = (ROOT / "scripts" / "transcribe_audiobook.py").read_text(encoding="utf-8")
    assert f'MODEL = "{settings.MODEL}"' in src and f'COMPUTE_TYPE = "{settings.COMPUTE_TYPE}"' in src
    assert f"MIN_SPAN_RATIO = {settings.MIN_SPAN_RATIO} " in src


def test_the_transcript_is_byte_for_byte_what_todays_worker_writes(tmp_path, monkeypatch, book):
    """Today's worker, as it is in the script, run on the same fake library: in one pass."""
    for name in ("faster_whisper", "faster_whisper.transcribe", "faster_whisper.vad", "ctranslate2"):
        monkeypatch.setitem(sys.modules, name, None)
    lib, _ = fakes.install()
    monkeypatch.setattr(sys.modules["faster_whisper"], "WhisperModel", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(sys.modules["faster_whisper"], "BatchedInferencePipeline", lib.BatchedInferencePipeline, raising=False)
    monkeypatch.setattr(sys, "argv", ["w", str(book.input), book.source, str(tmp_path / "t.json"), str(tmp_path / "t.txt"), "200.000",
                                      str(BATCH), settings.MODEL, settings.COMPUTE_TYPE])
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(todays_worker(), "today", "exec"), {"__name__": "today"})
    today = json.loads((tmp_path / "t.json").read_text(encoding="utf-8"))
    report = jobmod.run(book, fakes.FakeModel)
    mine = result(book)
    assert len(report["chunks"]) == 6 and list(today["meta"]) == list(check.META_KEYS)
    for doc in (today, mine):
        for key in ("gpu", "wall_clock_s", "realtime_factor", "run_utc"):
            doc["meta"][key] = "x"
    assert json.dumps(mine, ensure_ascii=False) == json.dumps(today, ensure_ascii=False)
    assert (book.out / "a_book.txt").read_text(encoding="utf-8") == (tmp_path / "t.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("start", [0.0, 0.14, 59.9996, 3599.999, 3600.0, 35999.5, 302400.25])
@pytest.mark.parametrize("text", [" Hello there.", "", "  Caf\u00e9 \u2014 \u201cyes\u201d  ", "two\nlines "])
def test_the_text_file_is_rendered_exactly_like_the_pipelines_own(start, text):
    segs = [{"start": start, "text": text}]
    assert check.render_txt(segs) == ingest_transcripts.render_txt(segs)


def test_the_worker_folder_imports_nothing_from_the_pipeline():
    for path in WORKER.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else []
            assert not any(n.split(".")[0] in ("app", "scripts", "tests") for n in names), (path.name, names)


# ---------------------------------------------------------------------------
# One pass, in chunks (on the fake library; test_transcribe_library.py asks the real one)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pause_s", [1.2, 0.6, 0.05])
@pytest.mark.parametrize("batch, max_s", [(1, 1), (1, 80), (2, 1), (2, 150), (3, 10 ** 6)])
def test_chunks_give_exactly_what_one_pass_gives(pause_s, batch, max_s):
    """Talk without a pause too: nothing is cut inside speech, because nothing is cut."""
    pcm = fakes.samples(fakes.talk(400, pause_s=pause_s), 400)
    chunks, segments = in_chunks(pcm, batch, max_s)
    assert segments == one_pass(pcm, batch)["segments"] and len(segments) >= 10
    assert (len(chunks) > 3) == (max_s == 1) or max_s > 1


@pytest.mark.parametrize("extra", [0, 1, 448, 449, 511])
@pytest.mark.parametrize("per_call", [7, 100, 10000])
def test_the_speech_found_in_blocks_is_the_speech_of_the_whole_book(extra, per_call, monkeypatch):
    lib, vad = fakes.library()
    pcm = np.concatenate([fakes.samples(fakes.talk(64), 64)[:2000 * 512], np.full(extra, 5, np.int16)])
    monkeypatch.setattr(windows, "ANSWERS_PER_CALL", per_call)
    reads = []

    def read(a, b):
        reads.append((a, b))
        return floats_of(pcm)[a:b]

    options = vad.VadOptions(max_speech_duration_s=30, min_silence_duration_ms=160)
    got = windows.find_speech(vad, options, read, len(pcm))
    assert got == [[s["start"], s["end"]] for s in vad.get_speech_timestamps(floats_of(pcm), options)] and len(got) > 10
    assert [a for a, _ in reads] == list(range(0, len(pcm) + (extra == 0), per_call * 512)) and reads[-1][1] == len(pcm)
    assert max(b - a for a, b in reads) <= per_call * 512
    # The answers themselves: a lost state or past need not move a stretch of speech to be wrong.
    whole = vad.get_vad_model()(np.pad(floats_of(pcm), (0, 512 - len(pcm) % 512)))
    assert np.array_equal(windows.speech_probs(vad.get_vad_model().session, read, len(pcm)), whole)


def test_the_windows_are_packed_by_the_library_over_the_whole_book():
    lib, vad = fakes.library()
    pcm = fakes.samples(fakes.talk(300), 300)
    plan = fakes.FakeModel().plan(lambda a, b: floats_of(pcm)[a:b], len(pcm))
    sounds, about = vad.collect_chunks(floats_of(pcm), [{"start": a, "end": b} for a, b in plan.speech], max_duration=30)
    assert len(plan.windows) == len(sounds) > 5
    for w, sound, meta in zip(plan.windows, sounds, about):
        assert np.array_equal(np.concatenate([floats_of(pcm)[a:b] for a, b in plan.speech[w.first:w.last]]), sound)
        assert (w.offset, w.duration) == (meta["offset"], meta["duration"])


def test_a_library_that_packs_otherwise_is_noticed():
    def drops_one(sound, speech, max_duration):
        return [sound[0:5]], [{"offset": 0, "duration": 1}]

    def swaps(sound, speech, max_duration):
        return [np.concatenate([sound[5:9], sound[0:5]])], [{"offset": 0, "duration": 1}]

    for collect in (drops_one, swaps):
        with pytest.raises(ValueError, match="does not know"):
            windows.pack(collect, [[0, 5], [5, 9]], 30)


def plan_with(n, window_s=40):
    """``n`` windows of one stretch each, every ``window_s`` seconds."""
    return windows.Plan([[i * window_s * RATE, (i * window_s + 30) * RATE] for i in range(n)],
                        [windows.Window(i, i + 1, i * 30.0, 30.0) for i in range(n)], 0.0)


@pytest.mark.parametrize("n", [1, 7, 8, 9, 24, 25, 100])
@pytest.mark.parametrize("batch", [1, 3, 8])
@pytest.mark.parametrize("max_s", [1, 300, 700, 1800, 10 ** 6])
def test_a_chunk_is_whole_batches_as_many_as_fit(n, batch, max_s):
    chunks = windows.cut(plan_with(n), batch, max_s * RATE)
    assert chunks[0].first == 0 and chunks[-1].last == n and [c.index for c in chunks] == list(range(len(chunks)))
    for c, following in zip(chunks, chunks[1:]):
        assert c.last == following.first and c.last % batch == 0
        assert c.end - c.start <= max_s * RATE or c.last - c.first == batch, "longer only when one batch already is"
        assert min(c.last + batch, n) * 40 * RATE - 10 * RATE - c.start > max_s * RATE, "and the next one did not fit"
    assert [(c.start, c.end) for c in chunks] == [(c.first * 40 * RATE, ((c.last - 1) * 40 + 30) * RATE) for c in chunks]


def test_a_batch_that_is_longer_than_a_chunk_may_be_is_a_chunk():
    assert [(c.first, c.last) for c in windows.cut(plan_with(20, window_s=4000), 8, 1800 * RATE)] == [(0, 8), (8, 16), (16, 20)]


def test_a_chunk_of_the_longest_book_is_bounded_and_there_are_few_enough_of_them():
    plan = plan_with(85 * 90)
    chunks = windows.cut(plan, 8, settings.MAX_CHUNK_S * RATE)
    assert len(chunks) < 2000 and max(c.last - c.first for c in chunks) <= 48


def test_the_books_silence_is_no_memory(monkeypatch):
    """The library is given something as long as the book, and it must not BE the book."""
    lib, _ = fakes.library()
    sizes = []
    real = lib.BatchedInferencePipeline.transcribe
    monkeypatch.setattr(lib.BatchedInferencePipeline, "transcribe",
                        lambda self, sound, **k: (sizes.append((sound.shape[0], sound.base.nbytes if sound.base is not None else sound.nbytes)),
                                                  real(self, sound, **k))[1])
    pcm = fakes.samples(fakes.talk(100), 100)
    in_chunks(pcm, 1, 1)
    assert max(n for n, _ in sizes) > 90 * RATE and max(size for _, size in sizes) <= 8


def test_what_the_chunk_before_left_behind_reaches_the_next_one():
    pcm = fakes.samples(fakes.talk(200), 200)

    def read(a, b):
        return floats_of(pcm)[a:b]

    plan = fakes.FakeModel().plan(read, len(pcm))
    first, second = windows.cut(plan, 1, 1)[:2]
    _, carry, _ = engine.run_chunk(fakes.FakeModel(), plan, first, read, 1, 0.0)
    assert carry > 20
    right, after, _ = engine.run_chunk(fakes.FakeModel(), plan, second, read, 1, carry)
    wrong, _, _ = engine.run_chunk(fakes.FakeModel(), plan, second, read, 1, 0.0)
    whole = [{k: v for k, v in s.items() if k != "id"} for s in one_pass(pcm)["segments"]]
    assert right == [whole[1]] and wrong != right and after > carry


# ---------------------------------------------------------------------------
# A whole job
# ---------------------------------------------------------------------------


def test_a_job_leaves_its_three_files_and_nothing_else(book):
    report = jobmod.run(book, fakes.FakeModel)
    assert sorted(p.name for p in book.out.iterdir()) == ["a_book.json", "a_book.txt", settings.REPORT_NAME]
    assert list(book.work.iterdir()) == [], "the decoded audio is gone"
    doc = result(book)
    pcm = np.frombuffer(book.input.read_bytes(), dtype=np.int16)
    assert doc["segments"] == one_pass(pcm)["segments"] and len(report["chunks"]) == report["windows"] == 6
    meta = doc["meta"]
    assert meta["source_m4b"] == "Some Author/A Book.m4b" and meta["gpu"] == "NVIDIA GeForce RTX 3080 (12 GB)"
    assert meta["batch_size"] == BATCH and meta["container_duration_s"] == meta["audio_duration_s"] == 200.0
    assert (book.out / "a_book.txt").read_bytes() == ingest_transcripts.render_txt(doc["segments"]).encode("utf-8")
    assert str(book.input.parent) not in (book.out / "a_book.json").read_text(encoding="utf-8")
    check.check(doc, 200.0)
    check.check_coverage(json.loads((book.out / settings.REPORT_NAME).read_text(encoding="utf-8")), meta)


def test_the_batch_size_reaches_the_model(book):
    model = fakes.FakeModel()
    jobmod.run(jobmod.Job(**{**book.__dict__, "batch_size": 5}), lambda d: model)
    assert set(model.batches) == {5} and result(book)["meta"]["batch_size"] == 5


def test_a_file_that_is_not_the_jobs_file_is_refused_before_anything(book):
    with pytest.raises(JobError) as e:
        jobmod.run(jobmod.Job(**{**book.__dict__, "sha256": "0" * 64}), lambda d: pytest.fail("the model was loaded"))
    assert e.value.code == "input_hash" and e.value.exit_code == errors.EXIT_BAD and not book.out.exists()


def test_audio_that_cannot_be_decoded_to_its_end_never_reaches_the_card(book, monkeypatch):
    monkeypatch.setattr(audio, "probe_duration", lambda p: 400.0)
    with pytest.raises(JobError) as e:
        jobmod.run(book, lambda d: pytest.fail("the model was loaded"))
    assert e.value.code == "truncated_audio" and e.value.detail == "ffmpeg said this"


def test_a_bad_result_is_a_failure_and_leaves_no_result(book):
    class Half(fakes.FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            yield from () if chunk.index > 1 else super().transcribe(plan, chunk, read, batch_size, carry)

    class Silent(fakes.FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            return iter(())

    for bad in (Half, Silent):
        with pytest.raises(JobError) as e:
            jobmod.run(book, bad)
        assert e.value.code == "bad_result" and e.value.exit_code == errors.EXIT_BAD and e.value.detail == "ffmpeg said this"
        assert not book.out.exists()
        shutil.rmtree(book.ckpt)


def test_a_book_in_which_nobody_speaks_is_final_and_never_reaches_the_card(book):
    book.input.write_bytes(bytes(RATE * 2 * 200))
    job = jobmod.Job(**{**book.__dict__, "sha256": files.sha256_file(book.input)})
    model = fakes.FakeModel()
    with pytest.raises(JobError) as e:
        jobmod.run(job, lambda d: model)
    assert e.value.code == "no_speech" and e.value.exit_code == errors.EXIT_BAD and model.heard == []


def test_the_book_is_read_a_stretch_at_a_time(book, monkeypatch):
    loaded, real = [], audio.read_samples
    monkeypatch.setattr(windows, "ANSWERS_PER_CALL", 500)
    monkeypatch.setattr(audio, "read_samples", lambda pcm, a, b: (loaded.append(b - a), real(pcm, a, b))[1])
    jobmod.run(book, fakes.FakeModel)
    assert max(loaded) == 500 * 512


def test_the_time_the_voice_detection_took_is_part_of_the_figure(book, monkeypatch):
    real = engine.Pipe.plan
    monkeypatch.setattr(engine.Pipe, "plan", lambda *a: windows.Plan(*(lambda p: (p.speech, p.windows, 500.0))(real(*a))))
    jobmod.run(book, fakes.FakeModel)
    assert 500 <= result(book)["meta"]["wall_clock_s"] < 510


# ---------------------------------------------------------------------------
# Checkpoint and resume
# ---------------------------------------------------------------------------


class Dies(fakes.FakeModel):
    """Gives up in chunk 2."""

    def transcribe(self, plan, chunk, read, batch_size, carry):
        if chunk.index == 2:
            raise RuntimeError("CUDA failed with error out of memory")
        yield from super().transcribe(plan, chunk, read, batch_size, carry)


def test_a_killed_job_goes_on_at_the_chunk_it_died_in_and_ends_the_same(book):
    with pytest.raises(JobError) as e:
        jobmod.run(book, Dies)
    assert e.value.exit_code == errors.EXIT_RETRY and "batch 1 may be too large" in str(e.value)
    assert sorted(p.name for p in book.ckpt.iterdir()) == ["chunk-00000.json", "chunk-00001.json", "plan.json"]
    model = fakes.FakeModel()
    report = jobmod.run(book, lambda d: model)
    assert model.heard == [2, 3, 4, 5] and report["chunks_reused"] == 2
    resumed = timeless(result(book))
    shutil.rmtree(book.ckpt)
    jobmod.run(book, fakes.FakeModel)
    assert timeless(result(book)) == resumed


def test_the_inference_time_of_an_earlier_attempt_still_counts(book):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    for i in range(2):
        path = book.ckpt / chunk_name(i)
        body = {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k != "sha256"}
        body["wall_s"] = 100.0
        path.write_text(json.dumps({**body, "sha256": files.sha256_bytes(files.canonical(body))}), encoding="utf-8")
    jobmod.run(book, fakes.FakeModel)
    assert 200 <= result(book)["meta"]["wall_clock_s"] < 210


@pytest.mark.parametrize("damage", [
    lambda p: p.write_bytes(p.read_bytes()[:-40]),
    lambda p: p.write_bytes(b""),
    lambda p: p.write_bytes(p.read_bytes().replace(b" w3", b" w4", 1)),
    lambda p: p.unlink(),
    lambda p: shutil.copyfile(p.with_name(chunk_name(1)), p),
])
def test_a_chunk_file_that_is_damaged_missing_or_anothers_is_made_again(book, damage):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    damage(book.ckpt / chunk_name(0))
    model = fakes.FakeModel()
    report = jobmod.run(book, lambda d: model)
    assert model.heard == [0, 2, 3, 4, 5] and report["chunks_reused"] == 1
    pcm = np.frombuffer(book.input.read_bytes(), dtype=np.int16)
    assert result(book)["segments"] == one_pass(pcm)["segments"]


@pytest.mark.parametrize("change", [{"batch_size": 2}, {"max_chunk_s": 45}])
def test_a_checkpoint_made_with_other_settings_is_not_used(book, change):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    report = jobmod.run(jobmod.Job(**{**book.__dict__, **change}), fakes.FakeModel)
    assert report["chunks_reused"] == 0


def test_a_checkpoint_of_another_book_or_another_decoder_is_not_used(book, monkeypatch):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)

    def other_decoder(src, dst):
        raw = bytearray(src.read_bytes())
        raw[4000:4002] = bytes([9, 0])
        dst.write_bytes(raw)
        return ""

    monkeypatch.setattr(audio, "decode", other_decoder)
    assert jobmod.run(book, fakes.FakeModel)["chunks_reused"] == 0


def test_a_checkpoint_made_with_other_weights_is_not_used(book):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)

    class Others(fakes.FakeModel):
        def __init__(self, model_dir=None):
            super().__init__(model_dir)
            self.weights = "d" * 64

    report = jobmod.run(book, Others)
    assert report["chunks_reused"] == 0 and report["model_sha256"] == "d" * 64


def test_other_weights_than_the_job_wants_never_touch_the_book(book):
    model = fakes.FakeModel()
    with pytest.raises(JobError) as e:
        jobmod.run(jobmod.Job(**{**book.__dict__, "model_sha256": "d" * 64}), lambda d: model)
    assert e.value.exit_code == errors.EXIT_RETRY and fakes.WEIGHTS in str(e.value) and model.heard == [] and not book.out.exists()
    assert jobmod.run(jobmod.Job(**{**book.__dict__, "model_sha256": fakes.WEIGHTS}), fakes.FakeModel)["model_sha256"] == fakes.WEIGHTS


def test_a_checkpoint_of_another_model_version_is_not_used(book):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)

    class Newer(fakes.FakeModel):
        def __init__(self, model_dir=None):
            super().__init__(model_dir)
            self.version = "fake 2"

    assert jobmod.run(book, Newer)["chunks_reused"] == 0


@pytest.mark.parametrize("change", [
    lambda d: d["chunks"][1].update(end=1), lambda d: d["plan"]["speech"][3].__setitem__(1, 5), lambda d: d["plan"]["windows"][2].__setitem__(2, 1.0),
    lambda d: d["plan"].update(seconds=9.0), lambda d: d.pop("plan"), lambda d: d["plan"].pop("windows"), lambda d: d.update(plan=None)])
def test_a_damaged_plan_starts_the_book_again(book, change):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    plan = book.ckpt / "plan.json"
    doc = json.loads(plan.read_text(encoding="utf-8"))
    change(doc)
    plan.write_text(json.dumps(doc), encoding="utf-8")
    assert jobmod.run(book, fakes.FakeModel)["chunks_reused"] == 0


def test_the_plan_is_kept_so_the_voice_is_not_looked_for_again(book, monkeypatch):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    monkeypatch.setattr(windows, "speech_probs", lambda *a: pytest.fail("looked for again"))
    assert jobmod.run(book, fakes.FakeModel)["chunks_reused"] == 2


def test_every_chunk_belongs_to_the_windows_it_was_made_from(book):
    """The plan's checksum, which covers speech, windows and chunks, is in every chunk's file."""
    jobmod.run(book, fakes.FakeModel)
    plan = json.loads((book.ckpt / "plan.json").read_text(encoding="utf-8"))
    assert plan["plan_id"] == files.sha256_bytes(files.canonical({k: plan[k] for k in ("fingerprint", "plan", "chunks")}))
    assert len(plan["plan"]["windows"]) == 6 and plan["plan"]["speech"]
    ids = {json.loads(p.read_text(encoding="utf-8"))["plan_id"] for p in book.ckpt.glob("chunk-*.json")}
    assert ids == {plan["plan_id"]}


def test_a_chunk_made_after_another_ending_is_made_again(book):
    """Chunk 1 is made again and ends otherwise: what was made from its old ending goes too."""
    jobmod.run(book, fakes.FakeModel)
    (book.ckpt / chunk_name(1)).unlink()

    class Otherwise(fakes.FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            yield from super().transcribe(plan, chunk, read, batch_size, carry)
            if chunk.index == 1:
                self._pipe.carry = 1.25

    model = Otherwise()
    jobmod.run(book, lambda d: model)
    assert model.heard == [1, 2], "chunk 3 still begins where chunk 2 ends"


def test_every_checkpoint_name_is_one_the_queue_accepts(book):
    """The queue's rule for a path in a checkpoint or a result."""
    jobmod.run(jobmod.Job(**{**book.__dict__, "handshake": True}), fakes.FakeModel)
    name = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
    for path in (*book.ckpt.iterdir(), *book.out.iterdir()):
        assert path.name == COMMIT or name.fullmatch(path.name)


EMPTY = windows.Plan([], [], 0.0)


def test_the_folder_is_left_alone_between_commit_and_its_removal(tmp_path):
    ckpt = Checkpoint(tmp_path, handshake=True)
    chunks = [windows.Chunk(i, i, i + 1, i, i + 1) for i in range(4)]
    ckpt.start({"a": 1}, EMPTY, chunks)
    assert not (tmp_path / COMMIT).exists()
    ckpt.save(chunks[0], [], 1.0, 0.0, 0.0)
    assert (tmp_path / COMMIT).exists()
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    ckpt.save(chunks[1], [], 1.0, 0.0, 0.0)
    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()} == before, "the worker may be uploading it"
    (tmp_path / COMMIT).unlink()
    ckpt.save(chunks[2], [], 1.0, 0.0, 0.0)
    assert (tmp_path / COMMIT).exists() and all(ckpt.done(c, 0.0) for c in chunks[:3]), "the one that waited went with it"


def test_commit_comes_after_the_files_it_stands_for(tmp_path, monkeypatch):
    from worker.transcribe import checkpoint as cp

    ckpt = Checkpoint(tmp_path, handshake=True)
    chunks = [windows.Chunk(0, 0, 1, 0, 1)]
    ckpt.start({}, EMPTY, chunks)

    def no_room(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cp, "write_atomic", no_room)
    with pytest.raises(OSError):
        ckpt.save(chunks[0], [], 1.0, 0.0, 0.0)
    assert not (tmp_path / COMMIT).exists()


def test_by_hand_there_is_no_commit_file_to_wait_for(book):
    jobmod.run(book, fakes.FakeModel)
    assert not (book.ckpt / COMMIT).exists() and len(list(book.ckpt.glob("chunk-*.json"))) == 6


def test_what_a_killed_attempt_left_is_swept(tmp_path):
    (tmp_path / "chunk-00003.json.tmp").write_bytes(b"half")
    (tmp_path / COMMIT).touch()
    Checkpoint(tmp_path, handshake=True)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_write_that_dies_leaves_the_old_file_whole_and_no_half_one(tmp_path, monkeypatch, step):
    path = tmp_path / "t.json"
    path.write_bytes(b"old")

    def dies(*a):
        assert path.read_bytes() == b"old", "the final name is untouched until the new bytes are on disk"
        raise OSError("power")

    monkeypatch.setattr(files.os, step, dies)
    with pytest.raises(OSError):
        files.write_atomic(path, b"new")
    assert [(p.name, p.read_bytes()) for p in tmp_path.iterdir()] == [("t.json", b"old")]


def test_the_bytes_are_on_disk_before_the_name_is(tmp_path, monkeypatch):
    order, real_sync, real_replace = [], os.fsync, os.replace
    monkeypatch.setattr(files.os, "fsync", lambda fd: (order.append("fsync"), real_sync(fd))[1])
    monkeypatch.setattr(files.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    files.write_atomic(tmp_path / "x", b"1")
    assert order[:2] == ["fsync", "replace"]


# ---------------------------------------------------------------------------
# The command, as a real process
# ---------------------------------------------------------------------------


class Command:
    """The job command under a ready worker's environment, on the fake model."""

    def __init__(self, tmp_path, seconds=200):
        self.dir = tmp_path
        self.pcm = fakes.samples(fakes.talk(seconds), seconds)
        self.inputs, self.out, self.ckpt = tmp_path / "in", tmp_path / "out", tmp_path / "ckpt"
        for d in (self.inputs, self.out, self.ckpt):
            d.mkdir()
        (self.inputs / "book.m4b").write_bytes(self.pcm.tobytes())
        self.sha = files.sha256_file(self.inputs / "book.m4b")
        self.job = fakes.job_file(tmp_path, sha256=self.sha, size=self.pcm.nbytes)

    def start(self, *argv, **env):
        full = {**os.environ, "JOBQ_JOB": str(self.job), "JOBQ_INPUTS": str(self.inputs), "JOBQ_OUT": str(self.out),
                "JOBQ_CKPT": str(self.ckpt), "TRANSCRIBE_WORK_DIR": str(self.dir / "work"), "TRANSCRIBE_MAX_CHUNK_S": "50",
                "FAKE_MARK": str(self.dir / "mark"), "PYTHONIOENCODING": "utf-8", **env}
        return subprocess.Popen([sys.executable, str(ROOT / "tests" / "_transcribe_fakes.py"), *(argv or ("--batch-size", "1"))], env=full, cwd=str(ROOT),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run(self, *argv, **env):
        proc = self.start(*argv, **env)
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out.decode("utf-8"), err.decode("utf-8")

    def until_marked(self, proc):
        end = time.monotonic() + 60
        while not (self.dir / "mark").exists():
            assert proc.poll() is None, proc.stderr.read().decode("utf-8", "replace")
            assert time.monotonic() < end
            # the ready worker's part
            (self.ckpt / COMMIT).unlink(missing_ok=True)
            time.sleep(0.02)


def test_the_command_takes_its_job_from_the_queues_environment(tmp_path):
    cmd = Command(tmp_path)
    rc, out, err = cmd.run()
    assert rc == 0, err
    lines = [line for line in out.splitlines() if line.startswith("JOBQ_PROGRESS ")]
    pcts = [float(line.split()[1]) for line in lines]
    assert pcts == sorted(pcts) and pcts[0] == 0 and pcts[-1] == 100 and len(set(pcts)) == 7
    doc = json.loads((cmd.out / "a_book.json").read_text(encoding="utf-8"))
    assert doc["segments"] == one_pass(cmd.pcm)["segments"]
    assert not (cmd.out / cli.FAILURE_LOG).exists()


def test_a_kill_in_the_middle_of_a_chunk_costs_that_chunk_only(tmp_path):
    cmd = Command(tmp_path)
    proc = cmd.start(FAKE_HANG="2,0", FAKE_SLOW="0.3")
    cmd.until_marked(proc)
    proc.kill()
    proc.communicate()
    assert sorted(p.name for p in cmd.ckpt.glob("chunk-*")) == ["chunk-00000.json", "chunk-00001.json"]
    assert list(cmd.out.iterdir()) == []
    rc, out, err = cmd.run()
    assert rc == 0, err
    assert "DONE 6 chunks, 2 from an earlier attempt" in out
    doc = json.loads((cmd.out / "a_book.json").read_text(encoding="utf-8"))
    assert doc["segments"] == one_pass(cmd.pcm)["segments"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to send")
def test_sigterm_ends_it_at_once_as_try_again(tmp_path):
    cmd = Command(tmp_path)
    proc = cmd.start(FAKE_HANG="2,0", FAKE_SLOW="0.3")
    cmd.until_marked(proc)
    t = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=10)
    assert time.monotonic() - t < 5 and proc.returncode == 75 and b"STOPPED by SIGTERM" in err
    assert len(list(cmd.ckpt.glob("chunk-*.json"))) == 2 and list((tmp_path / "work").iterdir()) == []


def test_a_stop_keeps_what_is_finished(book, monkeypatch):
    class StoppedInChunk2(fakes.FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            if chunk.index == 2:
                raise errors.Stopped("SIGTERM")
            yield from super().transcribe(plan, chunk, read, batch_size, carry)

    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], StoppedInChunk2) == errors.EXIT_RETRY
    assert len(list(book.ckpt.glob("chunk-*.json"))) == 2 and list(book.work.iterdir()) == []
    assert not (book.out / cli.FAILURE_LOG).exists()


def test_a_stop_goes_through_a_library_that_catches_everything(book, monkeypatch):
    class Swallows(fakes.FakeModel):
        def transcribe(self, plan, chunk, read, batch_size, carry):
            try:
                raise errors.Stopped("SIGTERM")
            except Exception:
                return super().transcribe(plan, chunk, read, batch_size, carry)

    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], Swallows) == errors.EXIT_RETRY and not book.out.exists()


@pytest.fixture(autouse=True)
def _signals_put_back():
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for s, h in before.items():
        signal.signal(s, h)


def test_a_failing_card_is_try_again_and_the_whole_error_is_kept(tmp_path):
    cmd = Command(tmp_path)
    rc, _, err = cmd.run(FAKE_RAISE="CUDA failed with error out of memory")
    assert rc == 75 and err.rstrip().splitlines()[-1].startswith("TRANSCRIBE FAILED inference: ")
    assert "Traceback" in err and (cmd.out / cli.FAILURE_LOG).read_text(encoding="utf-8").strip() == err.replace("\r\n", "\n").strip()


def test_a_wrong_file_is_not_tried_again(tmp_path):
    cmd = Command(tmp_path)
    (cmd.inputs / "book.m4b").write_bytes(b"something else")
    rc, _, err = cmd.run()
    assert rc == errors.EXIT_BAD and "TRANSCRIBE FAILED input_hash" in err


NAMED = {**settings.MADE_WITH, "model_sha256": fakes.WEIGHTS}


@pytest.mark.parametrize("change", [
    {"payload": {**NAMED, "stem": "../x", "source": "A/B.m4b"}}, {"payload": {**NAMED, "stem": "a", "source": "C:\\books\\B.m4b"}},
    {"payload": {**NAMED, "stem": "a", "source": "/library/B.m4b"}}, {"payload": {**NAMED, "stem": "a", "source": "A/../B.m4b"}},
    {"payload": {"stem": "a"}}, {"payload": {**settings.MADE_WITH, "stem": "a", "source": "A/B.m4b"}},
    {"payload": {**NAMED, "stem": "a", "source": "A/B.m4b", "model_sha256": "latest"}},
    {"payload": {"stem": "a", "source": "A/B.m4b"}},
    {"payload": None}, {"inputs": []}, {"payload": {**NAMED, "stem": "A Book", "source": "A/B.m4b"}},
])
def test_a_job_file_that_is_not_right_is_refused_before_the_book_is_touched(tmp_path, change, monkeypatch, capsys):
    doc = json.loads(fakes.job_file(tmp_path, sha256="0" * 64, size=1).read_text(encoding="utf-8"))
    (tmp_path / "job.txt").write_text(json.dumps({**doc, **change}), encoding="utf-8")
    for name, value in {"JOBQ_JOB": tmp_path / "job.txt", "JOBQ_INPUTS": tmp_path, "JOBQ_OUT": tmp_path / "o", "JOBQ_CKPT": tmp_path / "c"}.items():
        monkeypatch.setenv(name, str(value))
    assert cli.main([], lambda d: pytest.fail("the model was loaded")) == errors.EXIT_USAGE
    assert not (tmp_path / "c").exists()


@pytest.mark.parametrize("change", [{"model": "large-v2"}, {"compute_type": "int8"}, {"language": "de"}])
def test_a_job_that_wants_another_transcript_than_this_worker_makes_is_refused(tmp_path, change, monkeypatch, capsys):
    path = fakes.job_file(tmp_path, sha256="0" * 64, size=1)
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["payload"].update(change)
    path.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setenv("JOBQ_JOB", str(path))
    for name in ("JOBQ_INPUTS", "JOBQ_OUT", "JOBQ_CKPT"):
        monkeypatch.setenv(name, str(tmp_path))
    assert cli.main([]) == errors.EXIT_USAGE and str(next(iter(change.values()))) in capsys.readouterr().err


def test_the_batch_size_is_an_argument_and_defaults_to_eight(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBQ_JOB", str(fakes.job_file(tmp_path, sha256="0" * 64, size=1)))
    for name in ("JOBQ_INPUTS", "JOBQ_OUT", "JOBQ_CKPT"):
        monkeypatch.setenv(name, str(tmp_path))
    assert cli.make_job([]).batch_size == 8 and cli.make_job(["--batch-size", "4"]).batch_size == 4
    with pytest.raises(JobError):
        cli.make_job(["--batch-size", "0"])
    assert cli.make_job([]).handshake is True


def test_the_chunk_length_can_be_set_for_a_test_and_is_half_an_hour_otherwise(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBQ_JOB", str(fakes.job_file(tmp_path, sha256="0" * 64, size=1)))
    for name in ("JOBQ_INPUTS", "JOBQ_OUT", "JOBQ_CKPT"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("TRANSCRIBE_MAX_CHUNK_S", raising=False)
    assert cli.make_job([]).max_chunk_s == 1800 and cli.make_job(["--max-chunk-s", "480"]).max_chunk_s == 480
    monkeypatch.setenv("TRANSCRIBE_MAX_CHUNK_S", "300")
    assert cli.make_job([]).max_chunk_s == 300 and cli.make_job(["--max-chunk-s", "480"]).max_chunk_s == 480
    for bad in ("0", "-5", "1e9", "nan"):
        with pytest.raises(JobError):
            cli.make_job(["--max-chunk-s", bad])


def test_everything_that_was_said_is_kept_but_never_more_than_64_kib(capsys, tmp_path):
    cause = "the real cause, said first\n"
    e = JobError("ffmpeg", "ffmpeg ended with rc 1", detail=cause + "noise\n" * 50000 + "the symptom, said last")
    assert cli._fail(e, tmp_path) == errors.EXIT_BAD
    said = capsys.readouterr().err
    assert len(said.encode()) <= settings.STDERR_MAX and len(said) > 60000
    assert said.startswith(cause) and "the symptom, said last" in said and "bytes left out" in said
    assert said.rstrip().endswith("TRANSCRIBE FAILED ffmpeg: ffmpeg ended with rc 1")
    assert (tmp_path / cli.FAILURE_LOG).stat().st_size <= settings.STDERR_MAX


def test_an_unforeseen_error_is_tried_again_with_its_traceback(book, monkeypatch, capsys):
    class Broken(fakes.FakeModel):
        def plan(self, *a):
            raise ZeroDivisionError("oops")

    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], Broken) == 75
    err = capsys.readouterr().err
    assert "in plan" in err and "TRANSCRIBE FAILED unexpected: ZeroDivisionError: oops" in err


def test_an_old_failure_log_does_not_travel_with_a_good_result(book, monkeypatch):
    book.out.mkdir()
    (book.out / cli.FAILURE_LOG).write_text("old", encoding="utf-8")
    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], fakes.FakeModel) == 0
    assert not (book.out / cli.FAILURE_LOG).exists()


# ---------------------------------------------------------------------------
# ffmpeg, the model's surroundings
# ---------------------------------------------------------------------------


def m4b(tmp_path, pcm, *extra):
    """A lossless m4b: the word values survive it."""
    wav = tmp_path / "in.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    out = tmp_path / "book.m4b"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(wav), "-c:a", "alac", *extra, "-f", "ipod", str(out)], check=True)
    return out


@needs_ffmpeg
def test_a_real_m4b_goes_through_the_whole_job(tmp_path, monkeypatch):
    pcm = fakes.samples(fakes.talk(100), 100)
    src = m4b(tmp_path, pcm)
    monkeypatch.setattr(engine, "gpu_name", lambda: "unknown")
    job = jobmod.Job(input=src, sha256=files.sha256_file(src), stem="a_book", source="A/B.m4b", out=tmp_path / "out",
                     ckpt=tmp_path / "ckpt", work=tmp_path / "work", model_dir=tmp_path, batch_size=1, max_chunk_s=30)
    report = jobmod.run(job, fakes.FakeModel)
    assert len(report["chunks"]) >= 3 and abs(report["total_samples"] - len(pcm)) < 4096
    assert words_of(result(job)) == words_of(one_pass(pcm))
    assert result(job)["meta"]["container_duration_s"] == pytest.approx(100.0, abs=0.1)


@needs_ffmpeg
def test_the_samples_are_the_ones_todays_wav_holds(tmp_path):
    """Today: ffmpeg to a WAV. Here: ffmpeg to the same samples without the header."""
    src = m4b(tmp_path, fakes.samples(fakes.talk(20), 20), "-ar", "44100")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(src), "-ac", "1", "-ar", "16000", "-vn",
                    str(tmp_path / "today.wav")], check=True)
    audio.decode(src, tmp_path / "book.pcm")
    with wave.open(str(tmp_path / "today.wav"), "rb") as w:
        assert w.readframes(w.getnframes()) == (tmp_path / "book.pcm").read_bytes()


@needs_ffmpeg
def test_a_file_that_is_not_audio_fails_with_what_ffmpeg_said(tmp_path):
    bad = tmp_path / "book.m4b"
    bad.write_bytes(b"not audio at all" * 100)
    with pytest.raises(JobError) as e:
        audio.probe_duration(bad)
    assert e.value.exit_code == errors.EXIT_BAD and "Invalid data" in e.value.detail
    with pytest.raises(JobError) as e:
        audio.decode(bad, tmp_path / "x.pcm")
    assert e.value.code == "ffmpeg" and e.value.exit_code == errors.EXIT_BAD and "Invalid data" in e.value.detail


class FakeProc:
    def __init__(self, rc, said):
        self.rc, self.stderr, self.killed = rc, io.BytesIO(said), False

    def wait(self):
        return self.rc

    def kill(self):
        self.killed = True


@pytest.mark.parametrize("rc, said, code", [
    (1, b"corrupt packet", errors.EXIT_BAD), (-9, b"", errors.EXIT_RETRY), (1, b"av_interleaved_write: No space left on device", errors.EXIT_RETRY)])
def test_only_what_is_not_the_books_fault_is_tried_again(tmp_path, rc, said, code):
    with pytest.raises(JobError) as e:
        audio.decode(tmp_path / "a", tmp_path / "b", popen=lambda *a, **k: FakeProc(rc, said))
    assert e.value.exit_code == code and e.value.detail == said.decode()


def test_ffmpeg_is_ended_when_the_job_is_stopped(tmp_path):
    class Stops(io.BytesIO):
        def read1(self, n):
            raise errors.Stopped("SIGTERM")

    proc = FakeProc(0, b"")
    proc.stderr = Stops()
    with pytest.raises(errors.Stopped):
        audio.decode(tmp_path / "a", tmp_path / "b", popen=lambda *a, **k: proc)
    assert proc.killed


def test_a_very_talkative_ffmpeg_keeps_its_first_and_last_words(tmp_path):
    said = audio.decode(tmp_path / "a", tmp_path / "b", popen=lambda *a, **k: FakeProc(0, b"first" + b"x" * 10 ** 6 + b"last"))
    assert said.startswith("first") and said.endswith("last") and len(said.encode()) <= settings.STDERR_MAX


@pytest.mark.parametrize("out, want", [
    ("NVIDIA GeForce RTX 3080, 12288\n", "NVIDIA GeForce RTX 3080 (12 GB)"),
    ("NVIDIA GeForce RTX 4080 SUPER, 16376\n", "NVIDIA GeForce RTX 4080 SUPER (16 GB)"), ("", "unknown"), ("nonsense\n", "unknown")])
def test_the_card_is_asked_for_its_name(out, want):
    assert engine.gpu_name(lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=out)) == want


def test_no_nvidia_smi_means_unknown_and_not_a_failure():
    def missing(*a, **k):
        raise FileNotFoundError("nvidia-smi")

    assert engine.gpu_name(missing) == "unknown"
    assert engine.gpu_name(lambda *a, **k: types.SimpleNamespace(returncode=9, stdout="x, 1\n")) == "unknown"


def test_a_model_folder_that_would_need_the_network_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_MODEL_SHA256", raising=False)
    for name in engine.NEEDED:
        with pytest.raises(JobError) as e:
            engine.check_model(tmp_path)
        assert name in str(e.value) and e.value.exit_code == errors.EXIT_RETRY, "this machine's fault, not the book's"
        (tmp_path / name).write_bytes(b"x")
    assert engine.check_model(tmp_path) == files.sha256_bytes(b"x")
    monkeypatch.setenv("TRANSCRIBE_MODEL_SHA256", "0" * 64)
    with pytest.raises(JobError) as e:
        engine.check_model(tmp_path)
    assert e.value.exit_code == errors.EXIT_RETRY
    monkeypatch.setenv("TRANSCRIBE_MODEL_SHA256", files.sha256_bytes(b"x").upper())
    engine.check_model(tmp_path)


@pytest.fixture
def model_folder(tmp_path, monkeypatch):
    """A folder that holds a model, and the fake library in place of the real one."""
    monkeypatch.delenv("TRANSCRIBE_MODEL_SHA256", raising=False)
    for name in engine.NEEDED:
        (tmp_path / name).write_bytes(b"x")
    for name in ("faster_whisper", "faster_whisper.transcribe", "faster_whisper.vad", "ctranslate2"):
        monkeypatch.setitem(sys.modules, name, None)
    fakes.install()
    fakes.library()[0].LOADS.clear()
    return tmp_path


def test_the_model_is_loaded_offline_from_its_folder_with_todays_settings(model_folder, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    lib, vad = fakes.library()
    model = engine.FasterWhisper(model_folder)
    assert lib.LOADS == [((str(model_folder),), {"device": "cuda", "compute_type": "float16", "local_files_only": True})]
    assert model.weights == files.sha256_bytes(b"x")
    assert os.environ["HF_HUB_OFFLINE"] == "1" and model.version == "faster-whisper 1.2.1, ctranslate2 4.8.1"
    calls = []
    real = lib.BatchedInferencePipeline.transcribe
    monkeypatch.setattr(lib.BatchedInferencePipeline, "transcribe", lambda self, sound, **k: (calls.append(k), real(self, sound, **k))[1])
    pcm = fakes.samples(fakes.talk(60), 60)
    plan = model.plan(lambda a, b: floats_of(pcm)[a:b], len(pcm))
    list(model.transcribe(plan, windows.cut(plan, 8, 10 ** 9)[0], lambda a, b: floats_of(pcm)[a:b], 8, 0.0))
    assert [{k: v for k, v in c.items() if k != "batch_size"} for c in calls] == [settings.OPTIONS] * 2 and calls[1]["batch_size"] == 8


@pytest.mark.parametrize("version", ["1.2.0", "1.3.0"])
def test_another_version_of_the_library_is_refused(model_folder, version, monkeypatch):
    """The engine reaches into it; see its header."""
    monkeypatch.setattr(sys.modules["faster_whisper"], "__version__", version)
    with pytest.raises(JobError) as e:
        engine.FasterWhisper(model_folder)
    assert version in str(e.value) and e.value.exit_code == errors.EXIT_RETRY


def test_the_library_is_put_back_after_each_call_into_it():
    lib, vad = fakes.library()
    before = (lib.get_speech_timestamps, lib.collect_chunks, vad.get_vad_model)
    pcm = fakes.samples(fakes.talk(60), 60)
    in_chunks(pcm, 1, 1)
    assert (lib.get_speech_timestamps, lib.collect_chunks, vad.get_vad_model) == before

    def broken(a, b):
        raise OSError("disk")

    with pytest.raises(OSError):
        fakes.FakeModel().plan(broken, len(pcm))
    assert (lib.get_speech_timestamps, lib.collect_chunks, vad.get_vad_model) == before


def test_a_card_that_is_not_there_is_try_again(model_folder, monkeypatch):
    def no_card(*a, **k):
        raise RuntimeError("CUDA driver version is insufficient")

    monkeypatch.setattr(fakes.library()[0], "WhisperModel", no_card)
    with pytest.raises(JobError) as e:
        engine.FasterWhisper(model_folder)
    assert e.value.exit_code == errors.EXIT_RETRY


def test_the_library_path_is_set_once_and_kept_if_it_is_there(tmp_path, monkeypatch):
    for part in libs.PARTS:
        (tmp_path / "nvidia" / part / "lib").mkdir(parents=True)
    wanted = libs.dirs(tmp_path)
    assert len(wanted) == 3
    env = libs.with_path({"LD_LIBRARY_PATH": "/opt/x"}, wanted)
    assert env["LD_LIBRARY_PATH"] == ":".join([*wanted, "/opt/x"])
    assert libs.with_path(env, wanted) is None and libs.with_path({libs.MARK: "1"}, wanted) is None
    assert libs.with_path({}, []) is None
    monkeypatch.setattr(libs, "dirs", lambda: ["/wheels"])
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    started = []
    libs.ensure(["-m", "transcribe"], "win32", lambda *a: started.append(a))
    assert started == []
    libs.ensure(["-m", "transcribe", "--x"], "linux", lambda *a: started.append(a))
    (exe, argv, env), = started
    assert exe == sys.executable and argv == [sys.executable, "-m", "transcribe", "--x"] and env["LD_LIBRARY_PATH"] == "/wheels"


# ---------------------------------------------------------------------------
# The rule that judges a transcript
# ---------------------------------------------------------------------------


@pytest.fixture
def good():
    pcm = fakes.samples(fakes.talk(700), 700)
    return one_pass(pcm)


def _change(doc, path, value):
    *way, last = path
    for step in way:
        doc = doc[step]
    doc[last] = value


def test_a_good_transcript_passes(good):
    check.check(good)
    check.check(good, 700.4)


def shift_segment(doc, n, by):
    """Segment ``n`` and its words, ``by`` seconds earlier."""
    s = doc["segments"][n]
    s["start"] = round(s["start"] - by, 2)
    for w in s["words"]:
        w["s"], w["e"] = round(w["s"] - by, 2), round(w["e"] - by, 2)
    s["end"] = s["words"][-1]["e"]


def overlap(doc, n, seconds):
    shift_segment(doc, n, doc["segments"][n]["start"] - doc["segments"][n - 1]["end"] + seconds)


@pytest.mark.parametrize("seconds", [0.02, 0.3, 0.5, 0.83])
def test_segments_may_overlap_as_they_do_in_real_transcripts(good, seconds):
    """255 of the 1,160 real transcripts have it, up to 0.83 s (read 2026-12-01)."""
    overlap(good, 3, seconds)
    check.check(good)


def test_a_segment_may_start_before_the_one_before_it_does(good):
    """Six real transcripts have it: a first segment of a fraction of a second."""
    s = good["segments"][2]
    s["words"] = s["words"][-1:]
    s["start"] = s["words"][0]["s"]
    s["words"][0]["s"] = s["start"] = round(s["end"] - 0.2, 2)
    good["meta"]["n_words"] = sum(len(x["words"]) for x in good["segments"])
    overlap(good, 3, 0.7)
    assert good["segments"][3]["start"] < good["segments"][2]["start"]
    check.check(good)


@pytest.mark.parametrize("seconds", [0.2, 0.83, 5])
def test_inside_a_segment_words_do_not_go_back(good, seconds):
    """They do not in any of the 1,160."""
    words = good["segments"][3]["words"]
    words[2]["s"] = round(words[1]["s"] - seconds, 2)
    with pytest.raises(check.BadTranscript, match="word times"):
        check.check(good)


@pytest.mark.parametrize("seconds", [1.05, 5, 30])
def test_more_than_that_is_not_a_transcript(good, seconds):
    overlap(good, 3, seconds)
    with pytest.raises(check.BadTranscript, match="do not rise"):
        check.check(good)


def test_segments_shaped_as_the_model_shapes_them(good):
    """One a window: up to 30 s and a hundred words, punctuation in the words, a word of no
    length, times on hundredths, a window that begins inside the one before it."""
    segments, at = [], 0.14
    for n in range(24):
        words, t = [], at
        for i in range(90):
            words.append({"w": (" Word" if i % 7 else " \u201cWell,"), "s": round(t, 2), "e": round(t + (0 if i == 40 else 0.28), 2), "p": 0.912})
            t += 0.31
        segments.append({"id": n + 1, "start": words[0]["s"], "end": words[-1]["e"], "text": "".join(w["w"] for w in words), "words": words,
                         "avg_logprob": -0.1234, "no_speech_prob": 0.0, "compression_ratio": 1.623})
        at = round(words[-1]["e"] + (-0.3 if n % 5 == 2 else 0.9), 2)
    doc = {"meta": {**good["meta"], "container_duration_s": segments[-1]["end"] + 2, "audio_duration_s": segments[-1]["end"] + 2,
                    "transcribed_span_s": segments[-1]["end"], "n_segments": 24, "n_words": 24 * 90}, "segments": segments}
    check.check(json.loads(json.dumps(doc)))


@pytest.mark.parametrize("path, value, why", [
    (("meta", "source_m4b"), "C:\\Users\\x\\B.m4b", "library-relative"), (("meta", "source_m4b"), "/library/B.m4b", "library-relative"),
    (("meta", "model"), "large-v2", "meta.model"), (("meta", "compute_type"), "int8", "meta.compute_type"),
    (("meta", "transcribed_span_s"), 1.0, "span"), (("meta", "n_words"), 5, "counts other"), (("meta", "n_segments"), 5, "counts other"),
    (("meta", "container_duration_s"), 1400.0, "truncated"), (("meta", "container_duration_s"), 300.0, "longer than the book"),
    (("meta", "batch_size"), 0, "batch"), (("meta", "gpu"), "", "gpu"), (("meta", "wall_clock_s"), float("nan"), "not a number"),
    (("meta", "run_utc"), "yesterday", "run_utc"), (("segments", 3, "id"), 9, "carries the id"), (("segments", 3, "start"), 0.0, "do not rise"),
    (("segments", 3, "end"), 1.0, "do not rise"), (("segments", 3, "words", 1, "s"), 0.0, "do not rise"),
    (("segments", 3, "text"), None, "malformed"), (("segments", 3, "words"), None, "word list"), (("segments",), [], "no segments"),
    (("meta",), {}, "fields"),
])
def test_what_is_wrong_with_a_transcript_is_found_and_named(good, path, value, why):
    _change(good, path, value)
    with pytest.raises(check.BadTranscript, match=why):
        check.check(good)


@pytest.mark.parametrize("doc", [None, [], {}, {"meta": {}}, {"segments": [], "meta": {}}, "text"])
def test_what_is_not_a_transcript_at_all(doc):
    with pytest.raises(check.BadTranscript):
        check.check(doc)


def test_another_books_length_is_noticed(good):
    with pytest.raises(check.BadTranscript, match="long"):
        check.check(good, 705.0)


@pytest.mark.parametrize("keep", [0, 10 ** 6])
def test_an_implausible_number_of_words(good, keep):
    for s in good["segments"]:
        s["words"] = s["words"][:keep] if keep else []
    if keep:
        good["segments"][0]["words"] = [good["segments"][0]["words"][0]] * 20000
    good["meta"]["n_words"] = sum(len(s["words"]) for s in good["segments"])
    with pytest.raises(check.BadTranscript, match="plausible"):
        check.check(good)


def coverage(*parts, n=300, total=300):
    return {"total_samples": total, "windows": n, "chunks": [{"first": a, "last": b, "segments": 1} for a, b in parts]}


def test_a_chunk_that_is_missing_is_noticed_even_in_the_middle():
    meta = {"audio_duration_s": 300 / RATE, "n_segments": 3}
    check.check_coverage(coverage((0, 100), (100, 200), (200, 300)), meta)
    for bad in (coverage((0, 100), (200, 300)), coverage((0, 100), (100, 200)), coverage((100, 300)), coverage((0, 200), (100, 300)),
                coverage((0, 100), (100, 100), (100, 300)), coverage(), {}, None, {"chunks": [1]}):
        with pytest.raises(check.BadTranscript):
            check.check_coverage(bad, {**meta, "n_segments": len((bad or {}).get("chunks", []))})
    whole = coverage((0, 300))
    for other in ({"audio_duration_s": 1.0, "n_segments": 1}, {**meta, "n_segments": 2}):
        with pytest.raises(check.BadTranscript):
            check.check_coverage(whole, other)
    with pytest.raises(check.BadTranscript):
        check.check_coverage({**whole, "total_samples": None}, {**meta, "n_segments": 1})


# ---------------------------------------------------------------------------
# The image
# ---------------------------------------------------------------------------


def requirements():
    """``name -> (version, [sha256])`` as pip reads them."""
    text = (WORKER / "requirements.txt").read_text(encoding="utf-8").replace("\\\n", " ")
    out = {}
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            pin, *hashes = line.split()
            name, version = pin.split("==")
            out[name] = version, [h.removeprefix("--hash=sha256:") for h in hashes]
    return out


def test_every_package_is_pinned_to_one_exact_version_and_one_exact_file():
    pins = requirements()
    for name, (version, hashes) in pins.items():
        assert re.fullmatch(r"[0-9][0-9.]*", version) and len(hashes) == 1 and re.fullmatch("[0-9a-f]{64}", hashes[0]), name
    for name, version in {"faster-whisper": "1.2.1", "ctranslate2": "4.8.1", "av": "18.1.0", "onnxruntime": "1.29.0",
                          "tokenizers": "0.23.1", "numpy": "2.5.2", "huggingface_hub": "1.28.0", "nvidia-cublas-cu12": "12.9.2.10",
                          "nvidia-cudnn-cu12": "9.24.0.43", "nvidia-cuda-nvrtc-cu12": "12.9.86"}.items():
        assert pins[name][0] == version
    assert "torch" not in pins and engine.LIBRARY == pins["faster-whisper"][0]


def dockerfile(name="Dockerfile"):
    """Its instructions, one a line."""
    text = (WORKER / name).read_text(encoding="utf-8")
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return [line.strip() for line in text.replace("\\\n", " ").splitlines() if line.strip()]


def test_the_image_is_offline_unprivileged_and_knows_its_libraries():
    text = "\n".join(dockerfile())
    assert "HF_HUB_OFFLINE=1" in text and "USER worker" in text and "--no-deps" in text
    assert all(f"${{CUDA_WHEELS}}/{part}/lib" in text for part in libs.PARTS)
    assert not re.search(r"(?i)password|token=|secret|\d+\.\d+\.\d+\.\d+", text)


def test_the_image_is_made_of_exact_things():
    text = "\n".join(dockerfile())
    assert re.search(r"^FROM python:3\.12-slim-trixie@sha256:[0-9a-f]{64}$", text, re.M) and text.count("FROM ") == 1
    assert "--require-hashes" in text and "--only-binary :all:" in text
    assert 'python -c "import faster_whisper, ctranslate2, onnxruntime, av, tokenizers; assert ' in text


@pytest.mark.parametrize("name, folder", [("Dockerfile", "/opt/worker"), ("Dockerfile.ready-worker", "/opt/jobq")])
def test_the_image_can_read_its_own_files_whatever_the_checkouts_modes_were(name, folder):
    """Made from a checkout with a tight umask, it could not."""
    lines = dockerfile(name)
    copied = [i for i, line in enumerate(lines) if line.startswith("COPY ") and f" {folder}/" in line]
    opened = [i for i, line in enumerate(lines) if f"chmod -R a+rX {folder}" in line]
    users = [i for i, line in enumerate(lines) if line.startswith("USER ") and line != "USER 0"]
    assert copied and opened and max(copied) < min(opened) < min(users)


def test_the_ready_worker_is_not_in_this_repository():
    lines = dockerfile("Dockerfile.ready-worker")
    assert "COPY --from=jobq jobq_client /opt/jobq/jobq_client" in lines and "FROM ${BASE}" in lines
    assert any("env -i PATH=/usr/local/bin:/usr/bin:/bin python -m transcribe --help" in line for line in lines), "tried as a job will start it"
    assert not list(ROOT.glob("**/jobq_client"))
