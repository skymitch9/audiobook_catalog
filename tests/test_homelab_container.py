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


# ---------------------------------------------------------------------------
# Jobs with a switch of their own
# ---------------------------------------------------------------------------

SWITCHES = {"transcription": "JOB_TRANSCRIPTION", "ingest": "JOB_INGEST",
            "estate-access": "JOB_ESTATE_ACCESS",
            "estate-docs": "JOB_ESTATE_DOCS", "estate-links": "JOB_ESTATE_LINKS",
            "shelf-map": "JOB_SHELF_MAP", "uploads-intake": "JOB_UPLOADS_INTAKE"}
DAILY = {"estate-access": (4, 20), "estate-docs": (4, 35), "estate-links": (4, 50), "ingest": (4, 5)}
BY_COMMAND = {c: j.name for j in hs.JOBS + hs.SWITCHED_JOBS for c in j.commands}


@pytest.fixture(autouse=True)
def no_switches(monkeypatch, tmp_path):
    for name in SWITCHES.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hs.pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")


def _switched(name):
    return next(j for j in hs.SWITCHED_JOBS if j.name == name)


def _names(w):
    return [BY_COMMAND[tuple(p.cmd)] for p in w.procs]


def _life(jobs, monkeypatch):
    """Everything a status page, a person or the next container could see of two days with
    failures, a shut door, an unmounted library, hanging jobs and two restarts in them."""
    seen, w = [], World(jobs)
    for step in range(2 * 24 * 4):  # a quarter of an hour each
        hour = step / 4
        monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "off" if 10 <= hour < 12 else "on")
        gone = "not mounted" if 20 <= hour < 21 else None
        monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: gone)
        if hour in (6, 30.25):
            w = World(jobs, start=w.start + timedelta(seconds=w.t))
        before = len(w.procs)
        for _ in range(60):
            w.t += hs.TICK_S
            for r in w.s.running.values():
                if not (14 <= hour < 23 and r.job.name in ("drive-poll", "purchase-audit")):
                    r.proc.rc = 1 if 26 <= hour < 40 else 0
            w.s.tick()
        w.s.heartbeat()
        beat = json.loads(hs.HEARTBEAT_PATH.read_text())
        health = [hs.health()]
        hs.HEARTBEAT_PATH.write_text(json.dumps(dict(beat, last_ok={}, since=time.time() - 27 * 3600)))
        health.append(hs.health())
        seen.append((hour, [p.cmd for p in w.procs[before:]], beat["blocked"], beat["running"], sorted(beat["last_ok"]),
                     list(beat), health,
                     hs.SLOTS_PATH.read_bytes() if hs.SLOTS_PATH.exists() else None))
    hs.SLOTS_PATH.unlink(missing_ok=True)
    hs.HEARTBEAT_PATH.unlink(missing_ok=True)
    return seen


@pytest.mark.parametrize("value", [None, "onn"])
def test_with_every_switch_off_the_new_jobs_change_nothing_at_all(monkeypatch, value):
    for name in SWITCHES.values():
        if value is not None:
            monkeypatch.setenv(name, value)
    want = _life(hs.JOBS, monkeypatch)
    assert sum(len(x[1]) for x in want) > 1000 and any(not x[6][0][0] for x in want), "a life with something in it"
    assert _life(hs.JOBS + hs.SWITCHED_JOBS, monkeypatch) == want


def test_the_scheduler_that_runs_has_the_seven_first_and_the_new_ones_behind_them():
    assert hs.Scheduler().jobs == hs.JOBS + hs.SWITCHED_JOBS
    assert not any(j.switch or j.not_during_a_run for j in hs.JOBS)


