"""The coordinator (app/tools/transcription_jobs.py): which book becomes a job, what is
believed of a result, and what happens when any step of it is cut off.

The queue is in this process (_fake_jobq), the books are sound a fake model can read
(_transcribe_fakes), and the steps that would reach the cloud are recorded. The world
below points every path at a temp folder, and checks that it did.
"""

import csv
import json
import os
import sys
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core import active_writer, file_lock, ingest_control, ingest_pack, ingest_queue, ingest_transcripts, jobq, library_guard, run_mode
from app.core.ingest_control import PHOENIX, ControlState
from app.core.review_join import book_id_from_title
from app.tools import ingest_books
from app.tools import transcription_jobs as tj
from scripts import archive_audio_r2
from tests import _fake_jobq as fq
from tests import _transcribe_fakes as fakes
from worker.transcribe import check, settings
from worker.transcribe import audio as worker_audio
from worker.transcribe.files import sha256_bytes

pytest.importorskip("numpy")
ROOT = Path(__file__).resolve().parents[1]
NIGHT = datetime(2026, 12, 2, 2, 0, tzinfo=PHOENIX)
DAY = datetime(2026, 12, 2, 13, 0, tzinfo=PHOENIX)
SECONDS = 120
FAKE_ENV = {"TRANSCRIBE_MAX_CHUNK_S": "40"}


class World:
    """A library, its records and a queue, all in one temp folder."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.mp = tmp_path, monkeypatch
        self.lib, self.site, self.tr, self.out = (tmp_path / n for n in ("library", "site", "training", "output"))
        self.transcripts = self.tr / "transcripts"
        for d in (self.lib, self.site, self.transcripts, self.out):
            d.mkdir(parents=True)
        self.control, self.rows, self.ebooks, self.uploads = ControlState(), [], [], []
        self.queue = fq.Queue({"audiobooks": self.lib})
        monkeypatch.setattr(ingest_queue, "SITE", self.site)
        for module in (ingest_queue, ingest_books):
            monkeypatch.setattr(module, "TRANSCRIPTS_DIR", self.transcripts)
            monkeypatch.setattr(module, "STATE_PATH", self.tr / "ingest_state.json")
            monkeypatch.setattr(module, "PACKS_DIR", self.tr / "packs")
            monkeypatch.setattr(module, "RECEIPTS_DIR", self.tr / "receipts")
        for module, name, value in (
                (ingest_books, "LOCK_PATH", self.out / "ingest_books.lock"), (ingest_books, "_transcript_index", None),
                (tj, "ROOT_DIR", self.lib), (tj, "MEMO_PATH", self.out / "memo.json"), (tj, "REPORT_PATH", self.out / "report.json"),
                (tj, "LOCK_PATH", self.out / "jobs.lock"), (archive_audio_r2, "MANIFEST_PATH", self.out / "archive.json"),
                (library_guard, "check", lambda root=None: None), (ingest_queue, "count_reviews_by_book_id", lambda: {}),
                (ingest_control, "read_control", lambda: self.control), (ingest_control, "recent_realtime_factors", lambda *a, **k: []),
                (ingest_books, "upload_pack", self._pack), (ingest_pack, "r2_put", lambda key, path: self.uploads.append(key)),
                (ingest_books, "load_transcript_ledger", dict), (ingest_books, "save_transcript_ledger", lambda led: None),
                (ingest_books, "upload_transcript", self._backup)):
            monkeypatch.setattr(module, name, value)
        for name in ("TRANSCRIPTION_OUTSIDE_WINDOW", "TRANSCRIPTION_MAX_OPEN", "TRANSCRIPTION_MAX_BACKLOG", "TRANSCRIPTION_SOURCE_ROOT",
                     "TRANSCRIPTION_RAM_MB", "TRANSCRIPTION_VRAM_MB", "TRANSCRIPTION_CPUS"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("TRANSCRIPTION_MODEL_SHA256", fakes.WEIGHTS)
        monkeypatch.delenv("TRANSCRIPTION_MAX_FAILED", raising=False)
        monkeypatch.setenv("TRANSCRIPTION_WORKER_COMMIT", "a" * 40)
        monkeypatch.setenv("TRANSCRIPTION_WORKER_DIGEST", "sha256:" + "b" * 64)
        monkeypatch.setenv("TRANSCRIPTION_JOBS_ENABLED", "on")
        monkeypatch.setenv("ESTATE_TRAINING_ROOT", str(self.tr))
        # One window a batch, so that a book of two minutes is several chunks.
        monkeypatch.setenv("TRANSCRIPTION_BATCH_SIZE", "1")
        (tmp_path / "token").write_text(fq.SUBMITTER + "\n", encoding="ascii")
        monkeypatch.setenv("TRANSCRIPTION_QUEUE_URL", self.queue.url)
        monkeypatch.setenv("TRANSCRIPTION_QUEUE_TOKEN_FILE", str(tmp_path / "token"))
        self.state({"an-old-book": {"status": "done"}})
        (self.site / "chapters.json").write_text("{}", encoding="utf-8")
        self.ebook("An Unrelated Ebook")
        self.pack_error = None
        self.walks, self.probes = 0, 0
        real_walk = tj.Tick.library

        def library(tick):
            self.walks += tick._files is None
            return real_walk(tick)

        def probe(path):
            self.probes += 1
            return Path(path).stat().st_size / 2 / fakes.RATE

        monkeypatch.setattr(tj.Tick, "library", library)
        monkeypatch.setattr(worker_audio, "probe_duration", probe)

    def _pack(self, gz, book_id):
        if self.pack_error:
            raise self.pack_error
        self.uploads.append(f"text/{book_id}.json.gz")
        return self.uploads[-1]

    def _backup(self, path, ledger):
        self.uploads.append(f"transcripts/{path.stem}.json.gz")
        return {"status": "uploaded", "key": self.uploads[-1], "gz_bytes": 1}

    # -- records
    def book(self, title, seconds=SECONDS, *, file=None):
        """A catalogue row and its file."""
        name = file or title
        self.rows.append({"title": title, "author": "An Author", "duration_hhmm": "1:00", "cover_href": f"covers/An Author/{name}.jpg"})
        with open(self.site / "catalog.csv", "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, ["title", "author", "duration_hhmm", "cover_href"])
            w.writeheader()
            w.writerows(self.rows)
        path = self.lib / "An Author" / f"{name}.m4b"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(fakes.samples(fakes.talk(seconds), seconds).tobytes())
        return path

    def ebook(self, title, **more):
        self.ebooks.append({"title": title, "format": "epub", "path": f"An Author/{title}.epub", **more})
        (self.site / "ebooks.json").write_text(json.dumps({"root": str(self.lib), "ebooks": self.ebooks}), encoding="utf-8")

    def state(self, books=None):
        if books is not None:
            ingest_queue.save_state({"version": 1, "books": books, "runs": []}, self.tr / "ingest_state.json")
        return ingest_queue.load_state(self.tr / "ingest_state.json")["books"]

    def done_with(self, title):
        self.state({**self.state(), book_id_from_title(title): {"status": "done"}})

    def transcript(self, title, text="{}"):
        path = self.transcripts / f"{ingest_queue.transcript_filename_stem(title)}.json"
        path.write_text(text, encoding="utf-8")
        ingest_books._transcript_index = None
        return path

    # -- acting
    def tick(self, now=NIGHT, **kw):
        return tj.run(now=now, **kw)

    def worker(self, **env):
        return fq.ReadyWorker(self.queue, self.tmp / "worker", [sys.executable, str(ROOT / "tests" / "_transcribe_fakes.py")],
                              {**FAKE_ENV, "FAKE_MARK": str(self.tmp / "mark"), **env})

    def result(self, job, **change):
        """The three files a good worker returns, bent by ``change``."""
        files = good_result(self.lib / job["payload"]["source"], job)
        return {k: v for k, v in {**files, **change}.items() if v is not None}

    def files(self):
        return sorted(p.name for p in self.transcripts.iterdir())


def good_result(path, job):
    from tests.test_transcribe_worker import one_pass
    import numpy as np

    pcm = np.frombuffer(path.read_bytes(), dtype=np.int16)
    doc = one_pass(pcm)
    doc["meta"]["source_m4b"] = job["payload"]["source"]
    report = {"input_sha256": job["inputs"][0]["sha256"], "model_sha256": job["payload"]["model_sha256"], "total_samples": len(pcm), "windows": 4,
              "chunks": [{"first": 0, "last": 4, "segments": len(doc["segments"])}]}
    stem = job["payload"]["stem"]
    return {f"{stem}.json": json.dumps(doc, ensure_ascii=False).encode("utf-8"),
            f"{stem}.txt": check.render_txt(doc["segments"]).encode("utf-8"),
            settings.REPORT_NAME: json.dumps(report).encode("utf-8")}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    for path in (ingest_queue.STATE_PATH, ingest_queue.TRANSCRIPTS_DIR, ingest_books.TRANSCRIPTS_DIR, ingest_books.PACKS_DIR,
                 ingest_books.RECEIPTS_DIR, ingest_books.LOCK_PATH, tj.MEMO_PATH, tj.REPORT_PATH, tj.LOCK_PATH, tj.ROOT_DIR,
                 archive_audio_r2.MANIFEST_PATH, active_writer.record_path(), ingest_queue.SITE):
        assert tmp_path.parent in Path(path).resolve().parents or tmp_path in Path(path).resolve().parents, path
    yield w
    w.queue.close()


# ---------------------------------------------------------------------------
# From the first tick to the last
# ---------------------------------------------------------------------------


def test_a_book_goes_out_comes_back_is_packed_and_only_then_accepted(world):
    from tests.test_transcribe_worker import one_pass, timeless
    import numpy as np

    path = world.book("A New Book")
    assert world.tick().sent == [f"a-new-book:{sha256_bytes(path.read_bytes())}"]
    worker = world.worker()
    assert worker.one_job() == "uploaded", worker.stderr
    job, = world.queue.jobs
    assert worker.progress[0] == 0 and worker.progress[-1] == 100 and job["checkpoint"]["no"] >= 1
    order = []
    world.queue.before["/verify"] = lambda: order.append((list(world.uploads), world.state()["a-new-book"]["status"], world.files()))
    report = world.tick()
    assert order == [(["text/a-new-book.json.gz", "transcripts/new_book.json.gz"], "done", ["new_book.json", "new_book.txt"])]
    assert report.finished == [job["key"]] and job["state"] == "done" and report.problems == [] and report.sent == []
    assert world.uploads[-1] == ingest_pack.INDEX_KEY and len(list((world.tr / "receipts").iterdir())) == 1
    doc = json.loads((world.transcripts / "new_book.json").read_text(encoding="utf-8"))
    whole = one_pass(np.frombuffer(path.read_bytes(), dtype=np.int16))
    assert doc["segments"] == whole["segments"] and doc["meta"]["source_m4b"] == "An Author/A New Book.m4b"
    assert timeless(doc)["meta"].keys() == timeless(whole)["meta"].keys()
    assert (world.transcripts / "new_book.txt").read_bytes() == ingest_transcripts.render_txt(doc["segments"]).encode("utf-8")
    entry = world.state()["a-new-book"]
    assert entry["source"] == "transcript" and entry["key"] == "text/a-new-book.json.gz" and entry["chunks"] > 0
    calls = len(world.queue.calls)
    again = world.tick()
    assert (again.sent, again.finished, again.open) == ([], [], []) and not any(
        c.startswith("POST") for c in world.queue.calls[calls:])


def test_what_the_job_says(world, monkeypatch):
    path = world.book("A New Book")
    world.tick()
    job, = world.queue.jobs
    assert job["inputs"] == [{"name": "book.m4b", "sha256": sha256_bytes(path.read_bytes()), "bytes": path.stat().st_size,
                              "source": {"root": "audiobooks", "path": "An Author/A New Book.m4b"}}]
    assert job["payload"] == {"schema": 1, "book_id": "a-new-book", "title": "A New Book", "stem": "new_book",
                              "source": "An Author/A New Book.m4b", "duration_s": float(SECONDS), "model": "large-v3", "model_sha256": fakes.WEIGHTS,
                              "compute_type": "float16", "language": "en"}
    assert job["args"] == ["--batch-size", "1"] and job["code"] == {"commit": "a" * 40, "image_digest": "sha256:" + "b" * 64}
    assert job["resumable"] and not job["deterministic"] and job["max_attempts"] == 3
    assert job["resources"] == {"cpu": 4, "gpu": True, "ram_mb": 8192, "vram_mb": 8000, "disk_mb": 1024 + 3, "workers": 1}
    assert str(world.lib) not in json.dumps(job) and "\\" not in json.dumps(job["payload"])


@pytest.mark.parametrize("hours, timeout, disk", [(0.08, 3636, 1033), (12, 9000, 2406), (85.1, 41895, 10827)])
def test_the_limits_grow_with_the_book_and_stay_inside_the_queues(world, hours, timeout, disk):
    spec = tj.build_spec(SimpleNamespace(book_id="a", title="A"), "A/B.m4b", "0" * 64, 0, hours * 3600)
    assert spec["timeout_s"] == timeout and spec["resources"]["disk_mb"] == disk and timeout <= 86400


# ---------------------------------------------------------------------------
# Skip what is done
# ---------------------------------------------------------------------------


def test_a_book_that_is_done_is_not_sent(world):
    world.book("A New Book")
    world.done_with("A New Book")
    assert world.tick().sent == [] and world.queue.jobs == []


def test_a_book_that_has_a_transcript_is_not_sent_even_if_it_is_not_done(world):
    world.book("A New Book")
    world.transcript("A New Book")
    assert world.tick().sent == [] and world.queue.jobs == []


def test_a_transcript_is_found_by_the_m4b_it_was_made_from(world):
    """The rule of ingest_books._transcript_for, with today's Windows path in it."""
    world.book("Bunny Evolution 2: A Monster Evolution", file="Bunny Evolution 2")
    world.transcript("some other name", json.dumps({"meta": {"source_m4b": "C:\\books\\An Author\\Bunny Evolution 2 A Monster Evolution.m4b"},
                                                    "segments": []}))
    assert world.tick().sent == []


