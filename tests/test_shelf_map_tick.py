"""The hourly shelf-links tick (owner, 2026-12-08: "yes add the hourly job"):
STEP 5.85 between syncs, under the pipeline lock, committing only on a change."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core import active_writer, pipeline_lock
from app.tools import homelab_scheduler, shelf_map_tick
from scripts import sync_to_drive as sync


@pytest.fixture
def rig(monkeypatch):
    st = SimpleNamespace(released=0, committed=0, map_changed=False, commit_ok=True, acquire_error=None)

    class Lock:
        def release(self):
            st.released += 1

    def acquire(trigger):
        assert trigger == "shelf-map"
        if st.acquire_error:
            raise st.acquire_error
        return Lock()

    def commit():
        st.committed += 1
        return st.commit_ok

    monkeypatch.setattr(pipeline_lock, "acquire", acquire)
    monkeypatch.setattr(sync, "_run_shelf_map", lambda: st.map_changed)
    monkeypatch.setattr(sync, "_auto_commit_and_push", commit)
    return st


def test_an_unchanged_map_commits_nothing(rig):
    assert shelf_map_tick.main() == 0
    assert (rig.committed, rig.released) == (0, 1)


def test_a_changed_map_is_committed_and_the_lock_released(rig):
    rig.map_changed = True
    assert shelf_map_tick.main() == 0
    assert (rig.committed, rig.released) == (1, 1)


def test_a_failed_push_is_a_failed_tick(rig):
    rig.map_changed, rig.commit_ok = True, False
    assert shelf_map_tick.main() == 1
    assert rig.released == 1


def test_a_held_lock_skips_the_hour_quietly(rig, capsys):
    holder = SimpleNamespace(describe=lambda: "sync (scheduled)")
    err = pipeline_lock.PipelineLockHeld.__new__(pipeline_lock.PipelineLockHeld)
    err.holder = holder
    rig.acquire_error = err
    assert shelf_map_tick.main() == 0
    assert rig.committed == 0 and "skipped" in capsys.readouterr().out


def test_another_machine_writing_skips_the_hour(rig):
    rig.acquire_error = active_writer.NotActiveWriter("elsewhere")
    assert shelf_map_tick.main() == 0
    assert rig.committed == 0


def test_it_is_an_hourly_switched_job_with_a_group_of_its_own():
    """A switched job (JOB_SHELF_MAP) like the other later jobs; never beside a sync
    because the tick itself takes the pipeline lock (tested above)."""
    job = next(j for j in homelab_scheduler.SWITCHED_JOBS if j.name == "shelf-map")
    assert job.every_min == 60 and job.switch == "JOB_SHELF_MAP" and job.group == "shelf-map"
    assert job.commands == ((homelab_scheduler.PY, "-m", "app.tools.shelf_map_tick"),)
    assert "shelf-map" not in {j.name for j in homelab_scheduler.JOBS}
