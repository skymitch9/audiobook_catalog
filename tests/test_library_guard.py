"""app/core/library_guard.py — an unmounted disk must never look like an empty
library. Every refusal here is checked to have WRITTEN nothing as well."""

from __future__ import annotations

import json
import os

import pytest

from app import main as catalog
from app.core import library_guard as lg
from app.core import run_mode
from app.tools import fs_watcher


def _library(root, audio=100, ebooks=20):
    for i in range(audio):
        d = root / f"Author {i % 10}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"Book {i}.m4b").write_bytes(b"x")
    for i in range(ebooks):
        (root / "Author 0" / f"Text {i}.epub").write_bytes(b"x")
    return root


def _csv(rows):
    lg.CATALOG_CSV.parent.mkdir(parents=True, exist_ok=True)
    lg.CATALOG_CSV.write_text("title,author\n" + "".join(f"T{i},A\n" for i in range(rows)), encoding="utf-8")


def _state():
    return json.loads(lg.STATE_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = _library(tmp_path / "library")
    monkeypatch.setattr(lg, "ROOT_DIR", root)
    return root


# ---------------------------------------------------------------------------
# Present / missing / empty / shrunk
# ---------------------------------------------------------------------------


def test_a_healthy_library_passes_and_sets_the_mark(lib):
    got = lg.enter_run()
    assert (got.audio, got.ebooks) == (100, 20)
    assert _state()["audio"] == 100 and _state()["ebooks"] == 20


def test_a_dry_run_records_nothing(lib):
    lg.enter_run(dry_run=True)
    assert not lg.STATE_PATH.exists()


def test_a_missing_folder_is_refused(lib):
    with pytest.raises(lg.LibraryRefused, match="not mounted") as exc:
        lg.enter_run() if lib.rename(lib.with_name("gone")) else None
    assert exc.value.exit_code == run_mode.EXIT_LIBRARY
    assert not lg.STATE_PATH.exists()


def test_a_file_where_the_folder_should_be_is_refused(tmp_path):
    (tmp_path / "f").write_text("x")
    with pytest.raises(lg.LibraryRefused):
        lg.check(tmp_path / "f")


def test_an_empty_folder_is_refused_even_with_nothing_known(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(lg.LibraryRefused, match="no audiobooks at all"):
        lg.check(tmp_path / "empty")


@pytest.mark.parametrize("left,ok", [(100, True), (98, True), (97, True), (96, False), (50, False), (10, False)])
def test_the_tolerance_is_two_percent_or_three_books(lib, left, ok):
    lg.enter_run()
    for i in range(left, 100):
        next(lib.rglob(f"Book {i}.m4b")).unlink()
    if ok:
        assert lg.check().audio == left
    else:
        with pytest.raises(lg.LibraryRefused, match="are missing"):
            lg.check()


def test_with_no_mark_yet_the_published_catalogue_is_the_baseline(lib):
    _csv(1000)
    with pytest.raises(lg.LibraryRefused, match="the published catalogue had 1000"):
        lg.check()


def test_a_slow_leak_cannot_creep_past_the_mark(lib):
    """1 book a run: each step is inside the tolerance of the one before it."""
    lg.enter_run()
    refused_at = None
    for i in range(100):
        next(lib.rglob(f"Book {i}.m4b")).unlink()
        try:
            lg.enter_run()
        except lg.LibraryRefused:
            refused_at = i + 1
            break
    assert refused_at == 4, "the mark must not follow the library down"
    assert _state()["audio"] == 100


def test_accept_is_the_only_way_down(lib):
    lg.enter_run()
    for i in range(40):
        next(lib.rglob(f"Book {i}.m4b")).unlink()
    assert lg.main(["status"]) == run_mode.EXIT_LIBRARY
    assert lg.main(["accept"]) == 0
    assert lg.main(["status"]) == 0 and _state()["audio"] == 60


def test_accept_refuses_an_empty_folder(lib):
    lg.enter_run()
    for p in lib.rglob("*.m4b"):
        p.unlink()
    assert lg.main(["accept"]) == run_mode.EXIT_LIBRARY
    assert _state()["audio"] == 100


def test_losing_the_ebooks_is_refused_too(lib):
    lg.enter_run()
    for p in list(lib.rglob("*.epub"))[:10]:
        p.unlink()
    with pytest.raises(lg.LibraryRefused, match="ebooks"):
        lg.check()


def test_an_unreadable_mark_refuses_instead_of_forgetting_it(lib):
    lg.enter_run()
    lg.STATE_PATH.write_text("{truncated", encoding="utf-8")
    with pytest.raises(lg.LibraryRefused, match="unreadable"):
        lg.check()


def test_an_unreadable_folder_refuses_instead_of_counting_less(lib, monkeypatch):
    real = os.walk

    def walk(top, onerror=None, **k):
        yield from real(top, onerror=onerror, **k)
        onerror(OSError(5, "Input/output error"))

    monkeypatch.setattr(lg.os, "walk", walk)
    with pytest.raises(lg.LibraryRefused, match="could not be read"):
        lg.check()


@pytest.mark.parametrize("value", ["", "abc", "-5", "1000", "nan"])
def test_a_bad_tolerance_setting_never_means_no_limit(lib, monkeypatch, value):
    lg.enter_run()
    monkeypatch.setenv("LIBRARY_MAX_SHRINK_PCT", value)
    for i in range(60):
        next(lib.rglob(f"Book {i}.m4b")).unlink()
    with pytest.raises(lg.LibraryRefused):
        lg.check()


# ---------------------------------------------------------------------------
# The sentinel
# ---------------------------------------------------------------------------


def test_sentinel_default_is_required_everywhere_but_windows(monkeypatch):
    monkeypatch.delenv("LIBRARY_SENTINEL")
    assert lg.sentinel_required() is (os.name != "nt")


def test_a_required_sentinel_that_is_missing_refuses_a_full_library(lib, monkeypatch):
    monkeypatch.setenv("LIBRARY_SENTINEL", "required")
    with pytest.raises(lg.LibraryRefused, match="probably not mounted"):
        lg.check()
    assert lg.main(["init-sentinel"]) == 0
    assert lg.check().library_id


def test_once_seen_the_sentinel_is_required_even_where_it_was_optional(lib):
    lg.init_sentinel(lib)
    lg.enter_run()
    (lib / lg.SENTINEL_NAME).unlink()
    with pytest.raises(lg.LibraryRefused, match="probably not mounted"):
        lg.check()


def test_a_different_disk_in_the_same_place_is_refused(lib):
    lg.init_sentinel(lib)
    lg.enter_run()
    (lib / lg.SENTINEL_NAME).write_text(json.dumps({"library_id": "another"}), encoding="utf-8")
    with pytest.raises(lg.LibraryRefused, match="not the one this machine knows"):
        lg.check()


def test_the_sentinel_is_never_written_into_an_empty_mount_point_or_replaced(tmp_path, lib):
    (tmp_path / "mountpoint").mkdir()
    with pytest.raises(lg.LibraryRefused):
        lg.init_sentinel(tmp_path / "mountpoint")
    assert list((tmp_path / "mountpoint").iterdir()) == []
    first = lg.init_sentinel(lib)
    with pytest.raises(lg.LibraryRefused):
        lg.init_sentinel(lib)
    assert lg.read_sentinel(lib) == first


# ---------------------------------------------------------------------------
# The places that publish
# ---------------------------------------------------------------------------


class ReachedTheWriters(Exception):
    pass


@pytest.fixture
def build(lib, monkeypatch):
    """app.main.main() with every writer replaced by a recorder."""
    wrote: list[str] = []
    monkeypatch.setattr(catalog, "ROOT_DIR", lib)
    monkeypatch.setattr(catalog, "OUTPUT_DIR", lib.parent / "out")
    monkeypatch.setattr(catalog, "apply_catalog_twins",
                        lambda files, root: (files, type("T", (), {"applied": 0, "refused": [], "dropped": []})()))
    monkeypatch.setattr(catalog, "extract_metadata", lambda p: {"title": p.stem, "author": p.parent.name})
    monkeypatch.setattr("app.core.universes.report_coverage", lambda rows: wrote.append("reached the writers"))

    def stop(*_a, **_k):
        wrote.append("wrote")
        raise ReachedTheWriters

    monkeypatch.setattr("app.core.reference_stamps.stamp_reference_data_safe", stop)
    return wrote


@pytest.mark.parametrize("published", [1000, 200, 110])
def test_the_catalogue_build_refuses_before_it_writes_anything(build, published):
    _csv(published)
    with pytest.raises(lg.LibraryRefused, match="refusing to replace"):
        catalog.main()
    assert build == []


def test_the_catalogue_build_refuses_when_every_book_became_unreadable(build, monkeypatch):
    _csv(100)

    def broken(_p):
        raise OSError("read error")

    monkeypatch.setattr(catalog, "extract_metadata", broken)
    with pytest.raises(lg.LibraryRefused):
        catalog.main()
    assert build == []


def test_a_normal_catalogue_build_is_not_stopped(build):
    _csv(99)
    with pytest.raises(ReachedTheWriters):
        catalog.main()
    assert build == ["reached the writers", "wrote"]


def test_the_ebook_shelf_is_never_replaced_by_an_empty_one(lib, tmp_path, monkeypatch):
    from scripts import build_ebook_manifest as bem

    out = tmp_path / "ebooks.json"
    out.write_text(json.dumps({"count": 200, "ebooks": [{}] * 200}), encoding="utf-8")
    before = out.read_bytes()
    monkeypatch.setattr(bem, "OUT_PATH", out)
    monkeypatch.setattr(bem, "ROOT_DIR", lib)
    monkeypatch.setattr(bem, "scan", lambda *a, **k: [])
    with pytest.raises(lg.LibraryRefused, match="ebook shelf"):
        bem.build_manifest()
    assert out.read_bytes() == before


def test_the_commit_gate_refuses_a_catalogue_far_below_the_mark(lib):
    _csv(1000)
    lg.record(lg.Counts(100, 20, None))
    _csv(100)
    with pytest.raises(lg.LibraryRefused, match="catalogue on disk"):
        lg.check_publish()


def test_the_commit_gate_stops_the_commit_itself(lib, monkeypatch):
    from scripts import sync_to_drive as sync

    _csv(1000)
    lg.record(lg.Counts(100, 20, None))
    _csv(3)
    ran = []
    monkeypatch.setattr(sync.proc_tree, "run", lambda cmd, **k: ran.append(cmd))
    with pytest.raises(lg.LibraryRefused):
        sync._auto_commit_and_push()
    assert ran == []


# ---------------------------------------------------------------------------
# The other door into Drive, and the watcher
# ---------------------------------------------------------------------------


def test_drive_pull_enforce_downloads_nothing_into_an_unmounted_library(tmp_path, monkeypatch, capsys):
    import importlib
    import sys

    dp = importlib.import_module("scripts.drive_pull")
    asked = []
    monkeypatch.setattr(dp.A, "LIBRARY_ROOT", tmp_path / "not-mounted")
    monkeypatch.setattr(dp.A, "build_drive_service", lambda: asked.append("drive"))
    monkeypatch.setattr(sys, "argv", ["drive_pull.py", "--enforce", "--json-summary"])
    assert dp.main() == run_mode.EXIT_LIBRARY
    assert asked == []
    assert "Nothing pulled" in capsys.readouterr().out


def test_the_folder_watcher_stands_still_while_the_library_is_gone(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(fs_watcher, "WATCH_ROOT", lib)
    monkeypatch.setattr(fs_watcher, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(fs_watcher, "NOTICE_PATH", tmp_path / "notice.txt")
    monkeypatch.setattr(fs_watcher, "_scan", lambda: pytest.fail("looked at the tree"))
    monkeypatch.setattr(fs_watcher, "_fire", lambda *a: pytest.fail("fired a run"))
    lg.enter_run()
    for p in lib.rglob("*.m4b"):
        p.unlink()
    assert fs_watcher._tick() == 0
    assert not (tmp_path / "state.json").exists(), "the baseline must not move onto the empty folder"


def test_the_sentinel_is_not_archived_or_listed_as_a_stray_book(lib):
    from scripts import archive_audio_r2 as arch

    lg.init_sentinel(lib)
    archivable, unsorted = arch.scan_local(lib)
    assert lg.SENTINEL_NAME not in unsorted and lg.SENTINEL_NAME not in archivable


# ---------------------------------------------------------------------------
# What counts as a book
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("folder", ["zzzz_books_to_be_converted", "zzzz_Books_to_be_Converted",
                                    "Author 0/zzzz_books_to_be_converted/deep"])
def test_the_staging_pile_is_not_part_of_the_library(lib, folder):
    pile = lib / folder
    pile.mkdir(parents=True)
    for i in range(50):
        (pile / f"part {i}.m4a").write_bytes(b"x")
        (pile / f"part {i}.epub").write_bytes(b"x")
    got = lg.enter_run()
    assert (got.audio, got.ebooks) == (100, 20)
    for p in pile.iterdir():
        p.unlink()
    assert lg.problem() is None, "converting the pile is not a loss"


def test_the_guard_the_archive_and_the_watcher_share_one_definition():
    from app.core import library_layout
    from scripts import archive_audio_r2

    names = library_layout.EXCLUDED_DIR_NAMES
    assert lg.EXCLUDED_DIR_NAMES is names
    assert archive_audio_r2.EXCLUDED_DIR_NAMES is names and fs_watcher.EXCLUDED_DIR_NAMES is names


def test_a_zero_byte_book_is_a_missing_book(lib):
    lg.enter_run()
    for p in list(lib.rglob("*.m4b"))[:50]:
        p.write_bytes(b"")
    assert lg.count(lib).audio == 50
    with pytest.raises(lg.LibraryRefused, match="are missing"):
        lg.check()


def test_a_library_of_empty_files_is_an_empty_library(lib):
    for p in lib.rglob("*.*"):
        p.write_bytes(b"")
    with pytest.raises(lg.LibraryRefused, match="no audiobooks at all"):
        lg.check()


# ---------------------------------------------------------------------------
# A state file that exists is never "the first run"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", [
    b"null", b"[]", b"{}", b'"text"', b"5", b"", b"{half", bytes([255, 254, 123]), b'{"ebooks": 3}',
    b'{"audio": 0}', b'{"audio": "many"}', b'{"audio": null}', b'{"audio": true}', b'{"audio": -5}',
    b'{"audio": 100, "ebooks": "x"}', b'{"audio": 100, "library_id": 7}', b'{"audio": 1.5}',
])
def test_a_null_or_malformed_state_refuses_and_names_the_way_out(lib, content):
    lg.enter_run()
    lg.STATE_PATH.write_bytes(content)
    for p in list(lib.rglob("*.m4b"))[:60]:
        p.unlink()
    with pytest.raises(lg.LibraryRefused, match="library_guard accept"):
        lg.enter_run()
    assert lg.STATE_PATH.read_bytes() == content
    assert lg.main(["accept"]) == 0
    assert lg.main(["status"]) == 0 and _state()["audio"] == 40


def test_every_state_this_module_writes_is_one_it_reads(lib):
    lg.enter_run()
    assert lg.load_state()["audio"] == 100
    lg.accept(lib)
    assert lg.load_state()["audio"] == 100
    lg.init_sentinel(lib)
    lg.enter_run()
    assert lg.load_state()["library_id"] == lg.read_sentinel(lib)


# ---------------------------------------------------------------------------
# The first run and the ebooks
# ---------------------------------------------------------------------------


def _shelf(n, suffix="epub", folder="A"):
    lg.EBOOKS_JSON.parent.mkdir(parents=True, exist_ok=True)
    lg.EBOOKS_JSON.write_text(json.dumps({"ebooks": [{"path": f"{folder}/{i}.{suffix}"} for i in range(n)]}),
                              encoding="utf-8")


def test_the_first_run_takes_the_published_shelf_as_the_ebook_baseline(lib):
    _shelf(100)
    with pytest.raises(lg.LibraryRefused, match="20 ebooks, but the published shelf had 100"):
        lg.check()
    _shelf(21)
    lg.check()


def test_the_shelf_baseline_counts_only_what_the_guard_counts(lib):
    _shelf(100, "kepub")
    lg.check()
    _shelf(100, folder="zzzz_Books_to_be_Converted")
    lg.check()


@pytest.mark.parametrize("content", [None, "", "null", "[]", '{"ebooks": 5}', '{"ebooks": [null, 7]}'])
def test_no_shelf_is_no_baseline(lib, content):
    if content is not None:
        _shelf(0)
        lg.EBOOKS_JSON.write_text(content, encoding="utf-8")
    lg.check()


def test_a_recorded_mark_wins_over_the_published_shelf(lib):
    lg.enter_run()
    _shelf(100)
    lg.check()


# ---------------------------------------------------------------------------
# A folder that goes away while it is being counted
# ---------------------------------------------------------------------------


def _vanishing(monkeypatch, victim, times):
    """os.walk, with `victim` removed after it was listed and before it is read."""
    import shutil

    real, left = os.walk, [times]

    def walk(top, onerror=None, **k):
        gen = real(top, onerror=onerror, **k)
        yield next(gen)
        if left[0]:
            left[0] -= 1
            shutil.rmtree(victim)
        yield from gen

    monkeypatch.setattr(lg.os, "walk", walk)
    monkeypatch.setattr(lg, "RECOUNT_WAIT_S", 0)


def test_a_folder_removed_during_the_count_is_counted_again_and_is_not_a_missing_library(lib, monkeypatch):
    (lib / "Gone").mkdir()
    _vanishing(monkeypatch, lib / "Gone", 1)
    assert lg.check().audio == 100


def test_the_recount_does_not_weaken_the_guard(lib, monkeypatch):
    """The folder that vanished held 10 books: the recount is complete and says so."""
    lg.enter_run()
    _vanishing(monkeypatch, lib / "Author 9", 1)
    with pytest.raises(lg.LibraryRefused, match="holds 90 audiobooks"):
        lg.check()


def test_a_library_that_never_stands_still_is_busy_and_not_missing(lib, monkeypatch):
    def walk(top, onerror=None, **k):
        yield str(top), [], []
        onerror(FileNotFoundError(2, "gone", os.path.join(str(top), "Author 1")))

    monkeypatch.setattr(lg.os, "walk", walk)
    monkeypatch.setattr(lg, "RECOUNT_WAIT_S", 0)
    with pytest.raises(lg.LibraryBusy, match="changing while it is being counted"):
        lg.check()
    assert issubclass(lg.LibraryBusy, lg.LibraryRefused), "a run is still refused"


def test_the_root_itself_going_away_during_the_count_is_a_missing_library(lib, monkeypatch):
    def walk(top, onerror=None, **k):
        onerror(FileNotFoundError(2, "gone", str(top)))
        return iter(())

    monkeypatch.setattr(lg.os, "walk", walk)
    with pytest.raises(lg.LibraryRefused, match="could not be read") as exc:
        lg.check()
    assert not isinstance(exc.value, lg.LibraryBusy)


def test_a_file_that_is_moved_between_the_listing_and_its_size_is_counted_again(lib, monkeypatch):
    real, left = os.path.getsize, [1]

    def getsize(p):
        if left[0]:
            left[0] -= 1
            os.rename(p, lib / ("moved" + os.path.splitext(p)[1]))  # into a folder already walked
        return real(p)

    monkeypatch.setattr(lg.os.path, "getsize", getsize)
    monkeypatch.setattr(lg, "RECOUNT_WAIT_S", 0)
    got = lg.count(lib)
    assert got.audio + got.ebooks == 120
