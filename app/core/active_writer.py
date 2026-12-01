"""One machine writes. A record names it, and every other machine is OFF.

Why a lock is not enough: the pipeline lock is a file on ONE machine's disk. Two
machines each with their own copy of the repository have two lock files, and
both can hold theirs at once. Two writers means double downloads from Audible,
two upload histories and fighting commits — and the easy way to get there is an
old machine whose scheduled task was forgotten.

The record is ``output_files/active_writer.json`` (``ACTIVE_WRITER_FILE`` moves
it, for instance onto storage both machines can see). The rule, with no
exceptions built in:

    no record, an unreadable record, or a record naming another machine
    -> this machine does not write.

It is asked by the pipeline lock itself (before AND after taking it), so everything
that takes the lock is covered, and by the entry points that write without it: the
watchers, both Audible downloaders, the R2 archive, the Drive pull and the
publishing scripts run by hand. NOT asked by the estate steps or the ingest lane, which belong to a machine
that is not the writer.

Handing over is two commands and a file copy:

    old machine   python -m app.core.active_writer release --to NEW
                  (the old machine is now off)
    by hand       copy the record file to the new machine
    new machine   python -m app.core.active_writer claim
                  (works only if the record says it was released to it)

``release`` refuses while a run, the R2 archive or an Audible acquisition is at work
on this machine; it takes their locks while it writes the record. It cannot see a
tool that takes none of them (``drive_pull``, the older one-off scripts), so every
scheduled task has to be disabled AND no longer running first.

Others: ``status``; ``init --this-is-the-first-writer HOST``, for the very first
record on the machine that is the writer today; ``force-claim --from OLD --old-machine-is-off``, for an old
machine that died and cannot release; ``take-lock --from OLD``, see
pipeline_lock.take_over.

⚠️ What this cannot prove. A record on one machine's own disk cannot see the
other machine's disk. Two machines that BOTH had ``init`` run on them, or a
force-claim while the old machine was in fact alive, are two writers. The
commands refuse every way of getting there without a person saying so; only a
record on shared storage makes it impossible.

ACTIVE_WRITER_MODE=shadow excuses ONE thing, a record that does not exist yet, for
the first rollout on the machine that already writes. A record that is there (naming
another machine, released, unreadable) is enforced in shadow too, and nothing is
released or claimed while it is on. Anything else enforces.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from app.config import OUTPUT_DIR
from app.core.atomic_json import write_json_atomic
from app.core.host_identity import host_id, same_host
from app.core.run_mode import EXIT_NOT_WRITER, RunRefused


class NotActiveWriter(RunRefused):
    """This machine is not the one that may write. ``kind`` says which refusal."""

    exit_code = EXIT_NOT_WRITER

    def __init__(self, msg: str, kind: str = ""):
        super().__init__(msg)
        self.kind = kind


# Why a machine may not write. The first two mean nobody knows who the writer is;
# the third means this machine knows that it is not.
NO_RECORD, UNREADABLE, NOT_THIS_ONE = "no-record", "unreadable", "not-this-one"


class Denial(NamedTuple):
    kind: str
    why: str


def record_path() -> Path:
    return Path(os.getenv("ACTIVE_WRITER_FILE") or (OUTPUT_DIR / "active_writer.json"))


def read() -> dict | None:
    """The record; None when there is none. Raises NotActiveWriter when there is
    one that cannot be read: unreadable is not the same as absent."""
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise NotActiveWriter(f"the active-writer record is unreadable ({type(e).__name__}), so no machine may write",
                              UNREADABLE)
    if not isinstance(data, dict) or not (data.get("host") or data.get("released_to")):
        raise NotActiveWriter("the active-writer record is malformed, so no machine may write", UNREADABLE)
    return data


def _denied() -> Denial | None:
    try:
        rec = read()
    except NotActiveWriter as e:
        return Denial(e.kind, str(e))
    me = host_id()
    if rec is None:
        return Denial(NO_RECORD, (
            f"no active-writer record on this machine ({me}), so it may not write. If another machine was the writer: "
            f"`release --to {me}` there, copy its record here, then `python -m app.core.active_writer claim`. Only if "
            "no machine was ever named as the writer, anywhere: `python -m app.core.active_writer init --help`."))
    named = str(rec.get("host") or "")
    if named and same_host(named, me):
        return None
    if named:
        return Denial(NOT_THIS_ONE, f"{named} is the active writer, not this machine ({me})")
    return Denial(NOT_THIS_ONE, f"the writer role was released to {rec['released_to']} and not claimed yet; "
                                f"this machine is {me}")


def in_shadow() -> bool:
    return (os.getenv("ACTIVE_WRITER_MODE") or "").strip().lower() == "shadow"


def denial() -> Denial | None:
    """Why this machine may not write, or None when it may."""
    got = _denied()
    if got and got.kind == NO_RECORD and in_shadow():
        print(f"[active-writer] SHADOW: would have refused: {got.why}", file=sys.stderr, flush=True)
        return None
    return got


def refusal() -> str | None:
    """denial() for a caller that only wants the words."""
    got = denial()
    return got.why if got else None


def require() -> None:
    got = denial()
    if got:
        raise NotActiveWriter(got.why, got.kind)


def require_cli(*only_with: str, unless: str = "") -> None:
    """For a script run by hand: stop it with exit code 5. Only when one of the
    ``only_with`` flags was given, and not when ``unless`` was: a report or a dry
    run may happen anywhere."""
    flags = sys.argv[1:]
    if (only_with and not any(f in flags for f in only_with)) or (unless and unless in flags):
        return
    why = refusal()
    if why:
        print(f"[REFUSED] {why}", file=sys.stderr)
        sys.exit(EXIT_NOT_WRITER)


# ---------------------------------------------------------------------------
# Changing it
# ---------------------------------------------------------------------------


def _write(rec: dict) -> None:
    write_json_atomic(record_path(), dict(rec, changed_at=datetime.now(timezone.utc).isoformat()), indent=1)


def _epoch(rec: dict | None) -> int:
    try:
        return int((rec or {}).get("epoch") or 0)
    except (TypeError, ValueError):
        return 0


def _not_in_shadow(what: str) -> None:
    """A hand-over is only worth something where the record is enforced."""
    if in_shadow():
        raise NotActiveWriter(f"ACTIVE_WRITER_MODE=shadow is set: remove it before you {what} the role")


def init(first_writer: str = "") -> None:
    """Name this machine, if nothing was ever named here. The person says which
    machine that is, because the refusal text is read on every machine."""
    if not same_host(first_writer, host_id()):
        raise NotActiveWriter("a second machine with its own first record is a second writer. If another machine is or "
                              "was the writer, `claim` the role instead. If this one is the first: "
                              f"init --this-is-the-first-writer {host_id()}")
    if record_path().exists():
        raise NotActiveWriter("a record already exists; use release/claim (see `status`)")
    _write({"host": host_id(), "epoch": 1})


@contextlib.contextmanager
def _nothing_writing():
    """Hold what a run, the archive and an Audible acquisition hold, so that none
    of them is at work and none can start. Each asks this record again AFTER it has
    its lock, so one that slipped past an earlier check is stopped there."""
    from app.core import audible_stage, file_lock, pipeline_lock
    from scripts import archive_audio_r2 as archive

    with contextlib.ExitStack() as held:
        try:
            held.callback(audible_stage.keep_out().close)
        except file_lock.Busy:
            raise NotActiveWriter("an Audible acquisition is running; release when it has ended")
        try:
            held.callback(pipeline_lock.acquire("release").release)
        except pipeline_lock.PipelineLockHeld as e:
            raise NotActiveWriter(f"a pipeline run is in flight ({e.holder.describe()}); release when it has ended")
        try:
            held.callback(archive.ArchiveLock().acquire().release)
        except archive.ArchiveLockHeld as e:
            raise NotActiveWriter(f"the R2 archive is uploading ({e}); release when it has ended")
        yield


def release(to: str) -> None:
    """Give the role up. Only the writer can, and not while anything writes."""
    _not_in_shadow("release")
    rec = read()
    if rec is None or not same_host(str(rec.get("host") or ""), host_id()):
        raise NotActiveWriter("only the active writer can release the role")
    if not to.strip() or same_host(to, host_id()):
        raise NotActiveWriter("release names the OTHER machine")
    with _nothing_writing():
        _write({"host": "", "released_to": to.strip(), "released_by": host_id(), "epoch": _epoch(rec) + 1})


def claim() -> None:
    """Take the role this machine was given."""
    _not_in_shadow("claim")
    rec = read()
    if rec is None:
        raise NotActiveWriter("no record to claim: copy it from the old machine after `release --to "
                              f"{host_id()}`")
    if rec.get("host") or not same_host(str(rec.get("released_to") or ""), host_id()):
        got = _denied()
        raise NotActiveWriter(got.why if got else "this machine is already the writer")
    _write({"host": host_id(), "epoch": _epoch(rec) + 1, "claimed_from": rec.get("released_by")})


def force_claim(old: str, old_machine_is_off: bool) -> None:
    """The old machine died. A person says which one, and that it is off."""
    rec = read()
    named = str((rec or {}).get("host") or (rec or {}).get("released_to") or "")
    if not old_machine_is_off:
        raise NotActiveWriter("say --old-machine-is-off only when its scheduled tasks really are off")
    if rec is None or not named or not same_host(named, old):
        raise NotActiveWriter(f"the record names {named or 'nobody'}, not {old}")
    _write({"host": host_id(), "epoch": _epoch(rec) + 1, "forced_from": named})


def _status() -> int:
    """What a run on this machine would be told, shadow included."""
    got, shadow = _denied(), in_shadow()
    excused = got is not None and shadow and got.kind == NO_RECORD
    print(f"this machine : {host_id()}")
    print(f"record       : {record_path()}")
    if shadow:
        print("mode         : SHADOW IS ON (ACTIVE_WRITER_MODE): a missing record is excused, nothing else is")
    if got is None:
        print("may write    : yes")
    elif excused:
        print(f"may write    : yes, ONLY because of shadow - {got.why}")
    else:
        print(f"may write    : NO - {got.why}")
    return 0 if got is None or excused else EXIT_NOT_WRITER


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("status", "claim"):
        sub.add_parser(name)
    sub.add_parser("init").add_argument("--this-is-the-first-writer", dest="first", default="", metavar="HOST",
                   help="this machine's own name. Only if no machine was EVER the writer: "
                        "where another one was, use release and claim, or there will be two")
    sub.add_parser("release").add_argument("--to", required=True, metavar="HOST")
    forced = sub.add_parser("force-claim")
    forced.add_argument("--from", dest="old", required=True, metavar="HOST")
    forced.add_argument("--old-machine-is-off", action="store_true")
    sub.add_parser("take-lock").add_argument("--from", dest="old", required=True, metavar="HOST")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "init":
            init(args.first)
        elif args.cmd == "release":
            release(args.to)
        elif args.cmd == "claim":
            claim()
        elif args.cmd == "force-claim":
            force_claim(args.old, args.old_machine_is_off)
        elif args.cmd == "take-lock":
            from app.core import pipeline_lock

            print(f"lock moved aside to {pipeline_lock.take_over(args.old).name}")
            return 0
    except RunRefused as e:
        print(f"REFUSED: {e}")
        return EXIT_NOT_WRITER
    code = _status()
    return code if args.cmd == "status" else 0


if __name__ == "__main__":
    sys.exit(main())
