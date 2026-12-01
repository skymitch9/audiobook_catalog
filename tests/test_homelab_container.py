"""The pipeline container: its scheduler, and what the Compose file promises.

No container is built or started. The scheduler runs with an injected clock and
process starter; the Compose file is read as data.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest

from app.config import PROJECT_ROOT
from app.core import library_guard as lg
from app.tools import homelab_scheduler as hs

COMPOSE = PROJECT_ROOT / "compose.homelab.yml"
DOCKER_DIR = PROJECT_ROOT / "docker" / "homelab"


class Proc:
    """A child that runs until the test says it ended."""

    def __init__(self, cmd, env):
        self.cmd, self.env, self.rc, self.killed = cmd, env, None, False

    def poll(self):
        return self.rc


class World:
    def __init__(self, jobs, start=datetime(2026, 12, 2, 7, 59, 30)):
        self.t, self.start, self.procs = 0.0, start, []
        self.s = hs.Scheduler(jobs=jobs, clock=lambda: self.t, now=lambda: self.start + timedelta(seconds=self.t),
                              popen=self._popen)

    def _popen(self, cmd, cwd, env, stdin, stdout, stderr):
        assert stdin == subprocess.DEVNULL
        self.procs.append(Proc(cmd, env))
        return self.procs[-1]

    def go(self, seconds, end=None):
        stop = self.t + seconds
        while self.t < stop:
            self.t += hs.TICK_S
            if end is not None:
                for p in self.procs:
                    p.rc = end if p.rc is None else p.rc
            self.s.tick()
        return [p.cmd[0] for p in self.procs]


@pytest.fixture(autouse=True)
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(hs, "HEARTBEAT_PATH", tmp_path / "beat.json")
    monkeypatch.setattr(hs, "SLOTS_PATH", tmp_path / "slots.json")
    monkeypatch.setattr(hs.proc_tree, "kill_tree", lambda p: setattr(p, "killed", True))
    monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: None)
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "on")


def _job(name, **kw):
    kw.setdefault("commands", ((name,),))
    return hs.Job(name, **kw)


# ---------------------------------------------------------------------------
# Off unless everything says on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "off", "0", "false", "maybe"])
def test_the_schedules_are_off_unless_exactly_on(monkeypatch, value):
    monkeypatch.delenv("PIPELINE_SCHEDULE_ENABLED")
    if value is not None:
        monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", value)
    assert World(hs.JOBS).go(24 * 3600) == []


def test_a_host_no_record_names_starts_nothing(monkeypatch):
    monkeypatch.setenv("PIPELINE_HOST_ID", "some-other-host")
    assert World(hs.JOBS).go(24 * 3600) == []


def test_an_unmounted_library_starts_nothing(monkeypatch):
    monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: "not mounted")
    assert World(hs.JOBS).go(24 * 3600) == []


def test_opening_the_door_does_not_release_a_slot_that_passed_while_it_was_shut(monkeypatch):
    w = World([_job("sync", at=hs._at_8h)])
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "off")
    w.go(600)  # 08:00 passes
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "on")
    assert w.go(3600) == []


# ---------------------------------------------------------------------------
# A slot is due for a while, once
# ---------------------------------------------------------------------------


def _sync(**kw):
    return _job("sync", at=hs._at_8h, **kw)


def _at(hour, minute, second=0, day=2):
    return datetime(2026, 12, day, hour, minute, second)


def _restarted(w, after=0):
    """A new container on the same volume: nothing but the files survives."""
    return World(list(w.s.jobs), start=w.start + timedelta(seconds=w.t + after))


def test_a_slot_is_not_lost_when_no_tick_falls_into_its_minute():
    w = World([_sync()])
    w.s.tick()  # 07:59:30
    w.t = 125
    w.s.tick()  # 08:01:35: a slow tick, a paused machine, a clock step
    assert [p.cmd for p in w.procs] == [["sync"]]


def test_one_blocked_tick_does_not_clear_a_waiting_slot(monkeypatch):
    w = World([_job("audit", every_min=15, group="g"), _sync(group="g")])
    assert w.go(60) == ["audit"], "08:00 found its group busy"
    monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: "a folder could not be read")
    w.go(hs.TICK_S)
    monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: None)
    w.procs[0].rc = 0
    assert w.go(60) == ["audit", "sync"]


def test_a_library_that_comes_back_within_the_window_gets_its_run_and_later_does_not(monkeypatch):
    for minutes, ran in ((hs.SLOT_WINDOW_MIN - 5, ["sync"]), (hs.SLOT_WINDOW_MIN + 5, [])):
        hs.SLOTS_PATH.unlink(missing_ok=True)
        w = World([_sync()])
        w.go(15)
        monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: "not mounted")
        w.go(minutes * 60)
        monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: None)
        assert w.go(3600) == ran, minutes


def test_a_group_that_stays_busy_past_the_window_costs_that_slot_and_not_the_next():
    w = World([_job("audit", every_min=24 * 60, timeout_min=600, group="g"), _sync(group="g")])
    w.go(5 * 3600)
    w.procs[0].rc = 0
    assert w.go(2 * 3600) == ["audit"], "08:00 is hours late by now"
    assert w.go(2 * 3600) == ["audit", "sync"], "16:00 is on time"


def test_the_window_is_bounded_and_far_from_the_next_slot():
    assert 15 <= hs.SLOT_WINDOW_MIN <= 60


@pytest.mark.parametrize("gap", [5, 90, 600, 3000])
def test_a_restart_neither_loses_nor_repeats_a_slot(gap):
    w = World([_sync()])
    w.go(15)  # 07:59:45
    w = _restarted(w, gap)
    assert w.go(60) == ["sync"], "due while the container was away"
    again = _restarted(w, 30)
    assert again.go(3600) == [], "the slot was started once; a restart during the run does not repeat it"


def test_a_restart_long_after_the_slot_starts_nothing_stale():
    w = World([_sync()])
    w.go(15)
    assert _restarted(w, 2 * 3600).go(3600) == []


def test_the_first_start_ever_does_not_run_a_slot_that_passed_before_it():
    assert World([_sync()], start=_at(8, 20)).go(1800) == []


def test_switching_on_does_not_run_a_slot_that_passed_while_it_was_off_across_a_restart(monkeypatch):
    w = World([_sync()])
    w.go(15)
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "off")
    w.go(600)
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "on")
    assert _restarted(w).go(1800) == []


def test_receiving_the_writer_role_does_not_run_a_slot_that_passed_before(monkeypatch):
    real = hs.active_writer.record_path().read_text()
    hs.active_writer.record_path().write_text('{"host": "", "released_to": "elsewhere"}')
    w = World([_sync()])
    w.go(600)
    hs.active_writer.record_path().write_text(real)
    assert w.go(1800) == []


def test_a_record_that_cannot_be_read_for_a_moment_is_a_short_block(monkeypatch):
    w = World([_sync()])
    w.go(15)
    path = hs.active_writer.record_path()
    real = path.read_text()
    path.write_text("{half")
    w.go(120)
    path.write_text(real)
    assert w.go(60) == ["sync"]


@pytest.mark.parametrize("back", [30, 90, 1800])
def test_a_clock_that_steps_back_does_not_run_a_slot_twice(back):
    w = World([_sync()])
    assert w.go(60, end=0) == ["sync"]
    w.start -= timedelta(seconds=back)
    assert w.go(5400, end=0) == ["sync"]


def test_a_clock_that_was_far_in_the_future_does_not_block_the_slots():
    w = World([_sync()], start=_at(7, 59, 30, day=20))
    assert w.go(60, end=0) == ["sync"]
    w = World([_sync()], start=_at(7, 50))
    w.go(15)
    assert w.go(1800, end=0) == ["sync"]


def test_a_slot_that_cannot_be_written_down_is_not_started(monkeypatch):
    """Otherwise a restart would run it again."""
    w = World([_sync()])
    w.go(15)
    real = hs.write_json_atomic

    def broken(path, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(hs, "write_json_atomic", broken)
    assert w.go(300) == []
    monkeypatch.setattr(hs, "write_json_atomic", real)
    assert w.go(60) == ["sync"]


def test_a_command_that_could_not_be_started_has_not_used_up_its_slot():
    w = World([_sync()])
    w.go(15)
    real, w.s.popen = w.s.popen, lambda *a, **k: (_ for _ in ()).throw(OSError("no memory"))
    with pytest.raises(OSError):
        w.go(60)
    w.s.popen = real
    assert w.go(60) == ["sync"]


@pytest.mark.parametrize("content", ["", "{half", "null", "[]", '{"open_since": 5, "done": 7}',
                                     '{"open_since": null, "done": 7}', '{"open_since": "x", "done": {"sync": "y"}}'])
def test_an_unreadable_slot_file_starts_nothing_stale(content):
    hs.SLOTS_PATH.write_text(content)
    w = World([_sync()], start=_at(8, 20))
    assert w.go(1800) == []
    assert w.go(8 * 3600, end=0) == ["sync"]


def test_the_weekly_job_has_the_same_window():
    sunday = datetime(2026, 12, 6, 1, 59, 0)
    w = World([_job("audit", at=hs._weekly)], start=sunday)
    w.s.tick()
    w.t = 600
    w.s.tick()
    assert [p.cmd for p in w.procs] == [["audit"]]
    assert hs._weekly(datetime(2026, 12, 6, 1, 59)) == datetime(2026, 11, 29, 2, 0)
    assert hs._at_8h(_at(7, 59)) == _at(0, 0) and hs._at_8h(_at(16, 0)) == _at(16, 0)


# ---------------------------------------------------------------------------
# Cadence, groups, timeouts
# ---------------------------------------------------------------------------


def test_the_8_hourly_slots_fire_once_each():
    w = World([_job("sync", at=hs._at_8h)])
    assert w.go(24 * 3600, end=0) == ["sync"] * 3


def test_the_jobs_are_the_seven_windows_tasks_with_their_cadences():
    got = {j.name: j.every_min for j in hs.JOBS}
    assert got == {"sync": 0, "purchase-audit": 15, "run-now": 3, "folder-watch": 1, "drive-poll": 15,
                   "archive-r2": 60, "drive-audit": 0}
    commands = " ".join(" ".join(c) for j in hs.JOBS for c in j.commands)
    assert "ingest" not in commands and "run_estate_steps" not in commands, "those stay on the other machine"


def test_a_job_never_runs_twice_at_once():
    w = World([_job("watch", every_min=1)])
    assert w.go(3600) == ["watch"]


def test_one_group_runs_one_job_at_a_time_and_keeps_a_slot_that_had_to_wait():
    w = World([_job("audit", every_min=15, group="acquire"), _job("sync", at=hs._at_8h, group="acquire")])
    assert w.go(300) == ["audit"], "08:00 passed while the audit was running"
    w.procs[0].rc = 0
    assert w.go(60) == ["audit", "sync"]


def test_every_job_that_acquires_from_audible_is_in_one_group():
    for j in hs.JOBS:
        asks = any(x in " ".join(" ".join(c) for c in j.commands)
                   for x in ("auto_acquire", "purchase_audit", "pipeline_watcher"))
        assert (j.group == "acquire") is asks, j.name


def test_the_commands_of_a_job_run_in_order_whatever_the_first_returned():
    w = World([_job("sync", at=hs._at_8h, commands=(("acquire",), ("sync",)))])
    w.go(60)
    assert [p.cmd for p in w.procs] == [["acquire"]]
    w.procs[0].rc = 1
    w.go(30)
    assert [p.cmd for p in w.procs] == [["acquire"], ["sync"]]
    w.procs[1].rc = 0
    w.go(30)
    assert "sync" in w.s.last_ok and not w.s.running


def test_a_failed_sync_is_not_a_success():
    w = World([_job("sync", at=hs._at_8h)])
    w.go(60, end=4)
    assert w.procs and "sync" not in w.s.last_ok


def test_a_job_past_its_limit_has_its_whole_tree_ended_and_the_loop_goes_on():
    w = World([_job("wedged", every_min=1, timeout_min=10)])
    w.go(11 * 60)
    assert w.procs[0].killed
    assert w.go(120).count("wedged") >= 2


def test_the_timeout_covers_the_whole_job_not_each_command():
    w = World([_job("sync", at=hs._at_8h, timeout_min=10, commands=(("a",), ("b",)))])
    w.go(60)
    w.go(8 * 60)
    w.procs[0].rc = 0
    w.go(3 * 60)
    assert w.procs[1].killed


def test_every_command_runs_non_interactive_and_git_may_not_prompt():
    w = World(hs.JOBS)
    w.go(120)
    assert w.procs
    for p in w.procs:
        assert p.env["SYNC_NON_INTERACTIVE"] == "1" and p.env["GIT_TERMINAL_PROMPT"] == "0"
    assert hs.job_env(hs.JOBS[0])["PIPELINE_TRIGGER"] == "scheduled"


def test_a_job_finishes_before_the_next_slot():
    sync = next(j for j in hs.JOBS if j.name == "sync")
    assert sync.timeout_min < 8 * 60


# ---------------------------------------------------------------------------
# One container
# ---------------------------------------------------------------------------


def test_a_second_container_on_the_same_state_is_refused_while_the_first_lives():
    """A real second process, because the lock is the kernel's."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from pathlib import Path\n"
        "from app.tools import homelab_scheduler as hs\n"
        "hs.instance_lock.PATH = Path(sys.argv[2])\n"
        "try:\n    keep = hs.instance_lock.hold(); print('HELD')\n"
        "except hs.SecondInstance: print('REFUSED')\n"
    )
    args = [sys.executable, "-c", code, str(PROJECT_ROOT), str(hs.instance_lock.PATH)]
    keep = hs.instance_lock.hold()
    try:
        assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "REFUSED"
    finally:
        keep.close()
    assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "HELD"


