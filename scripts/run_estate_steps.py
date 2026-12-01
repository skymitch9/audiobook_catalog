"""STEPS 9, 10 and 11 on their own, for the machine that keeps them after the
audiobook pipeline has moved to another one. STEP 8 too, where DRIVE_PARITY=home
says that this machine is its home.

    python scripts/run_estate_steps.py            # a daily scheduled task

It is NOT an audiobook run and is deliberately not gated like one:
  * no active-writer check: the machine that keeps these steps is exactly the
    machine that stopped being the writer;
  * no library check: none of the three reads the audio library;
  * no pipeline status: pipeline_status/current belongs to the machine that runs
    the pipeline, and a push from here would overwrite its live card.

It stands aside (exit 0) while a pipeline run on this machine holds the lock,
because that run does these steps itself. ESTATE_STEPS=off turns it off.

ESTATE_STEPS must be SAID (on, off or a list): here an unset or unreadable value
runs nothing and ends with 2. Inside the pipeline unset still means what it always
meant on Windows, but this job exists to run SOME of the steps, so a typing error
must not mean all of them. It ends with 1 when STEP 8 was asked for and did not
reconcile, so that a task which no longer takes anybody's access away shows it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(PROJECT_ROOT), str(PROJECT_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.core import pipeline_lock, run_mode  # noqa: E402
from scripts import sync_to_drive as sync  # noqa: E402


class _Recorder(sync._NoStatus):
    """No pipeline status is written from here, but STEP 8's own word is kept."""

    def __init__(self) -> None:
        self.parity = ""

    def set_summary(self, **kw) -> str:
        self.parity = str(kw.get("driveParityState") or self.parity)
        return ""


def main() -> int:
    raw = os.getenv("ESTATE_STEPS")
    if not run_mode.estate_steps_stated():
        print(f"[REFUSED] ESTATE_STEPS is {raw!r}: say on, off or a list of 9, 10, 11. Nothing done.")
        return 2
    if not run_mode.estate_steps_enabled() and not run_mode.drive_parity_home():
        print("Estate steps are off on this machine (ESTATE_STEPS). Nothing done.")
        return 0
    state, holder = pipeline_lock.lock_status()
    if state == pipeline_lock.LOCK_HELD:
        print("A pipeline run is in flight and does these steps itself"
              + (f" ({holder.describe()})" if holder else "") + ". Nothing done.")
        return 0
    os.environ["SYNC_NON_INTERACTIVE"] = "1"  # unattended by definition
    sync.NON_INTERACTIVE = True
    sync.pstatus = recorder = _Recorder()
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
    sys.exit(main())
