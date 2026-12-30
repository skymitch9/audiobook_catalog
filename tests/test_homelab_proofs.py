"""The proofs asked for before the pipeline may move to another machine.

  (a) 1,500 books with Windows-style history, seen through POSIX paths, plan ZERO
      uploads;
  (b) the same library unmounted, empty or 90% missing publishes and uploads
      nothing, from every entry point;
  (c) two machines cannot both write;
  (d) a dead or wedged holder behaves as documented;
  (e) a full dry run reaches no network and no cloud tool.

Each drives the real entry points. Everything that could reach the outside is
replaced by a RECORDER and the list is asserted empty: a fake that only raises
proves nothing here, because most steps swallow exceptions. tests/conftest.py's
tripwire is underneath as the second net.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from app.core import library_guard as lg
from app.core import pipeline_lock as pl
from app.core import pipeline_schedule as sched
from app.core import run_mode
from scripts import sync_to_drive as sync

BOOKS = 1500
HOLDER_SCRIPT = Path(__file__).resolve().parent / "_pipeline_lock_holder.py"


def _rel(i: int) -> tuple[str, str]:
    """Author folder and file name, including the characters that bite."""
    author = f"Author {i % 120}, Co-Author & Friends" if i % 7 else f"Ärtúr Nämé {i % 120}"
    return author, f"Book {i} - A Tale, Vol. {i % 9} (Unabridged) #{i}.m4b"


def _windows_manifest(n: int = BOOKS) -> dict:
    return {
        "\\".join(_rel(i)): {"uploaded_at": "2026-01-01T00:00:00", "drive_file_id": f"id{i}",
                             "drive_folder": _rel(i)[0], "author": _rel(i)[0]}
        for i in range(n)
    }


# ---------------------------------------------------------------------------
# (a) zero uploads on POSIX paths
# ---------------------------------------------------------------------------


class PosixFile(PurePosixPath):
    """A file that only exists as a POSIX path, on any system."""

    def is_file(self):
        return True

    def stat(self):
        return SimpleNamespace(st_mtime=0.0, st_size=1)


class PosixLibrary(PurePosixPath):
    files: list = []

    def exists(self):
        return True

    def rglob(self, _pattern):
        return iter(self.files)


@pytest.fixture
def posix_library(tmp_path, monkeypatch):
    root = PosixLibrary("/library")
    root.files = [PosixFile("/library", *_rel(i)) for i in range(BOOKS)]
    monkeypatch.setattr("app.config.ROOT_DIR", root)
    monkeypatch.setattr(sync, "MANIFEST_PATH", tmp_path / "upload_manifest.json")
    return root


@pytest.mark.parametrize("style", ["windows", "posix", "half of each"])
def test_a_1500_uploaded_books_plan_zero_uploads_on_posix(posix_library, style):
    manifest = _windows_manifest()
    if style != "windows":
        manifest = {k.replace("\\", "/") if style == "posix" or i % 2 else k: v
                    for i, (k, v) in enumerate(manifest.items())}
    sync.MANIFEST_PATH.write_text(json.dumps(manifest), encoding="utf-8")

    planned = sync.detect_new_books(sync.load_manifest())

    assert [str(p) for p in planned] == []
    assert all("/" in str(p) and "\\" not in str(p) for p in posix_library.files), "the paths really are POSIX"


def test_a_the_one_genuinely_new_book_is_still_found(posix_library):
    sync.MANIFEST_PATH.write_text(json.dumps(_windows_manifest(BOOKS - 1)), encoding="utf-8")
    planned = sync.detect_new_books(sync.load_manifest())
    assert [p.name for p in planned] == [_rel(BOOKS - 1)[1]]


def test_a_what_an_upload_records_is_found_again_by_the_next_run(posix_library, monkeypatch):
    """Write then read back, on POSIX paths: the round trip, not two halves."""
    monkeypatch.setattr(sync, "resolve_author_to_drive_folder", lambda a, f, dry_run=False: (a, "folder"))
    monkeypatch.setattr(sync, "upload_file_to_drive", lambda *a, **k: ("new-id", False))
    updates, _o, _n, _l = sync._upload_new_files(posix_library.files[:25], posix_library, {}, {}, object())
    assert len(updates) == 25 and not any("\\" in k for k in updates)
    manifest = _windows_manifest()
    for key in list(manifest)[:25]:
        del manifest[key]
    manifest.update(updates)
    assert sync.detect_new_books(manifest) == []


def test_a_a_lost_history_trips_the_fuse_instead_of_uploading_everything(posix_library, monkeypatch):
    planned = sync.detect_new_books({})
    assert len(planned) == BOOKS
    monkeypatch.setenv("MAX_UPLOADS_PER_RUN", "150")
    with pytest.raises(lg.LibraryRefused, match="1500 files look new"):
        lg.check_uploads(len(planned))


@pytest.mark.parametrize("system,expect", [("nt", 0), ("posix", 150)])
def test_a_the_fuse_is_off_on_windows_and_on_elsewhere(monkeypatch, system, expect):
    monkeypatch.delenv("MAX_UPLOADS_PER_RUN", raising=False)
    monkeypatch.setattr(lg.os, "name", system)
    got = lg.max_uploads_per_run()
    monkeypatch.undo()
    assert got == expect


# ---------------------------------------------------------------------------
# A real tree and every way out of it, recorded
# ---------------------------------------------------------------------------


class Status:
    """pipeline_status, recorded."""

    def __init__(self, calls):
        self._calls = calls

    def __getattr__(self, name):
        return lambda *a, **k: self._calls.append(name) or ""


@pytest.fixture
def estate(tmp_path, monkeypatch):
    """A 1,500-book library, its history and its published site in a temp tree,
    with a recorder on everything that uploads, publishes or leaves the machine."""
    from app.tools import audit_new_purchases, extract_chapters, fetch_content_warnings
    from scripts import build_ebook_manifest as bem
    from scripts import publish_ebooks_manifest, upload_covers_r2, upload_ebooks_r2

    e = SimpleNamespace(tmp=tmp_path, lib=tmp_path / "library", site=tmp_path / "site", out=[], status=[])
    for i in range(BOOKS):
        author, name = _rel(i)
        folder = e.lib / author
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b"x")
    (e.lib / _rel(0)[0] / "A Text.epub").write_bytes(b"x")
    old = time.time() - 86400
    for p in e.lib.rglob("*.*"):
        os.utime(p, (old, old))
    lg.init_sentinel(e.lib)
    e.site.mkdir()
    e.csv = e.site / "catalog.csv"
    e.csv.write_text("title,author\n" + "".join(f"T{i},A\n" for i in range(BOOKS)), encoding="utf-8")
    e.shelf = e.site / "ebooks.json"
    e.shelf.write_text(json.dumps({"count": 1, "ebooks": [{"path": "A/B.epub"}]}), encoding="utf-8")
    e.manifest = tmp_path / "upload_manifest.json"
    history = _windows_manifest()
    history[_rel(0)[0] + "\\A Text.epub"] = dict(history["\\".join(_rel(0))], drive_file_id="text")
    e.manifest.write_text(json.dumps(history), encoding="utf-8")
    e.real = {n: getattr(sync, n) for n in ("upload_file_to_drive", "create_drive_folder")}

    for target in ("app.config.ROOT_DIR", "app.main.ROOT_DIR"):
        monkeypatch.setattr(target, e.lib)
    monkeypatch.setattr(sync, "OPENAUDIBLE_BOOKS_DIR", e.lib)
    monkeypatch.setattr(sync, "CONTAINER_BOOKS_DIR", tmp_path / "no-container")
    monkeypatch.setattr(sync, "EBOOK_SORT_LOG_PATH", tmp_path / "ebook_sort.jsonl")
    monkeypatch.setattr(sync, "MANIFEST_PATH", e.manifest)
    monkeypatch.setattr(sync, "DRIVE_FOLDERS_CACHE_PATH", tmp_path / "folders.json")
    monkeypatch.setattr(sync, "pstatus", Status(e.status))
    monkeypatch.setattr(sched, "pstatus", Status(e.status))
    monkeypatch.setattr(sync, "CLAUDE_API_KEY", "not-a-real-key")
    monkeypatch.setattr(sync, "NON_INTERACTIVE", True)
    monkeypatch.setattr("app.main.SITE_DIR", e.site)
    monkeypatch.setattr("app.main.OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(bem, "ROOT_DIR", e.lib)
    monkeypatch.setattr(bem, "OUT_PATH", e.shelf)
    monkeypatch.setattr(bem, "CATALOG_PATH", e.csv)
    monkeypatch.setattr(bem, "EBOOK_COVERS_DIR", tmp_path / "covers")
    monkeypatch.setattr(lg, "ROOT_DIR", e.lib)
    monkeypatch.setattr(lg, "CATALOG_CSV", e.csv)
    monkeypatch.setattr(pl, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(sched, "DEFER_MARKER_PATH", tmp_path / "defer.json")

    def record(module, name, result=None):
        monkeypatch.setattr(module, name, lambda *a, **k: e.out.append(name) or result)

    for name in ("_run_drive_pull", "upload_file_to_drive", "create_drive_folder", "save_manifest",
                 "_sync_ebook_shelf", "_push_estate_index", "_run_drive_parity", "_run_shelf_collections",
                 "_run_author_images", "_run_shelf_ebook_covers", "_run_estate_steps", "_push_pending_commits"):
        record(sync, name)
    record(sync.proc_tree, "run", subprocess.CompletedProcess([], 0, "M site/catalog.csv", ""))
    record(audit_new_purchases, "run_audit")
    record(extract_chapters, "run_extraction")
    record(fetch_content_warnings, "fulfill_requests")
    record(fetch_content_warnings, "check_new_books")
    record(upload_covers_r2, "main", 0)
    record(upload_ebooks_r2, "main", 0)
    record(publish_ebooks_manifest, "main", 0)
    # The rebuild itself is a recorder too. These "books" are one byte, so the
    # real one builds 0 rows and its own row check refuses EVERY rebuild, damaged
    # library or not, which would hide a missing check at the start of the run.
    # The row check is proved in tests/test_library_guard.py.
    monkeypatch.setattr("app.main.main", lambda: e.out.append("catalogue rebuilt"))
    import requests

    record(requests, "post")
    record(requests, "get")
    from scripts import drive_auth

    record(drive_auth, "build_drive_service")
    monkeypatch.setitem(sys.modules, "drive_auth", drive_auth)
    return e


def _main(monkeypatch, *argv, trigger="manual"):
    """sync_to_drive.py's own main(); its exit code."""
    monkeypatch.setenv("PIPELINE_TRIGGER", trigger)
    monkeypatch.setattr(sys, "argv", ["sync_to_drive.py", *argv])
    try:
        sync.main()
    except SystemExit as e:
        return e.code
    return 0