def test_the_second_instance_neither_loops_nor_runs_a_command(monkeypatch):
    monkeypatch.setattr(hs, "loop", lambda: pytest.fail("looped"))
    monkeypatch.setattr(hs.subprocess, "call", lambda *a, **k: pytest.fail("ran"))
    monkeypatch.setattr(hs.instance_lock, "hold", lambda: (_ for _ in ()).throw(hs.SecondInstance("busy")))
    assert hs.main([]) == hs.EXIT_SECOND_INSTANCE
    assert hs.main(["--run", "python", "x.py"]) == hs.EXIT_SECOND_INSTANCE


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


def _beat(**kw):
    hs.HEARTBEAT_PATH.write_text(json.dumps(dict({"at": time.time(), "blocked": "", "last_ok": {},
                                                  "since": time.time()}, **kw)), encoding="utf-8")


def _ok(hours_ago):
    return {"sync": (datetime.now().astimezone() - timedelta(hours=hours_ago)).isoformat()}


@pytest.mark.parametrize("beat,healthy", [
    (dict(), True),
    (dict(at=0), False),
    (dict(blocked="PIPELINE_SCHEDULE_ENABLED is off"), True),
    (dict(blocked="the library folder does not exist"), False),
    (dict(last_ok=_ok(9)), True),
    (dict(last_ok=_ok(27)), False),
    (dict(since=time.time() - 27 * 3600), False),
])
def test_health(beat, healthy):
    _beat(**beat)
    assert hs.health()[0] is healthy