def test_the_new_jobs_are_these():
    got = {j.name: (j.switch, j.commands) for j in hs.SWITCHED_JOBS}
    estate = (hs.PY, "scripts/run_estate_steps.py", "--only")
    assert got == {
        "transcription": ("JOB_TRANSCRIPTION", ((hs.PY, "-m", "app.tools.transcription_jobs", "--run"),)),
        "estate-access": ("JOB_ESTATE_ACCESS", (estate + ("8",),)),
        "estate-docs": ("JOB_ESTATE_DOCS", (estate + ("9",),)),
        "estate-links": ("JOB_ESTATE_LINKS", (estate + ("11",),)),
        # 2026-12-08 (owner: "yes add the hourly job"): STEP 5.85 between syncs.
        "shelf-map": ("JOB_SHELF_MAP", ((hs.PY, "-m", "app.tools.shelf_map_tick"),)),
        # 2026-12-26 (owner: "yes start on the uploads processing").
        "uploads-intake": ("JOB_UPLOADS_INTAKE", ((hs.PY, "-m", "app.tools.uploads_intake_tick"),)),
        # 2026-12-17 (owner: "Fix it"): EPUB + text-PDF ingestion, never re-created on docker1.
        "ingest": ("JOB_INGEST", ((hs.PY, "-m", "app.tools.ingest_books", "--run", "--cpu-only",
                                   "--no-reviews", "--publish-index"),)),
    }
    assert _switched("transcription").every_min == 15 and 60 <= _switched("transcription").timeout_min <= 180
    groups = {j.name: j.group for j in hs.SWITCHED_JOBS}
    assert groups["transcription"] and groups["estate-access"]
    assert not set(groups.values()) & {j.group for j in hs.JOBS}, "none of them may keep one of the seven waiting"
    assert list(groups.values()).count(groups["transcription"]) == 1
    assert len({j.name for j in hs.JOBS + hs.SWITCHED_JOBS}) == 14


def test_the_limits_are_above_what_the_steps_allow_themselves():
    from scripts import sync_to_drive as sync

    assert _switched("estate-access").timeout_min * 60 > sync.DRIVE_PARITY_TIMEOUT_S
    assert _switched("estate-docs").timeout_min * 60 > 2 * 300  # two uploads
    assert _switched("estate-links").timeout_min * 60 > 2 * sync.LINK_TIMEOUT_S


@pytest.mark.parametrize("name", SWITCHES)
@pytest.mark.parametrize("value,on", [
    ("on", True), ("1", True), ("true", True), ("YES", True), (" On ", True), ("off", False), ("0", False), ("", False),
    ("no", False), ("onn", False), ("o n", False), ("enabled", False), ('"on"', False), ("on;", False), ("2", False),
    ("home", False), (None, False),
])
def test_only_a_plain_on_word_starts_a_job_and_only_that_job(monkeypatch, name, value, on):
    if value is not None:
        monkeypatch.setenv(SWITCHES[name], value)
    w = World(hs.SWITCHED_JOBS, start=_at(3, 59))
    w.go(2 * 3600, end=0)
    assert set(_names(w)) == ({name} if on else set())


@pytest.mark.parametrize("name", SWITCHES)
def test_a_switch_does_not_open_the_door(monkeypatch, name):
    monkeypatch.setenv(SWITCHES[name], "on")
    for var, value in (("PIPELINE_SCHEDULE_ENABLED", "off"), ("PIPELINE_HOST_ID", "some-other-host")):
        with monkeypatch.context() as m:
            m.setenv(var, value)
            w = World(hs.SWITCHED_JOBS, start=_at(3, 59))
            w.go(2 * 3600)
            assert w.procs == []
    monkeypatch.setattr(hs.library_guard, "problem", lambda root=None: "not mounted")
    w = World(hs.SWITCHED_JOBS, start=_at(3, 59))
    w.go(2 * 3600)
    assert w.procs == []


@pytest.mark.parametrize("name", DAILY)
def test_each_daily_job_runs_once_a_day_at_its_own_time(monkeypatch, name):
    monkeypatch.setenv(SWITCHES[name], "on")
    w, times = World([_switched(name)], start=_at(0, 0)), []
    for _ in range(3 * 24 * 60):
        before = len(w.procs)
        w.go(60, end=0)
        times += [(w.s.now().day, w.s.now().hour, w.s.now().minute)] * (len(w.procs) - before)
    hour, minute = DAILY[name]
    assert times == [(day, hour, minute) for day in (2, 3, 4)]


