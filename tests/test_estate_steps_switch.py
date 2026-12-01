"""ESTATE_STEPS — STEPS 9, 10 and 11 run on the machine they belong to, or not at
all. The default is what has always happened on Windows."""

from __future__ import annotations

import pytest

from app.core import pipeline_lock, run_mode
from scripts import sync_to_drive as sync


@pytest.fixture
def ran(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(sync, "_publish_docs_snapshot", lambda *a, **k: calls.append("9"))
    monkeypatch.setattr(sync, "_mirror_estate_backups", lambda *a, **k: calls.append("10"))
    monkeypatch.setattr(sync, "_run_sibling_link", lambda *a, **k: calls.append(f"11 mark={k.get('mark_step', True)}"))
    monkeypatch.delenv("ESTATE_STEPS", raising=False)
    return calls


def _on(monkeypatch, system):
    monkeypatch.setattr(run_mode.os, "name", system)


@pytest.mark.parametrize("value,expect", [
    ("on", True), ("1", True), ("YES", True), ("off", False), ("0", False), ("No", False),
])
@pytest.mark.parametrize("system", ["nt", "posix"])
def test_an_explicit_word_wins_on_every_system(monkeypatch, system, value, expect):
    monkeypatch.setenv("ESTATE_STEPS", value)
    _on(monkeypatch, system)
    got = run_mode.estate_steps_enabled()
    monkeypatch.undo()
    assert got is expect


@pytest.mark.parametrize("value", [None, "", "  ", "maybe"])
@pytest.mark.parametrize("system,expect", [("nt", True), ("posix", False)])
def test_unset_or_unreadable_means_on_for_windows_and_off_elsewhere(monkeypatch, value, system, expect):
    monkeypatch.delenv("ESTATE_STEPS", raising=False)
    if value is not None:
        monkeypatch.setenv("ESTATE_STEPS", value)
    _on(monkeypatch, system)
    got = run_mode.estate_steps_enabled()
    monkeypatch.undo()
    assert got is expect


def test_on_runs_all_three_in_order(ran, monkeypatch):
    monkeypatch.setenv("ESTATE_STEPS", "on")
    sync._run_estate_steps()
    sync._run_estate_steps(mark_link_step=False)
    assert ran == ["9", "10", "11 mark=True", "9", "10", "11 mark=False"]


def test_off_runs_none_and_says_so(ran, monkeypatch, capsys):
    monkeypatch.setenv("ESTATE_STEPS", "off")
    sync._run_estate_steps()
    assert ran == []
    assert "estate steps are off" in capsys.readouterr().out


@pytest.mark.parametrize("value,expect", [
    ("9", ["9"]), ("10", ["10"]), ("11", ["11 mark=True"]), ("9,11", ["9", "11 mark=True"]),
    (" 11 , 9 ", ["9", "11 mark=True"]), ("9 10", ["9", "10"]), ("9,10,11", ["9", "10", "11 mark=True"]),
    ("9,9", ["9"]),
])
@pytest.mark.parametrize("system", ["nt", "posix"])
def test_a_list_runs_exactly_its_steps_in_order(ran, monkeypatch, system, value, expect):
    monkeypatch.setenv("ESTATE_STEPS", value)
    _on(monkeypatch, system)
    sync._run_estate_steps()
    monkeypatch.undo()
    assert ran == expect


@pytest.mark.parametrize("value", ["9,12", "9;11", "9-11", "not 10", "9,x", "110", "8", "1 0", "9,,eleven"])
@pytest.mark.parametrize("system", ["nt", "posix"])
def test_a_list_with_anything_unreadable_runs_nothing(monkeypatch, system, value):
    monkeypatch.setenv("ESTATE_STEPS", value)
    _on(monkeypatch, system)
    got = run_mode.estate_steps()
    monkeypatch.undo()
    assert got == frozenset()


def test_a_step_left_out_of_the_list_is_named_in_the_log(ran, monkeypatch, capsys):
    monkeypatch.setenv("ESTATE_STEPS", "9,11")
    sync._run_estate_steps()
    out = capsys.readouterr().out
    assert "[STEP 10] Skipped: it is off on this machine" in out
    assert "[STEP 9] Skipped" not in out and "[STEP 11] Skipped" not in out


@pytest.mark.parametrize("value,expect", [("9,10", []), ("11", ["11 mark=False"])])
def test_the_single_link_step_reads_its_own_number(ran, monkeypatch, value, expect):
    monkeypatch.setattr(sync, "pstatus", sync._NoStatus())
    monkeypatch.setenv("ESTATE_STEPS", value)
    sync._step_link()
    assert ran == expect


def test_the_runner_runs_only_its_list(runner, ran, monkeypatch):
    monkeypatch.setenv("ESTATE_STEPS", "9,10")
    assert runner.main() == 0
    assert ran == ["9", "10"]


def test_the_single_link_step_obeys_the_switch(ran, monkeypatch):
    monkeypatch.setattr(sync, "pstatus", sync._NoStatus())
    monkeypatch.setenv("ESTATE_STEPS", "off")
    sync._step_link()
    assert ran == []
    monkeypatch.setenv("ESTATE_STEPS", "on")
    sync._step_link()
    assert ran == ["11 mark=False"]


def test_both_cycle_paths_go_through_the_switch_and_nothing_else_calls_the_steps():
    """A call site that bypasses _run_estate_steps would run the steps on Linux."""
    src = (sync.SCRIPTS_DIR / "sync_to_drive.py").read_text(encoding="utf-8")
    calls = [ln.strip() for ln in src.splitlines() if not ln.strip().startswith("#")]
    assert sum(c.startswith("_run_estate_steps(") for c in calls) == 2
    assert sum(c.startswith("_publish_docs_snapshot(") for c in calls) == 1
    assert sum(c.startswith("_mirror_estate_backups(") for c in calls) == 1
    # one inside _run_estate_steps, one inside _step_link (which checks first)
    assert sum(c.startswith("_run_sibling_link(") for c in calls) == 2


# ---------------------------------------------------------------------------
# The standalone runner
# ---------------------------------------------------------------------------


@pytest.fixture
def runner(ran, tmp_path, monkeypatch):
    from scripts import run_estate_steps

    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(sync, "NON_INTERACTIVE", False)
    monkeypatch.setenv("SYNC_NON_INTERACTIVE", "")
    monkeypatch.setattr(sync, "pstatus", object())  # would raise if it were used
    return run_estate_steps


def test_the_runner_runs_them_without_touching_the_pipelines_status(runner, ran, monkeypatch):
    monkeypatch.setenv("ESTATE_STEPS", "on")
    assert runner.main() == 0
    assert ran == ["9", "10", "11 mark=False"]
    assert isinstance(sync.pstatus, sync._NoStatus)
    assert sync.pstatus.parity == ""


def test_the_runner_stands_aside_for_a_run_in_flight(runner, ran, monkeypatch, capsys):
    monkeypatch.setenv("ESTATE_STEPS", "on")
    with pipeline_lock.acquire("manual"):
        assert runner.main() == 0
    assert ran == [] and "in flight" in capsys.readouterr().out


@pytest.mark.parametrize("value", [None, "", "  ", "maybe", "of", "none", "nine,ten", "all", "9,12", "8"])
@pytest.mark.parametrize("system", ["nt", "posix"])
def test_the_runner_runs_nothing_unless_it_was_told_plainly(runner, ran, monkeypatch, capsys, value, system):
    """Inside the pipeline an unset value means "as always". Here it must not: one typing
    error in the launcher would run STEP 11 on a machine that was told 9 and 10."""
    monkeypatch.setenv("DRIVE_PARITY", "home")
    monkeypatch.setattr(sync, "_run_drive_parity", lambda *a, **k: ran.append("8"))
    if value is None:
        monkeypatch.delenv("ESTATE_STEPS", raising=False)
    else:
        monkeypatch.setenv("ESTATE_STEPS", value)
    _on(monkeypatch, system)
    got = runner.main()
    monkeypatch.undo()
    assert got == 2 and ran == []
    assert "[REFUSED] ESTATE_STEPS" in capsys.readouterr().out


def test_the_runner_obeys_the_switch(runner, ran, monkeypatch):
    monkeypatch.setenv("ESTATE_STEPS", "off")
    assert runner.main() == 0
    assert ran == []


def test_the_runner_is_non_interactive_by_definition(runner, monkeypatch):
    monkeypatch.setenv("SYNC_NON_INTERACTIVE", "")
    monkeypatch.setenv("ESTATE_STEPS", "on")
    runner.main()
    assert run_mode.non_interactive() and not run_mode.browser_allowed()