def test_no_heartbeat_is_unhealthy():
    assert hs.health()[0] is False


def test_the_heartbeat_the_loop_writes_is_the_one_the_check_reads(monkeypatch):
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "off")
    w = World([_job("watch", every_min=1)])
    w.go(60)
    w.s.heartbeat()
    assert hs.health() == (True, "idle: PIPELINE_SCHEDULE_ENABLED is off")


# ---------------------------------------------------------------------------
# The Compose file and the image, read as data
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def service():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert list(doc["services"]) == ["pipeline"], "one container"
    return doc["services"]["pipeline"], doc


def test_compose_promises(service):
    s, doc = service
    assert "ports" not in s and "network_mode" not in s and "privileged" not in s
    assert s["restart"] == "unless-stopped" and s["init"] is True and s["read_only"] is True
    assert s["cap_drop"] == ["ALL"] and s["security_opt"] == ["no-new-privileges:true"]
    assert s["user"].startswith("${PIPELINE_UID:-1000}")
    assert "--healthcheck" in s["healthcheck"]["test"]
    assert set(doc["volumes"]) == {"state", "output", "runtime", "home"}


def test_compose_safe_defaults(service):
    env = service[0]["environment"]
    assert env["PIPELINE_SCHEDULE_ENABLED"] == "${PIPELINE_SCHEDULE_ENABLED:-off}"
    assert env["ACTIVE_WRITER_MODE"] == "enforce" and env["LIBRARY_SENTINEL"] == "required"
    assert env["ESTATE_STEPS"] == "${ESTATE_STEPS:-off}" and env["SYNC_NON_INTERACTIVE"] == "1"
    assert env["PIPELINE_HOST_ID"].startswith("${PIPELINE_HOST_ID:?") and env["TZ"].startswith("${TZ:?")
    assert env["DRIVE_PULL_ENABLED"] == "${DRIVE_PULL_ENABLED:-0}"
    assert env["ACTIVE_WRITER_FILE"].startswith("/state/") and env["SYNC_DATA_DIR"] == "/state"


