"""Hand the audiobooks that need a transcript to the job queue, and take the transcripts back.

    python -m app.tools.transcription_jobs --run       # one tick; what a schedule starts
    python -m app.tools.transcription_jobs --dry-run   # what a tick would send; sends nothing
    python -m app.tools.transcription_jobs --status    # what is in the queue; changes nothing
    python -m app.tools.transcription_jobs --retry ID  # a person's decision about a failed job

This machine decides and records; the graphics card is on another one, which only ever
sees one m4b and returns three files (worker/transcribe). A tick does two things, in this
order:

TAKE BACK. A finished job is fetched, checked (checksums, then worker/transcribe/check.py),
put into the transcripts folder by rename, and handed to ingest_books.pack_one, which packs,
uploads and records it exactly as it always has. Only then is the queue told "accepted", so
a kill anywhere in between repeats the rest and nothing twice. First, because a book whose
transcript is already in place no longer looks as if it needed one. Anything odd about one
job is reported and stops that job, never the tick.

HAND OUT. Which books need a transcript is not decided here: build_queue and
ingest_books._transcript_for decide it. What is decided here is that a book and the exact
bytes of its m4b are ONE job for ever: the same key again is the same job, and a failed job
is reported, never sent again by itself.

⚠️ FAIL CLOSED. Every record that says "this book is done" is also the thing whose absence
would send the whole library to the card. So a missing state file, transcripts folder,
catalogue or ebook list, an unmounted library, an unreadable pause, or a suspiciously long
list refuses the tick instead of reading as "nothing is done yet".

THE OWNER'S PAUSE AND THE WINDOW are asked of ingest_control, for every tick, with a
credential that works (no credential refuses). Not asked: its GPU, CPU and process-list
gates. They protect the desktop the work used to run on, and this machine has no card.
While they are shut, a result is only fetched, checked and put into place: no pack, no
upload, no index and no answer to the queue (a "no" would start the book again), because
that is what the pause stops today. And a job that nobody has started is withdrawn
(cancelled, and remembered as withdrawn by us), so that a card that wakes up later does not
start it. A job that has started is never interrupted, as a running book never was.

Off unless TRANSCRIPTION_JOBS_ENABLED is on, and only on the active writer.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from app.config import OUTPUT_DIR, ROOT_DIR
from app.core import active_writer, bounded_call, file_lock, ingest_control, ingest_queue, jobq, library_guard, run_mode
from app.core.atomic_json import write_json_atomic
from app.core.ingest_queue import QueueItem, transcript_filename_stem
from app.core.path_keys import relative_key
from app.tools import ingest_books
from worker.transcribe import audio as worker_audio
from worker.transcribe import check, settings
from worker.transcribe.errors import JobError
from worker.transcribe.files import write_atomic

KIND = "audiobook.transcribe"
MEMO_PATH: Path = OUTPUT_DIR / "transcription_jobs.json"
REPORT_PATH: Path = OUTPUT_DIR / "transcription_report.json"
LOCK_PATH: Path = OUTPUT_DIR / "transcription_jobs.lock"
CONTROL_TIMEOUT_S = 60
MAX_RESULT_BYTES = 512 * 1024 * 1024
PACK_TRIES = 3
MAX_KEY = 200
# How long a book that could not be sent is left alone before its file is looked for again.
UNSENT_HOURS = 6
_SHA = re.compile(r"[0-9a-f]{64}")
# What ffmpeg says of damaged sound that it decoded all the same.
DAMAGE = ("Invalid data", "Error")


class Refusal(run_mode.RunRefused):
    """This tick does nothing, and says why."""


# ---------------------------------------------------------------------------
# Settings. No address and no path of a machine is written in this repository.
# ---------------------------------------------------------------------------


def _int(name: str, default: int, lo: int, hi: int) -> int:
    """A typo reads as the default, never as "no limit"."""
    try:
        return min(hi, max(lo, int(os.getenv(name) or default)))
    except ValueError:
        return default


def make_client() -> jobq.Client:
    url, token_file = os.getenv("TRANSCRIPTION_QUEUE_URL"), os.getenv("TRANSCRIPTION_QUEUE_TOKEN_FILE")
    if not url or not token_file:
        raise Refusal("TRANSCRIPTION_QUEUE_URL and TRANSCRIPTION_QUEUE_TOKEN_FILE must both be set")
    try:
        return jobq.Client(url, jobq.read_token(Path(token_file)))
    except (OSError, ValueError) as e:
        raise Refusal(f"the queue's address or token file is not usable ({type(e).__name__})")


# ---------------------------------------------------------------------------
# May this machine do this, right now?
# ---------------------------------------------------------------------------


def _records_missing() -> str | None:
    """Every record whose absence would make done books look undone."""
    if os.name != "nt" and not os.getenv("ESTATE_TRAINING_ROOT"):
        return "ESTATE_TRAINING_ROOT is not set, and its default is a path of another system"
    if not ingest_queue.TRANSCRIPTS_DIR.is_dir():
        return "the transcripts folder is not there"
    for path, what in ((ingest_queue.STATE_PATH, "the ingest state file"), (ingest_queue.SITE / "catalog.csv", "site/catalog.csv"),
                       (ingest_queue.SITE / "ebooks.json", "site/ebooks.json (without it a book that has an EPUB would be transcribed)"),
                       (ingest_queue.SITE / "chapters.json", "site/chapters.json")):
        if not path.is_file():
            return f"{what} is not there"
    try:
        if not ingest_queue.load_state(ingest_queue.STATE_PATH)["books"]:
            return "the ingest state file holds no books"
        if not ingest_queue.load_ebooks() or not ingest_queue.load_catalog():
            return "the catalogue or the ebook list is empty"
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return f"a record is unreadable ({type(e).__name__}: {e})"
    return None


def require_ready() -> None:
    """Raises. The writer record first: it is the one that says whose job this is."""
    if not run_mode.env_on("TRANSCRIPTION_JOBS_ENABLED"):
        raise Refusal("TRANSCRIPTION_JOBS_ENABLED is off")
    active_writer.require()
    library_guard.check()
    if not os.getenv("TRANSCRIPTION_WORKER_COMMIT") or not os.getenv("TRANSCRIPTION_WORKER_DIGEST"):
        # A ready worker refuses a job that does not name them, and that uses the job up.
        raise Refusal("TRANSCRIPTION_WORKER_COMMIT and TRANSCRIPTION_WORKER_DIGEST must name the worker image")
    if not _SHA.fullmatch(os.getenv("TRANSCRIPTION_MODEL_SHA256") or ""):
        raise Refusal("TRANSCRIPTION_MODEL_SHA256 must be the SHA-256 of the model's weights (model.bin)")
    why = _records_missing()
    if why:
        raise Refusal(why)


def _control_dict() -> dict:
    return asdict(ingest_control.read_control())


def read_control() -> ingest_control.ControlState:
    """The owner's controls, from a child that is killed if Firestore hangs. Anything but a
    document that was really read is unreadable, and unreadable is shut. ingest_control
    itself calls a machine without a credential "not paused": right for a person starting
    the ingester by hand on a fresh checkout, wrong for an unattended writer."""
    got = bounded_call.call(_control_dict, timeout=CONTROL_TIMEOUT_S)
    if not got.ok:
        return ingest_control.ControlState(readable=False, error=got.error or "no answer in time")
    state = ingest_control.ControlState(**got.value)
    if state.error:
        state.readable = False
    return state


def gate(control: ingest_control.ControlState, now: datetime) -> str | None:
    """Why no book may start now, in words, or None."""
    if not control.readable:
        return f"the owner's pause cannot be read ({control.error}) - treated as PAUSED"
    window_ok = ingest_control.may_start_new_book(now)
    blocked = ingest_control.control_defers_check(control, now) or \
        ingest_control.control_blocks_start(control, now, window_ok=window_ok)
    if blocked:
        return blocked
    if not window_ok and not run_mode.env_on("TRANSCRIPTION_OUTSIDE_WINDOW"):
        return "outside the nightly window, and TRANSCRIPTION_OUTSIDE_WINDOW is off"
    return None


# ---------------------------------------------------------------------------
# What this machine remembers between ticks
# ---------------------------------------------------------------------------


@dataclass
class Memo:
    """``withdrawn`` job ids we cancelled ourselves; ``pack_tries`` per job; ``bad`` results that
    are to be refused when the gates open; and what is known of the library, so that a tick
    with nothing new in it reads no file and walks no folder: ``places`` (which file a book
    is), ``files`` (that file's checksum and length, good while its size and time of change
    stay), ``unsent`` (books that could not be sent, and until when they are left alone).

    Losing it costs work, and withdrawn jobs then read as cancelled by a person: reported,
    not restarted."""

    withdrawn: list = field(default_factory=list)
    pack_tries: dict = field(default_factory=dict)
    bad: dict = field(default_factory=dict)
    places: dict = field(default_factory=dict)
    files: dict = field(default_factory=dict)
    unsent: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Memo":
        try:
            raw = json.loads(MEMO_PATH.read_text(encoding="utf-8"))
            blank = cls()
            return cls(**{k: raw[k] for k, v in asdict(blank).items() if type(raw.get(k)) is type(v)})
        except (OSError, ValueError, TypeError, AttributeError):
            return cls()

    def save(self) -> None:
        write_json_atomic(MEMO_PATH, asdict(self))


# ---------------------------------------------------------------------------
# Handing out
# ---------------------------------------------------------------------------


def job_key(book_id: str, sha256: str) -> str:
    """One book and one exact file: the same for ever. A replaced m4b is another job."""
    key = f"{book_id}:{sha256}"
    if len(key) > MAX_KEY:
        digest = hashlib.sha256(book_id.encode("utf-8")).hexdigest()[:16]
        key = f"{book_id[:MAX_KEY - len(sha256) - 18]}~{digest}:{sha256}"
    return key


def book_part(key: str) -> str:
    """Which book a key is of, whatever the file."""
    return key.rsplit(":", 1)[0]


def book_queue(control: ingest_control.ControlState) -> list[QueueItem]:
    """The existing queue, built the way ingest_books.run builds it, best book first."""
    return _queue(ingest_queue.count_reviews_by_book_id(), control.priority_front)


def _queue(reviews: dict, priority: list | None) -> list[QueueItem]:
    from app.core import book_text

    return ingest_queue.build_queue(state=ingest_queue.load_state(ingest_queue.STATE_PATH), review_counts=reviews,
                                    pdf_classifier=book_text.classify_pdf, priority_front=priority)


def needing_a_transcript(queue: list[QueueItem]) -> list[QueueItem]:
    """The books ingest_books.run would transcribe: its own two questions, asked of it."""
    return [i for i in queue if i.needs_gpu and not ingest_books._transcript_for(i.title)]


def facts(path: Path, rel: str, memo: Memo) -> tuple[str, int, float]:
    """SHA-256, size and length of a file. Known while size and time of change are the same;
    the checksum then comes from the archive's record if it is of this very file, and is
    computed otherwise. OSError when the file changes while it is read."""
    before = path.stat()
    same = [before.st_size, before.st_mtime_ns]
    if (memo.files.get(rel) or [])[:2] == same:
        _, _, sha, seconds = memo.files[rel]
        return sha, before.st_size, seconds
    from scripts import archive_audio_r2

    entry = archive_audio_r2.load_manifest()[0].get(rel) or {}
    if [entry.get("size"), entry.get("mtime_ns")] == same and entry.get("sha256"):
        sha = entry["sha256"]
    else:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while block := fh.read(1 << 20):
                digest.update(block)
        sha = digest.hexdigest()
    seconds = worker_audio.probe_duration(path)
    after = path.stat()
    if [after.st_size, after.st_mtime_ns] != same:
        raise OSError("the file changed while it was read")
    memo.files[rel] = [*same, sha, seconds]
    return sha, before.st_size, seconds


def build_spec(item: QueueItem, rel: str, sha256: str, size: int, duration_s: float) -> dict:
    """The job. Everything in it follows from the book and its file, so that sending it again
    is recognisably the same request."""
    hours = duration_s / 3600
    spec = {
        "kind": KIND, "key": job_key(item.book_id, sha256), "priority": "normal",
        "code": {"commit": os.getenv("TRANSCRIPTION_WORKER_COMMIT"), "image_digest": os.getenv("TRANSCRIPTION_WORKER_DIGEST")},
        "args": ["--batch-size", str(_int("TRANSCRIPTION_BATCH_SIZE", settings.DEFAULT_BATCH, 1, settings.MAX_BATCH))],
        "inputs": [{"name": settings.INPUT_NAME, "sha256": sha256, "bytes": size,
                    "source": {"root": os.getenv("TRANSCRIPTION_SOURCE_ROOT") or "audiobooks", "path": rel}}],
        "payload": {"schema": 1, "book_id": item.book_id, "title": item.title, "stem": transcript_filename_stem(item.title),
                    "source": rel, "duration_s": round(duration_s, 3),
                    "model_sha256": os.getenv("TRANSCRIPTION_MODEL_SHA256"), **settings.MADE_WITH},
        # Card: measured, 7.1 GB at batch 8 on the card this is for. Memory: computed (about 5 GB,
        # most of it the moment the weights are loaded); too little ends a job, so more is asked.
        "resources": {"cpu": _int("TRANSCRIPTION_CPUS", 4, 1, 1024), "gpu": True,
                      "ram_mb": _int("TRANSCRIPTION_RAM_MB", 8192, 16, 1 << 20),
                      "vram_mb": _int("TRANSCRIPTION_VRAM_MB", 8000, 1, 1 << 20),
                      # its samples at 32 kB a second, checkpoint and result; the worker adds the m4b itself
                      "disk_mb": int(duration_s * 0.032) + 1024,
                      "workers": 1},
        # Ten times slower than the slowest usual book, and at least an hour.
        "timeout_s": int(min(86400, 3600 + hours * 450)),
        "max_attempts": 3, "max_lost": 2, "resumable": True, "deterministic": False,
    }
    return spec


@dataclass
class Report:
    """What a tick found and did. Nothing in it is an instruction to anybody but a person."""

    blocked: str = ""
    sent: list = field(default_factory=list)
    would_send: list = field(default_factory=list)
    open: list = field(default_factory=list)
    waiting: list = field(default_factory=list)
    placed: list = field(default_factory=list)
    finished: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    withdrawn: list = field(default_factory=list)
    restored: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    failed: list = field(default_factory=list)

    def problem(self, what: str, why: str) -> None:
        self.problems.append({"what": what, "why": why})

    def save(self) -> None:
        write_json_atomic(REPORT_PATH, {"at": ingest_control.phoenix_now().isoformat(), **asdict(self)})

    def lines(self) -> list[str]:
        out = [f"blocked: {self.blocked}"] if self.blocked else []
        for name in ("sent", "would_send", "open", "waiting", "placed", "finished", "rejected", "withdrawn", "restored"):
            out += [f"{name.replace('_', ' ')}: {x}" for x in getattr(self, name)]
        out += [f"FAILED, waits for a person: {f['key']} ({f['id']}): {f['error']}" for f in self.failed]
        out += [f"problem: {p['what']}: {p['why']}" for p in self.problems]
        return out or ["nothing to do"]


class Tick:
    def __init__(self, client: jobq.Client, memo: Memo, report: Report, now: datetime):
        self.client, self.memo, self.report, self.now = client, memo, report, now
        self._files: list[Path] | None = None

    # -- hand out
    def library(self) -> list[Path]:
        """Every m4b. A walk over the whole library, so at most once a tick, and only when a book
        is asked for whose file is not known."""
        if self._files is None:
            self._files = [p for p in ROOT_DIR.rglob("*") if p.suffix.lower() == ".m4b"]
        return self._files

    def place_of(self, item: QueueItem, rows: list) -> Path:
        """The book's file: the one it was last time, while that is there and the catalogue says
        nothing else about the title; otherwise asked of the resolver."""
        from app.core.m4b_resolver import resolve_book_file

        says = [r.get("cover_href") or "" for r in rows if r.get("title") == item.title]
        rel, said = (self.memo.places.get(item.book_id) or [None, None])[:2]
        if rel and said == [item.title, *says] and (ROOT_DIR / rel).is_file():
            return ROOT_DIR / rel
        path = resolve_book_file(item.title, rows=rows, root=ROOT_DIR, files=self.library())
        self.memo.places[item.book_id] = [relative_key(path, ROOT_DIR), [item.title, *says]]
        return path

    def locate(self, item: QueueItem, rows: list) -> dict | None:
        """The job for this book, or None and a line in the report."""
        left = self.memo.unsent.get(item.book_id)
        if left and self.now < datetime.fromisoformat(left["until"]):
            self.report.problem(item.title, left["why"])
            return None
        try:
            path = self.place_of(item, rows)
            rel = relative_key(path, ROOT_DIR)
            if not transcript_filename_stem(item.title):
                raise ValueError("its title gives no file name for a transcript")
            if any(part.startswith(".") for part in rel.split("/")) or not check.is_relative_source(rel):
                raise ValueError("the queue cannot name its path")
            spec = build_spec(item, rel, *facts(path, rel, self.memo))
        except (OSError, ValueError, JobError) as e:
            why = f"cannot be sent: {e}"
            self.memo.unsent[item.book_id] = {"why": why, "until": (self.now + timedelta(hours=UNSENT_HOURS)).isoformat()}
            self.report.problem(item.title, why)
            return None
        self.memo.unsent.pop(item.book_id, None)
        return spec

    def may_hand_out(self, wanted: list[QueueItem]) -> str | None:
        """What is wrong with the whole list, or None."""
        limit = _int("TRANSCRIPTION_MAX_BACKLOG", 100, 1, 100000)
        if len(wanted) > limit:
            return (f"{len(wanted)} books seem to need a transcript, more than {limit}: that looks like a lost record, not like new "
                    "books. A person who knows better raises TRANSCRIPTION_MAX_BACKLOG")
        failed = {book_part(f["key"]) for f in self.report.failed}
        stuck = [i.title for i in wanted if book_part(job_key(i.book_id, "0" * 64)) in failed]  # as long as a real key: it may shorten the id
        limit = _int("TRANSCRIPTION_MAX_FAILED", 1, 0, 10000)
        if len(stuck) > limit:
            return (f"{len(stuck)} books that need a transcript have a failed job ({', '.join(stuck[:5])}): that looks like the worker, "
                    "not like the books. Nothing more is sent until a person has looked (--retry ID, or TRANSCRIPTION_MAX_FAILED)")
        return None

    def hand_out(self, wanted: list[QueueItem], control: ingest_control.ControlState, dry_run: bool) -> None:
        rows = ingest_queue.load_catalog()
        under_way = {book_part(k): k for k in self.report.open}
        under_way |= {book_part(j["key"]): j["key"] for j in self.client.list(kind=KIND, state="uploaded")}
        room = _int("TRANSCRIPTION_MAX_OPEN", 2, 1, 50) - len(self.report.open)
        names: set[str] = set()
        for item in wanted:
            if room <= 0:
                return
            late = ingest_control.deadline_blocks_start(control, self.now, audio_seconds=item.duration_sec)
            if late:
                self.report.problem(item.title, late)
                continue
            spec = self.locate(item, rows)
            if spec is None:
                continue
            other = under_way.get(book_part(spec["key"]), spec["key"])
            if other != spec["key"]:
                self.report.problem(item.title, f"a job for another file of this book is under way ({other}); this file waits for its end")
                continue
            stem = spec["payload"]["stem"]
            if stem in names:
                self.report.problem(item.title, f"another book of this tick already has the transcript name {stem}")
                continue
            names.add(stem)
            room -= self.send(spec, dry_run)

    def send(self, spec: dict, dry_run: bool) -> int:
        """1 when this job takes a place, 0 when it was settled before."""
        key = spec["key"]
        known = self.client.list(kind=KIND, key=key)
        if known:
            return self.known(known[0])
        if dry_run:
            self.report.would_send.append(key)
            return 1
        active_writer.require()
        got = self.client.submit(spec)
        if got.get("created"):
            self.report.sent.append(key)
            return 1
        # Somebody sent the same key between the look and this: one job all the same.
        return self.known(got["job"])

    def known(self, job: dict) -> int:
        state = job["state"]
        if state == "done":
            self.report.problem(job["key"], "the queue says done, but there is no transcript here; a person has to look")
        elif state == "cancelled" and job["id"] not in self.memo.withdrawn:
            self.report.problem(job["key"], f"cancelled by a person; --retry {job['id']} brings it back")
        return 0        # failed is reported for all jobs at once; queued and running are counted already

    # -- the gates
    def withdraw(self) -> None:
        """The gates are shut: nothing that nobody started may start. A job with an attempt
        behind it has started, and so has one that was given back; and withdrawing it would
        give it new attempts."""
        for job in self.client.list(kind=KIND, state="queued"):
            if job["attempts"] or job["failures"] or job["lost"] or job["releases"]:
                continue
            if job["id"] not in self.memo.withdrawn:
                self.memo.withdrawn.append(job["id"])
                self.memo.save()        # before the call: a kill after it must not make it a person's
            active_writer.require()
            try:
                after = self.client.cancel(job["id"])
            except jobq.Refused as e:
                self.report.problem(job["key"], f"could not be withdrawn: {e}")
                continue
            if after["state"] != "cancelled":
                self.report.problem(job["key"], "a worker took it in the moment it was withdrawn; it stops at its next heartbeat")
            self.report.withdrawn.append(job["key"])

    def restore(self, books: list[QueueItem]) -> None:
        """The gates are open again: what we withdrew goes back, if the book still needs it."""
        wanted = {i.book_id for i in books}
        room = _int("TRANSCRIPTION_MAX_OPEN", 2, 1, 50) - len(self.report.open)
        for job_id in list(self.memo.withdrawn):
            try:
                job = self.client.get(job_id)
            except jobq.Refused as e:
                self.report.problem(job_id, f"withdrawn, and the queue no longer knows it: {e}")
                self.memo.withdrawn.remove(job_id)
                continue
            if job["state"] == "running" and job.get("cancel_requested"):
                continue
            if job["state"] == "cancelled" and (job.get("payload") or {}).get("book_id") in wanted:
                if room <= 0:
                    continue
                active_writer.require()
                self.client.retry(job_id)
                self.report.restored.append(job["key"])
                self.report.open.append(job["key"])
                room -= 1
            self.memo.withdrawn.remove(job_id)
            self.memo.save()

    # -- take back
    def take_back(self, gates_open: bool) -> int:
        """How many books were packed."""
        packed = 0
        uploaded = self.client.list(kind=KIND, state="uploaded")
        self.memo.bad = {k: v for k, v in self.memo.bad.items() if k in {j.get("id") for j in uploaded}}
        for brief in uploaded:
            what = str(brief.get("key"))
            try:
                packed += self.take(self.client.get(brief["id"]), gates_open)
            except (jobq.Unreachable, jobq.Refused, OSError) as e:
                self.report.problem(what, f"its result waits in the queue: {e}")
            except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
                # One job that is not what it should be must not stop the others.
                self.report.problem(what, f"its job or result is malformed ({type(e).__name__}: {e}); a person has to look")
        return packed

    def take(self, job: dict, gates_open: bool) -> int:
        known = self.memo.bad.get(job["id"])
        if known and known[0] == job["result"]["sha256"]:
            self.bad(job, known[1], retry=known[2], gates_open=gates_open)
            return 0
        try:
            stem, entries = identify(job)
            target = ingest_queue.TRANSCRIPTS_DIR / f"{stem}.json"
            if not in_place(target, entries):
                self.fetch_and_place(job, stem, entries, target)
        except (jobq.BadBytes, check.BadTranscript) as e:
            self.bad(job, str(e), retry=True, gates_open=gates_open)
            return 0
        except Conflict as e:
            self.bad(job, str(e), retry=False, gates_open=gates_open)
            return 0
        if not gates_open:
            self.report.placed.append(job["key"])
            return 0
        verdict, packed = self.pack(job, str(job["payload"]["title"]), target)
        if verdict:
            active_writer.require()
            self.client.accept(job["id"], job["result"]["sha256"])
            self.memo.pack_tries.pop(job["id"], None)
            self.report.finished.append(job["key"])
        return packed

    def fetch_and_place(self, job: dict, stem: str, entries: dict, target: Path) -> None:
        title = str(job["payload"]["title"])
        data, txt, said = fetch_and_check(self.client, job, stem, entries)
        if target.exists():
            raise Conflict("there is already another transcript of this name; it is never overwritten")
        ingest_books._transcript_index = None
        if ingest_books._transcript_for(title):
            raise Conflict("another transcript answers for this title")
        active_writer.require()
        place(target, data, txt)
        ingest_books._transcript_index = None
        if any(word in said for word in DAMAGE):
            # The transcript is good by every rule; the file it was made from may not be.
            lines = [line for line in said.splitlines() if any(word in line for word in DAMAGE)]
            self.report.problem(title, f"transcribed, but ffmpeg found the m4b damaged in {len(lines)} place(s), first: {lines[0][:300]}")

    def bad(self, job: dict, why: str, *, retry: bool, gates_open: bool) -> None:
        """Refuse a result; while the gates are shut only remember to, for a refused job starts again."""
        if not gates_open:
            self.memo.bad[job["id"]] = [job["result"]["sha256"], why, retry]
            self.memo.save()
            self.report.problem(str(job["key"]), f"its result will be refused when the gates open: {why}")
            return
        active_writer.require()
        after = self.client.reject(job["id"], job["result"]["sha256"], why, retry=retry)
        self.memo.bad.pop(job["id"], None)
        self.report.rejected.append({"key": job["key"], "id": job["id"], "why": why, "now": after["state"]})

    def pack(self, job: dict, title: str, target: Path) -> tuple[bool, int]:
        """The existing steps, unchanged. ``(may the result be accepted, books packed)``."""
        tries = self.memo.pack_tries.get(job["id"], 0)
        if tries >= PACK_TRIES:
            self.report.problem(title, f"its transcript is in place, but packing failed {tries} times; a person has to look "
                                       "(`ingest_books --run --no-transcribe` packs it; the job is accepted after that)")
        with ingest_books._Lock(ingest_books.LOCK_PATH) as lock:
            if not lock.acquired:
                self.report.problem(title, "an ingest run is at work; packed at the next tick")
                return False, 0
            ingest_books._transcript_index = None
            state = ingest_queue.load_state(ingest_queue.STATE_PATH)
            if ingest_queue.is_done(state, job["payload"]["book_id"]):
                return True, 0
            if tries >= PACK_TRIES:
                return False, 0
            # The reviews decide only the order, and they are a network call.
            item = next((i for i in _queue({}, None) if i.book_id == job["payload"]["book_id"]), None)
            if item is None or item.source != "transcript":
                self.report.problem(title, "no longer needs a transcript (another source answers for it); the transcript is kept, not packed")
                return True, 0
            if ingest_books._transcript_for(item.title) != target:
                # It came between the placing and now. An end all the same, or it would come round for ever.
                self.bad(job, "another transcript answers for this title; nothing was packed", retry=False, gates_open=True)
                return False, 0
            return self._pack(job, item, state)

    def _pack(self, job: dict, item: QueueItem, state: dict) -> tuple[bool, int]:
        try:
            stats = ingest_books.pack_one(item, ingest_queue.load_chapters(), state)
        except Exception as e:  # what ingest_books.run does with one bad book
            ingest_queue.mark(state, item.book_id, ingest_queue.STATUS_FAILED, title=item.title, reason=f"{type(e).__name__}: {e}"[:300])
            ingest_queue.save_state(state, ingest_queue.STATE_PATH)
            self.memo.pack_tries[job["id"]] = self.memo.pack_tries.get(job["id"], 0) + 1
            self.memo.save()
            self.report.problem(item.title, f"transcribed, but not packed: {type(e).__name__}: {e}")
            return False, 0
        ingest_queue.save_state(state, ingest_queue.STATE_PATH)
        if not stats:
            # The text was refused; pack_one has recorded why. Another transcription would not change it.
            why = (state.get("books") or {}).get(item.book_id, {}).get("reason")
            self.report.problem(item.title, f"transcribed, but the pack was refused: {why}")
        return True, 1 if stats else 0


class Conflict(RuntimeError):
    """A good result that may not be used: something else already stands where it would go."""


def identify(job: dict) -> tuple[str, dict]:
    """The transcript's name and the result's files. Raises when book, file, key, name and
    files do not belong together."""
    payload, result = job.get("payload"), job["result"]
    if not isinstance(payload, dict) or not isinstance(payload.get("stem"), str) or not payload["stem"]:
        raise check.BadTranscript("the job does not say which book it is")
    stem = payload["stem"]
    if transcript_filename_stem(str(payload.get("title"))) != stem:
        raise check.BadTranscript("the job's title and its transcript name do not belong together")
    if job["key"] != job_key(str(payload.get("book_id")), job["inputs"][0]["sha256"]):
        raise check.BadTranscript("the job's key is not the one of its book and file")
    entries = {f["path"]: f for f in result["files"]}
    names = {f"{stem}.json", f"{stem}.txt", settings.REPORT_NAME}
    if set(entries) != names or len(result["files"]) != 3:
        raise check.BadTranscript(f"the result holds {sorted(entries)}, not {sorted(names)}")
    if jobq.result_sha256(result["files"], result["data"]) != result["sha256"]:
        raise jobq.BadBytes("the result's checksum is not the checksum of its files")
    return stem, entries


def in_place(target: Path, entries: dict) -> bool:
    """Is this very result in the transcripts folder already? Only a checked one ever gets
    there, so it is neither fetched nor checked again."""
    for path in (target, target.with_suffix(".txt")):
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != entries[path.name]["sha256"]:
            return False
    return True


def fetch_and_check(client: jobq.Client, job: dict, stem: str, entries: dict) -> tuple[bytes, bytes, str]:
    """The json and txt bytes of a finished job, and what ffmpeg said. Raises BadBytes or
    BadTranscript."""
    payload = job["payload"]
    length = payload["duration_s"]
    if isinstance(length, bool) or not isinstance(length, (int, float)):
        raise TypeError("payload.duration_s is not a number")
    data, txt, said = (client.fetch(job["id"], entries[n], MAX_RESULT_BYTES) for n in (f"{stem}.json", f"{stem}.txt", settings.REPORT_NAME))
    try:
        doc, report = json.loads(data), json.loads(said)
    except ValueError:
        raise check.BadTranscript("the result is not JSON")
    check.check(doc, float(length))
    check.check_coverage(report, doc["meta"])
    if doc["meta"]["source_m4b"] != payload.get("source") or report.get("input_sha256") != job["inputs"][0]["sha256"]:
        raise check.BadTranscript("the transcript was made from another file than the job's")
    want = os.getenv("TRANSCRIPTION_MODEL_SHA256")
    if report.get("model_sha256") != want:
        raise check.BadTranscript(f"the transcript was made with the weights {report.get('model_sha256')}, not {want}")
    if txt != check.render_txt(doc["segments"]).encode("utf-8"):
        raise check.BadTranscript("the text file is not the rendering of the transcript")
    return data, txt, str(report.get("ffmpeg_stderr") or "")


def place(target: Path, data: bytes, txt: bytes) -> None:
    """Into the transcripts folder, the json last: its presence is what "transcribed" means.
    The temp names end in .tmp, so that nothing that looks for *.json meets half of one."""
    write_atomic(target.with_suffix(".txt"), txt)
    write_atomic(target, data)


# ---------------------------------------------------------------------------
# A tick
# ---------------------------------------------------------------------------


def _publish(packed: int, report: Report) -> None:
    """What a scheduled ingest fire does after it packed something."""
    state = ingest_queue.load_state(ingest_queue.STATE_PATH)
    try:
        ingest_books._write_receipt(state, packed, 0, False)
        ingest_books.publish_index(state)
    except Exception as e:
        report.problem("index", f"packed, but the index was not published: {type(e).__name__}: {e}")


def tick(client: jobq.Client, *, dry_run: bool = False, now: datetime | None = None) -> Report:
    now = now or ingest_control.phoenix_now()
    report, memo = Report(), Memo.load()
    t = Tick(client, memo, report, now)
    control = read_control()        # before anything: shut, a tick may only fetch and place
    report.blocked = gate(control, now) or ""
    if not dry_run:
        packed = t.take_back(not report.blocked)
        if packed:
            _publish(packed, report)
        if report.blocked:
            t.withdraw()
    ingest_books._transcript_index = None
    wanted = [] if report.blocked else needing_a_transcript(book_queue(control))
    for state in ("queued", "running"):
        for job in client.list(kind=KIND, state=state):
            report.open.append(job["key"])
            if state == "queued":       # in words, from the queue: no worker awake, another image, paused
                report.waiting.append(f"{job['key']}: {client.get(job['id']).get('waiting')}")
    report.failed = [{"id": j["id"], "key": j["key"], "error": (j.get("error") or {}).get("message") or (j.get("error") or {}).get("code")}
                     for j in client.list(kind=KIND, state="failed")]
    if not report.blocked:
        report.blocked = t.may_hand_out(wanted) or ""
        if not report.blocked:
            if not dry_run:
                t.restore(wanted)
            t.hand_out(wanted, control, dry_run)
    if not dry_run:
        memo.save()
        report.save()
    return report


def run(*, dry_run: bool = False, client: jobq.Client | None = None, now: datetime | None = None) -> Report:
    require_ready()
    with contextlib.ExitStack() as held:
        try:
            held.callback(file_lock.lock(LOCK_PATH, exclusive=True).close)
        except file_lock.Busy:
            raise Refusal("another tick is at work")
        return tick(client or make_client(), dry_run=dry_run, now=now)


def status(client: jobq.Client) -> list[str]:
    out = []
    for job in client.list(kind=KIND):
        if job["state"] == "done":
            continue
        error = (job.get("error") or {}).get("message") or ""
        out.append(f"{job['state']:<10} {job['id']} {job['key']} attempts {job['attempts']}"
                   f"{' ' + str(job['progress']['pct']) + '%' if job['state'] == 'running' else ''}{' ' + error if error else ''}")
    return out or ["no open or failed jobs"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--run", action="store_true")
    what.add_argument("--dry-run", action="store_true")
    what.add_argument("--status", action="store_true")
    what.add_argument("--retry", metavar="ID")
    args = ap.parse_args(argv)
    try:
        if args.status:
            lines = status(make_client())
        elif args.retry:
            require_ready()
            lines = [f"{args.retry} is {make_client().retry(args.retry)['state']} again"]
        else:
            lines = run(dry_run=args.dry_run).lines()
    except run_mode.RunRefused as e:
        # Off is what a machine is by default, and not a failure of the schedule.
        off = isinstance(e, Refusal) and not run_mode.env_on("TRANSCRIPTION_JOBS_ENABLED")
        print(f"[transcription] {'idle' if off else 'REFUSED'}: {e}", flush=True)
        return 0 if off else e.exit_code
    except (jobq.Unreachable, jobq.Refused) as e:
        print(f"[transcription] the queue: {e}", flush=True)
        return 1
    for line in lines:
        print(f"[transcription] {line}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
