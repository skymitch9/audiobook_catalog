"""The pipeline container's only process: the schedules, one at a time, in one place.

On Windows, Task Scheduler runs seven tasks. In a container the same seven jobs
are started by this loop, because it needs nothing installed, runs without root,
and can be tested. Same cadences, same commands, same "do not start a second
instance of a job that is still running".

    python -m app.tools.homelab_scheduler                 # the container command
    python -m app.tools.homelab_scheduler --healthcheck   # Compose's healthcheck
    python -m app.tools.homelab_scheduler --list
    python -m app.tools.homelab_scheduler --run CMD ...   # one command, alone

⚠️ THREE LOCKS ON THE DOOR, ALL SHUT BY DEFAULT:
  1. ``PIPELINE_SCHEDULE_ENABLED`` is off unless it is exactly on: the container
     idles and starts nothing;
  2. ``active_writer``: a host no record names starts nothing;
  3. ``library_guard``: a library that is not mounted starts nothing.
They are asked again before every job, so any of them can be shut while it runs.

⚠️ ONE CONTAINER. At start it takes an exclusive kernel lock on a file in the
state volume and holds it for life; a second container on the same volume exits
at once. Only then may it clear a pipeline lock its own predecessor left behind
(pipeline_lock.reap_previous_container): pids mean nothing across containers.

GROUPS. The 8-hourly run, the purchase audit and the remote "run now" all
acquire from Audible, and that stage takes no pipeline lock. On Windows the audit
asks Task Scheduler whether the 8-hourly task is running; here they are one group
and a group runs one job at a time.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from app.config import OUTPUT_DIR, PROJECT_ROOT
from app.core import active_writer, library_guard, pipeline_lock, proc_tree, run_mode
from app.core.atomic_json import write_json_atomic

INSTANCE_LOCK_PATH: Path = OUTPUT_DIR / "pipeline_container.lock"
HEARTBEAT_PATH: Path = OUTPUT_DIR / "pipeline_container.json"
LOG_DIR: Path = OUTPUT_DIR / "logs"
TICK_S = 15
HEARTBEAT_MAX_AGE_S = 180
# Three missed 8-hour slots. Older than this, the container is not healthy.
RUN_MAX_AGE_H = 26.0
LOG_MAX_BYTES = 20 * 1024 * 1024
EXIT_SECOND_INSTANCE = 6

PY = sys.executable


@dataclass(frozen=True)
class Job:
    name: str
    commands: tuple[tuple[str, ...], ...]
    every_min: int = 0                     # an interval ...
    at: Callable[[datetime], bool] | None = None  # ... or fixed wall-clock slots
    timeout_min: int = 60
    group: str = ""
    env: dict = field(default_factory=dict)


def _at_8h(now: datetime) -> bool:
    return now.hour in (0, 8, 16) and now.minute == 0


def _weekly(now: datetime) -> bool:
    return now.weekday() == 6 and now.hour == 2 and now.minute == 0


JOBS: tuple[Job, ...] = (
    # A run may wait 2h for the lock and a big day is hours; 7h59 is "before the
    # next slot". Killing the tree releases nothing by itself: the next run sees
    # a dead pid in this same namespace and reclaims the lock.
    Job("sync", ((PY, "-m", "app.tools.auto_acquire", "--notify", "--stop-after"),
                 (PY, "scripts/sync_to_drive.py")),
        at=_at_8h, timeout_min=479, group="acquire", env={"PIPELINE_TRIGGER": "scheduled"}),
    Job("purchase-audit", ((PY, "-m", "app.tools.purchase_audit"),), every_min=15, timeout_min=120, group="acquire"),
    Job("run-now", ((PY, "-m", "app.tools.pipeline_watcher"),), every_min=3, timeout_min=479, group="acquire"),
    Job("folder-watch", ((PY, "-m", "app.tools.fs_watcher"),), every_min=1, timeout_min=479),
    Job("drive-poll", ((PY, "-m", "app.tools.drive_poll"),), every_min=15, timeout_min=120),
    Job("archive-r2", ((PY, "-m", "scripts.archive_audio_r2", "--commit"),), every_min=60, timeout_min=7 * 24 * 60),
    Job("drive-audit", ((PY, "scripts/drive_audit.py"),), at=_weekly, timeout_min=120),
)


def _log(msg: str) -> None:
    print(f"[scheduler] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# One container
# ---------------------------------------------------------------------------


class SecondInstance(RuntimeError):
    pass


def hold_instance_lock():
    """An exclusive lock on the state volume for the life of this process. The
    kernel drops it when the process ends, however it ends. Returns the open
    file, which the caller must keep."""
    INSTANCE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(INSTANCE_LOCK_PATH, "a+b")
    try:
        if os.name == "nt":  # so the rule can be tested here; the container is Linux
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise SecondInstance("another pipeline container already uses this state volume")
    return fh


# ---------------------------------------------------------------------------
# May a job start?
# ---------------------------------------------------------------------------


def blocked() -> str | None:
    """Why nothing may start right now, or None."""
    if not run_mode.env_on("PIPELINE_SCHEDULE_ENABLED"):
        return "PIPELINE_SCHEDULE_ENABLED is off"
    return active_writer.refusal() or library_guard.problem()


# ---------------------------------------------------------------------------
# Running jobs
# ---------------------------------------------------------------------------


def _rotate(path: Path) -> None:
    """Keep one previous log. The Windows main log reached 166 MB unrotated."""
    try:
        if path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_suffix(".log.1"))
    except OSError:
        pass


def job_env(job: Job) -> dict:
    """What every scheduled command runs with: nobody is at a keyboard."""
    return dict(os.environ, PYTHONIOENCODING="utf-8", SYNC_NON_INTERACTIVE="1", **proc_tree.NO_PROMPT_ENV, **job.env)


@dataclass
class Running:
    job: Job
    step: int
    proc: subprocess.Popen
    log: object
    deadline: float
    rcs: list[int] = field(default_factory=list)


class Scheduler:
    """The loop's state. ``clock``, ``now`` and ``popen`` are injected so a test
    can run a week without waiting for one."""

    def __init__(self, jobs=JOBS, clock=time.monotonic, now=datetime.now, popen=proc_tree.popen):
        self.jobs, self.clock, self.now, self.popen = jobs, clock, now, popen
        self.running: dict[str, Running] = {}
        self.last_start: dict[str, float] = {}
        self.last_slot: dict[str, datetime] = {}
        self.pending: set[str] = set()
        self.last_ok: dict[str, str] = {}
        self._why = ""

    def due(self, job: Job) -> bool:
        if job.at is None:
            last = self.last_start.get(job.name)
            return last is None or self.clock() - last >= job.every_min * 60
        slot = self.now().replace(second=0, microsecond=0)
        if job.at(slot) and self.last_slot.get(job.name) != slot:
            # A slot that finds its group busy is kept, not skipped.
            self.last_slot[job.name] = slot
            self.pending.add(job.name)
        return job.name in self.pending

    def free(self, job: Job) -> bool:
        if job.name in self.running:
            return False
        return not job.group or all(r.job.group != job.group for r in self.running.values())

    def _spawn(self, job: Job, step: int) -> Running:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"{job.name}.log"
        _rotate(path)
        log = open(path, "ab")
        log.write(f"================= {self.now():%Y-%m-%d %H:%M:%S} {' '.join(job.commands[step][1:])}\n".encode())
        log.flush()
        proc = self.popen(list(job.commands[step]), cwd=str(PROJECT_ROOT), env=job_env(job),
                          stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        return Running(job, step, proc, log, self.clock() + job.timeout_min * 60)

    def start(self, job: Job) -> None:
        self.pending.discard(job.name)
        self.last_start[job.name] = self.clock()
        self.running[job.name] = self._spawn(job, 0)
        if job.every_min > 5 or job.at:
            _log(f"started {job.name}")

    def _finish_step(self, r: Running, rc: int) -> None:
        proc_tree.forget(r.proc)
        r.log.close()
        r.rcs.append(rc)
        if r.step + 1 < len(r.job.commands):
            nxt = self._spawn(r.job, r.step + 1)
            nxt.rcs, nxt.deadline = r.rcs, r.deadline  # one timeout for the job
            self.running[r.job.name] = nxt
            return
        del self.running[r.job.name]
        # ⚠️ The LAST command's result, like the .bat: auto_acquire exiting 1
        # ("a download failed") does not make the sync run a failure.
        if rc == 0:
            self.last_ok[r.job.name] = datetime.now().astimezone().isoformat(timespec="seconds")
        if rc or r.job.every_min > 5 or r.job.at:
            _log(f"{r.job.name} ended, exit {r.rcs}")

    def reap(self) -> None:
        for r in list(self.running.values()):
            rc = r.proc.poll()
            if rc is None and self.clock() >= r.deadline:
                _log(f"{r.job.name} is past its {r.job.timeout_min} min limit: ending its whole process tree")
                proc_tree.kill_tree(r.proc)
                r.log.close()
                del self.running[r.job.name]
            elif rc is not None:
                self._finish_step(r, rc)

    def tick(self) -> None:
        self.reap()
        wanted = [j for j in self.jobs if self.due(j)]
        if not wanted:
            return  # the door is only looked at when somebody wants through it
        why = blocked()
        if why:
            if why != self._why:
                _log(f"idle: {why}")
            self._why = why
            # A slot that passed while the door was shut is gone, so opening it
            # does not release a run nobody expects.
            self.pending.clear()
            return
        if self._why:
            _log("the schedules are on")
            self._why = ""
        for job in wanted:
            if self.free(job):
                self.start(job)

    def heartbeat(self) -> None:
        write_json_atomic(HEARTBEAT_PATH, {
            "at": time.time(), "blocked": self._why, "running": sorted(self.running), "last_ok": self.last_ok,
            "since": _STARTED,
        })

    def stop(self) -> None:
        """Ask, wait a little, then end the trees. Compose gives 2 minutes."""
        for r in self.running.values():
            r.proc.terminate()
        end = time.monotonic() + 90
        while any(r.proc.poll() is None for r in self.running.values()) and time.monotonic() < end:
            time.sleep(0.5)
        for r in self.running.values():
            proc_tree.kill_tree(r.proc)
            r.log.close()


_STARTED = time.time()


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def health(now: float | None = None) -> tuple[bool, str]:
    """Healthy = the loop is alive and, when the schedules are on, the 8-hourly
    run has succeeded recently. Idle on purpose is healthy: off is not broken."""
    now = time.time() if now is None else now
    try:
        beat = json.loads(HEARTBEAT_PATH.read_text(encoding="utf-8"))
        age = now - float(beat["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return False, "no heartbeat"
    if age > HEARTBEAT_MAX_AGE_S:
        return False, f"the scheduler stopped {age:.0f}s ago"
    why = beat.get("blocked") or ""
    if why == "PIPELINE_SCHEDULE_ENABLED is off":
        return True, f"idle: {why}"
    if why:
        return False, f"blocked: {why}"
    last = (beat.get("last_ok") or {}).get("sync")
    since = datetime.fromisoformat(last).timestamp() if last else float(beat.get("since") or now)
    if (now - since) / 3600 > RUN_MAX_AGE_H:
        return False, f"no successful sync for {(now - since) / 3600:.0f}h"
    return True, "ok"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def loop() -> int:
    sched = Scheduler()
    stopping = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.append(True))
    aside = pipeline_lock.reap_previous_container()
    if aside:
        _log(f"moved aside the lock a previous container left behind: {aside.name}")
    _log(f"started; {len(sched.jobs)} jobs; {blocked() or 'the schedules are on'}")
    while not stopping:
        try:
            sched.tick()
            sched.heartbeat()
        except Exception as e:  # noqa: BLE001 - one bad tick must not end the container
            _log(f"tick failed: {type(e).__name__}: {e}")
        for _ in range(TICK_S):
            if stopping:
                break
            time.sleep(1)
    _log("stopping")
    sched.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--healthcheck", action="store_true")
    ap.add_argument("--list", action="store_true", help="show the jobs, start nothing")
    ap.add_argument("--run", nargs=argparse.REMAINDER, help="run one command, with the container's exclusive lock")
    args = ap.parse_args(argv)

    if args.healthcheck:
        ok, why = health()
        print(why)
        return 0 if ok else 1
    if args.list:
        for j in JOBS:
            print(f"{j.name:15} {'every ' + str(j.every_min) + ' min' if j.every_min else 'fixed times':14} "
                  f"group={j.group or '-'}")
        return 0
    try:
        keep = hold_instance_lock()
    except SecondInstance as e:
        _log(f"REFUSED: {e}")
        return EXIT_SECOND_INSTANCE
    try:
        if args.run:
            return subprocess.call(args.run, cwd=str(PROJECT_ROOT), env=dict(os.environ, SYNC_NON_INTERACTIVE="1"))
        return loop()
    finally:
        keep.close()


if __name__ == "__main__":
    sys.exit(main())