def test_a_book_whose_epub_answers_for_it_is_not_sent(world):
    world.book("A New Book")
    world.ebook("A New Book")
    assert world.tick().sent == []
    world.book("Another Book")
    assert len(world.tick().sent) == 1


def test_the_decision_is_asked_of_the_existing_code(world, monkeypatch):
    world.book("A New Book")
    asked = []
    real = ingest_queue.build_queue
    monkeypatch.setattr(ingest_queue, "build_queue", lambda **kw: (asked.append(kw), real(**kw))[1])
    monkeypatch.setattr(ingest_books, "_transcript_for", lambda title: asked.append(title) or Path("x"))
    world.control.priority_front = ["a-new-book"]
    assert world.tick().sent == []
    from app.core import book_text
    assert asked[0]["pdf_classifier"] is book_text.classify_pdf and asked[0]["priority_front"] == ["a-new-book"]
    assert "A New Book" in asked


def test_the_same_book_is_one_job_for_ever(world):
    world.book("A New Book")
    world.tick()
    world.tick()
    assert len(world.queue.jobs) == 1 and len(world.queue.seen("POST /v1/jobs")) == 1
    (world.out / "memo.json").unlink()
    world.tick()
    assert len(world.queue.jobs) == 1


def test_a_duplicate_submit_is_one_job(world, monkeypatch):
    """Somebody sent the same key between the look and the sending."""
    world.book("A New Book")
    world.tick()
    client = tj.make_client()
    real = client.list
    client.list = lambda **q: [] if q.get("key") else real(**q)
    world.mp.setenv("TRANSCRIPTION_MAX_OPEN", "5")
    report = tj.run(client=client, now=NIGHT)
    assert len(world.queue.jobs) == 1 and report.sent == [] and len(world.queue.seen("POST /v1/jobs")) == 2


@pytest.mark.parametrize("state", ["queued", "running", "uploaded"])
def test_a_replaced_file_waits_for_the_job_of_the_old_one(world, state):
    path = world.book("A New Book")
    world.tick()
    old = world.queue.jobs[0]
    if state == "uploaded":
        world.queue.put_result(old, {"x": b"1"})
        world.control.paused = False
        world.mp.setattr(tj.Tick, "take", lambda self, job, gates_open: 0)
    else:
        old["state"] = state
    path.write_bytes(path.read_bytes() + bytes(32000))
    report = world.tick()
    assert len(world.queue.jobs) == 1 and "another file of this book is under way" in report.problems[0]["why"]
    old["state"] = "failed"
    assert len(world.tick().sent) == 1


def test_a_replaced_file_is_another_job_and_the_old_failure_stays(world):
    path = world.book("A New Book")
    world.tick()
    world.queue.jobs[0]["state"] = "failed"
    path.write_bytes(path.read_bytes() + b"\0" * 32000)
    report = world.tick()
    assert len(world.queue.jobs) == 2 and len(report.sent) == 1 and len(report.failed) == 1


def test_a_long_book_id_still_gives_a_stable_key_the_queue_accepts():
    sha = "a" * 64
    one, two = tj.job_key("x" * 300, sha), tj.job_key("x" * 299 + "y", sha)
    assert len(one) <= 200 and len(two) <= 200 and one != two and one == tj.job_key("x" * 300, sha)
    assert one.endswith(sha) and tj.job_key("x" * 135, sha) == "x" * 135 + ":" + sha


