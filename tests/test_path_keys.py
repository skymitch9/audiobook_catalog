"""Persisted library paths: written POSIX, read either way, converted only on
purpose (app/core/path_keys.py, app/tools/migrate_path_keys.py).

The POSIX side is driven with PurePosixPath, never with a real tree: on Windows
a real tree yields backslashes, so a test built on one passes with the fix
removed.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from app.core import path_keys, pipeline_lock
from app.tools import extract_chapters as ec
from app.tools import migrate_path_keys as mig


def _entry(fid, when="2026-01-01T00:00:00"):
    return {"uploaded_at": when, "drive_file_id": fid, "drive_folder": "F", "author": "A"}


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [
    "Author A\\Book.m4b", "Author A/Book.m4b", "./Author A/Book.m4b", ".\\Author A\\Book.m4b",
    "/Author A/Book.m4b", PureWindowsPath("Author A") / "Book.m4b", PurePosixPath("Author A/Book.m4b"),
])
def test_posix_key_is_one_spelling_for_every_input(raw):
    assert path_keys.posix_key(raw) == "Author A/Book.m4b"


def test_relative_key_is_the_same_on_both_systems():
    win = path_keys.relative_key(PureWindowsPath(r"X:\lib\Author A\Book.m4b"), PureWindowsPath(r"X:\lib"))
    nix = path_keys.relative_key(PurePosixPath("/library/Author A/Book.m4b"), PurePosixPath("/library"))
    assert win == nix == "Author A/Book.m4b"


def test_a_path_outside_the_root_has_no_key():
    with pytest.raises(ValueError):
        path_keys.relative_key(PurePosixPath("/elsewhere/Book.m4b"), PurePosixPath("/library"))


def test_not_in_matches_old_and_new_keys_and_keeps_the_genuinely_new_one():
    root = PurePosixPath("/library")
    paths = [root / "A/old.m4b", root / "A/new-style.m4b", root / "A/never-seen.m4b"]
    manifest = {"A\\old.m4b": _entry("1"), "A/new-style.m4b": _entry("2")}
    assert path_keys.not_in(paths, root, manifest) == [root / "A/never-seen.m4b"]


def test_case_and_distinct_names_are_not_folded():
    root = PurePosixPath("/library")
    manifest = {"A\\Book.m4b": _entry("1")}
    assert path_keys.not_in([root / "A/book.m4b"], root, manifest) == [root / "A/book.m4b"]


def test_put_replaces_the_old_spelling_instead_of_adding_a_second_entry():
    m = {"A\\Book.m4b": _entry("old")}
    path_keys.put(m, PureWindowsPath("A") / "Book.m4b", _entry("new"))
    assert m == {"A/Book.m4b": _entry("new")}


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------


def test_convert_is_idempotent_and_reversible():
    m = {f"Author {i}\\Book {i}.m4b": _entry(str(i)) for i in range(200)}
    once, changed, merged = path_keys.convert_keys(m)
    assert changed == 200 and merged == []
    twice, changed_again, _ = path_keys.convert_keys(once)
    assert changed_again == 0 and twice == once
    back, _, _ = path_keys.convert_keys(once, to="windows")
    assert back == m


@pytest.mark.parametrize("first,second", [("A\\B.m4b", "A/B.m4b"), ("A/B.m4b", "A\\B.m4b")])
def test_two_spellings_of_one_file_keep_the_entry_with_the_drive_id(first, second):
    out, _, merged = path_keys.convert_keys({first: _entry(""), second: _entry("real")})
    assert out == {"A/B.m4b": _entry("real")} and merged == ["A/B.m4b"]


def test_two_real_spellings_keep_the_later_upload():
    out, _, _ = path_keys.convert_keys({
        "A\\B.m4b": _entry("later", "2026-05-01T00:00:00"),
        "A/B.m4b": _entry("earlier", "2026-01-01T00:00:00"),
    })
    assert out["A/B.m4b"]["drive_file_id"] == "later"


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


@pytest.fixture
def stored(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mig, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    data = {f"Author {i}\\Book {i}.m4b": _entry(str(i)) for i in range(50)}
    path = tmp_path / "upload_manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, data


def test_dry_run_is_the_default_and_writes_nothing(stored, tmp_path, capsys):
    path, data = stored
    before = path.read_bytes()
    assert mig.main([]) == 0
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["upload_manifest.json"]
    assert "50 entries, 50 to rewrite" in capsys.readouterr().out


def test_commit_converts_keeps_a_backup_and_a_second_run_does_nothing(stored, tmp_path):
    path, data = stored
    assert mig.main(["--commit"]) == 0
    now = json.loads(path.read_text(encoding="utf-8"))
    assert set(now) == {k.replace("\\", "/") for k in data}
    assert sorted(e["drive_file_id"] for e in now.values()) == sorted(e["drive_file_id"] for e in data.values())
    backups = list(tmp_path.glob("upload_manifest.json.bak-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text(encoding="utf-8")) == data
    assert mig.main(["--commit"]) == 0
    assert len(list(tmp_path.glob("upload_manifest.json.bak-*"))) == 1, "nothing to do must not rewrite or re-backup"


def test_the_way_back_restores_the_exact_original(stored):
    path, data = stored
    mig.main(["--commit"])
    mig.main(["--to", "windows", "--commit"])
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_it_refuses_an_unreadable_manifest_and_leaves_it_alone(stored):
    path, _ = stored
    path.write_text("{truncated", encoding="utf-8")
    assert mig.main(["--commit"]) == 1
    assert path.read_text(encoding="utf-8") == "{truncated"


def test_it_refuses_while_a_run_holds_the_lock(stored):
    path, data = stored
    with pipeline_lock.acquire("manual"):
        assert mig.main(["--commit"]) == 1
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_a_crash_during_the_write_leaves_the_old_file_whole(stored, monkeypatch):
    path, data = stored

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("app.core.atomic_json.os.replace", boom)
    with pytest.raises(OSError):
        mig.main(["--commit"])
    assert json.loads(path.read_text(encoding="utf-8")) == data


# ---------------------------------------------------------------------------
# The other persisted path key: the chapter tag cache
# ---------------------------------------------------------------------------


def test_tag_cache_writes_relative_keys_and_still_reads_the_old_absolute_one(tmp_path, monkeypatch):
    monkeypatch.setattr(ec, "ROOT_DIR", tmp_path)
    book = tmp_path / "Author A" / "Book.m4b"
    book.parent.mkdir()
    book.write_bytes(b"x")
    st = book.stat()
    monkeypatch.setattr(ec, "read_tags", lambda p: pytest.fail("the file was opened"))
    hit = {"mtime": st.st_mtime, "size": st.st_size, "title": "T", "author": "Author A"}

    assert ec.read_tags_cached(book, {str(book): hit}) == ("T", "Author A")
    assert ec.read_tags_cached(book, {"Author A/Book.m4b": hit}) == ("T", "Author A")

    monkeypatch.setattr(ec, "read_tags", lambda p: ("T", "Author A"))
    cache: dict = {}
    ec.read_tags_cached(book, cache)
    assert list(cache) == ["Author A/Book.m4b"]


def test_rebasing_the_tag_cache_only_touches_keys_under_the_named_folder():
    cache = {r"X:\Lib\Author A\B.m4b": 1, "Author C/D.m4b": 2, r"Y:\other\E.m4b": 3}
    out, n = mig.rebase_cache(cache, "x:\\lib")
    assert n == 1
    assert out == {"Author A/B.m4b": 1, "Author C/D.m4b": 2, r"Y:\other\E.m4b": 3}


def test_the_readers_outside_the_pipeline_accept_both_spellings():
    from app.tools import missing_purchases_report as mpr

    assert mpr.path_key("A\\B.m4b") == mpr.path_key("A/B.m4b")
    assert isinstance(mpr.manifest_path(), Path)


# ---------------------------------------------------------------------------
# A copy that changes Unicode form or case looks new: the read-only check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("on_disk,listed", [
    ("Caf" + chr(233) + ".m4b", []),
    ("Cafe" + chr(0x301) + ".m4b", ["Author/Cafe" + chr(0x301) + ".m4b"]),
    ("CAF" + chr(201) + ".m4b", ["Author/CAF" + chr(201) + ".m4b"]),
    ("Something Else.m4b", []),
])
@pytest.mark.parametrize("key", ["Author/Caf" + chr(233) + ".m4b", "Author" + chr(92) + "Caf" + chr(233) + ".m4b"])
def test_the_check_names_files_that_look_new_only_because_of_form_or_case(on_disk, listed, key):
    from app.core import path_keys

    assert path_keys.near_misses(["Author/" + on_disk], {key: {}}) == listed


def test_the_check_command_reports_and_writes_nothing(tmp_path, monkeypatch, capsys):
    from app.tools import migrate_path_keys as mk

    lib = tmp_path / "lib"
    (lib / "Author").mkdir(parents=True)
    (lib / "Author" / "BOOK.m4b").write_bytes(b"x")
    manifest = tmp_path / "upload_manifest.json"
    manifest.write_text(json.dumps({"Author/Book.m4b": {}}), encoding="utf-8")
    before = manifest.read_bytes()
    monkeypatch.setenv("SYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mk, "ROOT_DIR", lib)
    assert mk.main(["--check-names"]) == 1
    assert "Author/BOOK.m4b" in capsys.readouterr().out
    (lib / "Author" / "BOOK.m4b").rename(lib / "Author" / "tmp.m4b")
    (lib / "Author" / "tmp.m4b").rename(lib / "Author" / "Book.m4b")
    assert mk.main(["--check-names"]) == 0
    assert manifest.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == ["lib", "upload_manifest.json"]