def _snapshot(e):
    """Everything that could be uploaded, deleted, shrunk or published."""
    return {
        "csv": e.csv.read_bytes(), "shelf": e.shelf.read_bytes(), "manifest": e.manifest.read_bytes(),
        "library": sorted(p.relative_to(e.tmp).as_posix() for p in e.tmp.rglob("*")
                          if p.suffix in (".m4b", ".epub")),
    }


def _unmounted(e):
    e.lib.rename(e.tmp / "detached-disk")


def _empty_mount_point(e):
    e.lib.rename(e.tmp / "detached-disk")
    e.lib.mkdir()


def _ninety_percent_missing(e):
    (e.tmp / "lost").mkdir()
    for i, p in enumerate(sorted(e.lib.rglob("*.m4b"))):
        if i % 10:
            p.rename(e.tmp / "lost" / f"{i}.m4b")


def _another_disk(e):
    (e.lib / lg.SENTINEL_NAME).write_text(json.dumps({"library_id": "a-different-disk"}), encoding="utf-8")


DAMAGE = {"unmounted": _unmounted, "empty mount point": _empty_mount_point,
          "90% missing": _ninety_percent_missing, "another disk": _another_disk}
ENTRY = {
    "full run": [], "upload only": ["--upload-only"], "sort only": ["--sort-only"],
    "rebuild only": ["--rebuild-only"], "step upload": ["--step", "upload"],
    "step sort": ["--step", "sort"], "step catalog": ["--step", "catalog"], "step publish": ["--step", "publish"],
}


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("entry", ENTRY)
def test_b_a_damaged_library_uploads_and_publishes_nothing(estate, monkeypatch, entry, damage):
    lg.enter_run()  # the last good run
    estate.out.clear()
    DAMAGE[damage](estate)
    before = _snapshot(estate)

    code = _main(monkeypatch, *ENTRY[entry])

    assert code == run_mode.EXIT_LIBRARY
    assert estate.out == [], "nothing may upload, publish, download or ask Audible"
    assert _snapshot(estate) == before, "nothing written, moved, deleted or shrunk"
    assert not pl.LOCK_PATH.exists(), "the lock must be released"
    assert "fail_run" in estate.status and "finish_run" not in estate.status, "reported as failed, never as success"