def test_compose_never_creates_a_missing_host_folder_and_mounts_the_library_writable(service):
    binds = [v for v in service[0]["volumes"] if isinstance(v, dict)]
    assert all(v["bind"] == {"create_host_path": False} for v in binds)
    assert all(v["source"].startswith("${") for v in binds), "every host path comes from the environment"
    library = next(v for v in binds if v["target"] == "/library")
    assert not library.get("read_only")
    assert [v["target"] for v in binds if v.get("read_only")] == ["/repo/.env"]


def test_the_image_carries_no_credentials_and_does_not_run_as_root():
    text = (DOCKER_DIR / "Dockerfile").read_text(encoding="utf-8")
    copies = re.findall(r"^COPY .*", text, re.M)
    # From the checkout: one file. From another image: only Node, which Debian has too old.
    assert [c for c in copies if "--from=" not in c] == ["COPY requirements.txt /tmp/requirements.txt"]
    assert {c for c in copies if "--from=" in c} == {
        "COPY --from=node /usr/local/bin/node /usr/local/bin/node",
        "COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules",
    }
    assert re.findall(r"^FROM .*", text, re.M) == ["FROM node:22-trixie-slim AS node", "FROM python:3.12-slim-trixie"]
    assert "ADD " not in text and re.search(r"^USER pipeline$", text, re.M)
    assert "audible-cli==0.3.3" in text
    ignore = (DOCKER_DIR / "Dockerfile.dockerignore").read_text(encoding="utf-8")
    assert [ln for ln in ignore.splitlines() if ln and not ln.startswith("#")] == ["*", "!requirements.txt"]