def test_why_a_job_waits_is_said_in_the_queues_words(waiting):
    waiting.job["waiting"] = "no awake worker has this commit and image"
    assert waiting.tick().waiting == [f"{waiting.job['key']}: no awake worker has this commit and image"]


def test_only_a_few_are_open_at_a_time(world):
    for n in range(5):
        world.book(f"Book Number {n}")
    assert len(world.tick().sent) == 2 and len(world.tick().sent) == 0
    world.queue.jobs[0]["state"] = "running"
    assert len(world.tick().sent) == 0
    world.queue.jobs[0]["state"] = "failed"
    assert len(world.tick().sent) == 1


def test_a_tick_with_nothing_new_walks_no_folder_and_reads_no_file(world):
    """Books that wait for a place are not even looked for; books whose jobs are settled are
    looked for once."""
    world.mp.setenv("TRANSCRIPTION_MAX_FAILED", "9")
    for n in range(5):
        world.book(f"Book Number {n}")
    for _ in range(3):
        world.tick()
        assert (world.walks, world.probes) == (1, 2)
    world.queue.jobs[0]["state"] = world.queue.jobs[1]["state"] = "failed"
    world.tick()
    assert (world.walks, world.probes) == (2, 4)
    world.queue.jobs[2]["state"] = world.queue.jobs[3]["state"] = "failed"
    world.tick()
    assert (world.walks, world.probes) == (3, 5)
    for _ in range(3):
        world.tick()
        assert (world.walks, world.probes) == (3, 5)


def test_what_is_known_of_a_file_is_used_again(world):
    world.book("A New Book")
    world.tick()
    assert (world.walks, world.probes) == (1, 1)
    for _ in range(3):
        world.queue.jobs.clear()        # sent again each time, from what is remembered
        assert len(world.tick().sent) == 1
    assert (world.walks, world.probes) == (1, 1)


def test_a_book_whose_file_moved_or_whose_row_changed_is_looked_for_again(world):
    path = world.book("A New Book")
    world.tick()
    path.rename(path.with_name("A New Book - Unabridged.m4b"))
    world.queue.jobs.clear()
    world.tick()
    assert world.walks == 2 and world.queue.jobs[0]["payload"]["source"] == "An Author/A New Book - Unabridged.m4b"
    path.write_bytes(fakes.samples(fakes.talk(60), 60).tobytes())
    world.rows[0]["cover_href"] = "covers/An Author/A New Book.png"
    world.book("Unrelated")
    world.queue.jobs.clear()
    world.tick()
    assert world.walks == 3 and world.queue.jobs[0]["payload"]["source"] == "An Author/A New Book.m4b"


def test_a_book_that_cannot_be_sent_is_looked_for_again_after_hours_not_minutes(world):
    path = world.book("A Lost Book")
    kept = path.read_bytes()
    path.unlink()
    for minutes in (0, 10, 5 * 60):
        report = world.tick(now=NIGHT + timedelta(minutes=minutes))
        assert "cannot be sent" in report.problems[0]["why"] and world.walks == 1
    path.write_bytes(kept)
    assert world.tick(now=NIGHT + timedelta(hours=5)).sent == []
    assert len(world.tick(now=NIGHT + timedelta(days=1)).sent) == 1 and world.walks == 2


def test_a_book_without_a_file_is_reported_and_stops_nobody(world):
    world.book("A Lost Book").unlink()
    world.book("A New Book")
    report = world.tick()
    assert len(report.sent) == 1 and report.problems[0]["what"] == "A Lost Book" and "cannot be sent" in report.problems[0]["why"]


def test_a_file_ffprobe_cannot_read_is_reported_and_stops_nobody(world, monkeypatch):
    from worker.transcribe.errors import JobError

    world.book("A Broken Book")
    world.book("A New Book")
    real = worker_audio.probe_duration

    def probe(path):
        if "Broken" in path.name:
            raise JobError("ffprobe", "ffprobe gave no duration")
        return real(path)

    monkeypatch.setattr(worker_audio, "probe_duration", probe)
    report = world.tick()
    assert len(report.sent) == 1 and "ffprobe gave no duration" in report.problems[0]["why"]


def test_two_books_with_one_transcript_name_are_not_both_sent(world, monkeypatch):
    world.book("A New Book")
    world.book("The New Book")
    report = world.tick()
    assert len(report.sent) == 1 and "already has the transcript name new_book" in report.problems[0]["why"]


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------


def test_the_archives_checksum_is_used_only_for_the_very_same_file(world):
    path = world.book("A New Book")
    st, rel = path.stat(), "An Author/A New Book.m4b"
    record = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": "c" * 64}
    for change, want in (({}, "c" * 64), ({"mtime_ns": 1}, sha256_bytes(path.read_bytes())), ({"size": 1}, sha256_bytes(path.read_bytes())),
                         ({"sha256": None}, sha256_bytes(path.read_bytes()))):
        (world.out / "archive.json").write_text(json.dumps({"files": {rel: {**record, **change}}}), encoding="utf-8")
        assert tj.facts(path, rel, tj.Memo()) == (want, st.st_size, float(SECONDS))


def test_a_file_is_read_and_probed_once_and_again_when_it_changed(world):
    path = world.book("A New Book")
    memo = tj.Memo()
    first = tj.facts(path, "r", memo)
    memo.files["r"][2:] = ["from memory", 7.0]
    assert tj.facts(path, "r", memo) == ("from memory", first[1], 7.0) and world.probes == 1
    os.utime(path, ns=(1, 1))
    assert tj.facts(path, "r", memo) == first and world.probes == 2
    path.write_bytes(path.read_bytes()[:-2])
    os.utime(path, ns=(1, 1))
    assert tj.facts(path, "r", memo)[0] != first[0] and world.probes == 3


def test_a_file_that_is_being_written_is_not_sent(world, monkeypatch):
    path = world.book("A New Book")
    real = archive_audio_r2.load_manifest

    def grows():
        with open(path, "ab") as fh:
            fh.write(b"more")
        return real()

    monkeypatch.setattr(archive_audio_r2, "load_manifest", grows)
    report = world.tick()
    assert report.sent == [] and "changed while it was read" in report.problems[0]["why"]


# ---------------------------------------------------------------------------
# What is believed of a result
# ---------------------------------------------------------------------------


@pytest.fixture
def waiting(world):
    """One job, sent and not yet taken."""
    world.book("A New Book")
    world.tick()
    world.job, = world.queue.jobs
    return world


def bent(data, fn):
    doc = json.loads(data)
    fn(doc)
    return json.dumps(doc, ensure_ascii=False).encode("utf-8")


