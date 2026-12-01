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
    monkeypatch.setattr(hs, "INSTANCE_LOCK_PATH", tmp_path / "instance.lock")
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
        "hs.INSTANCE_LOCK_PATH = Path(sys.argv[2])\n"
        "try:\n    keep = hs.hold_instance_lock(); print('HELD')\n"
        "except hs.SecondInstance: print('REFUSED')\n"
    )
    args = [sys.executable, "-c", code, str(PROJECT_ROOT), str(hs.INSTANCE_LOCK_PATH)]
    keep = hs.hold_instance_lock()
    try:
        assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "REFUSED"
    finally:
        keep.close()
    assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "HELD"


def test_the_second_instance_neither_loops_nor_runs_a_command(monkeypatch):
    monkeypatch.setattr(hs, "loop", lambda: pytest.fail("looped"))
    monkeypatch.setattr(hs.subprocess, "call", lambda *a, **k: pytest.fail("ran"))
    monkeypatch.setattr(hs, "hold_instance_lock", lambda: (_ for _ in ()).throw(hs.SecondInstance("busy")))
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
    assert env["ESTATE_STEPS"] == "off" and env["SYNC_NON_INTERACTIVE"] == "1"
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
    assert re.findall(r"^COPY .*", text, re.M) == ["COPY requirements.txt /tmp/requirements.txt"]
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
