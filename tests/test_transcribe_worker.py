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
from worker.transcribe import assemble, audio, check, cli, engine, errors, files, job as jobmod, libs, settings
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


def plan_of(pcm, max_s=60, search_s=10, overlap_s=2):
    model = fakes.FakeModel()
    floats = pcm.astype(np.float32) / 32768.0
    return audio.plan(len(pcm), lambda a, b: floats[a:b], model.speech, max_s, search_s, overlap_s), floats


def transcript(pcm, chunks, floats):
    results = []
    for c in chunks:
        segs, wall = engine.run_chunk(fakes.FakeModel(), floats[c.start:c.end], 8)
        results.append({"segments": segs, "wall_s": 1.0})
    return assemble.build(chunks, results, source="A/B.m4b", batch_size=8, gpu="unknown",
                          container_s=len(pcm) / RATE, total_samples=len(pcm))


def words_of(doc):
    return [(w["w"], w["s"], w["e"], w["p"]) for s in doc["segments"] for w in s["words"]]


def one_pass(pcm):
    floats = pcm.astype(np.float32) / 32768.0
    return transcript(pcm, [audio.Chunk(0, 0, len(pcm), 0, len(pcm))], floats)


@pytest.fixture
def book(tmp_path, monkeypatch):
    """A job on a 200 s "book" of raw samples: five chunks, cut in silence."""
    pcm = fakes.samples(fakes.talk(200), 200)
    src = tmp_path / "in" / "book.m4b"
    src.parent.mkdir()
    src.write_bytes(pcm.tobytes())
    monkeypatch.setattr(audio, "probe_duration", lambda p: len(pcm) / RATE)
    monkeypatch.setattr(audio, "decode", lambda s, d: (shutil.copyfile(s, d), "ffmpeg said this")[1])
    monkeypatch.setattr(engine, "gpu_name", lambda: "NVIDIA GeForce RTX 3080 (12 GB)")
    return jobmod.Job(input=src, sha256=files.sha256_file(src), stem="a_book", source="Some Author/A Book.m4b",
                      out=tmp_path / "out", ckpt=tmp_path / "ckpt", work=tmp_path / "work", model_dir=tmp_path,
                      max_chunk_s=50, search_s=10, overlap_s=2)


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


def test_one_chunk_is_byte_for_byte_what_todays_worker_writes(tmp_path, monkeypatch):
    """Today's worker, as it is in the script, run on the same fake model."""
    pcm = fakes.samples(fakes.talk(100), 100)
    stub = types.ModuleType("faster_whisper")

    class Pipe:
        def __init__(self, model):
            pass

        def transcribe(self, wav, language, batch_size, word_timestamps, vad_filter):
            return fakes.FakeModel().transcribe(pcm.astype(np.float32) / 32768.0, batch_size), types.SimpleNamespace(duration=100.0)

    stub.WhisperModel, stub.BatchedInferencePipeline = (lambda *a, **k: None), Pipe
    monkeypatch.setitem(sys.modules, "faster_whisper", stub)
    monkeypatch.setattr(sys, "argv", ["w", "x.wav", "A/B.m4b", str(tmp_path / "t.json"), str(tmp_path / "t.txt"), "100.000", "8",
                                      settings.MODEL, settings.COMPUTE_TYPE])
    with contextlib.redirect_stdout(io.StringIO()):
        exec(compile(todays_worker(), "today", "exec"), {"__name__": "today"})
    today = json.loads((tmp_path / "t.json").read_text(encoding="utf-8"))
    mine = one_pass(pcm)
    assert list(mine) == list(today) and list(mine["meta"]) == list(today["meta"]) == list(check.META_KEYS)
    for doc in (today, mine):
        for key in ("gpu", "wall_clock_s", "realtime_factor", "run_utc"):
            doc["meta"][key] = "x"
    assert json.dumps(mine, ensure_ascii=False) == json.dumps(today, ensure_ascii=False)
    assert check.render_txt(mine["segments"]) == (tmp_path / "t.txt").read_text(encoding="utf-8")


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
# Cutting
# ---------------------------------------------------------------------------


