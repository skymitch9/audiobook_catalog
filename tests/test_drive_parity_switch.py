"""DRIVE_PARITY — STEP 8 runs where its inputs are, or says plainly that it does not.
The default is on, as it always was."""

from __future__ import annotations

import pytest

from app.core import run_mode
from scripts import sync_to_drive as sync


@pytest.mark.parametrize("value,expect", [
    (None, True), ("", True), ("on", True), ("1", True), ("maybe", True),
    ("off", False), ("0", False), ("No", False), (" OFF ", False), ("false", False),
])
def test_only_a_plain_no_turns_it_off(monkeypatch, value, expect):
    if value is None:
        monkeypatch.delenv("DRIVE_PARITY", raising=False)
    else:
        monkeypatch.setenv("DRIVE_PARITY", value)
    assert run_mode.drive_parity_enabled() is expect


@pytest.fixture
def parity(monkeypatch, tmp_path):
    reports: list[tuple[str, str]] = []
    started: list[list[str]] = []
    token = tmp_path / "token.json"
    token.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sync, "DRIVE_PARITY_TOKEN", token)
    monkeypatch.setattr(sync, "_parity_report", lambda s, d: reports.append((s, d)))

    def run(cmd, **kw):
        started.append(cmd)
        raise OSError("the script was started")

    monkeypatch.setattr(sync.proc_tree, "run", run)
    return reports, started


def test_off_starts_nothing_reports_a_skip_and_says_so(parity, monkeypatch, capsys):
    reports, started = parity
    monkeypatch.setenv("DRIVE_PARITY", "off")
    sync._run_drive_parity()
    assert started == []
    assert reports == [("skipped", "off on this machine (DRIVE_PARITY)")]
    assert "Parity SKIPPED: it is off on this machine" in capsys.readouterr().out


def test_unset_still_runs_it(parity, monkeypatch):
    reports, started = parity
    monkeypatch.delenv("DRIVE_PARITY", raising=False)
    sync._run_drive_parity()
    assert len(started) == 1
    assert reports == [("failed", "could not start: the script was started")]


def test_the_container_has_it_off_unless_told_otherwise():
    text = (sync.PROJECT_ROOT / "compose.homelab.yml").read_text(encoding="utf-8")
    assert "DRIVE_PARITY: ${DRIVE_PARITY:-off}" in text