@pytest.mark.parametrize("damage", ["unmounted", "empty mount point", "90% missing"])
def test_b_a_fresh_machine_with_no_recorded_state_is_protected_too(estate, monkeypatch, damage):
    """Only what git carries (the published catalogue) is known here."""
    assert not lg.STATE_PATH.exists()
    DAMAGE[damage](estate)
    assert _main(monkeypatch) == run_mode.EXIT_LIBRARY
    assert estate.out == []


@pytest.mark.parametrize("trigger", ["scheduled", "reactive", "manual"])
def test_b_every_trigger_is_refused_and_releases_the_lock(estate, monkeypatch, trigger):
    lg.enter_run()
    _unmounted(estate)
    assert _main(monkeypatch, trigger=trigger) == run_mode.EXIT_LIBRARY
    assert estate.out == [] and not pl.LOCK_PATH.exists()


@pytest.mark.parametrize("damage", ["unmounted", "empty mount point", "90% missing"])
def test_b_a_disk_that_goes_away_during_the_run_publishes_nothing(estate, monkeypatch, damage):
    """After the first check passed: STEP 0b is where it disappears here."""
    monkeypatch.setattr(sync, "_run_drive_pull", lambda *a, **k: DAMAGE[damage](estate) or 0)
    csv, shelf = estate.csv.read_bytes(), estate.shelf.read_bytes()
    assert _main(monkeypatch, "--upload-only") == run_mode.EXIT_LIBRARY
    assert [c for c in estate.out if c != "run_audit"] == []
    assert estate.csv.read_bytes() == csv and estate.shelf.read_bytes() == shelf
    assert not pl.LOCK_PATH.exists()


