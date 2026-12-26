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

⚠️ ONE CONTAINER. At start it holds app/core/instance_lock.py exclusively, which
only works while no other container and no one-off run is alive on the volume; a
second container exits at once. Only then may it clear a pipeline lock a predecessor
left behind (pipeline_lock.reap_previous_container): pids mean nothing across
containers. Then it shares the lock, so its own jobs can hold it too, for life.

A SLOT (00:00, 08:00, 16:00; Sunday 02:00) is due for SLOT_WINDOW_MIN after its
time, once. So a slow tick, a restart, a folder that could not be read for a moment
or a busy group delays it instead of losing it, and nothing starts hours late. What
was started is written down BEFORE it starts (pipeline_slots.json), so a restart
does not repeat it. A slot from before the door was opened by a person (the switch,
the writer role) never runs: the file also remembers since when it has been open.

GROUPS. The 8-hourly run, the purchase audit and the remote "run now" all
acquire from Audible, and that stage takes no pipeline lock. On Windows the audit
asks Task Scheduler whether the 8-hourly task is running; here they are one group
and a group runs one job at a time.

JOBS WITH A SWITCH OF THEIR OWN (SWITCHED_JOBS) exist only while their variable is a
plain on-word (run_mode.env_on); anything else, and everything here is as if they were
not written down. They pass the same three locks, and come after the seven in every tick.
  * A fixed time that passed before the switch was turned on never runs: the slot file
    remembers since when each has been on, as it does for the door.
  * Nothing they do can stop a tick or make the container unhealthy. A failure stands in
    the heartbeat (last_failed: job -> at, why) until that job has succeeded again.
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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from app.config import OUTPUT_DIR, PROJECT_ROOT
from app.core import active_writer, instance_lock, library_guard, pipeline_lock, proc_tree, run_mode
from app.core.atomic_json import write_json_atomic
from app.core.instance_lock import SecondInstance

HEARTBEAT_PATH: Path = OUTPUT_DIR / "pipeline_container.json"
SLOTS_PATH: Path = OUTPUT_DIR / "pipeline_slots.json"
LOG_DIR: Path = OUTPUT_DIR / "logs"
TICK_S = 15
HEARTBEAT_MAX_AGE_S = 180
# How late a slot may still start. Longer than a restart, a remount, a slow tick or
# an ordinary purchase audit; with the run's own 2 h wait for the lock
# (pipeline_schedule) it still begins 5 h before the next slot.
SLOT_WINDOW_MIN = 60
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
    at: Callable[[datetime], datetime] | None = None  # ... or wall-clock slots: the last one by now
    timeout_min: int = 60
    group: str = ""
    env: dict = field(default_factory=dict)
    switch: str = ""                       # the variable that must plainly say on; none: always on
    not_during_a_run: bool = False         # wait, within the slot's window, for the pipeline lock to be free
    shadow: bool = False                   # the switch also takes "shadow": it starts, and only reports

    @property
    def on(self) -> bool:
        return not self.switch or self.mode != "off"

    @property
    def mode(self) -> str:
        """on, off or (only a job that knows it) shadow."""
        got = run_mode.env_mode(self.switch)
        return got if self.shadow or got != "shadow" else "off"