def test_a_book_shorter_than_a_chunk_is_not_cut():
    pcm = fakes.samples(fakes.talk(40), 40)
    chunks, _ = plan_of(pcm)
    assert [c.to_dict() for c in chunks] == [{"index": 0, "start": 0, "end": len(pcm), "own_from": 0, "own_to": len(pcm)}]


def test_cuts_lie_in_silence_on_whole_hundredths_and_leave_no_hole():
    pcm = fakes.samples(fakes.talk(300), 300)
    chunks, floats = plan_of(pcm)
    assert len(chunks) >= 5 and chunks[0].own_from == 0 and chunks[-1].own_to == len(pcm)
    for left, right in zip(chunks, chunks[1:]):
        assert left.end == left.own_to == right.own_from == right.start
        assert right.start % settings.GRID == 0
        assert not floats[right.start - 1600:right.start + 1600].any(), "a tenth of a second on both sides is silent"
    assert all(c.end - c.start <= 60 * RATE for c in chunks)


def test_the_longest_silence_of_the_window_is_taken():
    for words, want in (([(1, 0, 51), (2, 52.5, 54), (3, 57.0, 100)], 55.5), ([(1, 0, 51), (2, 54, 55), (3, 56.5, 100)], 52.5)):
        chunks, _ = plan_of(fakes.samples(words, 100))
        assert chunks[0].end == int(want * RATE)


def test_without_a_silence_the_cut_is_fixed_and_both_sides_hear_it():
    chunks, _ = plan_of(fakes.samples(fakes.talk(200, pause_s=0.05), 200))
    assert len(chunks) > 3
    for left, right in zip(chunks, chunks[1:]):
        assert left.own_to == right.own_from == left.end - 2 * RATE == right.start + 2 * RATE
    assert chunks[0].own_from == 0 and chunks[-1].own_to == 200 * RATE
    assert all(c.end - c.start <= 60 * RATE for c in chunks)


def test_lengths_that_do_not_fit_together_are_refused():
    with pytest.raises(JobError) as e:
        plan_of(fakes.samples(fakes.talk(200), 200), max_s=10, search_s=8, overlap_s=2)
    assert e.value.exit_code == errors.EXIT_USAGE


def test_the_real_lengths_fit_together_and_bound_memory():
    assert settings.MAX_CHUNK_S <= 3600 and settings.MAX_CHUNK_S - settings.SEARCH_S > 2 * settings.OVERLAP_S
    loads = []
    total = 10 * 3600 * RATE

    def load(a, b):
        loads.append(b - a)
        return np.zeros(1, dtype=np.float32)

    chunks = audio.plan(total, load, lambda a, pad: [{"start": 0, "end": settings.SEARCH_S * RATE}])
    assert max(loads) == settings.SEARCH_S * RATE and max(c.end - c.start for c in chunks) == settings.MAX_CHUNK_S * RATE
    assert len(chunks) < 2000 / 85 * 10, "an 85 h book stays inside the queue's 2,000 checkpoint files"


# ---------------------------------------------------------------------------
# Putting together
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pause_s", [1.2, 0.9, 0.6])
@pytest.mark.parametrize("lengths", [(60, 10, 2), (20, 6, 2), (33.33, 7.77, 1.11)])
def test_chunks_put_together_equal_one_pass(pause_s, lengths):
    pcm = fakes.samples(fakes.talk(200, pause_s=pause_s), 200)
    chunks, floats = plan_of(pcm, *lengths)
    assert len(chunks) > 3
    whole, parts = one_pass(pcm), transcript(pcm, chunks, floats)
    assert parts["segments"] == whole["segments"]
    assert [s["id"] for s in parts["segments"]] == list(range(1, len(whole["segments"]) + 1))
    for key in ("transcribed_span_s", "audio_duration_s", "n_segments", "n_words"):
        assert parts["meta"][key] == whole["meta"][key]


