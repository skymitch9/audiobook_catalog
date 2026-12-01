"""Is the library really here? Asked before anything is uploaded or published.

The pipeline treats the library folder as the truth: what is not in it drops out
of the catalogue, the ebook shelf and the search index, and STEP 0b downloads it
again from Drive. A disk that did not mount looks exactly like a library somebody
emptied. Until 2026-12-01 nothing told the two apart: ``app/main.py`` would
publish whatever it found, and STEP 1b would publish an EMPTY ebook shelf.

A run is refused (``LibraryRefused``, exit code 4, the lock released, nothing
written) when:

1. the folder is missing, is not a folder, or cannot be read through;
2. **the sentinel is missing or is the wrong one.** ``.audiobook-library.json``
   sits in the library root and carries a random id. It is written once, by hand,
   INTO the mounted disk, so an empty mount point cannot contain it, and a
   DIFFERENT disk mounted in the same place carries a different id. That is the
   only check that can tell "unmounted" from "emptied", so it is required on
   every system but Windows. Windows keeps working without one until one exists;
   after that it is required there too (the id is remembered);
3. it holds no audiobooks at all;
4. it lost too much since the last known good state.

Rule 4's baseline is a HIGH-WATER MARK (``output_files/library_guard.json``): it
only rises by itself, so a slow leak of 1% a run cannot creep past it. It comes
down one way, ``accept``, run by a person after a deliberate clean-up. With no
mark yet, the committed ``site/catalog.csv`` is the baseline for the audiobook
count and ``site/ebooks.json`` (when this machine has one) for the ebooks. A state
file that exists but is null or malformed refuses: it is not "no mark yet".
⚠️ NOT upload_manifest.json: measured 2026-12-01, 125 of its 1,553
entries name files that were since renamed or replaced, so a healthy library is
8% "smaller" than it.

What counts: a file with a book's extension and at least one byte, outside the
staging pile (app/core/library_layout.py). A folder that vanishes while the tree
is being counted makes the count start again; a library that will not stand still
is ``LibraryBusy``, which still refuses a run but is not "missing".

    python -m app.core.library_guard status          # what a run would decide
    python -m app.core.library_guard init-sentinel   # once, on the mounted disk
    python -m app.core.library_guard accept          # "yes, I removed those"

Tuning (percent lost, against the mark): LIBRARY_MAX_SHRINK_PCT (2),
CATALOG_MAX_SHRINK_PCT (2), EBOOK_MAX_SHRINK_PCT (15; a real clean-up once set
aside 8% of the ebooks in one run). Up to MIN_ALLOWED_LOSS items are always
allowed, so a small library is not frozen by rounding. LIBRARY_SENTINEL is
``required`` or ``optional``.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from app.config import EXTS, OUTPUT_DIR, ROOT_DIR, SITE_CSV_NAME, SITE_DIR
from app.core.atomic_json import write_json_atomic
from app.core.library_layout import EXCLUDED_DIR_NAMES
from app.core.run_mode import EXIT_LIBRARY, RunRefused

SENTINEL_NAME = ".audiobook-library.json"
STATE_PATH: Path = OUTPUT_DIR / "library_guard.json"
CATALOG_CSV: Path = SITE_DIR / SITE_CSV_NAME
EBOOKS_JSON: Path = SITE_DIR / "ebooks.json"
MIN_ALLOWED_LOSS = 3
# A clean walk is required; this is how often one is tried when a folder vanishes
# under it (a sort or a converter is working), and the pause between two tries.
COUNT_TRIES = 4
RECOUNT_WAIT_S = 0.5

AUDIO_EXTS = frozenset(e.lower() for e in EXTS)
EBOOK_EXTS = frozenset({".pdf", ".epub", ".mobi", ".azw3"})  # app.metadata.COMPANION_EXTS


class LibraryRefused(RunRefused):
    """The library is missing, empty or far too small. Nothing was changed."""

    exit_code = EXIT_LIBRARY


class LibraryBusy(LibraryRefused):
    """It is there, but folders come and go while it is being counted. The next
    look will do; nobody has to repair anything."""


class _Vanished(Exception):
    """Something listed a moment ago is gone: count again."""


@dataclass(frozen=True)
class Counts:
    audio: int
    ebooks: int
    library_id: str | None


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------


def _pct(name: str, default: float) -> float:
    """A percentage setting, clamped to 0..50. Unreadable means the default: a
    typo must never read as "no limit"."""
    try:
        return min(50.0, max(0.0, float(os.getenv(name) or default)))
    except ValueError:
        return default


def allowed_loss(baseline: int, pct: float) -> int:
    return max(int(baseline * pct / 100.0), min(MIN_ALLOWED_LOSS, max(0, baseline - 1)))


def too_small(now: int, baseline: int, pct: float) -> bool:
    """Below the mark by more than the tolerance. Zero is always too small for
    a baseline that was not."""
    if baseline <= 0:
        return False
    return now <= 0 or baseline - now > allowed_loss(baseline, pct)


def sentinel_required() -> bool:
    want = (os.getenv("LIBRARY_SENTINEL") or "").strip().lower()
    if want in ("required", "optional"):
        return want == "required"
    return os.name != "nt"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def load_state() -> dict:
    """The last known good state; {} when there is none. ⚠️ A state that is there
    but unreadable, null or malformed REFUSES: treating it as "no state" would
    silently drop the high-water mark."""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # ValueError: bad JSON, bad UTF-8
        raise _bad_state(f"unreadable ({type(e).__name__})")
    if not _well_formed(data):
        raise _bad_state("malformed")
    return data


def _bad_state(how: str) -> LibraryRefused:
    return LibraryRefused(f"{STATE_PATH.name} is {how}: the last known size of the library is unknown. Fix or restore "
                          "the file, or run `python -m app.core.library_guard accept` after checking the library.")


def _well_formed(data) -> bool:
    """Is this something record() or accept() wrote? Both always write a count of
    at least one audiobook."""
    def whole(key, least):
        n = data.get(key, least)
        return isinstance(n, int) and not isinstance(n, bool) and n >= least

    return (isinstance(data, dict) and "audio" in data and whole("audio", 1) and whole("ebooks", 0)
            and whole("catalog_rows", 0) and isinstance(data.get("library_id"), (str, type(None))))


def _save_state(state: dict) -> None:
    write_json_atomic(STATE_PATH, dict(state, updated_at=datetime.now(timezone.utc).isoformat()), indent=1)


def _int(state: dict, key: str) -> int:
    try:
        return max(0, int(state.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def csv_rows(path: Path) -> int:
    """Data rows of a catalogue CSV; 0 when there is none."""
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return sum(1 for _ in csv.DictReader(fh))
    except FileNotFoundError:
        return 0


# ---------------------------------------------------------------------------
# Looking at the disk
# ---------------------------------------------------------------------------


def read_sentinel(root: Path) -> str | None:
    """The library id in the sentinel, or None when there is no usable one."""
    try:
        raw = json.loads((root / SENTINEL_NAME).read_text(encoding="utf-8"))
        return str(raw["library_id"]) or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def shelf_rows(path: Path) -> int:
    """Ebooks the published shelf lists that count() would count; 0 when there is
    no usable shelf (it is not in git, so a fresh clone has none)."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["ebooks"]
        paths = [PureWindowsPath(str(r["path"])) for r in rows if isinstance(r, dict) and r.get("path")]
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    return sum(p.suffix.lower() in EBOOK_EXTS
               and not any(part.casefold() in EXCLUDED_DIR_NAMES for part in p.parts[:-1]) for p in paths)