def test_nothing_about_a_real_machine_is_in_the_public_files():
    for path in (COMPOSE, *DOCKER_DIR.iterdir(), PROJECT_ROOT / "app" / "tools" / "homelab_scheduler.py",
                 PROJECT_ROOT / "app" / "core" / "active_writer.py", PROJECT_ROOT / "app" / "core" / "library_guard.py",
                 PROJECT_ROOT / "app" / "core" / "host_identity.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), f"an IP address in {path.name}"
        assert not re.search(r"[A-Z]:\\|/home/(?!pipeline)\w|/mnt/\w|/srv/\w|\.ts\.net|\.local\b", text), path.name


def test_the_old_compose_file_was_not_changed_or_reused():
    text = COMPOSE.read_text(encoding="utf-8")
    assert "Dockerfile.sync" not in text.replace("docker-compose.sync.yml", "")
    assert "extends" not in text and "audit_drive_vs_local" not in text


def test_lg_is_the_guard_the_scheduler_asks():
    assert hs.library_guard is lg


# ---------------------------------------------------------------------------
# A one-off beside the container (`compose run` without --run)
#
# Real processes: the protection is the kernel's. Another pid namespace is a
# patched pid_namespace(), because that is all the lock file knows about it.
# ---------------------------------------------------------------------------

ONE_OFF = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from app.core import instance_lock, pipeline_lock as pl\n"
    "instance_lock.PATH, pl.LOCK_PATH = Path(sys.argv[1]), Path(sys.argv[2])\n"
    "pl.pid_namespace = lambda: 'pid:[111]'\n"
    "lock = pl.acquire('one-off')\n"
    "print('HELD', flush=True)\n"
    "sys.stdin.readline()\n"
    "lock.release() if sys.argv[3] == 'release' else None\n"
    "print('DONE', flush=True)\n"
    "sys.stdin.readline()\n"
)


