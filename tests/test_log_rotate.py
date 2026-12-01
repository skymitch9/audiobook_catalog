"""The pipeline's main log is rotated before a run opens it (app/core/log_rotate.py)."""

from __future__ import annotations

import os

import pytest

from app.config import PROJECT_ROOT
from app.core import log_rotate


def test_a_log_over_the_limit_becomes_the_one_previous_file(tmp_path):
    log, old = tmp_path / "pipeline_8h.log", tmp_path / "pipeline_8h.log.1"
    old.write_text("older")
    log.write_text("x" * 11)
    log_rotate.rotate(log, 10)
    assert not log.exists() and old.read_text() == "x" * 11


@pytest.mark.parametrize("size", [0, 1, 10])
def test_a_log_up_to_the_limit_stays(tmp_path, size):
    log = tmp_path / "pipeline_8h.log"
    log.write_text("x" * size)
    log_rotate.rotate(log, 10)
    assert log.read_text() == "x" * size and not (tmp_path / "pipeline_8h.log.1").exists()


def test_nothing_there_and_a_file_that_cannot_be_moved_are_no_error(tmp_path, monkeypatch):
    log_rotate.rotate(tmp_path / "none.log", 10)
    log = tmp_path / "pipeline_8h.log"
    log.write_text("x" * 11)

    def refuse(*a):
        raise PermissionError("open elsewhere")

    monkeypatch.setattr(os, "replace", refuse)
    log_rotate.rotate(log, 10)
    assert log.read_text() == "x" * 11


@pytest.mark.parametrize("name", ["fs_watcher", "pipeline_watcher"])
def test_every_place_that_opens_the_main_log_rotates_it_first(name):
    lines = [ln.strip() for ln in (PROJECT_ROOT / "app" / "tools" / f"{name}.py").read_text(encoding="utf-8").splitlines()]
    opens = [i for i, ln in enumerate(lines) if ln.startswith("with open(LOG_PATH")]
    assert opens and all("log_rotate.rotate(LOG_PATH)" in lines[i - 2:i] for i in opens)
