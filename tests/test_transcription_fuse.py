"""Small rules a reviewer found after the rest was tested."""

from __future__ import annotations

import pytest

from app.config import PROJECT_ROOT
from app.tools import transcription_jobs as tj


@pytest.mark.parametrize("length", [1, 100, 135, 136, 150, 199, 200, 400])
def test_a_failed_jobs_key_is_recognised_whatever_the_length_of_the_books_id(length):
    """The key shortens a long id to fit with the 64 characters of the checksum. The fuse
    compares the book part of a real key, so it must be made with a checksum as long."""
    book = "b" * length
    real = tj.job_key(book, "a" * 64)
    assert tj.book_part(tj.job_key(book, "0" * 64)) == tj.book_part(real)
    src = (PROJECT_ROOT / "app" / "tools" / "transcription_jobs.py").read_text(encoding="utf-8")
    assert 'book_part(job_key(i.book_id, "0" * 64)) in failed' in src


def test_the_writer_is_asked_right_before_a_job_is_withdrawn():
    src = (PROJECT_ROOT / "app" / "tools" / "transcription_jobs.py").read_text(encoding="utf-8")
    before = src[:src.index('after = self.client.cancel(job["id"])')].rstrip().splitlines()[-2:]
    assert before[0].strip() == "active_writer.require()" and before[1].strip() == "try:"


def test_the_image_build_refuses_another_library_version():
    text = (PROJECT_ROOT / "worker" / "transcribe" / "Dockerfile").read_text(encoding="utf-8")
    assert "assert faster_whisper.__version__ == '1.2.1'" in text