def _count_once(root: Path) -> tuple[int, int]:
    def fail(e: OSError):
        if isinstance(e, FileNotFoundError) and e.filename and Path(e.filename) != root:
            raise _Vanished
        raise LibraryRefused(f"part of the library could not be read ({type(e).__name__}: {e.strerror})")

    audio = ebooks = 0
    for folder, dirs, names in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if d.casefold() not in EXCLUDED_DIR_NAMES]
        for name in names:
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTS and ext not in EBOOK_EXTS:
                continue
            full = False
            try:
                full = os.path.getsize(os.path.join(folder, name)) > 0  # an empty file is a missing book
            except OSError as e:
                fail(e)
            audio += full and ext in AUDIO_EXTS
            ebooks += full and ext in EBOOK_EXTS
    return audio, ebooks


def count(root: Path) -> Counts:
    """Walk the library. An unreadable folder REFUSES rather than counting less,
    and only a walk that saw nothing vanish is believed."""
    for _ in range(COUNT_TRIES):
        try:
            audio, ebooks = _count_once(root)
            return Counts(audio, ebooks, read_sentinel(root))
        except _Vanished:
            time.sleep(RECOUNT_WAIT_S)
    raise LibraryBusy("the library is changing while it is being counted")


def _check_sentinel(got: str | None, state: dict) -> None:
    known = state.get("library_id")
    if got is None and (known or sentinel_required()):
        raise LibraryRefused(
            f"the library folder has no {SENTINEL_NAME}: the disk is probably not mounted. "
            "(New library? `python -m app.core.library_guard init-sentinel`, once, on the mounted disk.)"
        )
    if known and got != known:
        raise LibraryRefused("the mounted library is not the one this machine knows (its id is different)")


