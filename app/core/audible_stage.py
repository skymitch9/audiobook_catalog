"""Is something acquiring from Audible on this machine? A reliable yes or no.

The acquire stage takes no pipeline lock on purpose (see app/tools/purchase_audit.py),
so nothing could tell whether it was running: Task Scheduler's status covers one of
its three starters, and a lock FILE is left behind by a crash. This is a kernel lock,
held SHARED by every acquisition. It never stops or delays one; it only shows that
one is there, and ``active_writer release`` looks.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

from app.config import OUTPUT_DIR
from app.core import file_lock

LOCK_PATH: Path = OUTPUT_DIR / "audible_acquire.lock"
# release() holds it exclusively for the moment it takes to write one file.
WAIT_S = 5.0


@contextlib.contextmanager
def running():
    """Show that an acquisition is running. Ask active_writer INSIDE this, so that
    a release which did not see it is seen by it."""
    fh = None
    try:
        fh = file_lock.lock(LOCK_PATH, exclusive=False, wait_s=WAIT_S)
    except OSError as e:
        print(f"[audible-stage] could not show that an acquisition is running ({e})", file=sys.stderr)
    try:
        yield
    finally:
        if fh is not None:
            fh.close()


def keep_out():
    """Nobody is acquiring, and nobody starts until the returned file is closed.
    Raises file_lock.Busy."""
    return file_lock.lock(LOCK_PATH, exclusive=True)
