"""STEPS 9, 10 and 11 on their own, for the machine that keeps them after the
audiobook pipeline has moved to another one. STEP 8 too, where DRIVE_PARITY=home
says that this machine is its home.

    python scripts/run_estate_steps.py            # a daily scheduled task
    python scripts/run_estate_steps.py --only 8   # one step alone: 8, 9 or 11

It is NOT an audiobook run and is deliberately not gated like one:
  * no active-writer check: the machine that keeps these steps is exactly the
    machine that stopped being the writer;
  * no library check: none of the three reads the audio library;
  * no pipeline status: pipeline_status/current belongs to the machine that runs
    the pipeline, and a push from here would overwrite its live card.

Without an argument it stands aside (exit 0) while a pipeline run on this machine holds
the lock, because that run does these steps itself. ESTATE_STEPS=off turns it off.

ESTATE_STEPS must be SAID (on, off or a list): here an unset or unreadable value
runs nothing and ends with 2. Inside the pipeline unset still means what it always
meant on Windows, but this job exists to run SOME of the steps, so a typing error
must not mean all of them. It ends with 1 when STEP 8 was asked for and did not
reconcile, so that a task which no longer takes anybody's access away shows it.

--only N runs exactly STEP 8, 9 or 11, whatever ESTATE_STEPS and DRIVE_PARITY say: it
sets both for its own process, before anything that reads them is imported. It is for
the container, where both stay off so that the 8-hourly run does none of these steps.
It ends with 1 unless its step said that it did its work, and with 2, having done
nothing, for any other argument. There is no way to STEP 10 through it. It HOLDS the
pipeline lock while it works, so no run starts beside it: the 8-hourly one waits, any other
is refused. If it cannot take the lock it has done nothing, and ends with 1.

--only 8 may be given the directory's address and key in a file (ESTATE_DIRECTORY_FILE),
so that they are in no other process: not in the container's own environment, and not in
that of any other job. The file says those two names once each and nothing else; a file
that does not is refused with 2, because without them STEP 8 would look somewhere else.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# What --only N means: (ESTATE_STEPS, DRIVE_PARITY). ⚠️ A table and not arithmetic: the
# argument itself never becomes a setting, so what is not written here cannot be asked for.
ONLY = {"8": ("off", "home"), "9": ("9", "off"), "11": ("11", "off")}


DIRECTORY_FILE = "ESTATE_DIRECTORY_FILE"
DIRECTORY_NAMES = ("ESTATE_DIRECTORY_URL", "ESTATE_DIRECTORY_KEY")


def _read_directory_file(path: str) -> str | None:
    """Put the two settings into this process's own environment, or say why not. Never a
    value, not even a line of the file: a reason stands in a log."""
    try:
        with open(path, "rb") as fh:
            text = fh.read(4097).decode("utf-8")
    except (OSError, ValueError) as e:
        return f"cannot be read ({type(e).__name__})"
    pairs = [line.strip().partition("=") for line in text.splitlines() if line.strip()]
    found = {name: value.strip() for name, _, value in pairs}
    if len(text) > 4096 or "\0" in text or len(pairs) != 2 or set(found) != set(DIRECTORY_NAMES) or not all(found.values()):
        return f"must say {' and '.join(DIRECTORY_NAMES)} once each, and nothing else"
    os.environ.update(found)
    return None


def settle(argv: list[str]) -> str | None:
    """Which step alone, having set this process's own environment for it; None for no
    argument at all, which changes nothing. Ends the process for anything else."""
    if not argv:
        return None
    if len(argv) != 2 or argv[0] != "--only" or argv[1] not in ONLY:
        print(f"[REFUSED] {' '.join(argv)!a}: no argument, or --only 8, --only 9 or --only 11. Nothing done.")
        sys.exit(2)
    os.environ["ESTATE_STEPS"], os.environ["DRIVE_PARITY"] = ONLY[argv[1]]
    path = os.environ.get(DIRECTORY_FILE, "").strip()
    if argv[1] == "8" and path and (why := _read_directory_file(path)):
        print(f"[REFUSED] {DIRECTORY_FILE}: the file {why}. Nothing done.")
        sys.exit(2)
    return argv[1]


if __name__ == "__main__":
    settle(sys.argv[1:])

from app.core import active_writer, pipeline_lock, run_mode  # noqa: E402
from scripts import sync_to_drive as sync  # noqa: E402


class _Recorder(sync._NoStatus):
    """No pipeline status is written from here, but the steps' own words are kept."""

    def __init__(self) -> None:
        self.parity = self.link = ""

    def set_summary(self, **kw) -> str:
        self.parity = str(kw.get("driveParityState") or self.parity)
        self.link = str(kw.get("siblingLinkState") or self.link)
        return ""