def test_the_daily_times_are_after_four_apart_and_away_from_the_runs():
    slots = [j.at(_at(23, 59)) for j in hs.SWITCHED_JOBS if j.at]
    assert len(slots) == 4 and len(set(slots)) == 4
    assert all(s > _at(4, 0) and s + timedelta(minutes=hs.SLOT_WINDOW_MIN) < _at(8, 0) for s in slots)


def test_they_come_behind_the_seven_in_the_same_tick(monkeypatch):
    for switch in SWITCHES.values():
        monkeypatch.setenv(switch, "on")
    w = World(hs.JOBS + hs.SWITCHED_JOBS, start=_at(3, 0))
    w.s.tick()
    # the interval switched jobs, in SWITCHED_JOBS order, after the seven
    assert list(_names(w))[-3:] == ["transcription", "shelf-map", "uploads-intake"] and len(_names(w)) == 7


@pytest.mark.parametrize("name", SWITCHES)
def test_shadow_starts_only_the_job_that_knows_the_word(monkeypatch, name):
    monkeypatch.setenv(SWITCHES[name], " Shadow ")
    assert _switched(name).on is (name == "uploads-intake")
    assert _switched(name).mode == ("shadow" if name == "uploads-intake" else "off")


# -- since when


@pytest.mark.parametrize("name", DAILY)
@pytest.mark.parametrize("late_s", [15, 60, 1800, 3500])
def test_a_time_that_passed_before_the_switch_was_turned_on_never_runs(monkeypatch, name, late_s):
    hour, minute = DAILY[name]
    w = World([_switched(name)], start=_at(hour, minute) - timedelta(minutes=10))
    w.go(600 + late_s)
    monkeypatch.setenv(SWITCHES[name], "on")
    w.go(3 * 3600, end=0)
    assert w.procs == []
    w.go(24 * 3600, end=0)
    assert _names(w) == [name], "the next day is the first"


@pytest.mark.parametrize("name", DAILY)
def test_switched_on_by_recreating_the_container_is_the_same(monkeypatch, name):
    """How it is really done: another environment, the same files."""
    hour, minute = DAILY[name]
    w = World([_switched(name)], start=_at(hour, minute) - timedelta(minutes=10))
    w.go(900)
    monkeypatch.setenv(SWITCHES[name], "on")
    w = _restarted(w, 30)
    w.go(2 * 3600, end=0)
    assert w.procs == []


def test_one_switch_does_not_date_another(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(3, 0))
    w.go(100 * 60, end=0)  # 04:40, after the second one's time
    monkeypatch.setenv("JOB_ESTATE_DOCS", "on")
    w.go(3600, end=0)
    assert _names(w) == ["estate-access"]


def test_off_and_on_again_does_not_release_what_passed_in_between_nor_repeat_what_ran(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 10))
    w.go(300)
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "off")
    w.go(900)
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w.go(1800, end=0)
    assert w.procs == []
    w.go(23 * 3600 + 1200, end=0)
    assert _names(w) == ["estate-access"], "the next day's"
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "off")
    w.go(60, end=0)
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w.go(1800, end=0)
    assert _names(w) == ["estate-access"]


def test_the_switch_does_not_stand_in_for_the_door(monkeypatch):
    """On for days, but the writer role or the schedule switch came only now."""
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "off")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 10))
    w.go(1200)
    monkeypatch.setenv("PIPELINE_SCHEDULE_ENABLED", "on")
    w.go(3600, end=0)
    assert w.procs == []


@pytest.mark.parametrize("name", DAILY)
@pytest.mark.parametrize("gap", [5, 90, 600, 3000])
def test_a_restart_neither_loses_nor_repeats_a_daily_slot(monkeypatch, name, gap):
    monkeypatch.setenv(SWITCHES[name], "on")
    hour, minute = DAILY[name]
    w = World([_switched(name)], start=_at(hour, minute) - timedelta(seconds=40))
    w.go(30)
    w = _restarted(w, gap)
    w.go(60)
    assert _names(w) == [name], "due while the container was away"
    w = _restarted(w, 30)
    w.go(3600)
    assert w.procs == []


