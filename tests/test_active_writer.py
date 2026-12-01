"""One writer: the record that names it, the lock that compares hosts, and the
hand-over that has no moment with two.

A second machine is simulated by PIPELINE_HOST_ID, which is what decides who this
machine is, plus its own record and lock files where the scenario says it has its
own disk.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

from app.core import active_writer as aw
from app.core import host_identity, run_mode
from app.core import pipeline_lock as pl
from app.core import pipeline_schedule as sched


@pytest.fixture(autouse=True)
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(sched, "DEFER_MARKER_PATH", tmp_path / "defer.json")
    monkeypatch.setenv("ACTIVE_WRITER_FILE", str(tmp_path / "active_writer.json"))


class Machine:
    """A simulated machine: a name, and its own disk for the record and lock."""

    def __init__(self, name, folder, monkeypatch):
        self.name, self.folder, self.mp = name, folder, monkeypatch
        folder.mkdir(exist_ok=True)

    def __enter__(self):
        self.mp.setenv("PIPELINE_HOST_ID", self.name)
        self.mp.setenv("ACTIVE_WRITER_FILE", str(self.folder / "active_writer.json"))
        self.mp.setattr(pl, "LOCK_PATH", self.folder / "pipeline.lock")
        return self

    def __exit__(self, *_):
        pass

    def can_write(self):
        with self:
            try:
                pl.acquire("manual").release()
            except run_mode.RunRefused:
                return False
            return True


@pytest.fixture
def two(tmp_path, monkeypatch):
    return Machine("old-pc", tmp_path / "old", monkeypatch), Machine("new-server", tmp_path / "new", monkeypatch)


def _as(monkeypatch, name):
    monkeypatch.setenv("PIPELINE_HOST_ID", name)


def _lock(**kw):
    rec = {"pid": 999_999_999, "host": "other-pc", "trigger": "scheduled",
           "started_at": datetime.now(timezone.utc).isoformat()}
    rec.update(kw)
    pl.LOCK_PATH.write_text(json.dumps(rec), encoding="utf-8")


# ---------------------------------------------------------------------------
# Default OFF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", [None, "", "{truncated", "[]", "{}", '{"host": ""}', '{"host": "someone-else"}'])
def test_a_machine_no_record_names_cannot_take_the_lock(monkeypatch, content):
    _as(monkeypatch, "this-pc")
    if content is not None:
        aw.record_path().write_text(content, encoding="utf-8")
    with pytest.raises(aw.NotActiveWriter) as exc:
        pl.acquire("manual")
    assert exc.value.exit_code == run_mode.EXIT_NOT_WRITER
    assert not pl.LOCK_PATH.exists()


def test_the_named_machine_can_whatever_the_letter_case(monkeypatch):
    _as(monkeypatch, "This-PC")
    aw.record_path().write_text('{"host": "THIS-pc"}', encoding="utf-8")
    pl.acquire("manual").release()


def test_shadow_mode_lets_it_through_and_says_so(monkeypatch, capsys):
    _as(monkeypatch, "this-pc")
    monkeypatch.setenv("ACTIVE_WRITER_MODE", "shadow")
    pl.acquire("manual").release()
    assert "SHADOW: would have refused" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["", "enforce", "off", "Shadow mode", "0"])
def test_only_the_exact_word_shadow_relaxes_it(monkeypatch, mode):
    monkeypatch.setenv("ACTIVE_WRITER_MODE", mode)
    with pytest.raises(aw.NotActiveWriter):
        pl.acquire("manual")


# ---------------------------------------------------------------------------
# Two machines
# ---------------------------------------------------------------------------


def test_on_shared_storage_exactly_one_of_two_machines_can_write(tmp_path, monkeypatch):
    for named in ("old-pc", "new-server"):
        aw.record_path().write_text(json.dumps({"host": named}), encoding="utf-8")
        got = {}
        for me in ("old-pc", "new-server"):
            _as(monkeypatch, me)
            try:
                pl.acquire("manual").release()
                got[me] = True
            except aw.NotActiveWriter:
                got[me] = False
        assert got == {"old-pc": named == "old-pc", "new-server": named == "new-server"}


def test_a_copied_repository_is_off_until_the_role_is_handed_over(two):
    old, new = two
    with old:
        aw.init()
    (new.folder / "active_writer.json").write_bytes((old.folder / "active_writer.json").read_bytes())
    assert (old.can_write(), new.can_write()) == (True, False)
    with new, pytest.raises(aw.NotActiveWriter):
        aw.claim()
    with new, pytest.raises(aw.NotActiveWriter):
        aw.init()


def test_the_hand_over_never_has_two_writers_and_goes_both_ways(two):
    old, new = two
    with old:
        aw.init()
    for giver, taker in ((old, new), (new, old)):
        assert (giver.can_write(), taker.can_write()) == (True, False)
        with giver:
            aw.release(taker.name)
        assert (giver.can_write(), taker.can_write()) == (False, False)
        (taker.folder / "active_writer.json").write_bytes((giver.folder / "active_writer.json").read_bytes())
        assert (giver.can_write(), taker.can_write()) == (False, False)
        with taker:
            aw.claim()
        assert (giver.can_write(), taker.can_write()) == (False, True)


def test_a_release_to_one_machine_cannot_be_claimed_by_another(two, monkeypatch):
    old, new = two
    with old:
        aw.init()
        aw.release("third-pc")
        data = (old.folder / "active_writer.json").read_bytes()
        with pytest.raises(aw.NotActiveWriter):
            aw.claim()
    (new.folder / "active_writer.json").write_bytes(data)
    with new, pytest.raises(aw.NotActiveWriter, match="third-pc"):
        aw.claim()


def test_the_role_cannot_be_released_in_the_middle_of_a_run(two):
    old, _ = two
    with old:
        aw.init()
        with pl.acquire("manual"):
            with pytest.raises(aw.NotActiveWriter, match="in flight"):
                aw.release("new-server")
        assert old.can_write()


def test_only_the_writer_can_release(two):
    old, new = two
    with old:
        aw.init()
    (new.folder / "active_writer.json").write_bytes((old.folder / "active_writer.json").read_bytes())
    with new, pytest.raises(aw.NotActiveWriter, match="only the active writer"):
        aw.release("new-server")


def test_force_claim_needs_the_right_name_and_the_statement(two):
    old, new = two
    with old:
        aw.init()
    (new.folder / "active_writer.json").write_bytes((old.folder / "active_writer.json").read_bytes())
    with new:
        with pytest.raises(aw.NotActiveWriter):
            aw.force_claim("old-pc", old_machine_is_off=False)
        with pytest.raises(aw.NotActiveWriter):
            aw.force_claim("wrong-pc", old_machine_is_off=True)
        assert not new.can_write()
    with new:
        assert aw.main(["force-claim", "--from", "old-pc", "--old-machine-is-off"]) == 0
    assert new.can_write()


# ---------------------------------------------------------------------------
# The lock compares hosts
# ---------------------------------------------------------------------------


@pytest.fixture
def writer(monkeypatch):
    _as(monkeypatch, "this-pc")
    aw.record_path().write_text('{"host": "this-pc"}', encoding="utf-8")


@pytest.mark.parametrize("age_hours", [0, 5, 23, 25, 24 * 30])
@pytest.mark.parametrize("pid", [999_999_999, os.getpid()])
def test_another_machines_lock_is_held_whatever_its_pid_or_age(writer, age_hours, pid):
    started = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
    _lock(pid=pid, started_at=started)
    before = pl.LOCK_PATH.read_bytes()
    with pytest.raises(pl.PipelineLockHeld) as exc:
        pl.acquire("manual")
    assert exc.value.holder.host == "other-pc"
    assert pl.lock_status()[0] == pl.LOCK_HELD
    assert pl.LOCK_PATH.read_bytes() == before


def test_a_dead_holder_on_this_machine_is_still_reclaimed_at_once(writer):
    _lock(host="THIS-PC")
    pl.acquire("manual").release()


def test_another_containers_lock_is_held_even_with_the_same_host_name(writer, monkeypatch):
    monkeypatch.setattr(pl, "pid_namespace", lambda: "pid:[2]")
    _lock(host="this-pc", pidns="pid:[1]")
    with pytest.raises(pl.PipelineLockHeld):
        pl.acquire("manual")
    _lock(host="this-pc", pidns="pid:[2]")  # same namespace: a dead pid is a dead pid
    pl.acquire("manual").release()


def test_take_over_is_explicit_and_moves_the_lock_aside(writer, tmp_path):
    _lock()
    with pytest.raises(aw.NotActiveWriter, match="other-pc, not wrong-pc"):
        pl.take_over("wrong-pc")
    assert aw.main(["take-lock", "--from", "other-pc"]) == 0
    assert not pl.LOCK_PATH.exists()
    aside = list(tmp_path.glob("pipeline.lock.taken-*"))
    assert len(aside) == 1 and json.loads(aside[0].read_text(encoding="utf-8"))["host"] == "other-pc"


def test_a_machine_that_is_not_the_writer_cannot_take_a_lock_over(writer, monkeypatch):
    _lock()
    _as(monkeypatch, "third-pc")
    with pytest.raises(aw.NotActiveWriter):
        pl.take_over("other-pc")
    assert pl.LOCK_PATH.exists()


def test_this_machines_own_lock_is_never_taken_over_by_hand(writer):
    with pl.acquire("manual"):
        with pytest.raises(aw.NotActiveWriter, match="from this machine"):
            pl.take_over("this-pc")


def test_only_a_previous_container_of_this_host_is_reaped_at_start(writer, monkeypatch):
    monkeypatch.setattr(pl, "pid_namespace", lambda: "pid:[2]")
    _lock()  # another machine's
    assert pl.reap_previous_container() is None and pl.LOCK_PATH.exists()
    _lock(host="this-pc", pidns="pid:[2]", pid=os.getpid())  # our own
    assert pl.reap_previous_container() is None and pl.LOCK_PATH.exists()
    _lock(host="this-pc", pidns="pid:[1]")
    assert pl.reap_previous_container().name.startswith("pipeline.lock.previous-container-")
    assert not pl.LOCK_PATH.exists()


def test_a_run_that_lost_its_lock_does_not_delete_the_next_runs_lock(writer, capsys):
    """Wedged past the 24h net, replaced, then woke up and finished."""
    wedged = pl.acquire("scheduled")
    _lock(host="this-pc", pid=4242, started_at=datetime.now(timezone.utc).isoformat())
    theirs = pl.LOCK_PATH.read_bytes()
    wedged.release()
    assert pl.LOCK_PATH.read_bytes() == theirs
    assert "taken over by" in capsys.readouterr().err


@pytest.mark.parametrize("content", [b"", b"{half", b"[]", b"null"])
def test_release_leaves_a_lock_it_cannot_read_and_a_later_run_recovers_it(writer, capsys, content):
    """The next run creates its lock file empty and then writes it. A release that
    cannot read the file cannot know it is its own, so it must not delete it."""
    run = pl.acquire("scheduled")
    pl.LOCK_PATH.write_bytes(content)
    run.release()
    assert pl.LOCK_PATH.read_bytes() == content
    assert "cannot be read" in capsys.readouterr().err
    assert pl.lock_status()[0] == pl.LOCK_HELD, "fresh: somebody may be writing it"
    old = datetime.now().timestamp() - (pl.UNREADABLE_LOCK_HOURS + 0.1) * 3600
    os.utime(pl.LOCK_PATH, (old, old))
    assert pl.lock_status()[0] == pl.LOCK_LEFTOVER
    pl.acquire("manual").release()
    assert not pl.LOCK_PATH.exists()


@pytest.mark.parametrize("change", [{"host": "other-pc"}, {"pidns": "pid:[9]"}, {"pid": 4242},
                                    {"started_at": "2026-01-01T00:00:00+00:00"}])
def test_release_deletes_only_a_lock_that_is_its_own_in_every_field(writer, change):
    run = pl.acquire("scheduled")
    theirs = dict(json.loads(pl.LOCK_PATH.read_text(encoding="utf-8")), **change)
    pl.LOCK_PATH.write_text(json.dumps(theirs), encoding="utf-8")
    run.release()
    assert pl.LOCK_PATH.exists()


def test_release_of_a_lock_somebody_already_removed_is_quiet(writer, capsys):
    run = pl.acquire("scheduled")
    pl.LOCK_PATH.unlink()
    run.release()
    assert capsys.readouterr().err == ""


def test_another_machines_deferral_is_believed_until_its_window_is_up(writer):
    def marker(minutes):
        since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        return sched.DeferralMarker(deferring_since=since, pid=999_999_999, host="other-pc")

    assert sched._marker_is_live(marker(30)) is True
    assert sched._marker_is_live(marker(121)) is False


# ---------------------------------------------------------------------------
# host_id
# ---------------------------------------------------------------------------


def test_host_id_order_and_that_it_is_never_a_shared_placeholder(monkeypatch):
    monkeypatch.setattr(host_identity.socket, "gethostname", lambda: "from-socket")
    monkeypatch.setenv("PIPELINE_HOST_ID", "explicit")
    monkeypatch.setenv("COMPUTERNAME", "windows-name")
    assert host_identity.host_id() == "explicit"
    monkeypatch.setenv("PIPELINE_HOST_ID", "  ")
    assert host_identity.host_id() == "windows-name"
    monkeypatch.delenv("COMPUTERNAME")
    monkeypatch.setenv("HOSTNAME", "ignored-shell-variable")
    assert host_identity.host_id() == "from-socket"


def test_nothing_else_reads_the_host_name_from_the_environment():
    from app.config import PROJECT_ROOT

    hits = [
        p.relative_to(PROJECT_ROOT).as_posix()
        for folder in ("app", "scripts")
        for p in (PROJECT_ROOT / folder).rglob("*.py")
        if 'getenv("COMPUTERNAME")' in p.read_text(encoding="utf-8")
    ]
    assert hits == ["app/core/host_identity.py"]


# ---------------------------------------------------------------------------
# The doors that write without the pipeline lock
# ---------------------------------------------------------------------------


@pytest.fixture
def not_the_writer(monkeypatch):
    _as(monkeypatch, "spare-pc")
    aw.record_path().write_text('{"host": "the-server"}', encoding="utf-8")


def test_the_purchase_audit_stands_down(not_the_writer, tmp_path, monkeypatch, capsys):
    from app.tools import purchase_audit as pa

    monkeypatch.setattr(pa, "TICK_LOCK_PATH", tmp_path / "tick")
    monkeypatch.setattr(pa, "NOTICE_PATH", tmp_path / "notice")
    monkeypatch.setattr(pa, "STATE_PATH", tmp_path / "state")
    monkeypatch.setattr(pa, "run_purchase_audit", lambda **k: pytest.fail("Audible was asked"))
    assert pa.poll_once() == 0
    assert "the-server is the active writer" in capsys.readouterr().out
    assert not (tmp_path / "state").exists()


def test_the_drive_poll_stands_down(not_the_writer, tmp_path, monkeypatch):
    from app.tools import drive_poll as dp

    monkeypatch.setattr(dp, "TICK_LOCK_PATH", tmp_path / "tick")
    monkeypatch.setattr(dp, "NOTICE_PATH", tmp_path / "notice")
    monkeypatch.setattr(dp, "STATE_PATH", tmp_path / "state")
    monkeypatch.setattr(dp, "probe_drive", lambda t: pytest.fail("Drive was asked"))
    assert dp.poll_once() == 0


def test_the_folder_watcher_stands_down(not_the_writer, tmp_path, monkeypatch):
    from app.tools import fs_watcher as fsw

    monkeypatch.setattr(fsw, "NOTICE_PATH", tmp_path / "notice")
    monkeypatch.setattr(fsw, "_scan", lambda: pytest.fail("looked"))
    assert fsw._tick() == 0


def test_the_remote_watcher_leaves_the_request_for_the_writer(not_the_writer, tmp_path, monkeypatch):
    from app.tools import pipeline_watcher as pw

    monkeypatch.setattr(pw, "NOTICE_PATH", tmp_path / "notice")
    monkeypatch.setattr(pw, "claim_request", lambda: pytest.fail("the request was consumed"))
    assert pw.poll_once() == 0


def test_the_audible_downloader_refuses(not_the_writer, monkeypatch):
    from app.tools import audit_new_purchases, auto_acquire

    monkeypatch.setattr(audit_new_purchases, "audible_cli_books", lambda: pytest.fail("Audible was asked"))
    monkeypatch.setattr(sys, "argv", ["auto_acquire"])
    assert auto_acquire.main() == run_mode.EXIT_NOT_WRITER


def test_the_r2_archive_refuses_to_upload(not_the_writer, tmp_path, monkeypatch):
    from scripts import archive_audio_r2 as arch

    monkeypatch.setattr(arch, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(arch, "MANIFEST_PATH", tmp_path / "m.json")
    monkeypatch.setattr(arch, "s3_client", lambda: pytest.fail("R2 was reached"))
    assert arch.main(["--commit"]) == run_mode.EXIT_NOT_WRITER
    assert arch.main([]) == 0, "the report still works anywhere"


def test_drive_pull_enforce_refuses(not_the_writer, monkeypatch):
    from scripts import drive_pull as dp

    monkeypatch.setattr(dp.A, "build_drive_service", lambda: pytest.fail("Drive was asked"))
    monkeypatch.setattr(sys, "argv", ["drive_pull.py", "--enforce"])
    assert dp.main() == run_mode.EXIT_NOT_WRITER


@pytest.mark.parametrize("args,flags,refused", [
    ((), [], True),
    (("--commit",), [], False),
    (("--commit",), ["--commit"], True),
])
def test_hand_run_scripts_refuse_only_what_writes(not_the_writer, monkeypatch, args, flags, refused):
    monkeypatch.setattr(sys, "argv", ["script.py", *flags])
    if refused:
        with pytest.raises(SystemExit) as exc:
            aw.require_cli(*args)
        assert exc.value.code == run_mode.EXIT_NOT_WRITER
    else:
        aw.require_cli(*args)


def test_every_publishing_script_run_by_hand_has_the_gate():
    from app.config import PROJECT_ROOT

    for rel in ("scripts/upload_covers_r2.py", "scripts/upload_ebooks_r2.py", "scripts/publish_ebooks_manifest.py",
                "scripts/drive_role_parity.py", "scripts/sync_shelf_collections.py", "scripts/set_author_images.py",
                "app/index_push.py"):
        tail = (PROJECT_ROOT / rel).read_text(encoding="utf-8").split('if __name__ == "__main__":')[-1]
        assert "active_writer.require_cli(" in tail, rel


# ---------------------------------------------------------------------------
# The run itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [[], ["--upload-only"], ["--rebuild-only"], ["--step", "upload"]])
def test_a_run_on_the_wrong_machine_exits_5_and_leaves_the_writers_status_alone(not_the_writer, monkeypatch, capsys, argv):
    from scripts import sync_to_drive as sync

    class Status:
        def __getattr__(self, name):
            pytest.fail(f"pipeline_status.{name} was written by a machine that is not the writer")

    monkeypatch.setattr(sync, "pstatus", Status())
    monkeypatch.setattr(sched, "pstatus", Status())
    monkeypatch.setattr(sync, "_run_pipeline_body", lambda **k: pytest.fail("the run started"))
    monkeypatch.setenv("PIPELINE_TRIGGER", "scheduled")
    monkeypatch.setattr(sys, "argv", ["sync_to_drive.py", *argv])
    with pytest.raises(SystemExit) as exc:
        sync.main()
    assert exc.value.code == run_mode.EXIT_NOT_WRITER
    assert "the-server is the active writer" in capsys.readouterr().out


def test_the_purchase_audit_uses_the_locks_own_staleness_rule(monkeypatch):
    """Not a second copy of it: an observer and the next run must agree."""
    import inspect

    from app.tools import purchase_audit as pa

    assert "pipeline_lock.lock_status()" in inspect.getsource(pa._tick)
    _as(monkeypatch, "this-pc")
    _lock(host="this-pc")
    assert pl.lock_status()[0] == pl.LOCK_LEFTOVER  # a dead run on this machine
    _lock(host="other-pc")
    assert pl.lock_status()[0] == pl.LOCK_HELD  # another machine's, whatever its pid