def test_beside_a_fixed_cut_no_word_is_lost_and_none_is_there_twice():
    """The segments differ there, and must: the model was stopped in mid-sentence."""
    pcm = fakes.samples(fakes.talk(200, pause_s=0.05), 200)
    chunks, floats = plan_of(pcm)
    assert any(c.end != c.own_to for c in chunks)
    whole, parts = one_pass(pcm), transcript(pcm, chunks, floats)
    assert words_of(parts) == words_of(whole)
    check._check_segments(parts["segments"])
    for s in parts["segments"]:
        assert s["text"] == "".join(w["w"] for w in s["words"]) and (s["start"], s["end"]) == (s["words"][0]["s"], s["words"][-1]["e"])


def seg(start, end, words=(), text="x"):
    return {"start": start, "end": end, "text": text, "words": [{"w": f" {i}", "s": a, "e": b, "p": 1.0} for i, (a, b) in enumerate(words)],
            "avg_logprob": 0.0, "no_speech_prob": 0.0, "compression_ratio": 1.0}


def test_a_word_timed_past_a_silent_cut_is_pulled_back_not_dropped():
    two = [audio.Chunk(0, 0, 160000, 0, 160000), audio.Chunk(1, 160000, 320000, 160000, 320000)]
    out = assemble.merge(two, [{"segments": [seg(9, 10.6, [(9, 9.5), (10.1, 10.6)])]}, {"segments": [seg(0.5, 1, [(0.5, 1)])]}])
    assert [(w["s"], w["e"]) for w in out[0]["words"]] == [(9, 9.5), (10, 10)] and out[0]["end"] == 10
    assert out[1]["start"] == 10.5


def test_two_passes_that_place_the_seam_differently_still_give_rising_times():
    two = [audio.Chunk(0, 0, 192000, 0, 160000), audio.Chunk(1, 128000, 320000, 160000, 320000)]
    out = assemble.merge(two, [{"segments": [seg(9, 10.4, [(9, 9.5), (9.5, 10.4)])]}, {"segments": [seg(1.9, 3, [(1.9, 2.2), (2.2, 3)])]}])
    assert [(s["start"], s["end"]) for s in out] == [(9, 10.4), (10.4, 11)]
    assert [(w["s"], w["e"]) for w in out[1]["words"]] == [(10.4, 10.4), (10.4, 11)]


def test_a_segment_without_words_belongs_to_the_side_its_middle_is_on():
    two = [audio.Chunk(0, 0, 192000, 0, 160000), audio.Chunk(1, 128000, 320000, 160000, 320000)]
    out = assemble.merge(two, [{"segments": [seg(8, 10), seg(10.5, 11.5)]}, {"segments": [seg(0, 2), seg(2.5, 3.5)]}])
    assert [(s["start"], s["end"]) for s in out] == [(8, 10), (10.5, 11.5)]


def test_the_books_own_ends_are_left_as_the_model_gave_them():
    one = [audio.Chunk(0, 0, 160000, 0, 160000)]
    assert assemble.merge(one, [{"segments": [seg(9, 10.4, [(9, 10.4)])]}])[0]["end"] == 10.4


# ---------------------------------------------------------------------------
# A whole job
# ---------------------------------------------------------------------------


def test_a_job_leaves_its_three_files_and_nothing_else(book):
    report = jobmod.run(book, fakes.FakeModel)
    assert sorted(p.name for p in book.out.iterdir()) == ["a_book.json", "a_book.txt", settings.REPORT_NAME]
    assert list(book.work.iterdir()) == [], "the decoded audio is gone"
    doc = result(book)
    pcm = np.frombuffer(book.input.read_bytes(), dtype=np.int16)
    assert doc["segments"] == one_pass(pcm)["segments"] and len(report["chunks"]) == 5
    meta = doc["meta"]
    assert meta["source_m4b"] == "Some Author/A Book.m4b" and meta["gpu"] == "NVIDIA GeForce RTX 3080 (12 GB)"
    assert meta["batch_size"] == 8 and meta["container_duration_s"] == meta["audio_duration_s"] == 200.0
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
        def transcribe(self, sound, batch_size):
            yield from list(super().transcribe(sound, batch_size))[:2 if len(self.heard) < 5 else 1]

    class Silent(fakes.FakeModel):
        def transcribe(self, sound, batch_size):
            return iter(())

    for bad in (Half, Silent):
        with pytest.raises(JobError) as e:
            jobmod.run(book, bad)
        assert e.value.code == "bad_result" and e.value.exit_code == errors.EXIT_BAD and e.value.detail == "ffmpeg said this"
        assert not book.out.exists()
        shutil.rmtree(book.ckpt)