def test_a_clock_that_was_far_in_the_future_does_not_block_a_daily_job(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_DOCS", "on")
    World(hs.SWITCHED_JOBS, start=_at(3, 0, day=20)).go(60)
    w = World(hs.SWITCHED_JOBS, start=_at(3, 0))
    w.go(2 * 3600, end=0)
    assert _names(w) == ["estate-docs"]


@pytest.mark.parametrize("content", ['5', '[]', '{"estate-docs": 5}', '{"estate-docs": "yesterday"}', 'null', '"x"'])
def test_an_unreadable_since_costs_the_new_jobs_one_slot_and_the_seven_nothing(monkeypatch, content):
    monkeypatch.setenv("JOB_ESTATE_DOCS", "on")
    text = '{"open_since": "2026-12-01T00:00:00", "done": {}, "on_since": %s}' % content
    jobs = [hs.JOBS[0], *hs.SWITCHED_JOBS]
    hs.SLOTS_PATH.write_text(text)
    w = World(jobs, start=_at(4, 45))
    w.go(1800, end=0)
    assert w.procs == []
    hs.SLOTS_PATH.write_text(text)
    w = World(jobs, start=_at(8, 20))
    w.go(30)
    assert _names(w) == ["sync"]


def test_a_file_from_before_is_read_and_ours_says_the_same_to_code_from_before(monkeypatch):
    hs.SLOTS_PATH.write_text('{"open_since": "2026-12-01T00:00:00", "done": {"sync": "2026-12-02T00:00:00"}}')
    monkeypatch.setenv("JOB_ESTATE_DOCS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 0))
    w.go(3000, end=0)
    assert _names(w) == ["estate-docs"]
    raw = json.loads(hs.SLOTS_PATH.read_text())
    assert raw["open_since"] == "2026-12-01T00:00:00" and raw["done"]["sync"] == "2026-12-02T00:00:00"
    assert set(raw) == {"open_since", "done", "on_since"}
    monkeypatch.setenv("JOB_ESTATE_DOCS", "off")
    w.go(60)
    assert json.loads(hs.SLOTS_PATH.read_text()) == {
        "open_since": "2026-12-01T00:00:00", "done": {"sync": "2026-12-02T00:00:00"}}, "nothing of it stays behind"


def test_a_switch_that_cannot_be_written_down_is_not_on_yet(monkeypatch):
    """Otherwise a restart would date it later than the job believed."""
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 10))
    real = hs.write_json_atomic

    def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(hs, "write_json_atomic", full)
    w.go(300)
    assert w.s.on_since == {}
    monkeypatch.setattr(hs, "write_json_atomic", real)
    w.go(1800, end=0)
    assert _names(w) == ["estate-access"], "written down before its time came"


# -- a run in flight


def _a_run_is_in_flight():
    hs.pipeline_lock.LOCK_PATH.write_text("half a record")  # fresh and unreadable: held
    assert hs.pipeline_lock.lock_status()[0] == hs.pipeline_lock.LOCK_HELD


@pytest.mark.parametrize("name", DAILY)
def test_a_daily_job_waits_for_a_run_and_does_not_use_up_its_day(monkeypatch, name):
    monkeypatch.setenv(SWITCHES[name], "on")
    hour, minute = DAILY[name]
    w = World([_switched(name)], start=_at(hour, minute) - timedelta(seconds=40))
    _a_run_is_in_flight()
    w.go(40 * 60, end=0)
    assert w.procs == []
    hs.pipeline_lock.LOCK_PATH.unlink()
    w.go(60, end=0)
    assert _names(w) == [name]


def test_the_transcription_job_and_the_seven_do_not_wait_for_a_run(monkeypatch):
    monkeypatch.setenv("JOB_TRANSCRIPTION", "on")
    _a_run_is_in_flight()
    w = World(hs.JOBS + hs.SWITCHED_JOBS, start=_at(7, 0))
    w.go(30)
    assert "transcription" in _names(w) and "folder-watch" in _names(w)


