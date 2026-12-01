"""app/core/atomic_move.py — a book is never in the library half-written."""

from __future__ import annotations

import errno
import os

import pytest

from app.core import atomic_move
from scripts import sync_to_drive as sync


@pytest.fixture
def files(tmp_path):
    src = tmp_path / "downloads" / "Book.m4b"
    src.parent.mkdir()
    src.write_bytes(b"audio" * 1000)
    (tmp_path / "library").mkdir()
    return src, tmp_path / "library" / "Book.m4b"


@pytest.fixture
def two_disks(monkeypatch):
    def rename(a, b):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(atomic_move.os, "rename", rename)


def test_one_disk_is_a_rename(files):
    src, dest = files
    atomic_move.move(src, dest)
    assert dest.read_bytes() == b"audio" * 1000 and not src.exists()


def test_two_disks_copy_under_another_name_then_rename(files, two_disks, monkeypatch):
    src, dest = files
    seen = []
    real = atomic_move.shutil.copy2
    monkeypatch.setattr(atomic_move.shutil, "copy2", lambda a, b: seen.append((os.path.basename(b), dest.exists())) or real(a, b))
    atomic_move.move(src, dest)
    assert seen == [("Book.m4b.moving", False)]
    assert dest.read_bytes() == b"audio" * 1000 and not src.exists()
    assert [p.name for p in dest.parent.iterdir()] == ["Book.m4b"]


def test_a_copy_that_dies_leaves_the_source_and_nothing_in_the_library(files, two_disks, monkeypatch):
    src, dest = files

    def half(a, b):
        with open(b, "wb") as fh:
            fh.write(b"au")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic_move.shutil, "copy2", half)
    with pytest.raises(OSError):
        atomic_move.move(src, dest)
    assert src.read_bytes() == b"audio" * 1000
    assert list(dest.parent.iterdir()) == []


def test_a_short_copy_is_refused(files, two_disks, monkeypatch):
    src, dest = files
    monkeypatch.setattr(atomic_move.shutil, "copy2", lambda a, b: open(b, "wb").close())
    with pytest.raises(OSError, match="same size"):
        atomic_move.move(src, dest)
    assert src.exists() and list(dest.parent.iterdir()) == []


def test_it_never_overwrites(files):
    src, dest = files
    dest.write_bytes(b"already here")
    with pytest.raises(FileExistsError):
        atomic_move.move(src, dest)
    assert dest.read_bytes() == b"already here" and src.exists()


def test_the_leftover_name_is_invisible_to_every_scan():
    from app.core import library_guard
    from app.tools import fs_watcher

    ext = os.path.splitext("Book.m4b" + atomic_move.SUFFIX)[1]
    assert ext not in sync.AUDIOBOOK_EXTS | set(fs_watcher.WATCH_EXTS)
    assert ext not in library_guard.AUDIO_EXTS | library_guard.EBOOK_EXTS


def test_the_sorter_moves_books_this_way(tmp_path, two_disks, monkeypatch):
    lib, inbox = tmp_path / "library", tmp_path / "inbox"
    lib.mkdir()
    inbox.mkdir()
    (inbox / "New.m4b").write_bytes(b"x" * 10)
    monkeypatch.setattr("app.config.ROOT_DIR", lib)
    monkeypatch.setattr(sync, "OPENAUDIBLE_BOOKS_DIR", lib)
    monkeypatch.setattr(sync, "CONTAINER_BOOKS_DIR", inbox)
    monkeypatch.setattr("app.author_names.get_author_name", lambda p: "Somebody")
    moved = sync.sort_books()
    assert moved == [lib / "Somebody" / "New.m4b"] and moved[0].read_bytes() == b"x" * 10
    assert list(inbox.iterdir()) == []