def test_only_one_chunk_is_in_memory_at_a_time(book, monkeypatch):
    loaded, real = [], audio.read_samples
    monkeypatch.setattr(audio, "read_samples", lambda pcm, a, b: (loaded.append(b - a), real(pcm, a, b))[1])
    jobmod.run(book, fakes.FakeModel)
    assert max(loaded) <= 50 * RATE < 200 * RATE


# ---------------------------------------------------------------------------
# Checkpoint and resume
# ---------------------------------------------------------------------------


class Dies(fakes.FakeModel):
    """Gives up in the middle of chunk ``at``."""
    at = 2

    def transcribe(self, sound, batch_size):
        mine = len(self.heard)
        for n, s in enumerate(super().transcribe(sound, batch_size)):
            if mine == self.at and n == 1:
                raise RuntimeError("CUDA failed with error out of memory")
            yield s


def test_a_killed_job_goes_on_at_the_chunk_it_died_in_and_ends_the_same(book):
    with pytest.raises(JobError) as e:
        jobmod.run(book, Dies)
    assert e.value.exit_code == errors.EXIT_RETRY and "batch 8 may be too large" in str(e.value)
    assert sorted(p.name for p in book.ckpt.iterdir()) == ["chunk-00000.json", "chunk-00001.json", "plan.json"]
    model = fakes.FakeModel()
    report = jobmod.run(book, lambda d: model)
    assert len(model.heard) == 3 and report["chunks_reused"] == 2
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
    assert len(model.heard) == 4 and report["chunks_reused"] == 1
    pcm = np.frombuffer(book.input.read_bytes(), dtype=np.int16)
    assert result(book)["segments"] == one_pass(pcm)["segments"]


@pytest.mark.parametrize("change", [{"batch_size": 4}, {"max_chunk_s": 45}, {"overlap_s": 3}])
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


def test_a_checkpoint_of_another_model_version_is_not_used(book):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)

    class Newer(fakes.FakeModel):
        version = "fake 2"

    assert jobmod.run(book, Newer)["chunks_reused"] == 0


def test_a_damaged_plan_starts_the_book_again(book):
    with pytest.raises(JobError):
        jobmod.run(book, Dies)
    plan = book.ckpt / "plan.json"
    doc = json.loads(plan.read_text(encoding="utf-8"))
    doc["chunks"][1]["end"] += 160
    plan.write_text(json.dumps(doc), encoding="utf-8")
    assert jobmod.run(book, fakes.FakeModel)["chunks_reused"] == 0


def test_every_checkpoint_name_is_one_the_queue_accepts(book):
    """The queue's rule for a path in a checkpoint or a result."""
    jobmod.run(jobmod.Job(**{**book.__dict__, "handshake": True}), fakes.FakeModel)
    name = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
    for path in (*book.ckpt.iterdir(), *book.out.iterdir()):
        assert path.name == COMMIT or name.fullmatch(path.name)