def test_b_the_same_run_on_the_healthy_library_is_not_refused(estate, monkeypatch):
    """The control: without damage the run reaches its end, so the refusals above
    are refusals and not a harness that cannot run."""
    monkeypatch.setattr("scripts.build_ebook_manifest.build_manifest", lambda dry=False: 0)
    assert _main(monkeypatch, "--upload-only") == 0
    assert "_push_estate_index" in estate.out and "finish_run" in estate.status
    assert "upload_file_to_drive" not in estate.out, "1,500 uploaded books: nothing to upload"


def test_b_an_idle_run_uploads_staged_covers_before_it_publishes_the_shelf(estate, monkeypatch):
    """Found 2026-12-21 (cover audit): the idle path published the ebook shelf
    (STEP 5.8) but never ran STEP 5.7, so 12 newly staged covers went live as
    links to objects nobody had uploaded. An idle run must upload covers, and
    before the manifest that links to them."""
    from scripts import upload_covers_r2
    monkeypatch.setattr("scripts.build_ebook_manifest.build_manifest", lambda dry=False: 0)
    monkeypatch.setattr(upload_covers_r2, "main", lambda *a, **k: estate.out.append("covers->R2") or 0)
    assert _main(monkeypatch, "--upload-only") == 0
    assert "upload_file_to_drive" not in estate.out, "this must be the idle path"
    assert "covers->R2" in estate.out, "an idle run must upload staged covers"
    assert estate.out.index("covers->R2") < estate.out.index("_sync_ebook_shelf")


@pytest.mark.parametrize("entry", ["rebuild only", "step upload", "step sort", "step catalog", "step publish"])
def test_b_every_other_entry_point_also_runs_on_the_healthy_library(estate, monkeypatch, entry):
    assert _main(monkeypatch, *ENTRY[entry]) == 0
    assert "finish_run" in estate.status and "fail_run" not in estate.status
    assert ("catalogue rebuilt" in estate.out) is (entry in ("rebuild only", "step catalog"))


# ---------------------------------------------------------------------------
# (c) two machines — real processes
# ---------------------------------------------------------------------------


def _holder(lock_path: Path, record: Path, host: str, *mode: str) -> subprocess.Popen:
    env = dict(os.environ, PIPELINE_HOST_ID=host, ACTIVE_WRITER_FILE=str(record), PYTHONIOENCODING="utf-8")
    return subprocess.Popen([sys.executable, str(HOLDER_SCRIPT), str(lock_path), *mode],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", env=env)


def _first_line(proc) -> str:
    return (proc.stdout.readline() or "").strip()


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "LOCK_PATH", tmp_path / "pipeline.lock")
    record = tmp_path / "active_writer.json"
    record.write_text('{"host": "server"}', encoding="utf-8")
    monkeypatch.setenv("ACTIVE_WRITER_FILE", str(record))
    return SimpleNamespace(lock=tmp_path / "pipeline.lock", record=record)


