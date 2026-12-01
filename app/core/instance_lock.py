"""Who is alive on this state volume? The kernel answers, across containers.

A pid means nothing in another container, so a pipeline lock another container of
this host left behind can only be judged by asking whether anybody is alive:

* every pipeline lock taken in a container is taken with this lock held SHARED,
  from before the file is created until after it is gone, and says so in the file;
* a pipeline container starts by holding it EXCLUSIVELY. That only works while no
  other container and no one-off run is alive, and only then may it set aside a
  pipeline lock that was left behind. Then it shares the lock and keeps it for life,
  which is what refuses a second container.

So a live run's lock cannot be set aside, however the run was started: not a rule
about which command to type, but two kernel locks that exclude each other.

Only in a container (``required()``). Windows and a plain Linux checkout judge
locks by pid and never touch this file. Linux flock on a local volume is assumed;
over a network file system it may not exclude anything.
"""

from __future__ import annotations

from pathlib import Path

from app.config import OUTPUT_DIR
from app.core import file_lock, run_mode

PATH: Path = OUTPUT_DIR / "pipeline_container.lock"
DOCKER_MARK = Path("/.dockerenv")
# A starting container holds it exclusively only while it sets one file aside.
SHARE_WAIT_S = 10.0


class SecondInstance(RuntimeError):
    """Another container, or a one-off run, is alive on this state volume."""


def required() -> bool:
    return run_mode.env_on("PIPELINE_CONTAINER") or DOCKER_MARK.exists()


class Held:
    """The lock, for as long as this object is kept."""

    def __init__(self, fh, exclusive: bool):
        self._fh, self.exclusive = fh, exclusive

    def share(self) -> None:
        self.exclusive = False
        try:
            file_lock.downgrade(self._fh)
        except file_lock.Busy as e:
            raise SecondInstance(str(e))

    def close(self) -> None:
        self.exclusive = False
        self._fh.close()


def hold() -> Held:
    """Alone on this volume, or SecondInstance."""
    try:
        return Held(file_lock.lock(PATH, exclusive=True), True)
    except file_lock.Busy:
        raise SecondInstance("another pipeline container or one-off run already uses this state volume")


def share() -> Held:
    """Alive beside others. Raises file_lock.Busy while a container is starting."""
    return Held(file_lock.lock(PATH, exclusive=False, wait_s=SHARE_WAIT_S), False)