def test_the_folder_is_left_alone_between_commit_and_its_removal(tmp_path):
    ckpt = Checkpoint(tmp_path, handshake=True)
    chunks = [audio.Chunk(i, i, i + 1, i, i + 1) for i in range(4)]
    ckpt.start({"a": 1}, chunks)
    assert not (tmp_path / COMMIT).exists()
    ckpt.save(chunks[0], [], 1.0)
    assert (tmp_path / COMMIT).exists()
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    ckpt.save(chunks[1], [], 1.0)
    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()} == before, "the worker may be uploading it"
    (tmp_path / COMMIT).unlink()
    ckpt.save(chunks[2], [], 1.0)
    assert (tmp_path / COMMIT).exists() and all(ckpt.done(c) for c in chunks[:3]), "the one that waited went with it"


def test_commit_comes_after_the_files_it_stands_for(tmp_path, monkeypatch):
    from worker.transcribe import checkpoint as cp

    ckpt = Checkpoint(tmp_path, handshake=True)
    chunks = [audio.Chunk(0, 0, 1, 0, 1)]
    ckpt.start({}, chunks)

    def no_room(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cp, "write_atomic", no_room)
    with pytest.raises(OSError):
        ckpt.save(chunks[0], [], 1.0)
    assert not (tmp_path / COMMIT).exists()


def test_by_hand_there_is_no_commit_file_to_wait_for(book):
    jobmod.run(book, fakes.FakeModel)
    assert not (book.ckpt / COMMIT).exists() and len(list(book.ckpt.glob("chunk-*.json"))) == 5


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
                "JOBQ_CKPT": str(self.ckpt), "TRANSCRIBE_WORK_DIR": str(self.dir / "work"), "FAKE_MAX_CHUNK_S": "50",
                "FAKE_SEARCH_S": "10", "FAKE_OVERLAP_S": "2", "FAKE_MARK": str(self.dir / "mark"), "PYTHONIOENCODING": "utf-8", **env}
        return subprocess.Popen([sys.executable, str(ROOT / "tests" / "_transcribe_fakes.py"), *argv], env=full, cwd=str(ROOT),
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
    rc, out, err = cmd.run("--batch-size", "8")
    assert rc == 0, err
    lines = [line for line in out.splitlines() if line.startswith("JOBQ_PROGRESS ")]
    pcts = [float(line.split()[1]) for line in lines]
    assert pcts == sorted(pcts) and pcts[0] == 0 and pcts[-1] == 100 and len(pcts) == 6
    doc = json.loads((cmd.out / "a_book.json").read_text(encoding="utf-8"))
    assert doc["segments"] == one_pass(cmd.pcm)["segments"]
    assert not (cmd.out / cli.FAILURE_LOG).exists()


def test_a_kill_in_the_middle_of_a_chunk_costs_that_chunk_only(tmp_path):
    cmd = Command(tmp_path)
    proc = cmd.start(FAKE_HANG="2,3", FAKE_SLOW="0.05")
    cmd.until_marked(proc)
    proc.kill()
    proc.communicate()
    assert sorted(p.name for p in cmd.ckpt.glob("chunk-*")) == ["chunk-00000.json", "chunk-00001.json"]
    assert list(cmd.out.iterdir()) == []
    rc, out, err = cmd.run()
    assert rc == 0, err
    assert "DONE 5 chunks, 2 from an earlier attempt" in out
    doc = json.loads((cmd.out / "a_book.json").read_text(encoding="utf-8"))
    assert doc["segments"] == one_pass(cmd.pcm)["segments"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to send")
def test_sigterm_ends_it_at_once_as_try_again(tmp_path):
    cmd = Command(tmp_path)
    proc = cmd.start(FAKE_HANG="2,3", FAKE_SLOW="0.05")
    cmd.until_marked(proc)
    t = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=10)
    assert time.monotonic() - t < 5 and proc.returncode == 75 and b"STOPPED by SIGTERM" in err
    assert len(list(cmd.ckpt.glob("chunk-*.json"))) == 2 and list((tmp_path / "work").iterdir()) == []


def test_a_stop_keeps_what_is_finished(book, monkeypatch):
    class StoppedInChunk2(fakes.FakeModel):
        def transcribe(self, sound, batch_size):
            if len(self.heard) == 2:
                raise errors.Stopped("SIGTERM")
            return super().transcribe(sound, batch_size)

    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], StoppedInChunk2) == errors.EXIT_RETRY
    assert len(list(book.ckpt.glob("chunk-*.json"))) == 2 and list(book.work.iterdir()) == []
    assert not (book.out / cli.FAILURE_LOG).exists()