def test_c_of_two_machines_started_together_only_the_named_one_writes(shared):
    procs = {h: _holder(shared.lock, shared.record, h, "hold", "2") for h in ("old-pc", "server")}
    try:
        first = {h: _first_line(p) for h, p in procs.items()}
        rest = {h: p.communicate(timeout=30)[0] for h, p in procs.items()}
    finally:
        for p in procs.values():
            p.kill()
    assert first["server"].startswith("HELD ")
    assert not first["old-pc"].startswith("HELD ")
    assert "NotActiveWriter" in first["old-pc"] + rest["old-pc"]


def test_c_the_other_machine_cannot_take_a_live_runs_lock(shared, monkeypatch):
    """Even a machine that has (wrongly) been given its own record: a live run's
    lock from another host is never reclaimed, although its pid is unknown here."""
    proc = _holder(shared.lock, shared.record, "server", "hold", "6")
    try:
        assert _first_line(proc).startswith("HELD ")
        monkeypatch.setenv("PIPELINE_HOST_ID", "old-pc")
        shared.record.write_text('{"host": "old-pc"}', encoding="utf-8")
        monkeypatch.setattr(pl, "pid_alive", lambda pid: False)  # what another machine would see
        with pytest.raises(pl.PipelineLockHeld) as exc:
            pl.acquire("manual")
        assert exc.value.holder.host == "server"
        assert shared.lock.exists()
    finally:
        proc.kill()
        proc.communicate(timeout=10)


# ---------------------------------------------------------------------------
# (d) dead and wedged holders
# ---------------------------------------------------------------------------


def _crashed(shared, host):
    proc = _holder(shared.lock, shared.record, host, "crash")
    assert _first_line(proc).startswith("HELD ")
    proc.communicate(timeout=15)
    assert shared.lock.exists()


def test_d_a_dead_holder_on_this_machine_is_reclaimed_at_once(shared, monkeypatch):
    _crashed(shared, "server")
    monkeypatch.setenv("PIPELINE_HOST_ID", "server")
    assert pl.lock_status()[0] == pl.LOCK_LEFTOVER
    pl.acquire("manual").release()


def test_d_a_dead_holder_on_another_machine_waits_for_a_person(shared, monkeypatch):
    _crashed(shared, "server")
    monkeypatch.setenv("PIPELINE_HOST_ID", "old-pc")
    shared.record.write_text('{"host": "old-pc"}', encoding="utf-8")
    with pytest.raises(pl.PipelineLockHeld):
        pl.acquire("manual")
    pl.take_over("server")
    pl.acquire("manual").release()


@pytest.mark.parametrize("hours,held", [(1, True), (16, True), (23.9, True), (24.1, False)])
def test_d_a_wedged_live_holder_keeps_the_lock_until_the_24h_net(shared, monkeypatch, capsys, hours, held):
    """16 h is the 2026-11-30 run. The net itself is unchanged."""
    monkeypatch.setenv("PIPELINE_HOST_ID", "server")
    started = datetime.now(timezone.utc) - timedelta(hours=hours)
    monkeypatch.setattr(pl, "process_start_time", lambda pid: started.timestamp() - 1)
    shared.lock.write_text(json.dumps({"pid": os.getpid(), "host": "server", "trigger": "scheduled",
                                       "started_at": started.isoformat()}), encoding="utf-8")
    if held:
        with pytest.raises(pl.PipelineLockHeld):
            pl.acquire("manual")
    else:
        pl.acquire("manual").release()
        assert "STILL RUNNING" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# (d2) the incident itself: a book is waiting and Drive cannot be used at STEP 3
# ---------------------------------------------------------------------------


def _waiting_book(e):
    new = e.lib / "An Author Nobody Has Seen" / "Brand New.m4b"
    new.parent.mkdir()
    new.write_bytes(b"x")
    os.utime(new, (time.time() - 86400,) * 2)


@pytest.mark.parametrize("argv", [[], ["--upload-only"], ["--step", "upload"], ["--step", "folders"]])
@pytest.mark.parametrize("trigger", ["scheduled", "manual"])
@pytest.mark.parametrize("err", [run_mode.DriveUnavailable, run_mode.DriveReauthRequired])
def test_d_a_drive_auth_error_in_the_real_run_exits_3_and_releases_the_lock(estate, monkeypatch, capsys, trigger, err,
                                                                            argv):
    """The 2026-11-30 shape, through the real run body. Swallowing the error and
    returning used to exit 0, which looks like a run with nothing to do."""
    from scripts import drive_auth

    _waiting_book(estate)

    def down():
        raise err("could not reach Google")

    monkeypatch.setattr(drive_auth, "build_drive_service", down)
    before = _snapshot(estate)

    code = _main(monkeypatch, *argv, trigger=trigger)

    assert code == run_mode.EXIT_AUTH
    assert not pl.LOCK_PATH.exists(), "the lock must be released"
    after = _snapshot(estate)
    assert (after["csv"], after["manifest"]) == (before["csv"], before["manifest"])
    assert "fail_run" in estate.status and "finish_run" not in estate.status
    assert "upload_file_to_drive" not in estate.out and "catalogue rebuilt" not in estate.out
    assert "[REFUSED] could not reach Google" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# (e) a dry run reaches nothing