def test_the_estate_jobs_run_one_after_the_other(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    monkeypatch.setenv("JOB_ESTATE_DOCS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 15))
    w.go(6 * 60)
    w.s.running["estate-access"].deadline += 3600
    w.go(20 * 60)
    assert _names(w) == ["estate-access"], "04:35 found it still at work"
    w.procs[0].rc = 0
    w.go(30)
    assert _names(w) == ["estate-access", "estate-docs"]


# -- a failure is seen, and hurts nobody else


def _beat_now(w):
    w.s.heartbeat()
    return json.loads(hs.HEARTBEAT_PATH.read_text())


@pytest.mark.parametrize("name", SWITCHES)
def test_a_failing_new_job_is_in_the_heartbeat_and_the_container_stays_healthy(monkeypatch, name):
    monkeypatch.setenv(SWITCHES[name], "on")
    w = World([_switched(name)], start=_at(4, 0))
    w.go(3600, end=3)
    beat = _beat_now(w)
    assert set(beat["last_failed"]) == {name} and name not in beat["last_ok"]
    assert beat["last_failed"][name]["why"] == "exit 3"
    assert datetime.fromisoformat(beat["last_failed"][name]["at"]).tzinfo
    assert hs.health() == (True, "ok")


def test_the_next_success_takes_it_out_again(monkeypatch):
    monkeypatch.setenv("JOB_TRANSCRIPTION", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 0))
    w.go(600, end=1)
    assert "last_failed" in _beat_now(w)
    w.go(1200, end=0)
    beat = _beat_now(w)
    assert "last_failed" not in beat and "transcription" in beat["last_ok"]


def test_a_new_job_past_its_limit_is_a_failure_too(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 19))
    w.go(20 * 60)
    assert w.procs[0].killed and "limit" in _beat_now(w)["last_failed"]["estate-access"]["why"]


def test_a_restart_does_not_hide_a_failure_and_a_switch_that_is_off_does(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 19))
    w.go(120, end=1)
    said = _beat_now(w)["last_failed"]
    w = _restarted(w, 60)
    w.go(30)
    assert _beat_now(w)["last_failed"] == said
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "off")
    assert "last_failed" not in _beat_now(w)


@pytest.mark.parametrize("content", ["", "{half", "[]", '{"last_failed": 5}', '{"last_failed": {"estate-access": 5}}',
                                     '{"last_failed": {"estate-access": {}}}', '{"last_failed": null}'])
def test_an_unreadable_heartbeat_is_no_failure(monkeypatch, content):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    hs.HEARTBEAT_PATH.write_text(content)
    assert "last_failed" not in _beat_now(World(hs.SWITCHED_JOBS))


@pytest.mark.parametrize("error", [OSError("no memory"), ValueError("bad"), RuntimeError("x")])
@pytest.mark.parametrize("name", SWITCHES)
def test_a_new_job_that_cannot_be_started_does_not_stop_the_tick(monkeypatch, name, error):
    """A tick that raises writes no heartbeat, and then the container is unhealthy."""
    monkeypatch.setenv(SWITCHES[name], "on")
    w = World([_job("watch", every_min=1), *hs.SWITCHED_JOBS], start=_at(4, 0))
    real, tries = w.s.popen, []

    def broken(cmd, **kw):
        if cmd[0] != "watch":
            tries.append(cmd)
            raise error
        return real(cmd, **kw)

    w.s.popen = broken
    assert len(w.go(3600, end=0)) >= 40, "the others go on"
    assert "could not be started" in _beat_now(w)["last_failed"][name]["why"] and hs.health()[0]
    if name == "transcription":
        assert len(tries) <= 5, "its next turn, not every tick"