def test_a_stop_goes_through_a_library_that_catches_everything(book, monkeypatch):
    class Swallows(fakes.FakeModel):
        def transcribe(self, sound, batch_size):
            try:
                raise errors.Stopped("SIGTERM")
            except Exception:
                return super().transcribe(sound, batch_size)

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


@pytest.mark.parametrize("change", [
    {"payload": {**settings.MADE_WITH, "stem": "../x", "source": "A/B.m4b"}}, {"payload": {**settings.MADE_WITH, "stem": "a", "source": "C:\\books\\B.m4b"}},
    {"payload": {**settings.MADE_WITH, "stem": "a", "source": "/library/B.m4b"}}, {"payload": {**settings.MADE_WITH, "stem": "a", "source": "A/../B.m4b"}},
    {"payload": {"stem": "a"}},
    {"payload": {"stem": "a", "source": "A/B.m4b"}},
    {"payload": None}, {"inputs": []}, {"payload": {**settings.MADE_WITH, "stem": "A Book", "source": "A/B.m4b"}},
])
def test_a_job_file_that_is_not_right_is_refused_before_the_book_is_touched(tmp_path, change, monkeypatch, capsys):
    doc = json.loads(fakes.job_file(tmp_path, sha256="0" * 64, size=1).read_text(encoding="utf-8"))
    (tmp_path / "job.txt").write_text(json.dumps({**doc, **change}), encoding="utf-8")
    for name, value in {"JOBQ_JOB": tmp_path / "job.txt", "JOBQ_INPUTS": tmp_path, "JOBQ_OUT": tmp_path / "o", "JOBQ_CKPT": tmp_path / "c"}.items():
        monkeypatch.setenv(name, str(value))
    assert cli.main([], lambda d: pytest.fail("the model was loaded")) == errors.EXIT_USAGE
    assert not (tmp_path / "c").exists()


@pytest.mark.parametrize("change", [{"model": "large-v2"}, {"compute_type": "int8"}, {"language": "de"}, {"max_chunk_s": 60}])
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
        def speech(self, *a):
            raise ZeroDivisionError("oops")

    monkeypatch.setattr(cli, "make_job", lambda argv: book)
    assert cli.main([], Broken) == 75
    err = capsys.readouterr().err
    assert "in speech" in err and "TRANSCRIBE FAILED unexpected: ZeroDivisionError: oops" in err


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
                     ckpt=tmp_path / "ckpt", work=tmp_path / "work", model_dir=tmp_path, max_chunk_s=30, search_s=8, overlap_s=2)
    report = jobmod.run(job, fakes.FakeModel)
    assert len(report["chunks"]) >= 4 and abs(report["total_samples"] - len(pcm)) < 4096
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
        assert name in str(e.value) and e.value.exit_code == errors.EXIT_USAGE
        (tmp_path / name).write_bytes(b"x")
    engine.check_model(tmp_path)
    monkeypatch.setenv("TRANSCRIBE_MODEL_SHA256", "0" * 64)
    with pytest.raises(JobError):
        engine.check_model(tmp_path)
    monkeypatch.setenv("TRANSCRIBE_MODEL_SHA256", files.sha256_bytes(b"x").upper())
    engine.check_model(tmp_path)


def fake_library(monkeypatch, model):
    lib, ct, vad = types.ModuleType("faster_whisper"), types.ModuleType("ctranslate2"), types.ModuleType("faster_whisper.vad")
    lib.__version__, ct.__version__ = "1.2.1", "4.8.1"
    lib.WhisperModel, lib.vad = model, vad
    lib.BatchedInferencePipeline = lambda model: types.SimpleNamespace(
        transcribe=lambda sound, **kw: (seen.append(kw), ([], None))[1])
    vad.VadOptions = lambda **kw: kw
    vad.get_speech_timestamps = lambda sound, options: [options]
    seen = []
    monkeypatch.setitem(sys.modules, "faster_whisper", lib)
    monkeypatch.setitem(sys.modules, "ctranslate2", ct)
    return seen