@contextlib.contextmanager
def _watched(module, name: str):
    """Every call of ``module.name`` while this lasts, as (arguments, answer). The steps
    tell a person what happened and their caller nothing; this only listens."""
    real, calls = getattr(module, name), []

    def listening(*args, **kw):
        got = real(*args, **kw)
        calls.append((args, got))
        return got

    setattr(module, name, listening)
    try:
        yield calls
    finally:
        setattr(module, name, real)


def _access_reconciled(recorder: _Recorder) -> bool:
    """STEP 8. "In sync" is also what it says when it could not read who has an account
    and so decided nothing, and "applied" when only some of it could be applied."""
    with _watched(sync, "_report_parity_summary") as reports:
        sync._run_drive_parity()
    return (recorder.parity in ("applied", "in-sync")
            and not any(args[0].get("estateUnreadable") or args[0].get("failed") for args, _ in reports))


def _docs_published() -> bool:
    """STEP 9."""
    from scripts import publish_docs_snapshot as docs

    with _watched(docs, "main") as runs:
        sync._run_estate_steps(mark_link_step=False)
    return [answer for _, answer in runs] == [0]


def _run_only(step: str, recorder: _Recorder) -> int:
    """Only what plainly says that it worked is a success: nobody reads this log, and a
    job that does nothing every day must not look like one that does."""
    if step == "8":
        ok, said = _access_reconciled(recorder), recorder.parity
    elif step == "9":
        ok, said = _docs_published(), ""
    else:
        sync._run_estate_steps(mark_link_step=False)
        ok, said = recorder.link in ("applied", "in-sync"), recorder.link
    if not ok:
        print(f"[STEP {step}] did not do its work{f': {said}' if said else ''}.")
    return 0 if ok else 1


def _unattended() -> _Recorder:
    os.environ["SYNC_NON_INTERACTIVE"] = "1"
    sync.NON_INTERACTIVE = True
    sync.pstatus = recorder = _Recorder()
    return recorder


def _run_only_locked(step: str) -> int:
    """⚠️ Taken and not only looked at: a run that started between the look and the step
    would work beside it, and a step that stood aside would have looked like one that ran."""
    try:
        lock = pipeline_lock.acquire(f"estate-step-{step}")
    except pipeline_lock.PipelineLockHeld as held:
        print(f"A pipeline run is in flight ({held.holder.describe()}). Nothing done.")
        return 1
    except active_writer.NotActiveWriter as e:
        print(f"[REFUSED] {e} Nothing done.")
        return 1
    with lock:
        return _run_only(step, _unattended())


def main(argv: list[str] | None = None) -> int:
    only = settle(argv or [])
    raw = os.getenv("ESTATE_STEPS")
    if not run_mode.estate_steps_stated():
        print(f"[REFUSED] ESTATE_STEPS is {raw!r}: say on, off or a list of 9, 10, 11. Nothing done.")
        return 2
    if not run_mode.estate_steps_enabled() and not run_mode.drive_parity_home():
        print("Estate steps are off on this machine (ESTATE_STEPS). Nothing done.")
        return 0
    if only:
        return _run_only_locked(only)
    state, holder = pipeline_lock.lock_status()
    if state == pipeline_lock.LOCK_HELD:
        print("A pipeline run is in flight and does these steps itself"
              + (f" ({holder.describe()})" if holder else "") + ". Nothing done.")
        return 0
    recorder = _unattended()
    if run_mode.drive_parity_home():  # STEP 8, only where DRIVE_PARITY=home says so
        sync._run_drive_parity()
    else:
        print(f"[STEP 8] not run here: DRIVE_PARITY is {os.getenv('DRIVE_PARITY')!r}, not 'home'.")
    sync._run_estate_steps(mark_link_step=False)
    if recorder.parity in ("failed", "skipped", "estate-unreadable"):
        print(f"[STEP 8] did not reconcile Drive access: {recorder.parity}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
