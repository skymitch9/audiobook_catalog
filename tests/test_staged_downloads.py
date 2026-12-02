"""A download that waits for the next run is not downloaded again (app/tools/auto_acquire.py)."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from app.tools import audible_download, auto_acquire, license_refused


@pytest.fixture
def staging(tmp_path, monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(audible_download, "DEFAULT_OUT", tmp_path)
    monkeypatch.setattr(license_refused, "STORE", tmp_path / "refused.json")
    monkeypatch.setattr(audible_download, "download_and_convert", lambda asin, *a, **k: called.append(asin) or tmp_path / "new.m4b")
    return tmp_path, called


def book(path, asin=None):
    from mutagen.mp4 import MP4

    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc", "-t", "0.2", "-c:a", "aac", str(path)],
                   check=True, stdin=subprocess.DEVNULL)
    mp4 = MP4(str(path))
    if mp4.tags is None:
        mp4.add_tags()
    if asin is not None:
        mp4.tags["CDEK"] = [asin]
    mp4.save()


def acquire(*asins):
    books = [{"title": f"Book {a}", "asin": a, "profile": "p"} for a in asins]
    return auto_acquire.download_missing([("2026-12-01", b["title"]) for b in books], books)


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg here")


@needs_ffmpeg
def test_a_finished_download_is_left_waiting_and_the_rest_is_downloaded(staging, capsys):
    folder, called = staging
    book(folder / "any name.m4b", "B01")
    assert acquire("B01", "B02") == (["Book B02"], [], [])
    assert called == ["B02"]
    out = capsys.readouterr().out
    assert "STAGED: Book B01 -> any name.m4b" in out
    # what purchase_audit counts: neither a download (it would start a run) nor a failure
    assert not [ln for ln in out.splitlines() if ln.startswith(("DOWNLOADED: Book B01", "FAILED:"))]


@needs_ffmpeg
@pytest.mark.parametrize("asin", [None, "", "  ", "B0"])
def test_a_file_without_this_books_asin_does_not_count(staging, asin):
    folder, called = staging
    book(folder / "Book B01.m4b", asin)
    acquire("B01")
    assert called == ["B01"]


@pytest.mark.parametrize("content", [b"", b"half a file", bytes(3) + b" ftypM4A "])
def test_a_half_written_file_does_not_count_and_stops_nothing(staging, content):
    folder, called = staging
    (folder / "Book B01.m4b").write_bytes(content)
    acquire("B01")
    assert called == ["B01"]


def test_no_staging_folder_yet(staging, monkeypatch):
    folder, called = staging
    monkeypatch.setattr(audible_download, "DEFAULT_OUT", folder / "not-there")
    acquire("B01")
    assert called == ["B01"]


@needs_ffmpeg
def test_a_download_in_a_subfolder_is_not_finished(staging):
    folder, called = staging
    (folder / "_dl_B01").mkdir()
    book(folder / "_dl_B01" / "x.m4b", "B01")
    acquire("B01")
    assert called == ["B01"]