def test_the_model_is_loaded_offline_from_its_folder_with_todays_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_MODEL_SHA256", raising=False)
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    for name in engine.NEEDED:
        (tmp_path / name).write_bytes(b"x")
    loads = []
    seen = fake_library(monkeypatch, lambda *a, **k: loads.append((a, k)))
    model = engine.FasterWhisper(tmp_path)
    assert loads == [((str(tmp_path),), {"device": "cuda", "compute_type": "float16", "local_files_only": True})]
    assert os.environ["HF_HUB_OFFLINE"] == "1" and model.version == "faster-whisper 1.2.1, ctranslate2 4.8.1"
    model.transcribe("sound", 8)
    assert seen == [{"batch_size": 8, "language": "en", "word_timestamps": True, "vad_filter": True}]
    assert model.speech("sound", 400) == [{"max_speech_duration_s": 30, "min_silence_duration_ms": 160, "speech_pad_ms": 400}]


def test_a_card_that_is_not_there_is_try_again(tmp_path, monkeypatch):
    monkeypatch.delenv("TRANSCRIBE_MODEL_SHA256", raising=False)
    for name in engine.NEEDED:
        (tmp_path / name).write_bytes(b"x")

    def no_card(*a, **k):
        raise RuntimeError("CUDA driver version is insufficient")

    fake_library(monkeypatch, no_card)
    with pytest.raises(JobError) as e:
        engine.FasterWhisper(tmp_path)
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


def coverage(*parts, total=300):
    return {"total_samples": total, "chunks": [{"own_from": a, "own_to": b, "segments": 1} for a, b in parts]}


def test_a_chunk_that_is_missing_is_noticed_even_in_the_middle():
    meta = {"audio_duration_s": 300 / RATE}
    check.check_coverage(coverage((0, 100), (100, 200), (200, 300)), meta)
    for bad in (coverage((0, 100), (200, 300)), coverage((0, 100), (100, 200)), coverage((100, 300)), coverage((0, 200), (100, 300)),
                coverage(), {}, None, {"chunks": [1]}):
        with pytest.raises(check.BadTranscript):
            check.check_coverage(bad, meta)
    with pytest.raises(check.BadTranscript):
        check.check_coverage(coverage((0, 300)), {"audio_duration_s": 1.0})


# ---------------------------------------------------------------------------
# The image
# ---------------------------------------------------------------------------


def test_every_package_is_pinned_to_one_exact_version():
    pins = dict(line.split("==") for line in (WORKER / "requirements.txt").read_text(encoding="utf-8").splitlines()
                if line and not line.startswith("#"))
    assert all(re.fullmatch(r"[0-9][0-9.]*", v) for v in pins.values())
    for name, version in {"faster-whisper": "1.2.1", "ctranslate2": "4.8.1", "av": "18.1.0", "onnxruntime": "1.29.0",
                          "tokenizers": "0.23.1", "numpy": "2.5.2", "huggingface_hub": "1.28.0", "nvidia-cublas-cu12": "12.9.2.10",
                          "nvidia-cudnn-cu12": "9.24.0.43", "nvidia-cuda-nvrtc-cu12": "12.9.86"}.items():
        assert pins[name] == version
    assert "torch" not in pins


def test_the_image_is_offline_unprivileged_and_knows_its_libraries():
    text = (WORKER / "Dockerfile").read_text(encoding="utf-8")
    assert "HF_HUB_OFFLINE=1" in text and "USER worker" in text and "--no-deps" in text
    assert all(f"${{CUDA_WHEELS}}/{part}/lib" in text for part in libs.PARTS)
    assert not re.search(r"(?i)password|token=|secret|\d+\.\d+\.\d+\.\d+", text)