def test_a_good_result_is_accepted(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    assert waiting.tick().finished == [waiting.job["key"]]


def bad_results():
    def truncated(d):
        d["segments"] = d["segments"][:len(d["segments"]) // 2]
        d["meta"].update(n_segments=len(d["segments"]), n_words=sum(len(s["words"]) for s in d["segments"]),
                         transcribed_span_s=d["segments"][-1]["end"])

    return {
        "half the book": ("json", lambda b: bent(b, truncated), "truncated"),
        "half a file": ("json", lambda b: b[:len(b) // 2], "not JSON"),
        "another model": ("json", lambda b: bent(b, lambda d: d["meta"].update(model="small")), "meta.model"),
        "another file": ("json", lambda b: bent(b, lambda d: d["meta"].update(source_m4b="B/C.m4b")), "another file"),
        "a machine's path": ("json", lambda b: bent(b, lambda d: d["meta"].update(source_m4b="/library/x.m4b")), "library-relative"),
        "another length": ("json", lambda b: bent(b, lambda d: d["meta"].update(container_duration_s=SECONDS + 5.0)), "long"),
        "times that fall": ("json", lambda b: bent(b, lambda d: d["segments"][2].update(start=0.0)), "do not rise"),
        "another text": ("txt", lambda b: b + b"x", "rendering"),
        "a report of another file": ("report", lambda b: bent(b, lambda d: d.update(input_sha256="0" * 64)), "another file"),
        "other weights": ("report", lambda b: bent(b, lambda d: d.update(model_sha256="d" * 64)), "weights"),
        "unknown weights": ("report", lambda b: bent(b, lambda d: d.pop("model_sha256")), "weights"),
        "a hole": ("report", lambda b: bent(b, lambda d: d["chunks"][0].update(first=1)), "hole"),
        "no report": ("report", lambda b: None, "holds"),
        "no text": ("txt", lambda b: None, "holds"),
    }


@pytest.mark.parametrize("name", sorted(bad_results()))
def test_a_bad_result_is_rejected_with_its_reason_and_nothing_is_kept(waiting, name):
    part, fn, why = bad_results()[name]
    files = waiting.result(waiting.job)
    path = {"json": "new_book.json", "txt": "new_book.txt", "report": settings.REPORT_NAME}[part]
    waiting.queue.put_result(waiting.job, {k: v for k, v in {**files, path: fn(files[path])}.items() if v is not None})
    report = waiting.tick()
    assert why in report.rejected[0]["why"] and report.finished == []
    assert waiting.job["state"] == "queued" and waiting.job["error"]["code"] == "rejected" and why in waiting.job["error"]["message"]
    assert waiting.files() == [] and waiting.uploads == [] and "a-new-book" not in waiting.state()


def test_an_extra_file_in_the_result_is_refused(waiting):
    waiting.queue.put_result(waiting.job, {**waiting.result(waiting.job), "other.json": b"{}"})
    assert "holds" in waiting.tick().rejected[0]["why"] and waiting.files() == []


def test_bytes_that_do_not_match_their_checksum_are_rejected(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.queue.corrupt.add("new_book.txt")
    report = waiting.tick()
    assert "does not match the checksum" in report.rejected[0]["why"] and waiting.files() == []


def test_a_result_whose_total_checksum_is_wrong_is_rejected(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.job["result"]["sha256"] = "0" * 64
    assert "checksum of its files" in waiting.tick().rejected[0]["why"] and waiting.files() == []


def test_a_job_whose_parts_do_not_belong_together_is_rejected(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    for change in ({"title": "Another Book"}, {"book_id": "another-book"}, {"stem": "../x"}):
        before = dict(waiting.job["payload"])
        waiting.job["payload"].update(change)
        with pytest.raises(check.BadTranscript):
            tj.identify(waiting.job)
        waiting.job["payload"] = before


MALFORMED = {
    "no inputs": lambda j: j.update(inputs=[]), "inputs of another kind": lambda j: j.update(inputs=None),
    "an input without a checksum": lambda j: j.update(inputs=[{"name": "book.m4b"}]),
    "no length": lambda j: j["payload"].pop("duration_s"), "a length in words": lambda j: j["payload"].update(duration_s="long"),
    "a length that is true": lambda j: j["payload"].update(duration_s=True),
    "no files": lambda j: j["result"].pop("files"), "files of another kind": lambda j: j["result"].update(files=None),
    "a file without a path": lambda j: j["result"]["files"][0].pop("path"), "a file without a checksum": lambda j: j["result"]["files"][0].pop("sha256"),
    "no data": lambda j: j["result"].pop("data"), "data that is not JSON": lambda j: j["result"].update(data=float("nan")),
    "no result": lambda j: j.update(result=None), "no key": lambda j: j.update(key=None),
    "a title of another kind": lambda j: j["payload"].update(title=None), "no payload": lambda j: j.update(payload=None),
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
@pytest.mark.parametrize("paused", [False, True])
def test_a_malformed_job_is_reported_and_stops_nobody(waiting, name, paused, monkeypatch):
    import copy

    waiting.book("Another New Book")
    waiting.tick()
    good = waiting.queue.by_key(next(j["key"] for j in waiting.queue.jobs if j is not waiting.job))
    for job in (waiting.job, good):
        waiting.queue.put_result(job, waiting.result(job))
    client = tj.make_client()
    real = client.get

    def get(job_id):
        job = copy.deepcopy(real(job_id))
        if job_id == waiting.job["id"]:
            MALFORMED[name](job)
        return job

    client.get = get
    waiting.control.paused = paused
    report = tj.run(client=client, now=NIGHT)
    assert (report.placed if paused else report.finished) == [good["key"]], "the other one goes through"
    told = [p["why"] for p in report.problems] + [r["why"] for r in report.rejected]
    assert len(told) >= 1 and waiting.job["state"] != "done" and "new_book.json" not in waiting.files()
    if "length" in name:
        # The result may be good: what cannot be judged is not refused, for that would make it again.
        assert "malformed" in told[0] and report.rejected == [] and waiting.job["state"] == "uploaded"


def test_a_malformed_list_entry_is_reported_and_stops_nobody(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    client = tj.make_client()
    real = client.list
    client.list = lambda **q: real(**q) + ([{"key": "x"}] if q.get("state") == "uploaded" and not waiting.files() else [])
    report = tj.run(client=client, now=NIGHT)
    assert report.finished == [waiting.job["key"]] and "malformed" in report.problems[0]["why"]


@pytest.mark.parametrize("said, damaged", [
    ("[aac @ 0x1] Invalid data found when processing input\nmore", True), ("Error submitting packet to decoder", True),
    ("Input #0, mov\n  Duration: 00:02:00", False), ("", False)])
def test_damage_ffmpeg_saw_is_a_problem_to_report_and_not_a_refusal(waiting, said, damaged):
    files = waiting.result(waiting.job)
    files[settings.REPORT_NAME] = bent(files[settings.REPORT_NAME], lambda d: d.update(ffmpeg_stderr=said))
    waiting.queue.put_result(waiting.job, files)
    report = waiting.tick()
    assert report.finished == [waiting.job["key"]] and report.rejected == []
    assert [p for p in report.problems if "damaged" in p["why"]] == ([] if not damaged else report.problems) and bool(report.problems) == damaged


def test_attempts_are_bounded_by_the_queue_and_a_failed_job_is_only_reported(waiting):
    rejected = 0
    for _ in range(6):
        if waiting.job["state"] == "queued":
            waiting.queue.put_result(waiting.job, {"new_book.json": b"nonsense"})
        rejected += len(waiting.tick().rejected)
    assert rejected == 3 and waiting.job["state"] == "failed" and len(waiting.queue.jobs) == 1
    report = waiting.tick()
    assert report.sent == [] and report.failed == [{"id": waiting.job["id"], "key": waiting.job["key"], "error": waiting.job["error"]["message"]}]
    assert not waiting.queue.seen("/retry")
    assert "FAILED, waits for a person" in "\n".join(report.lines())
    assert json.loads((waiting.out / "report.json").read_text(encoding="utf-8"))["failed"] == report.failed


def fail_job(world, n):
    job = world.queue.jobs[n]
    job.update(state="failed", error={"code": "exit_2", "message": "the reason"})
    return job


def test_one_failed_book_stops_nobody_and_two_stop_everything(world):
    for n in range(5):
        world.book(f"Book Number {n}")
    assert len(world.tick().sent) == 2
    fail_job(world, 0)
    report = world.tick()
    assert report.blocked == "" and len(report.sent) == 1
    fail_job(world, 1)
    for _ in range(2):
        report = world.tick()
        assert "2 books that need a transcript have a failed job (Book Number 0, Book Number 1)" in report.blocked and report.sent == []
    assert len(world.queue.jobs) == 3 and world.tick(dry_run=True).would_send == []


def test_while_failed_books_stop_everything_nothing_is_given_back_either(world):
    for n in range(4):
        world.book(f"Book Number {n}")
    world.tick()
    world.control.paused = True
    assert len(world.tick().withdrawn) == 2
    world.control.paused = False
    fail_job(world, 0)
    other = {**world.queue.jobs[0], "id": "j" + "9" * 24, "key": "book-number-3:" + "0" * 64}
    world.queue.jobs.append(other)
    assert world.tick().restored == [] and world.queue.jobs[1]["state"] == "cancelled"


def test_a_failed_job_of_a_book_that_needs_nothing_any_more_does_not_count(world):
    for n in range(4):
        world.book(f"Book Number {n}")
    world.tick()
    for n in (0, 1):
        fail_job(world, n)
    world.done_with("Book Number 0")
    assert world.tick().blocked == ""


def test_a_person_who_knows_better_raises_the_limit(world, monkeypatch):
    for n in range(4):
        world.book(f"Book Number {n}")
    world.tick()
    for n in (0, 1):
        fail_job(world, n)
    monkeypatch.setenv("TRANSCRIPTION_MAX_FAILED", "2")
    assert len(world.tick().sent) == 2


def test_a_result_is_taken_back_also_while_failed_books_stop_the_sending(world):
    for n in range(3):
        world.book(f"Book Number {n}")
    world.mp.setenv("TRANSCRIPTION_MAX_OPEN", "3")
    world.tick()
    for n in (0, 1):
        fail_job(world, n)
    world.queue.put_result(world.queue.jobs[2], world.result(world.queue.jobs[2]))
    assert world.tick().finished == [world.queue.jobs[2]["key"]]


def test_a_person_can_send_a_failed_job_again(waiting, capsys):
    waiting.job.update(state="failed", attempts=3)
    assert tj.main(["--retry", waiting.job["id"]]) == 0
    assert waiting.job["state"] == "queued" and waiting.job["attempts"] == 0


def test_an_existing_transcript_is_never_overwritten(waiting):
    other = waiting.transcript("A New Book", '{"meta": {}, "segments": []}')
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    report = waiting.tick()
    assert "never overwritten" in report.rejected[0]["why"] and waiting.job["state"] == "failed"
    assert other.read_text(encoding="utf-8") == '{"meta": {}, "segments": []}' and waiting.uploads == []


def other_transcript(world):
    """Of another name, and it answers for the book by the m4b it was made from."""
    world.transcript("earlier name", json.dumps({"meta": {"source_m4b": "An Author/A New Book.m4b"}, "segments": []}))


def test_another_transcript_that_answers_for_the_title_ends_it_at_once(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    other_transcript(waiting)
    report = waiting.tick()
    assert "another transcript answers" in report.rejected[0]["why"] and waiting.job["state"] == "failed" and "new_book.json" not in waiting.files()
    calls = len(waiting.queue.seen("/results/"))
    waiting.tick()
    assert len(waiting.queue.seen("/results/")) == calls


def test_one_that_comes_after_the_placing_ends_it_too(waiting, monkeypatch):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    real = tj.place

    def place(*a):
        real(*a)
        other_transcript(waiting)

    monkeypatch.setattr(tj, "place", place)
    report = waiting.tick()
    assert "another transcript answers" in report.rejected[0]["why"] and waiting.job["state"] == "failed" and waiting.uploads == []
    for _ in range(3):
        waiting.tick()
    assert len(waiting.queue.seen("/results/")) == 3


def test_a_queue_that_says_done_for_a_book_without_transcript_is_reported(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.job["state"] = "done"
    report = waiting.tick()
    assert report.sent == [] and "a person has to look" in report.problems[0]["why"]


def test_a_job_a_person_cancelled_stays_cancelled(waiting):
    waiting.job["state"] = "cancelled"
    report = waiting.tick()
    assert report.sent == [] and "cancelled by a person" in report.problems[0]["why"] and waiting.job["state"] == "cancelled"


# ---------------------------------------------------------------------------
# Cut off anywhere
# ---------------------------------------------------------------------------


class Killed(BaseException):
    """A power cut: nothing after it runs, and no handler gets a say."""


@pytest.mark.parametrize("where", ["place.txt", "place.json", "pack", "state", "accept"])
def test_a_tick_that_dies_anywhere_is_finished_by_the_next_one(waiting, where, monkeypatch):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    real_write, real_pack, real_save, real_accept = tj.write_atomic, ingest_books.pack_one, ingest_queue.save_state, jobq.Client.accept

    def dies(*a, **k):
        raise Killed(where)

    with monkeypatch.context() as m:
        if where.startswith("place"):
            m.setattr(tj, "write_atomic", lambda p, d: dies() if p.name.endswith(where[-4:].lstrip(".")) else real_write(p, d))
        elif where == "pack":
            m.setattr(ingest_books, "pack_one", dies)
        elif where == "state":
            m.setattr(ingest_queue, "save_state", dies)
        else:
            m.setattr(jobq.Client, "accept", dies)
        with pytest.raises(Killed):
            waiting.tick()
    assert waiting.job["state"] == "uploaded", "the queue still holds the result"
    assert (real_write, real_pack, real_save, real_accept) and not (waiting.out / "ingest_books.lock").exists()
    report = waiting.tick()
    assert report.finished == [waiting.job["key"]] and waiting.job["state"] == "done" and waiting.state()["a-new-book"]["status"] == "done"
    assert waiting.files() == ["new_book.json", "new_book.txt"] and len(waiting.queue.jobs) == 1
    if where == "accept":
        assert waiting.uploads.count("text/a-new-book.json.gz") == 1, "already packed: not packed and uploaded again"


def test_half_a_transcript_never_has_the_transcripts_name(waiting, monkeypatch):
    """The json is what says "transcribed". Cut off while it is written, it must not be there."""
    from worker.transcribe import files as wf

    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    real, seen = os.replace, []

    def replace(src, dst):
        seen.append((Path(src).name, Path(dst).name, sorted(p.name for p in waiting.transcripts.glob("*.json"))))
        if Path(dst).name == "new_book.json":
            assert len(Path(src).read_bytes()) == len(waiting.result(waiting.job)["new_book.json"])
            raise Killed("rename")
        return real(src, dst)

    with monkeypatch.context() as m:
        m.setattr(wf.os, "replace", replace)
        with pytest.raises(Killed):
            waiting.tick()
    assert [s for s in seen if s[1] == "new_book.json"] == [("new_book.json.tmp", "new_book.json", [])]
    assert list(waiting.transcripts.glob("*.json")) == []


def test_a_result_that_breaks_off_waits_for_the_next_tick(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.queue.before["/results/"] = lambda: setattr(waiting.queue, "down", True)
    waiting.queue.before["GET /v1/jobs?kind"] = lambda: setattr(waiting.queue, "down", False)
    report = waiting.tick()
    assert "waits in the queue" in report.problems[0]["why"] and waiting.job["state"] == "uploaded" and report.rejected == []
    waiting.queue.before.clear()
    assert waiting.tick().finished == [waiting.job["key"]]


def test_a_pack_that_fails_is_tried_three_times_and_then_waits_for_a_person(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.pack_error = RuntimeError("wrangler put failed")
    for _ in range(3):
        report = waiting.tick()
        assert "not packed" in report.problems[0]["why"] and waiting.job["state"] == "uploaded"
    assert waiting.state()["a-new-book"]["status"] == "failed" and "wrangler" in waiting.state()["a-new-book"]["reason"]
    waiting.pack_error = None       # it would work now, and still waits
    report = waiting.tick()
    assert "failed 3 times" in report.problems[0]["why"] and waiting.job["state"] == "uploaded" and waiting.uploads == []
    assert waiting.files() == ["new_book.json", "new_book.txt"], "the GPU's work is kept"
    waiting.done_with("A New Book")     # a person packed it
    assert waiting.tick().finished == [waiting.job["key"]]


def test_a_pack_that_is_refused_is_recorded_and_not_transcribed_again(waiting, monkeypatch):
    def refuses(*a, **k):
        raise ingest_pack.PackRefused("too much text")

    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    monkeypatch.setattr(ingest_books, "build_pack", refuses)
    report = waiting.tick()
    assert "too much text" in report.problems[0]["why"] and waiting.job["state"] == "done"
    assert waiting.state()["a-new-book"]["status"] == "failed" and waiting.tick().sent == []


def test_an_ingest_run_at_work_is_waited_for(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    (waiting.out / "ingest_books.lock").write_text(json.dumps({"pid": os.getpid(), "host": ingest_books._this_host(), "at": "now"}), encoding="utf-8")
    report = waiting.tick()
    assert "an ingest run is at work" in report.problems[0]["why"] and waiting.job["state"] == "uploaded" and waiting.uploads == []
    (waiting.out / "ingest_books.lock").unlink()
    assert waiting.tick().finished == [waiting.job["key"]]


def test_an_epub_that_came_meanwhile_answers_and_the_transcript_is_kept(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.ebook("A New Book")
    report = waiting.tick()
    assert "another source answers" in report.problems[0]["why"] and waiting.job["state"] == "done"
    assert waiting.files() == ["new_book.json", "new_book.txt"] and "text/a-new-book.json.gz" not in waiting.uploads


def test_an_index_that_cannot_be_published_is_reported_and_costs_nothing(waiting, monkeypatch):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    monkeypatch.setattr(ingest_books, "publish_index", lambda state: 1 / 0)
    report = waiting.tick()
    assert report.finished == [waiting.job["key"]] and report.problems[0]["what"] == "index"


# ---------------------------------------------------------------------------
# The worker's side of the queue
# ---------------------------------------------------------------------------


def test_a_worker_that_lost_its_lease_stops_and_the_next_one_goes_on_from_the_checkpoint(waiting):
    worker = waiting.worker(FAKE_SLOW="0.3")
    worker.on_commit = lambda: waiting.queue.lose_lease(waiting.job) if waiting.job["checkpoint"]["no"] == 2 else None
    assert worker.one_job() == "stale_lease"
    assert waiting.job["state"] == "queued" and waiting.job["lost"] == 1 and waiting.job["result"] is None
    names = [f["path"] for f in waiting.job["checkpoint"]["files"]]
    assert "plan.json" in names and len(names) >= 3
    second = waiting.worker()
    assert second.one_job() == "uploaded", second.stderr
    report = json.loads(waiting.queue.blobs[next(f["sha256"] for f in waiting.job["result"]["files"] if f["path"] == settings.REPORT_NAME)])
    assert report["chunks_reused"] == len(names) - 1 >= 2
    assert waiting.tick().finished == [waiting.job["key"]]


def test_an_old_lease_cannot_complete_what_another_worker_has(waiting):
    worker = waiting.worker()
    worker.on_commit = lambda: waiting.job.update(lease="f" * 64)
    assert worker.one_job() == "stale_lease" and waiting.job["state"] == "running" and waiting.job["result"] is None


def test_a_failing_card_is_tried_three_times_and_then_reported(waiting):
    for n in range(3):
        assert waiting.worker(FAKE_RAISE="CUDA failed with error out of memory").one_job() == "failed 75"
    assert waiting.job["state"] == "failed" and waiting.worker().one_job() is None
    report = waiting.tick()
    assert "TRANSCRIBE FAILED inference: " in report.failed[0]["error"] and "batch 1 may be too large" in report.failed[0]["error"]


def test_a_file_that_changed_since_it_was_sent_fails_and_is_not_tried_again(waiting):
    path = waiting.lib / "An Author" / "A New Book.m4b"
    path.write_bytes(path.read_bytes()[:-2])
    assert waiting.worker().one_job() == "failed 65" and waiting.job["state"] == "failed"
    assert "input_hash" in waiting.job["error"]["message"]


# ---------------------------------------------------------------------------
# One writer, off by default, fail closed
# ---------------------------------------------------------------------------


def nothing_happened(world):
    return world.queue.calls == [] and world.uploads == [] and world.files() == [] and not (world.out / "report.json").exists()


@pytest.mark.parametrize("value", [None, "", "off", "0", "maybe"])
def test_it_is_off_unless_it_is_on(world, value, monkeypatch, capsys):
    world.book("A New Book")
    if value is None:
        monkeypatch.delenv("TRANSCRIPTION_JOBS_ENABLED")
    else:
        monkeypatch.setenv("TRANSCRIPTION_JOBS_ENABLED", value)
    assert tj.main(["--run"]) == 0 and "idle: TRANSCRIPTION_JOBS_ENABLED is off" in capsys.readouterr().out
    assert nothing_happened(world)


@pytest.mark.parametrize("record", [{"host": "another-machine", "epoch": 3}, {"host": "", "released_to": "another-machine", "epoch": 4}, None, "junk"])
@pytest.mark.parametrize("what", ["--run", "--dry-run"])
def test_only_the_active_writer_does_anything(world, record, what, capsys):
    world.book("A New Book")
    path = active_writer.record_path()
    path.unlink() if record is None else path.write_text(record if isinstance(record, str) else json.dumps(record), encoding="utf-8")
    assert tj.main([what]) == run_mode.EXIT_NOT_WRITER and "REFUSED" in capsys.readouterr().out
    assert nothing_happened(world)


@pytest.mark.parametrize("step", ["/v1/jobs HTTP", "place", "accept"])
def test_a_machine_that_stops_being_the_writer_stops_in_the_middle(waiting, step, monkeypatch):
    """Asked again before every step that writes, as the pipeline lock does."""
    other = json.dumps({"host": "another-machine", "epoch": 9})

    def lose(*a):
        active_writer.record_path().write_text(other, encoding="utf-8")

    if step == "/v1/jobs HTTP":
        waiting.book("Another New Book")
        waiting.queue.before["key=another-new-book"] = lose
    else:
        waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
        if step == "place":
            waiting.queue.before["/results/new_book.txt"] = lose
        else:
            real = ingest_books.pack_one
            monkeypatch.setattr(ingest_books, "pack_one", lambda *a, **k: (real(*a, **k), lose())[0])
    with pytest.raises(active_writer.NotActiveWriter):
        waiting.tick()
    if step == "/v1/jobs HTTP":
        assert len(waiting.queue.jobs) == 1
    else:
        assert waiting.job["state"] == "uploaded" and (waiting.files() == []) == (step == "place")


def test_an_unmounted_library_refuses(world, monkeypatch, capsys):
    def gone(root=None):
        raise library_guard.LibraryRefused("the library is not there")

    monkeypatch.setattr(library_guard, "check", gone)
    world.book("A New Book")
    assert tj.main(["--run"]) == run_mode.EXIT_LIBRARY and nothing_happened(world)


@pytest.mark.parametrize("lose", [
    lambda w: (w.tr / "ingest_state.json").unlink(), lambda w: w.state({}), lambda w: w.transcripts.rmdir(),
    lambda w: (w.site / "catalog.csv").unlink(), lambda w: (w.site / "ebooks.json").unlink(), lambda w: (w.site / "chapters.json").unlink(),
    lambda w: (w.tr / "ingest_state.json").write_text("{broken", encoding="utf-8"),
    lambda w: (w.site / "ebooks.json").write_text('{"ebooks": []}', encoding="utf-8"),
    lambda w: (w.tr / "ingest_state.json").write_text("[]", encoding="utf-8"),
])
def test_a_lost_record_refuses_instead_of_reading_as_nothing_done(world, lose, capsys):
    world.book("A New Book")
    lose(world)
    assert tj.main(["--run"]) == 1 and "REFUSED" in capsys.readouterr().out
    assert world.queue.calls == [] and world.uploads == []


def test_off_windows_the_training_folder_must_be_named(world, monkeypatch):
    world.book("A New Book")
    monkeypatch.delenv("ESTATE_TRAINING_ROOT")
    monkeypatch.setattr(tj, "os", SimpleNamespace(name="posix", getenv=os.getenv))
    with pytest.raises(tj.Refusal, match="ESTATE_TRAINING_ROOT"):
        tj.require_ready()


def test_a_suspiciously_long_list_is_a_lost_record_not_new_books(world, monkeypatch):
    for n in range(4):
        world.book(f"Book Number {n}")
    monkeypatch.setenv("TRANSCRIPTION_MAX_BACKLOG", "3")
    report = world.tick()
    assert "looks like a lost record" in report.blocked and world.queue.jobs == []


def test_two_ticks_never_run_at_once(world):
    world.book("A New Book")
    # Shared on purpose: a tick that only shared the lock would get in beside this one.
    with file_lock.lock(world.out / "jobs.lock", exclusive=False):
        with pytest.raises(tj.Refusal, match="another tick"):
            world.tick()


def test_a_dry_run_sends_and_changes_nothing(waiting):
    waiting.book("Another New Book")
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    calls = len(waiting.queue.calls)
    before = sorted(p.name for p in waiting.out.iterdir())
    report = waiting.tick(dry_run=True)
    assert len(report.would_send) == 1 and not any(not c.startswith("GET") for c in waiting.queue.calls[calls:])
    assert waiting.job["state"] == "uploaded" and waiting.files() == [] and waiting.uploads == []
    assert sorted(p.name for p in waiting.out.iterdir()) == before
    assert waiting.tick(now=DAY, dry_run=True).blocked and not any(not c.startswith("GET") for c in waiting.queue.calls[calls:])


@pytest.mark.parametrize("name", ["TRANSCRIPTION_QUEUE_URL", "TRANSCRIPTION_QUEUE_TOKEN_FILE", "TRANSCRIPTION_WORKER_COMMIT",
                                  "TRANSCRIPTION_WORKER_DIGEST", "TRANSCRIPTION_MODEL_SHA256"])
def test_without_an_address_or_a_token_nothing_runs(world, name, monkeypatch, capsys):
    monkeypatch.delenv(name)
    world.book("A New Book")
    assert tj.main(["--run"]) == 1 and nothing_happened(world)


@pytest.mark.parametrize("value", ["", "large-v3", "E" * 64, "e" * 63])
def test_weights_that_are_not_named_exactly_are_not_named(world, value, monkeypatch):
    world.book("A New Book")
    monkeypatch.setenv("TRANSCRIPTION_MODEL_SHA256", value)
    with pytest.raises(tj.Refusal, match="TRANSCRIPTION_MODEL_SHA256"):
        world.tick()


def test_a_worker_with_other_weights_does_not_touch_the_book(waiting):
    worker = waiting.worker(FAKE_WEIGHTS="d" * 64)
    assert worker.one_job() == "failed 75" and "the weights here are" in waiting.job["error"]["message"]
    assert waiting.job["state"] == "queued" and waiting.job["checkpoint"] is None


def test_a_queue_that_is_down_is_said_and_costs_nothing(world, capsys):
    world.book("A New Book")
    world.queue.down = True
    assert tj.main(["--run"]) == 1 and "the queue: " in capsys.readouterr().out
    assert fq.SUBMITTER not in capsys.readouterr().out


def test_the_status_shows_what_is_open(waiting, capsys):
    waiting.job.update(state="failed", error={"code": "x", "message": "the reason"})
    assert tj.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert waiting.job["id"] in out and "the reason" in out


# ---------------------------------------------------------------------------
# The owner's pause and the window
# ---------------------------------------------------------------------------

LATER = (NIGHT + timedelta(hours=2)).isoformat()


@pytest.mark.parametrize("control, now, words", [
    (dict(paused=True), NIGHT, "paused by the dashboard"),
    (dict(paused_until=LATER), NIGHT, "paused until"),
    (dict(dont_check_until=LATER), NIGHT, "not checking until"),
    (dict(pause_windows=[{"from": (NIGHT - timedelta(hours=1)).isoformat(), "until": LATER}]), NIGHT, "pause window"),
    (dict(recurring_windows=[{"days": list(range(1, 8)), "from": "01:00", "until": "03:00"}]), NIGHT, "recurring blocker"),
    (dict(readable=False, error="no network"), NIGHT, "cannot be read"),
    (dict(error="firestore unavailable (no client)"), NIGHT, "cannot be read"),
    (dict(), DAY, "outside the nightly window"),
    (dict(), NIGHT.replace(hour=7, minute=45), "outside the nightly window"),
    (dict(paused=True, pause_mode="manual_only"), DAY, "manual start"),
])
def test_nothing_is_sent_while_the_gates_are_shut(world, control, now, words):
    world.book("A New Book")
    world.control = ControlState(**control)
    report = world.tick(now=now)
    assert words in report.blocked and report.sent == [] and world.queue.jobs == []


@pytest.mark.parametrize("control, now", [(dict(), NIGHT), (dict(), NIGHT.replace(hour=7, minute=44)), (dict(paused=True, pause_mode="manual_only"), NIGHT),
                                          (dict(paused_until=(NIGHT - timedelta(hours=1)).isoformat()), NIGHT)])
def test_the_gates_that_are_open(world, control, now):
    world.control = ControlState(**control)
    assert tj.gate(world.control, now) is None


def test_outside_the_window_only_when_it_is_said(world, monkeypatch):
    world.book("A New Book")
    monkeypatch.setenv("TRANSCRIPTION_OUTSIDE_WINDOW", "on")
    assert len(world.tick(now=DAY).sent) == 1
    world.control.paused = True
    world.control.pause_mode = "manual_only"
    assert "manual start" in tj.gate(world.control, DAY)


def test_a_control_read_that_hangs_or_breaks_is_shut(world, monkeypatch):
    monkeypatch.setattr(ingest_control, "read_control", lambda: 1 / 0)
    state = tj.read_control()
    assert not state.readable and "ZeroDivisionError" in state.error and "PAUSED" in tj.gate(state, NIGHT)


def test_the_control_survives_its_trip_through_the_child(world):
    world.control = ControlState(paused=True, pause_mode="manual_only", priority_front=["x"], exempt_processes=["a.exe"],
                                 recurring_windows=[{"days": [1], "from": "01:00", "until": "03:00"}])
    assert tj.read_control() == world.control


def test_a_book_that_would_not_be_done_by_the_end_of_the_window_waits(world):
    world.book("A Long Book")
    world.rows[-1]["duration_hhmm"] = "200:00"
    world.book("A New Book")
    report = world.tick()
    assert len(report.sent) == 1 and report.sent[0].startswith("a-new-book:") and report.problems[0]["what"] == "A Long Book"


def test_a_pause_takes_back_what_nobody_started_and_its_end_gives_it_back(waiting):
    waiting.control.paused = True
    report = waiting.tick()
    assert report.withdrawn == [waiting.job["key"]] and waiting.job["state"] == "cancelled"
    assert waiting.worker().one_job() is None, "a card that wakes up now finds nothing"
    waiting.tick()
    assert len(waiting.queue.seen("/cancel")) == 1
    waiting.control.paused = False
    report = waiting.tick()
    assert report.restored == [waiting.job["key"]] and waiting.job["state"] == "queued" and report.sent == [] and len(waiting.queue.jobs) == 1


def test_the_end_of_the_window_takes_it_back_too(waiting):
    assert waiting.tick(now=DAY).withdrawn == [waiting.job["key"]]
    assert waiting.tick(now=NIGHT).restored == [waiting.job["key"]]


@pytest.mark.parametrize("change", [{"state": "running"}, {"attempts": 1}, {"failures": 1}, {"lost": 1}, {"releases": 1}])
def test_what_has_started_is_never_interrupted(waiting, change):
    waiting.job.update(change)
    waiting.control.paused = True
    assert waiting.tick().withdrawn == [] and not waiting.queue.seen("/cancel")


def test_a_job_taken_in_the_same_moment_comes_back_later(waiting):
    waiting.control.paused = True
    waiting.queue.before["/cancel"] = lambda: waiting.job.update(state="running")
    report = waiting.tick()
    assert "in the moment it was withdrawn" in report.problems[0]["why"] and waiting.job["cancel_requested"]
    waiting.queue.before.clear()
    waiting.control.paused = False
    assert waiting.tick().restored == []
    waiting.job.update(state="cancelled", cancel_requested=False)
    assert waiting.tick().restored == [waiting.job["key"]]


def test_a_tick_that_dies_after_the_withdrawal_still_knows_it_was_ours(waiting, monkeypatch):
    waiting.control.paused = True
    real = jobq.Client.cancel
    with monkeypatch.context() as m:
        def dies(self, job_id):
            real(self, job_id)
            raise Killed()
        m.setattr(jobq.Client, "cancel", dies)
        with pytest.raises(Killed):
            waiting.tick()
    waiting.control.paused = False
    assert waiting.tick().restored == [waiting.job["key"]]


def test_a_withdrawn_book_that_needs_nothing_any_more_stays_withdrawn(waiting):
    waiting.control.paused = True
    waiting.tick()
    waiting.done_with("A New Book")
    waiting.control.paused = False
    assert waiting.tick().restored == [] and waiting.job["state"] == "cancelled"


@pytest.mark.parametrize("state", ["failed", "queued", "running"])
def test_a_withdrawn_job_a_person_brought_back_is_left_to_its_own_fate(waiting, state):
    waiting.control.paused = True
    waiting.tick()
    waiting.job.update(state=state, attempts=1)
    waiting.control.paused = False
    assert waiting.tick().restored == [] and not waiting.queue.seen("/retry") and waiting.job["state"] == state
    assert json.loads((waiting.out / "memo.json").read_text(encoding="utf-8"))["withdrawn"] == []


SHUT = [(dict(paused=True), NIGHT), (dict(readable=False, error="no network"), NIGHT), (dict(error="firestore unavailable"), NIGHT), (dict(), DAY),
        (dict(dont_check_until=LATER), NIGHT)]


@pytest.mark.parametrize("control, now", SHUT)
def test_while_the_gates_are_shut_a_result_is_fetched_and_placed_and_nothing_else(waiting, control, now):
    """The pause stops the pack and the upload today, so it does here."""
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.control = ControlState(**control)
    before = waiting.state()
    for _ in range(3):
        report = waiting.tick(now=now)
        assert report.placed == [waiting.job["key"]] and report.finished == [] and report.blocked
    assert waiting.files() == ["new_book.json", "new_book.txt"] and waiting.job["state"] == "uploaded"
    assert waiting.uploads == [] and waiting.state() == before and not (waiting.tr / "packs").exists() and not (waiting.tr / "receipts").exists()
    assert len(waiting.queue.seen("/results/")) == 3, "fetched once, three files"
    waiting.control = ControlState()
    report = waiting.tick()
    assert report.finished == [waiting.job["key"]] and waiting.uploads[0] == "text/a-new-book.json.gz"
    assert len(waiting.queue.seen("/results/")) == 3


@pytest.mark.parametrize("control, now", SHUT)
def test_while_the_gates_are_shut_a_bad_result_is_not_sent_back_to_be_made_again(waiting, control, now):
    waiting.queue.put_result(waiting.job, {**waiting.result(waiting.job), "new_book.txt": b"x"})
    waiting.control = ControlState(**control)
    for _ in range(3):
        report = waiting.tick(now=now)
        assert "refused when the gates open" in report.problems[0]["why"] and report.rejected == []
    assert waiting.job["state"] == "uploaded" and not waiting.queue.seen("/verify") and waiting.files() == []
    assert len(waiting.queue.seen("/results/")) == 3, "and not fetched again each time"
    waiting.control = ControlState()
    report = waiting.tick()
    assert "rendering" in report.rejected[0]["why"] and waiting.job["state"] == "queued" and len(waiting.queue.seen("/results/")) == 3
    assert json.loads((waiting.out / "memo.json").read_text(encoding="utf-8"))["bad"] == {}


def test_a_new_result_of_the_same_job_is_judged_by_itself(waiting):
    waiting.queue.put_result(waiting.job, {"new_book.json": b"nonsense"})
    waiting.control.paused = True
    waiting.tick()
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.control.paused = False
    assert waiting.tick().finished == [waiting.job["key"]]


def test_the_control_is_read_before_anything_is_done(waiting, monkeypatch):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    calls = len(waiting.queue.calls)
    seen = []
    monkeypatch.setattr(ingest_control, "read_control", lambda: seen.append(len(waiting.queue.calls)) or ControlState(paused=True))
    waiting.tick()
    assert seen == [calls]


def test_a_placed_result_that_is_waiting_is_not_transcribed_again(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.control.paused = True
    waiting.tick()
    assert tj.needing_a_transcript(tj.book_queue(ControlState())) == []


def test_a_placed_file_that_was_changed_is_not_taken_for_the_result(waiting):
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.control.paused = True
    waiting.tick()
    path = waiting.transcripts / "new_book.json"
    path.write_bytes(path.read_bytes() + b" ")
    waiting.control.paused = False
    report = waiting.tick()
    assert "never overwritten" in report.rejected[0]["why"] and waiting.uploads == []


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


def test_the_token_is_never_shown_and_never_in_an_address(waiting):
    client = tj.make_client()
    waiting.queue.put_result(waiting.job, waiting.result(waiting.job))
    waiting.tick()
    assert fq.SUBMITTER not in repr(client) and not any(fq.SUBMITTER in c for c in waiting.queue.calls)
    waiting.queue.down = True
    with pytest.raises(jobq.Unreachable) as e:
        client.list()
    assert fq.SUBMITTER not in str(e.value) and waiting.queue.url not in str(e.value)


def test_a_redirect_is_not_followed(world, monkeypatch):
    real = world.queue.route
    monkeypatch.setattr(world.queue, "route", lambda h, p, q: (302, {}) if p == "/v1/jobs" else real(h, p, q))
    with pytest.raises(jobq.Refused) as e:
        tj.make_client().list()
    assert e.value.status == 302 and len(world.queue.calls) == 1


def test_all_pages_are_read(world, monkeypatch):
    for n in range(7):
        world.queue.submit({"kind": tj.KIND, "key": str(n), "args": [], "inputs": [], "payload": {}, "timeout_s": 60, "max_attempts": 3,
                            "max_lost": 2, "resources": {"cpu": 1, "ram_mb": 16, "vram_mb": 0, "disk_mb": 0, "gpu": False}})
    world.queue.page = 3
    assert [j["key"] for j in tj.make_client().list(kind=tj.KIND)] == list("6543210")


@pytest.mark.parametrize("url", ["https://h:1", "http://h:1/v1", "http://u:p@h:1", "h:1", "", "http://h:1?x=1"])
def test_an_address_that_is_more_than_host_and_port_is_refused(url):
    with pytest.raises(ValueError):
        jobq.Client(url, "t" * 40)


def test_a_file_without_a_token_is_refused(tmp_path):
    (tmp_path / "t").write_text("short\n", encoding="ascii")
    with pytest.raises(ValueError) as e:
        jobq.read_token(tmp_path / "t")
    assert "short" not in str(e.value)


@pytest.mark.parametrize("path, size", [("../x", 1), (".x", 1), ("a/b", 1), ("x", -1), ("x", 10 ** 12), ("x", "1")])
def test_a_result_path_or_size_that_is_not_one_is_never_fetched(world, path, size):
    with pytest.raises(jobq.BadBytes):
        tj.make_client().fetch("j" + "0" * 24, {"path": path, "bytes": size, "sha256": "0" * 64}, 1000)
    assert world.queue.calls == []


@pytest.mark.parametrize("answer", [b"not json", b"[]", b""])
def test_an_answer_that_is_not_the_protocols_is_unreachable(answer):
    class Strange(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Strange)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        with pytest.raises(jobq.Unreachable):
            jobq.Client(f"http://127.0.0.1:{server.server_address[1]}", "t" * 40).call("GET", "/v1/jobs")
    finally:
        server.shutdown()
        server.server_close()


def test_nobody_there_is_unreachable():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(jobq.Unreachable):
        jobq.Client(f"http://127.0.0.1:{port}", "t" * 40, timeout=5).list()


# ---------------------------------------------------------------------------
# The traps that stopped the ingest code on Linux; nothing changes on Windows
# ---------------------------------------------------------------------------

STAT = "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 1 2 3 4\n"
STAT_LATER = "cpu  160 0 120 900 20 0 0 0 50 0\ncpu0 1 2 3 4\n"


def test_linux_reads_its_own_processor():
    texts = [STAT, STAT_LATER]
    assert ingest_control._proc_stat_cpu(lambda: texts.pop(0), lambda s: None) == pytest.approx(40.0)


@pytest.mark.parametrize("raw", ["", "nonsense", "cpu x y z q", "intr 1 2 3 4 5", None])
def test_a_processor_reading_that_is_not_one_is_none(raw):
    assert ingest_control.parse_proc_stat(raw) is None
    assert ingest_control._proc_stat_cpu(lambda: raw, lambda s: None) is None


def test_a_clock_that_did_not_move_is_none_and_not_idle():
    assert ingest_control._proc_stat_cpu(lambda: STAT, lambda s: None) is None


@pytest.mark.parametrize("windows, want", [(False, 12.5), (True, None)])
def test_the_linux_reading_is_asked_only_off_windows(windows, want, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    monkeypatch.setattr(ingest_control, "_WINDOWS", windows)
    monkeypatch.setattr(ingest_control, "_proc_stat_cpu", lambda: 12.5)
    monkeypatch.setattr(ingest_control.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=""))
    assert ingest_control.cpu_utilisation() == want


@pytest.mark.parametrize("windows, named, want", [(False, "/credentials/x", "/credentials/x"), (False, "  ", ""), (True, "/credentials/x", "")])
def test_the_credential_is_the_one_the_environment_names_off_windows(windows, named, want, monkeypatch):
    monkeypatch.setattr(ingest_control, "_WINDOWS", windows)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", named)
    assert ingest_control.named_service_account() == want


def test_the_named_credential_is_the_one_that_is_opened(tmp_path, monkeypatch):
    firebase_admin = pytest.importorskip("firebase_admin")
    from firebase_admin import credentials, firestore

    key = tmp_path / "account"
    key.write_text("x", encoding="utf-8")
    opened = []
    monkeypatch.setattr(ingest_control, "_WINDOWS", False)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", str(key))
    monkeypatch.setattr(firebase_admin, "_apps", {})
    monkeypatch.setattr(firebase_admin, "initialize_app", lambda cred: opened.append(cred))
    monkeypatch.setattr(credentials, "Certificate", lambda path: path)
    monkeypatch.setattr(firestore, "client", lambda: "client")
    assert ingest_control._firestore_client() == "client" and opened == [str(key)]


@pytest.mark.parametrize("windows, readable", [(False, False), (True, True)])
def test_a_named_credential_that_does_not_work_is_a_pause_off_windows(windows, readable, monkeypatch):
    monkeypatch.setattr(ingest_control, "_WINDOWS", windows)
    monkeypatch.setattr(ingest_control, "_firestore_client", lambda: None)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "/credentials/missing")
    state = ingest_control.read_control()
    assert state.readable is readable and bool(ingest_control.control_blocks_start(state, NIGHT, window_ok=True)) is not readable
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "")
    assert ingest_control.read_control().readable, "a checkout that names none behaves as it always did"


@pytest.mark.parametrize("windows, stored, want", [
    (False, "Z:/nobody/here/books", "ROOT"), (True, "Z:/nobody/here/books", "stored"), (False, "real", "stored"), (True, "real", "stored")])
def test_the_ebook_folder_of_another_machine_is_not_believed_off_windows(windows, stored, want, tmp_path, monkeypatch):
    from app import config

    root = str(tmp_path) if stored == "real" else stored
    (tmp_path / "ebooks.json").write_text(json.dumps({"root": root, "ebooks": []}), encoding="utf-8")
    monkeypatch.setattr(ingest_queue, "SITE", tmp_path)
    monkeypatch.setattr(ingest_queue, "_WINDOWS", windows)
    monkeypatch.setattr(config, "ROOT_DIR", Path("/library"))
    assert ingest_queue.ebooks_root() == (Path("/library") if want == "ROOT" else Path(root))


# ---------------------------------------------------------------------------
# Public repository, existing schedule
# ---------------------------------------------------------------------------


def test_nothing_of_a_machine_is_written_in_the_new_files():
    """An address, a home folder, or the name of the machine or person the test runs as."""
    import getpass
    import re
    import socket

    names = {n.casefold() for n in (socket.gethostname(), getpass.getuser()) if len(n) > 4} - {"worker", "runner", "pipeline"}
    for path in (ROOT / "app/core/jobq.py", ROOT / "app/tools/transcription_jobs.py", ROOT / "tests/_fake_jobq.py",
                 ROOT / "tests/_transcribe_fakes.py", *(p for p in (ROOT / "worker").rglob("*.*") if p.suffix != ".pyc")):
        # package versions have four numbers too
        text = re.sub(r"==[0-9.]+", "", path.read_text(encoding="utf-8")).replace("127.0.0.1", "")
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b|[A-Z]:[\\/]+Users|/home/\w", text), path
        assert not [n for n in names if n in text.casefold()], path


def test_the_schedule_does_not_start_it_unless_its_own_switch_says_on(monkeypatch):
    """A person turns it on, later."""
    from app.tools import homelab_scheduler as hs

    starts = [j for j in hs.JOBS + hs.SWITCHED_JOBS if any("transcription_jobs" in part for c in j.commands for part in c)]
    assert [j.switch for j in starts] == ["JOB_TRANSCRIPTION"] and not any(j in hs.JOBS for j in starts)
    monkeypatch.delenv("JOB_TRANSCRIPTION", raising=False)
    assert not starts[0].on