@pytest.fixture
def container(tmp_path, monkeypatch):
    from app.core import instance_lock, pipeline_lock

    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(pipeline_lock, "pid_namespace", lambda: "pid:[222]")
    monkeypatch.setenv("PIPELINE_CONTAINER", "1")
    monkeypatch.setattr(hs, "loop", lambda: None)
    started = []

    def one_off(end="release"):
        p = subprocess.Popen([sys.executable, "-c", ONE_OFF, str(instance_lock.PATH), str(pipeline_lock.LOCK_PATH), end],
                             cwd=str(PROJECT_ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        started.append(p)
        assert p.stdout.readline().strip() == "HELD"
        return p

    yield one_off
    for p in started:
        p.kill()
        p.communicate(timeout=10)


def test_the_lock_of_a_live_one_off_cannot_be_set_aside_by_a_starting_container(container):
    from app.core import pipeline_lock as pl

    one_off = container()
    before = pl.LOCK_PATH.read_bytes()
    assert hs.main([]) == hs.EXIT_SECOND_INSTANCE, "the container does not start while it runs"
    assert pl.LOCK_PATH.read_bytes() == before
    one_off.stdin.write("\n")
    one_off.stdin.flush()
    assert one_off.stdout.readline().strip() == "DONE"
    assert hs.main([]) is None, "released: it starts, although that process is still alive"


def test_the_lock_of_a_dead_one_off_is_set_aside_by_the_next_container(container):
    from app.core import pipeline_lock as pl

    one_off = container("leave it")
    one_off.kill()
    one_off.wait(timeout=10)
    assert pl.LOCK_PATH.exists()
    assert hs.main([]) is None
    assert not pl.LOCK_PATH.exists() and list(pl.LOCK_PATH.parent.glob("pipeline.lock.previous-container-*"))


def test_a_running_container_lets_its_own_children_take_the_lock(container, monkeypatch):
    """The scheduler keeps the instance lock for life; the job it starts must still
    get the pipeline lock, and a second container must still be refused."""
    from app.core import instance_lock
    from app.core import pipeline_lock as pl

    def loop():
        with pytest.raises(hs.SecondInstance):
            instance_lock.hold()
        p = container()
        assert json.loads(pl.LOCK_PATH.read_text(encoding="utf-8"))["instance"] is True
        p.stdin.write("\n")
        p.stdin.flush()
        assert p.stdout.readline().strip() == "DONE"
        return 0

    monkeypatch.setattr(hs, "loop", loop)
    assert hs.main([]) == 0
    monkeypatch.setattr(hs.subprocess, "call", lambda *a, **k: loop())
    assert hs.main(["--run", "x"]) == 0


def test_a_run_waits_for_nothing_and_takes_nothing_while_a_container_is_starting(container, monkeypatch):
    from app.core import instance_lock
    from app.core import pipeline_lock as pl

    starting = instance_lock.hold()
    monkeypatch.setattr(instance_lock, "SHARE_WAIT_S", 0.2)
    with pytest.raises(pl.PipelineLockHeld, match="starting"):
        pl.acquire("manual")
    assert not pl.LOCK_PATH.exists()
    starting.share()
    pl.acquire("manual").release()


@pytest.mark.parametrize("lost", ["shared", "closed", "none"])
def test_nothing_is_set_aside_without_the_exclusive_lock(container, lost):
    from app.core import instance_lock
    from app.core import pipeline_lock as pl

    held = instance_lock.hold()
    {"shared": held.share, "closed": held.close, "none": lambda: None}[lost]()
    pl.LOCK_PATH.write_text(json.dumps({"pid": 7, "host": pl.host_id(), "started_at": pl._now_iso(),
                                        "pidns": "pid:[111]", "instance": True}))
    with pytest.raises(RuntimeError, match="exclusive"):
        pl.reap_previous_container(None if lost == "none" else held)
    assert pl.LOCK_PATH.exists()


def test_a_lock_that_was_taken_without_the_instance_lock_is_left_for_a_person(container):
    """Written by code that did not know it was in a container: nothing says it is dead."""
    from app.core import pipeline_lock as pl

    pl.LOCK_PATH.write_text(json.dumps({"pid": 7, "host": pl.host_id(), "started_at": pl._now_iso(),
                                        "pidns": "pid:[111]"}))
    assert hs.main([]) is None
    assert pl.lock_status()[0] == pl.LOCK_HELD


def test_take_lock_cannot_take_a_live_one_offs_lock_either(container):
    from app.core import active_writer
    from app.core import pipeline_lock as pl

    one_off = container()
    with pytest.raises(active_writer.NotActiveWriter, match="alive"):
        pl.take_over(pl.host_id())
    one_off.kill()
    one_off.wait(timeout=10)
    pl.take_over(pl.host_id())
    assert not pl.LOCK_PATH.exists()


def test_a_run_outside_a_container_does_not_touch_the_instance_lock(container, monkeypatch):
    """Windows, and a plain Linux checkout."""
    from app.core import instance_lock
    from app.core import pipeline_lock as pl

    monkeypatch.delenv("PIPELINE_CONTAINER")
    starting = instance_lock.hold()
    with pl.acquire("manual"):
        assert json.loads(pl.LOCK_PATH.read_text(encoding="utf-8")).get("instance") in (None, False)
    starting.close()


@pytest.mark.parametrize("env,dockerenv,want", [("1", False, True), ("", True, True), ("", False, False), ("0", True, True)])
def test_a_container_is_one_that_says_so_or_that_docker_marked(monkeypatch, tmp_path, env, dockerenv, want):
    from app.core import instance_lock

    monkeypatch.setenv("PIPELINE_CONTAINER", env)
    monkeypatch.setattr(instance_lock, "DOCKER_MARK", tmp_path / "dockerenv")
    if dockerenv:
        (tmp_path / "dockerenv").touch()
    assert instance_lock.required() is want


def test_the_compose_file_says_it_is_a_container(service):
    assert service[0]["environment"]["PIPELINE_CONTAINER"] == "1"


def test_the_example_time_zone_keeps_the_slots_where_they_are_today():
    """00:00, 08:00 and 16:00 are Phoenix times (no daylight saving). In UTC the same
    slots would be 17:00, 01:00 and 09:00 there."""
    text = (DOCKER_DIR / "env.example").read_text(encoding="utf-8")
    assert re.findall(r"^TZ=(.*)$", text, re.M) == ["America/Phoenix"]