def _at_8h(now: datetime) -> datetime:
    return now.replace(hour=now.hour // 8 * 8, minute=0, second=0, microsecond=0)


def _weekly(now: datetime) -> datetime:
    """Sunday 02:00."""
    slot = now.replace(hour=2, minute=0, second=0, microsecond=0) - timedelta(days=(now.weekday() + 1) % 7)
    return slot if slot <= now else slot - timedelta(days=7)


def _daily(hour: int, minute: int) -> Callable[[datetime], datetime]:
    def slot(now: datetime) -> datetime:
        today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return today if today <= now else today - timedelta(days=1)

    return slot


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


def _estate(step: str) -> tuple[tuple[str, ...], ...]:
    return ((PY, "scripts/run_estate_steps.py", "--only", step),)


SWITCHED_JOBS: tuple[Job, ...] = (
    # A tick walks the library, hashes new files, fetches, packs and uploads (each call
    # has its own limit); ended half-way, the next one repeats the rest. It also has a
    # switch, a lock and gates of its own (see the tool).
    Job("transcription", ((PY, "-m", "app.tools.transcription_jobs", "--run"),), every_min=15, timeout_min=120,
        group="transcription", switch="JOB_TRANSCRIPTION"),
    # Owner 2026-12-17 ("Make sure Gabi has ingested every book" -> "Fix it"): the EPUB and
    # text-PDF half of book ingestion. It was the PC's AudiobookIngestNightly and was never
    # re-created here, so 51 books (17 EPUB + 34 text PDF) sat unread by GABI. CPU only: the
    # audio half is the job above. 04:05, inside the owner's 00:00-08:00 book window and,
    # like the estate steps, after four and clear of the 08:00 run; the tool's own gates
    # still decide each start. A group of its own: it shares ingest_state.json with
    # transcription, but both take ingest_books' own lock to write it (transcription_jobs
    # holds ingest_books._Lock while it packs), so they never write side by side.
    # --publish-index so what it packs reaches GABI's index the same night.
    Job("ingest", ((PY, "-m", "app.tools.ingest_books", "--run", "--cpu-only", "--no-reviews",
                    "--publish-index"),), at=_daily(4, 5), timeout_min=150,
        group="ingest", switch="JOB_INGEST", not_during_a_run=True),
    # One of STEPS 8, 9 and 11 each, after the midnight run and before the 08:00 one. The
    # script stands aside for a run, and a slot used up by standing aside would be a day
    # lost, so they wait for the run here. The limits are above the steps' own.
    Job("estate-access", _estate("8"), at=_daily(4, 20), timeout_min=15, group="estate",
        switch="JOB_ESTATE_ACCESS", not_during_a_run=True),
    Job("estate-docs", _estate("9"), at=_daily(4, 35), timeout_min=30, group="estate",
        switch="JOB_ESTATE_DOCS", not_during_a_run=True),
    Job("estate-links", _estate("11"), at=_daily(4, 50), timeout_min=45, group="estate",
        switch="JOB_ESTATE_LINKS", not_during_a_run=True),
    # Owner 2026-12-08: "yes add the hourly job". STEP 5.85 between syncs, so a book the
    # shelf picked up gets its link within the hour. It takes the PIPELINE LOCK itself and
    # skips the hour while a run holds it, so it never commits beside a sync; a group of its
    # own keeps it from delaying any of the seven. See app/tools/shelf_map_tick.py.
    Job("shelf-map", ((PY, "-m", "app.tools.shelf_map_tick"),), every_min=60, timeout_min=20,
        group="shelf-map", switch="JOB_SHELF_MAP"),
    # Owner 2026-12-26: "yes start on the uploads processing". Books contributors drop in
    # Drive's !Uploads: down, verified, to the library root, then a run is asked for. It
    # takes the PIPELINE LOCK itself, only when there is something to do, and starts no new
    # file after 15 minutes; the limit is for one very large last file. off | shadow | on:
    # the tool reads the word. See app/core/uploads_intake.py.
    Job("uploads-intake", ((PY, "-m", "app.tools.uploads_intake_tick"),), every_min=30, timeout_min=90,
        group="uploads-intake", switch="JOB_UPLOADS_INTAKE", shadow=True),
)


def _log(msg: str) -> None:
    print(f"[scheduler] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# May a job start?
# ---------------------------------------------------------------------------


def blocked() -> str | None:
    """Why nothing may start right now, or None."""
    if not run_mode.env_on("PIPELINE_SCHEDULE_ENABLED"):
        return "PIPELINE_SCHEDULE_ENABLED is off"
    return active_writer.refusal() or library_guard.problem()


def switched_off() -> bool:
    """Shut by a person, as opposed to blocked for now: the schedule switch, or the
    writer role being elsewhere. A record that cannot be read is blocked for now."""
    if not run_mode.env_on("PIPELINE_SCHEDULE_ENABLED"):
        return True
    got = active_writer.denial()
    return got is not None and got.kind != active_writer.UNREADABLE


def _load_slots() -> tuple[datetime | None, dict[str, datetime]]:
    """(open since, last slot started per job). Unreadable reads as "never open",
    which starts nothing that is already past."""
    try:
        raw = json.loads(SLOTS_PATH.read_text(encoding="utf-8"))
        since = raw["open_since"]
        return (datetime.fromisoformat(since) if since else None,
                {str(k): datetime.fromisoformat(v) for k, v in raw["done"].items()})
    except FileNotFoundError:
        return None, {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        _log(f"{SLOTS_PATH.name} is unreadable ({type(e).__name__}): slots before now will not run")
        return None, {}


def _load_on_since() -> dict[str, datetime]:
    """Since when each job with a switch has been on. Read apart from the rest, so that
    nothing in it can make the seven jobs' own slots unreadable. Unreadable reads as
    "never on", which starts nothing that is already past."""
    try:
        raw = json.loads(SLOTS_PATH.read_text(encoding="utf-8"))["on_since"]
        got = {str(k): datetime.fromisoformat(v) for k, v in raw.items()}
        # With a time zone it could not be compared with a slot, and every tick would end there.
        return got if all(v.tzinfo is None for v in got.values()) else {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _load_failed() -> dict[str, dict]:
    """What the last heartbeat said had failed, so that a restart does not hide it."""
    try:
        raw = json.loads(HEARTBEAT_PATH.read_text(encoding="utf-8"))["last_failed"]
        return {str(k): {"at": str(v["at"]), "why": str(v["why"])} for k, v in raw.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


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

    def __init__(self, jobs=JOBS + SWITCHED_JOBS, clock=time.monotonic, now=datetime.now, popen=proc_tree.popen):
        self.jobs, self.clock, self.now, self.popen = jobs, clock, now, popen
        self.running: dict[str, Running] = {}
        self.last_start: dict[str, float] = {}
        self.open_since, self.done = _load_slots()
        self.on_since = _load_on_since()
        self.last_ok: dict[str, str] = {}
        self.last_failed = _load_failed()
        self._why = ""

    def due(self, job: Job) -> bool:
        if job.at is None:
            last = self.last_start.get(job.name)
            return last is None or self.clock() - last >= job.every_min * 60
        now = self.now()
        slot, window = job.at(now), timedelta(minutes=SLOT_WINDOW_MIN)
        if now - slot > window or self.open_since is None or slot < self.open_since.replace(second=0, microsecond=0):
            return False
        if job.switch and (job.name not in self.on_since or slot < self.on_since[job.name]):
            return False
        # The slots of one job are far more than a window apart, so the last one
        # started is the only one that could come round again (a clock stepping back).
        return self.done.get(job.name) != slot

    def _save_slots(self) -> bool:
        slots = {"open_since": self.open_since and self.open_since.isoformat(),
                 "done": {k: v.isoformat() for k, v in self.done.items()}}
        if self.on_since:
            slots["on_since"] = {k: v.isoformat() for k, v in self.on_since.items()}
        try:
            write_json_atomic(SLOTS_PATH, slots)
            return True
        except OSError as e:
            _log(f"{SLOTS_PATH.name} could not be written ({type(e).__name__})")
            return False

    def _watch_door(self) -> None:
        """Remember since when the door has been open, across restarts."""
        now = self.now()
        if switched_off():
            if self.open_since is not None:
                self.open_since = None
                self._save_slots()
        elif self.open_since is None or self.open_since - now > timedelta(minutes=SLOT_WINDOW_MIN):
            self.open_since = now
            self._save_slots()

    def _watch_switches(self) -> None:
        """The same for each job that has a fixed time and a switch. What cannot be written
        down has not happened: it is tried again at the next tick, and nothing starts."""
        now = self.now()
        for job in self.jobs:
            if not job.switch or not job.at:
                continue
            since, done = dict(self.on_since), dict(self.done)
            if not job.on:
                self.on_since.pop(job.name, None)
                self.done.pop(job.name, None)
            elif job.name not in since or since[job.name] - now > timedelta(minutes=SLOT_WINDOW_MIN):
                self.on_since[job.name] = now
            if (self.on_since, self.done) != (since, done) and not self._save_slots():
                self.on_since, self.done = since, done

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
        before = dict(self.done)
        if job.at:
            self.done[job.name] = job.at(self.now())
            if not self._save_slots():  # it would run again after a restart
                self.done = before
                return
        try:
            self.running[job.name] = self._spawn(job, 0)
        except OSError:
            if job.at:
                self.done = before
                self._save_slots()
            raise
        self.last_start[job.name] = self.clock()
        if job.every_min > 5 or job.at:
            _log(f"started {job.name}")

    def _start_switched(self, job: Job) -> None:
        """start(), for a job that must not be able to hurt the seven: whatever goes wrong
        is this job's failure, not the tick's (a tick that fails writes no heartbeat)."""
        try:
            if not self.free(job):
                return
            if job.not_during_a_run and pipeline_lock.lock_status()[0] == pipeline_lock.LOCK_HELD:
                return
            self.start(job)
        except Exception as e:  # noqa: BLE001 - see above
            self.last_start[job.name] = self.clock()  # an interval job waits for its next turn
            self._failed(job, f"could not be started ({type(e).__name__})")

    def _failed(self, job: Job, why: str) -> None:
        if not job.switch:
            return
        if self.last_failed.get(job.name, {}).get("why") != why:
            _log(f"{job.name} failed: {why}")
        self.last_failed[job.name] = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "why": why}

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
            self.last_failed.pop(r.job.name, None)
        else:
            self._failed(r.job, f"exit {rc}")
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
                self._failed(r.job, f"ended at its {r.job.timeout_min} min limit")
            elif rc is not None:
                self._finish_step(r, rc)

    def tick(self) -> None:
        self.reap()
        self._watch_door()
        self._watch_switches()
        wanted = [j for j in self.jobs if j.on and self.due(j)]
        if not wanted:
            return  # the door is only looked at when somebody wants through it
        why = blocked()
        if why:
            if why != self._why:
                _log(f"idle: {why}")
            self._why = why
            return
        if self._why:
            _log("the schedules are on")
            self._why = ""
        for job in wanted:
            if job.switch:
                self._start_switched(job)
            elif self.free(job):
                self.start(job)

    def heartbeat(self) -> None:
        beat = {
            "at": time.time(), "blocked": self._why, "running": sorted(self.running), "last_ok": self.last_ok,
            "since": _STARTED,
        }
        failed = {j.name: self.last_failed[j.name] for j in self.jobs if j.switch and j.on and j.name in self.last_failed}
        if failed:
            beat["last_failed"] = failed
        write_json_atomic(HEARTBEAT_PATH, beat)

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
    run has succeeded recently. Idle on purpose is healthy: off is not broken.

    ⚠️ Not asked: last_failed. A job with a switch of its own may fail while the
    pipeline is fine; the heartbeat says so to whoever shows it."""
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
    _log(f"started; {sum(j.on for j in sched.jobs)} jobs; {blocked() or 'the schedules are on'}")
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
        for j in SWITCHED_JOBS:
            print(f"{j.name:15} {'every ' + str(j.every_min) + ' min' if j.every_min else 'once a day':14} "
                  f"group={j.group} {j.switch}={j.mode}")
        return 0
    try:
        keep = instance_lock.hold()
    except SecondInstance as e:
        _log(f"REFUSED: {e}")
        return EXIT_SECOND_INSTANCE
    try:
        aside = None if args.run else pipeline_lock.reap_previous_container(keep)
        if aside:
            _log(f"moved aside the lock a previous container left behind: {aside.name}")
        try:
            keep.share()
        except SecondInstance as e:
            _log(f"REFUSED: {e}")
            return EXIT_SECOND_INSTANCE
        if args.run:
            return subprocess.call(args.run, cwd=str(PROJECT_ROOT), env=dict(os.environ, SYNC_NON_INTERACTIVE="1"))
        return loop()
    finally:
        keep.close()


if __name__ == "__main__":
    sys.exit(main())
