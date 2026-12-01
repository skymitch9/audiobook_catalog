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

It is asked by the pipeline lock itself, so everything that takes the lock is
covered, and by the entry points that write without it: the watchers, the Audible
downloader, the R2 archive, the Drive pull and the publishing scripts run by
hand. NOT asked by the estate steps or the ingest lane, which belong to a machine
that is not the writer.

Handing over is two commands and a file copy, in an order that has no moment
with two writers:

    old machine   python -m app.core.active_writer release --to NEW
                  (the old machine is now off)
    by hand       copy the record file to the new machine
    new machine   python -m app.core.active_writer claim
                  (works only if the record says it was released to it)

Others: ``status``; ``init``, for the very first record on the machine that is
the writer today; ``force-claim --from OLD --old-machine-is-off``, for an old
machine that died and cannot release; ``take-lock --from OLD``, see
pipeline_lock.take_over.

⚠️ What this cannot prove. A record on one machine's own disk cannot see the
other machine's disk. Two machines that BOTH had ``init`` run on them, or a
force-claim while the old machine was in fact alive, are two writers. The
commands refuse every way of getting there without a person saying so; only a
record on shared storage makes it impossible.

ACTIVE_WRITER_MODE=shadow logs what would have been refused and lets it through,
for proving the record on the machine that already writes. Anything else enforces.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from app.config import OUTPUT_DIR
from app.core.atomic_json import write_json_atomic
from app.core.host_identity import host_id, same_host
from app.core.run_mode import EXIT_NOT_WRITER, RunRefused


class NotActiveWriter(RunRefused):
    """This machine is not the one that may write."""

    exit_code = EXIT_NOT_WRITER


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
        raise NotActiveWriter(f"the active-writer record is unreadable ({type(e).__name__}), so no machine may write")
    if not isinstance(data, dict):
        raise NotActiveWriter("the active-writer record is malformed, so no machine may write")
    return data


def _denied() -> str | None:
    try:
        rec = read()
    except NotActiveWriter as e:
        return str(e)
    me = host_id()
    if rec is None:
        return (f"no active-writer record on this machine ({me}), so it may not write. If this IS the writer: "
                "`python -m app.core.active_writer init`.")
    named = str(rec.get("host") or "")
    if named and same_host(named, me):
        return None
    if named:
        return f"{named} is the active writer, not this machine ({me})"
    to = str(rec.get("released_to") or "nobody")
    return f"the writer role was released to {to} and not claimed yet; this machine is {me}"


def refusal() -> str | None:
    """Why this machine may not write, or None when it may."""
    why = _denied()
    if why and (os.getenv("ACTIVE_WRITER_MODE") or "").strip().lower() == "shadow":
        print(f"[active-writer] SHADOW: would have refused: {why}", file=sys.stderr, flush=True)
        return None
    return why


def require() -> None:
    why = refusal()
    if why:
        raise NotActiveWriter(why)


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


def init() -> None:
    """Name this machine, if nothing was ever named here."""
    if record_path().exists():
        raise NotActiveWriter("a record already exists; use release/claim (see `status`)")
    _write({"host": host_id(), "epoch": 1})


def release(to: str) -> None:
    """Give the role up. Only the writer can, and not in the middle of a run."""
    from app.core import pipeline_lock

    rec = read()
    if rec is None or not same_host(str(rec.get("host") or ""), host_id()):
        raise NotActiveWriter("only the active writer can release the role")
    if not to.strip() or same_host(to, host_id()):
        raise NotActiveWriter("release names the OTHER machine")
    if pipeline_lock.lock_status()[0] == pipeline_lock.LOCK_HELD:
        raise NotActiveWriter("a pipeline run is in flight; release when it has ended")
    _write({"host": "", "released_to": to.strip(), "released_by": host_id(), "epoch": _epoch(rec) + 1})


def claim() -> None:
    """Take the role this machine was given."""
    rec = read()
    if rec is None:
        raise NotActiveWriter("no record to claim: copy it from the old machine after `release --to "
                              f"{host_id()}`")
    if rec.get("host") or not same_host(str(rec.get("released_to") or ""), host_id()):
        raise NotActiveWriter(_denied() or "this machine is already the writer")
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
    why = _denied()
    print(f"this machine : {host_id()}")
    print(f"record       : {record_path()}")
    print("may write    : " + ("yes" if why is None else f"NO - {why}"))
    return 0 if why is None else EXIT_NOT_WRITER


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("status", "init", "claim"):
        sub.add_parser(name)
    sub.add_parser("release").add_argument("--to", required=True, metavar="HOST")
    forced = sub.add_parser("force-claim")
    forced.add_argument("--from", dest="old", required=True, metavar="HOST")
    forced.add_argument("--old-machine-is-off", action="store_true")
    sub.add_parser("take-lock").add_argument("--from", dest="old", required=True, metavar="HOST")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "init":
            init()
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
    _status()
    return 0


if __name__ == "__main__":
    sys.exit(main())