def _check_size(now: Counts, state: dict) -> None:
    pct = _pct("LIBRARY_MAX_SHRINK_PCT", 2.0)
    mark = _int(state, "audio")
    source = "the last known good run"
    if not mark:
        mark, source = csv_rows(CATALOG_CSV), "the published catalogue"
    if now.audio <= 0:
        raise LibraryRefused("the library folder holds no audiobooks at all")
    if too_small(now.audio, mark, pct):
        raise LibraryRefused(
            f"the library holds {now.audio} audiobooks, but {source} had {mark}: more than "
            f"{allowed_loss(mark, pct)} are missing. If they were removed on purpose, run "
            "`python -m app.core.library_guard accept`."
        )
    ebook_mark, source = _int(state, "ebooks"), "the last known good run"
    if not state:
        ebook_mark, source = shelf_rows(EBOOKS_JSON), "the published shelf"
    ebook_pct = _pct("EBOOK_MAX_SHRINK_PCT", 15.0)
    if too_small(now.ebooks, ebook_mark, ebook_pct):
        raise LibraryRefused(f"the library holds {now.ebooks} ebooks, but {source} had {ebook_mark}. "
                             "If they were removed on purpose, run `python -m app.core.library_guard accept`.")


def check(root: Path | None = None) -> Counts:
    """Refuse, or return what is there. Writes nothing."""
    root = Path(ROOT_DIR if root is None else root)
    if not root.is_dir():
        raise LibraryRefused("the library folder does not exist: the disk is probably not mounted")
    state = load_state()
    now = count(root)
    _check_sentinel(now.library_id, state)
    _check_size(now, state)
    return now


def problem(root: Path | None = None) -> str | None:
    """Why a run would be refused, or None. For watchers, which must not raise."""
    try:
        check(root)
    except LibraryRefused as e:
        return str(e)
    return None


def record(now: Counts) -> None:
    """Raise the high-water mark to what was just seen. Never lowers it."""
    state = load_state()
    new = dict(state)
    new["audio"] = max(_int(state, "audio"), now.audio)
    new["ebooks"] = max(_int(state, "ebooks"), now.ebooks)
    new["catalog_rows"] = max(_int(state, "catalog_rows"), csv_rows(CATALOG_CSV))
    new["library_id"] = now.library_id or state.get("library_id")
    if new != state:
        _save_state(new)


def enter_run(dry_run: bool = False) -> Counts:
    """The first thing a run does: refuse, or note what is there."""
    now = check()
    if not dry_run:
        record(now)
    return now


# ---------------------------------------------------------------------------
# Before something is published
# ---------------------------------------------------------------------------