def test_a_daily_job_that_could_not_be_started_has_not_used_up_its_slot(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    w = World(hs.SWITCHED_JOBS, start=_at(4, 19))
    real, w.s.popen = w.s.popen, lambda *a, **k: (_ for _ in ()).throw(OSError("no memory"))
    w.go(300)
    w.s.popen = real
    w.go(120, end=0)
    assert _names(w) == ["estate-access"] and "last_failed" not in _beat_now(w)


def test_a_lock_that_cannot_be_asked_is_that_jobs_failure(monkeypatch):
    monkeypatch.setenv("JOB_ESTATE_ACCESS", "on")
    monkeypatch.setattr(hs.pipeline_lock, "lock_status", lambda: (_ for _ in ()).throw(PermissionError("no")))
    w = World(hs.SWITCHED_JOBS, start=_at(4, 19))
    w.go(300)
    assert w.procs == [] and "PermissionError" in _beat_now(w)["last_failed"]["estate-access"]["why"]


def test_one_of_the_seven_that_fails_is_reported_as_it_always_was(monkeypatch):
    for switch in SWITCHES.values():
        monkeypatch.setenv(switch, "on")
    w = World([_job("watch", every_min=1, timeout_min=2)])
    w.go(120, end=1)
    w.go(600)
    assert any(p.killed for p in w.procs)
    assert set(_beat_now(w)) == {"at", "blocked", "running", "last_ok", "since"} and w.s.last_failed == {}


def test_health_does_not_read_the_failures():
    failed = {n: {"at": "2026-12-02T04:21:00+00:00", "why": "exit 1"} for n in SWITCHES}
    _beat(last_failed=failed, last_ok=_ok(1))
    assert hs.health() == (True, "ok")
    _beat(last_failed=failed, last_ok=_ok(27))
    assert hs.health()[0] is False, "and they do not hide the pipeline's own"


# -- what a person sees


SEVEN = ["sync            fixed times    group=acquire", "purchase-audit  every 15 min   group=acquire",
         "run-now         every 3 min    group=acquire", "folder-watch    every 1 min    group=-",
         "drive-poll      every 15 min   group=-", "archive-r2      every 60 min   group=-",
         "drive-audit     fixed times    group=-"]


@pytest.mark.parametrize("value", ["off", "on"])
def test_the_list_says_the_same_of_the_seven_and_the_state_of_the_rest(monkeypatch, capsys, value):
    for switch in SWITCHES.values():
        monkeypatch.setenv(switch, value)
    assert hs.main(["--list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:7] == SEVEN
    assert [ln.split()[0] for ln in lines[7:]] == list(SWITCHES)
    assert all(ln.endswith(f"{SWITCHES[ln.split()[0]]}={value}") for ln in lines[7:])


@pytest.mark.parametrize("on,count", [((), 7), (("JOB_TRANSCRIPTION",), 8), (tuple(SWITCHES.values()), 14)])
def test_the_start_line_counts_the_jobs_there_are(monkeypatch, capsys, on, count):
    for switch in on:
        monkeypatch.setenv(switch, "on")
    monkeypatch.setattr(hs.signal, "signal", lambda sig, handler: handler())  # stops before the first tick
    assert hs.loop() == 0
    assert f"started; {count} jobs; " in capsys.readouterr().out


# -- Compose


def test_every_switch_is_handed_on_and_off_by_default(service):
    env = service[0]["environment"]
    for switch in (*SWITCHES.values(), "TRANSCRIPTION_JOBS_ENABLED", "TRANSCRIPTION_OUTSIDE_WINDOW"):
        assert env[switch] == "${%s:-off}" % switch
    assert env["ESTATE_STEPS"] == "${ESTATE_STEPS:-off}" and env["DRIVE_PARITY"] == "${DRIVE_PARITY:-off}"


def test_every_setting_the_transcription_tool_reads_is_handed_on_empty(service):
    text = (PROJECT_ROOT / "app" / "tools" / "transcription_jobs.py").read_text(encoding="utf-8")
    read = set(re.findall(r'(?:getenv|env_on|_int)\("(TRANSCRIPTION_[A-Z0-9_]+)"', text))
    env = service[0]["environment"]
    passed = {k: v for k, v in env.items() if k.startswith("TRANSCRIPTION_")}
    assert set(passed) == read and len(read) > 10
    assert all(v in ("${%s:-}" % k, "${%s:-off}" % k) for k, v in passed.items())
    assert not [k for k in env if "TOKEN" in k and not k.endswith(("_FILE", "_PATH"))], "a path, never a token"


def test_empty_is_not_set_for_the_tool(monkeypatch):
    """What an untouched host hands the tool must be what the tool means by nothing."""
    from app.tools import transcription_jobs as tj

    item = type("Item", (), {"book_id": "b", "title": "T"})()
    names = re.findall(r"(TRANSCRIPTION_[A-Z0-9_]+): \$\{\1:-\}", COMPOSE.read_text(encoding="utf-8"))
    specs = []
    for value in (None, ""):
        for name in names:
            monkeypatch.delenv(name, raising=False)
            if value is not None:
                monkeypatch.setenv(name, value)
        spec = tj.build_spec(item, "a/b.m4b", "0" * 64, 1, 3600.0)
        spec["code"] = spec["payload"]["model_sha256"] = None  # without these it refuses to start: see below
        specs.append((spec, tj._int("TRANSCRIPTION_MAX_OPEN", 2, 1, 50), tj._int("TRANSCRIPTION_MAX_BACKLOG", 100, 1, 1000),
                      tj._int("TRANSCRIPTION_MAX_FAILED", 1, 0, 1000)))
    assert specs[0] == specs[1] and len(names) > 10
    monkeypatch.setenv("TRANSCRIPTION_JOBS_ENABLED", "on")
    monkeypatch.setattr(tj.library_guard, "check", lambda: None)
    with pytest.raises(tj.Refusal, match="WORKER_COMMIT"):
        tj.require_ready()
    with pytest.raises(tj.Refusal, match="QUEUE_URL"):
        tj.make_client()


def test_the_training_folder_is_not_set_unless_the_host_sets_it(service):
    """Set but empty would be the current folder: the checkout of a public repository."""
    env = service[0]["environment"]
    assert "ESTATE_TRAINING_ROOT" in env and env["ESTATE_TRAINING_ROOT"] is None


def test_a_host_without_the_training_folder_mounts_exactly_what_it_did(service):
    targets = [v["target"] for v in service[0]["volumes"] if isinstance(v, dict)]
    assert targets == ["/library", "/repo", "/credentials", "/repo/.env"]
    assert [v for v in service[0]["volumes"] if isinstance(v, str)] == [
        "state:/state", "output:/repo/output_files", "runtime:/repo/runtime", "home:/home/pipeline"]


def test_the_example_for_the_training_folder_is_a_compose_file_that_adds_one_safe_mount():
    yaml = pytest.importorskip("yaml")
    text = COMPOSE.read_text(encoding="utf-8")
    lines = text.split("#   services:\n", 1)[1].split("#\n", 1)[0].splitlines()
    doc = yaml.safe_load("\n".join(["services:", *(ln[4:] for ln in lines)]))
    assert list(doc) == ["services"] and list(doc["services"]) == ["pipeline"]
    assert list(doc["services"]["pipeline"]) == ["volumes"]
    (mount,) = doc["services"]["pipeline"]["volumes"]
    assert mount["type"] == "bind" and mount["target"] == "/training" and mount["bind"] == {"create_host_path": False}
    assert mount["source"].startswith("${ESTATE_TRAINING_DIR:?")
    assert "ESTATE_TRAINING_ROOT=/training" in text


def test_the_example_environment_switches_nothing_on():
    text = (DOCKER_DIR / "env.example").read_text(encoding="utf-8")
    said = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", text, re.M))
    for switch in (*SWITCHES.values(), "TRANSCRIPTION_JOBS_ENABLED"):
        assert said[switch] == "off"
    assert not [k for k in said if k.startswith("ESTATE_")]


def test_an_on_since_with_a_time_zone_cannot_stop_the_tick(tmp_path, monkeypatch):
    """Reviewer: it could not be compared with a slot, and every tick ended there."""
    from app.tools import homelab_scheduler as hs

    monkeypatch.setattr(hs, "SLOTS_PATH", tmp_path / "slots.json")
    for value, kept in (("2026-12-01T04:00:00", 1), ("2026-12-01T04:00:00+00:00", 0)):
        hs.SLOTS_PATH.write_text('{"on_since": {"estate-docs": "%s"}}' % value, encoding="utf-8")
        assert len(hs._load_on_since()) == kept