# ---------------------------------------------------------------------------


def test_e_a_full_dry_run_reaches_no_network_and_no_cloud_tool(estate, monkeypatch, outside_world, capsys):
    """With a genuinely new book and a Claude key present, so the planning code
    has every reason to ask somebody something."""
    for name, real in estate.real.items():
        monkeypatch.setattr(sync, name, real)  # their own dry-run branches, with no service
    new = estate.lib / "An Author Nobody Has Seen" / "Brand New.m4b"
    new.parent.mkdir()
    new.write_bytes(b"x")
    os.utime(new, (time.time() - 86400,) * 2)
    before = _snapshot(estate)

    assert _main(monkeypatch, "--dry-run") == 0

    out = capsys.readouterr().out
    assert "Found 1 new file(s) to upload." in out
    assert "Would create Drive folder: 'An Author Nobody Has Seen'" in out
    assert "Would upload: Brand New.m4b" in out
    assert estate.out == [], "nothing was asked: not Drive, Audible, Claude, R2 or git"
    assert estate.status == [], "a preview must not write the pipeline's status"
    assert _snapshot(estate) == before
    assert not pl.LOCK_PATH.exists() and not lg.STATE_PATH.exists()
    assert outside_world == []


def test_e_the_dry_run_of_1500_known_books_plans_zero(estate, monkeypatch, capsys):
    """The shadow test of the rollout, on this system's own paths."""
    assert _main(monkeypatch, "--dry-run") == 0
    assert "Found 0 new file(s) to upload." in capsys.readouterr().out
    assert estate.out == [] and estate.status == []


def test_e_the_tripwire_itself_works(outside_world):
    """If the net under these tests had a hole, they would prove nothing."""
    for cmd in (["node", "x.mjs"], ["npx", "wrangler"], ["C:/x/wrangler.cmd", "r2"], ["docker", "ps"],
                ["rclone", "sync"], [sys.executable, "-m", "audible_cli"], ["git", "-C", ".", "push"]):
        with pytest.raises(AssertionError):
            subprocess.run(cmd, capture_output=True)
    import socket

    with pytest.raises(AssertionError):
        socket.create_connection(("192.0.2.1", 443), timeout=1)
    assert len(outside_world) == 8
    outside_world.clear()


def test_e_the_tripwire_sees_names_and_grpc_and_child_processes(outside_world):
    import socket

    grpc = pytest.importorskip("grpc")  # first: a skip after the lookup would leave its record behind
    with pytest.raises(AssertionError):
        socket.getaddrinfo("host.example", 443)
    assert outside_world == ["name lookup: host.example"]
    for target in ("host.example:443", "dns:///host.example:443"):
        for opener in (lambda t: grpc.insecure_channel(t),
                       lambda t: grpc.secure_channel(t, grpc.ssl_channel_credentials())):
            with pytest.raises(AssertionError):
                opener(target)
    assert outside_world[1:] == ["grpc: host.example"] * 4
    grpc.insecure_channel("127.0.0.1:9").close()
    outside_world.clear()

    child = "import socket; socket.create_connection(('192.0.2.1', 443), timeout=1)"
    grandchild = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import subprocess; " \
                 "subprocess.run([chr(103)+chr(105)+chr(116), chr(112)+chr(117)+chr(115)+chr(104)])'])"
    for code in (child, grandchild):
        subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
    from app.core import bounded_call

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(bounded_call, "IN_CHILD", True)
        bounded_call.call(_look_a_name_up, timeout=30, relay=False)
    outside_world.collect()
    assert outside_world == ["in a child process: socket: 192.0.2.1",
                             "in a child process: git remote command: ['git', 'push']",
                             "in a child process: name lookup: host.example"]
    outside_world.clear()


def _look_a_name_up():
    import socket

    socket.getaddrinfo("host.example", 443)
