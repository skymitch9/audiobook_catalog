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


@pytest.mark.parametrize("value,expect", [
    ("home", True), (" HOME ", True), ('"home"', True), ("' home '", True), ("home\r", True),
    (None, False), ("", False), ("on", False), ("1", False), ("off", False), ("homes", False), ("hom", False), ('""', False),
])
def test_only_the_word_home_names_it(monkeypatch, value, expect):
    if value is None:
        monkeypatch.delenv("DRIVE_PARITY", raising=False)
    else:
        monkeypatch.setenv("DRIVE_PARITY", value)
    assert run_mode.drive_parity_home() is expect
    if expect:
        assert run_mode.drive_parity_enabled()


@pytest.fixture
def estate(monkeypatch, tmp_path):
    from app.core import pipeline_lock
    from scripts import run_estate_steps

    ran: list[str] = []
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setenv("SYNC_NON_INTERACTIVE", "")
    monkeypatch.setattr(sync, "NON_INTERACTIVE", False)
    monkeypatch.setattr(sync, "pstatus", object())
    monkeypatch.setattr(sync, "_run_drive_parity", lambda *a, **k: ran.append("8"))
    monkeypatch.setattr(sync, "_run_estate_steps", lambda **k: ran.append("9-11"))
    return run_estate_steps, ran


@pytest.mark.parametrize("parity,steps,expect", [
    ("home", "9,10", ["8", "9-11"]), ("home", "off", ["8", "9-11"]),
    (None, "9,10", ["9-11"]), ("on", "9,10", ["9-11"]), ("off", "9,10", ["9-11"]), (None, "off", []),
])
def test_the_daily_job_runs_step_8_only_at_home(estate, monkeypatch, parity, steps, expect):
    runner, ran = estate
    monkeypatch.setenv("ESTATE_STEPS", steps)
    if parity is None:
        monkeypatch.delenv("DRIVE_PARITY", raising=False)
    else:
        monkeypatch.setenv("DRIVE_PARITY", parity)
    assert runner.main() == 0
    assert ran == expect


def test_the_daily_job_says_when_step_8_is_not_its_business(estate, monkeypatch, capsys):
    runner, ran = estate
    monkeypatch.setenv("ESTATE_STEPS", "9,10")
    monkeypatch.setenv("DRIVE_PARITY", "hom")
    assert runner.main() == 0
    assert "[STEP 8] not run here: DRIVE_PARITY is 'hom', not 'home'." in capsys.readouterr().out
    assert ran == ["9-11"]


@pytest.mark.parametrize("state,rc", [("applied", 0), ("in-sync", 0), ("failed", 1), ("skipped", 1), ("estate-unreadable", 1)])
def test_the_daily_job_fails_when_step_8_did_not_reconcile(estate, monkeypatch, capsys, state, rc):
    runner, ran = estate
    monkeypatch.setenv("ESTATE_STEPS", "9,10")
    monkeypatch.setenv("DRIVE_PARITY", "home")
    monkeypatch.setattr(sync, "_run_drive_parity", lambda *a, **k: sync.pstatus.set_summary(driveParityState=state))
    assert runner.main() == rc
    assert ran == ["9-11"]  # the other steps run either way
    assert ("did not reconcile" in capsys.readouterr().out) is bool(rc)


def test_the_daily_job_runs_no_step_8_while_a_run_holds_the_lock(estate, monkeypatch):
    from app.core import pipeline_lock

    runner, ran = estate
    monkeypatch.setenv("ESTATE_STEPS", "9,10")
    monkeypatch.setenv("DRIVE_PARITY", "home")
    with pipeline_lock.acquire("manual"):
        assert runner.main() == 0
    assert ran == []


# The child below is the proof of the script's gate. That the text of the call is in
# the file (test_active_writer) would still hold if the call were behind `if False:`.
@pytest.mark.parametrize("parity,rc", [(None, 5), ("on", 5), ("off", 5), ("home", 0)])
def test_the_script_itself_refuses_a_commit_anywhere_but_home_or_the_writer(tmp_path, parity, rc):
    """Run for real, in a child: another machine is the writer. The main() is cut off
    before it could reach anything."""
    import json
    import os
    import subprocess
    import sys

    record = tmp_path / "active_writer.json"
    record.write_text(json.dumps({"host": "SOMEONE-ELSE", "epoch": 1, "changed_at": "2026-12-01T00:00:00+00:00"}), encoding="utf-8")
    env = dict(os.environ, ACTIVE_WRITER_FILE=str(record), ACTIVE_WRITER_MODE="enforce")
    env["DRIVE_PARITY"] = parity or ""  # set, so that a .env on this machine cannot supply it
    src = (sync.SCRIPTS_DIR / "drive_role_parity.py").read_text(encoding="utf-8")
    tail = src[src.index('if __name__ == "__main__":'):].replace("sys.exit(main())", "sys.exit(0)")
    code = ("import sys\nfrom app.core import active_writer, run_mode\n" + tail)
    got = subprocess.run([sys.executable, "-c", code, "--commit"], env=env, cwd=str(sync.PROJECT_ROOT),
                         capture_output=True, text=True, timeout=60)
    assert got.returncode == rc, got.stderr


def test_the_container_has_it_off_unless_told_otherwise():
    text = (sync.PROJECT_ROOT / "compose.homelab.yml").read_text(encoding="utf-8")
    assert "DRIVE_PARITY: ${DRIVE_PARITY:-off}" in text


def test_the_launcher_says_both_settings_in_the_form_a_space_cannot_spoil_and_pulls_first():
    lines = (sync.SCRIPTS_DIR / "run_estate_steps.bat").read_text(encoding="ascii").splitlines()
    assert 'set "ESTATE_STEPS=9,10,11"' in lines and 'set "DRIVE_PARITY=home"' in lines
    code = [ln for ln in lines if ln and not ln.startswith("rem")]
    pull = next(i for i, ln in enumerate(code) if ln.startswith("git pull --ff-only"))
    run = next(i for i, ln in enumerate(code) if "run_estate_steps.py" in ln)
    assert code[pull + 1] == "if errorlevel 1 (" and "exit /b 3" in "".join(code[pull:run]) and pull < run
    assert code[run + 1] == "exit /b %errorlevel%"
    vbs = (sync.SCRIPTS_DIR / "run_estate_steps_hidden.vbs").read_text(encoding="ascii")
    assert vbs.rstrip().endswith('WScript.Quit shell.Run("""" & batPath & """", 0, True)')


def test_the_settings_are_said_nowhere_else_in_the_repository():
    """In .env they would also open the writer gate for every hand run."""
    example = sync.PROJECT_ROOT / ".env.example"
    if example.exists():
        text = example.read_text(encoding="utf-8")
        assert "DRIVE_PARITY" not in text and "ESTATE_STEPS" not in text