def check_rows(what: str, now: int, before: int, pct_env: str = "CATALOG_MAX_SHRINK_PCT", pct: float = 2.0) -> None:
    """Refuse to replace a published list with an empty or much smaller one."""
    limit = _pct(pct_env, pct)
    if too_small(now, before, limit):
        raise LibraryRefused(
            f"the new {what} would have {now} entries, the current one has {before}: refusing to replace it "
            f"(at most {allowed_loss(before, limit)} may disappear at once). If that is on purpose, raise {pct_env} "
            "for one run."
        )


def max_uploads_per_run() -> int:
    """0 = no limit. Unset: no limit on Windows (a lost manifest must degrade to
    "re-scan", F3, 2026-08-24, and Drive de-duplicates by name), 150 elsewhere,
    where a manifest that was never copied or converted is the likely cause."""
    raw = (os.getenv("MAX_UPLOADS_PER_RUN") or "").strip()
    if raw.isdigit():
        return int(raw)
    return 0 if os.name == "nt" else 150


def check_uploads(planned: int) -> None:
    """The fuse behind the path-key fix: a run that suddenly wants to upload a
    large part of the library is far more likely to have lost its history."""
    limit = max_uploads_per_run()
    if limit and planned > limit:
        raise LibraryRefused(
            f"{planned} files look new, more than {limit} in one run: the upload history is probably missing or "
            "from another path style. Nothing was uploaded. Check with --dry-run; if it is right, set "
            "MAX_UPLOADS_PER_RUN for one run."
        )


def check_catalog(rows: int) -> None:
    """app/main.py, before it writes anything: against what is on the site now."""
    check_rows("catalogue", rows, csv_rows(CATALOG_CSV))


def check_publish() -> None:
    """The last gate, before the commit: whatever wrote site/catalog.csv, do not
    publish one far below the high-water mark."""
    mark = _int(load_state(), "catalog_rows")
    if mark:
        check_rows("catalogue on disk", csv_rows(CATALOG_CSV), mark)


# ---------------------------------------------------------------------------
# By hand
# ---------------------------------------------------------------------------


def init_sentinel(root: Path) -> str:
    """Write the sentinel into the library root. Refuses on an empty folder (that
    is the unmounted disk this exists to catch) and never replaces one."""
    if read_sentinel(root) or (root / SENTINEL_NAME).exists():
        raise LibraryRefused(f"{SENTINEL_NAME} is already there")
    if not root.is_dir() or count(root).audio <= 0:
        raise LibraryRefused("there are no audiobooks in that folder: is the disk mounted?")
    library_id = uuid.uuid4().hex
    write_json_atomic(root / SENTINEL_NAME, {
        "library_id": library_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "note": "Marks the mounted audiobook library. Do not copy it to another disk by hand.",
    })
    return library_id


def accept(root: Path) -> Counts:
    """Take what is on the disk now as the new mark, down as well as up."""
    if not root.is_dir():
        raise LibraryRefused("the library folder does not exist")
    now = count(root)
    if now.audio <= 0:
        raise LibraryRefused("the library folder holds no audiobooks at all: there is nothing to accept")
    try:
        known = load_state().get("library_id")
    except LibraryRefused:
        known = None
    _check_sentinel(now.library_id, {"library_id": known})
    _save_state({"audio": now.audio, "ebooks": now.ebooks, "catalog_rows": 0,
                 "library_id": now.library_id or known})
    return now


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("status", "init-sentinel", "accept"))
    action = ap.parse_args(argv).action
    try:
        if action == "init-sentinel":
            print(f"sentinel written, library id {init_sentinel(Path(ROOT_DIR))}")
        elif action == "accept":
            got = accept(Path(ROOT_DIR))
            print(f"accepted: {got.audio} audiobooks, {got.ebooks} ebooks")
        else:
            got = check()
            print(f"ok: {got.audio} audiobooks, {got.ebooks} ebooks, sentinel {'present' if got.library_id else 'absent'}")
    except LibraryRefused as e:
        print(f"REFUSED: {e}")
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
