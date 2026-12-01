"""run_estate_steps.py --only 8|9|11: exactly one step, for a container whose own
ESTATE_STEPS and DRIVE_PARITY stay off. No step is run here: each is replaced."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.core import pipeline_lock, run_mode
from scripts import run_estate_steps as runner
from scripts import sync_to_drive as sync

SCRIPT = sync.SCRIPTS_DIR / "run_estate_steps.py"
SETTINGS = [(None, None), ("off", "off"), ("on", "on"), ("9,10,11", "home"), ("10", "home"), ("maybe", "hom"), ("", "")]
UNREADABLE = [["--only"], ["--only", ""], ["--only", "10"], ["--only", "8,9"], ["--only", "9", "10"], ["--only", "9", "--only", "10"],
              ["--only=8"], ["--only=10"], ["--only", " 8"], ["--only", "08"], ["--only", "8.0"], ["--only", "on"], ["--only", "all"],
              ["--only", "12"], ["--only", "1"], ["--only", "٩"], ["--only", "¹¹"], ["--on", "8"], ["8"], ["10"], [""],
              ["--only", "8", "--commit"], ["--help"], ["--ONLY", "8"]]


@pytest.fixture
def ran(monkeypatch, tmp_path):
    """Which steps ran, each saying that it worked unless the test says otherwise. What the
    step's own process environment was at that moment is kept too."""
    calls = SimpleNamespace(steps=[], env=[], access="in-sync", docs=0, link="in-sync")

    def note(step):
        calls.steps.append(step)
        calls.env.append((os.environ.get("ESTATE_STEPS"), os.environ.get("DRIVE_PARITY")))

    def access(*a, **k):
        note("8")
        sync.pstatus.set_summary(driveParityState=calls.access)

    def docs(*a, **k):
        note("9")
        from scripts.publish_docs_snapshot import main

        main([])

    def link(*a, **k):
        note("11")
        assert k["mark_step"] is False
        sync.pstatus.set_summary(siblingLinkState=calls.link)

    from scripts import publish_docs_snapshot

    monkeypatch.setattr(publish_docs_snapshot, "main", lambda argv=None: calls.docs)
    monkeypatch.setattr(sync, "_run_drive_parity", access)
    monkeypatch.setattr(sync, "_publish_docs_snapshot", docs)
    monkeypatch.setattr(sync, "_mirror_estate_backups", lambda *a, **k: note("10"))
    monkeypatch.setattr(sync, "_run_sibling_link", link)
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(sync, "NON_INTERACTIVE", False)
    monkeypatch.setattr(sync, "pstatus", object())
    for name in ("ESTATE_STEPS", "DRIVE_PARITY", "SYNC_NON_INTERACTIVE"):
        monkeypatch.setenv(name, "")  # registered, so that what main() sets is taken back
    return calls


def _settings(monkeypatch, steps, parity):
    for name, value in (("ESTATE_STEPS", steps), ("DRIVE_PARITY", parity)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("step", ["8", "9", "11"])
@pytest.mark.parametrize("steps,parity", SETTINGS)
def test_exactly_that_step_runs_whatever_the_settings_of_the_container_say(ran, monkeypatch, step, steps, parity):
    _settings(monkeypatch, steps, parity)
    assert runner.main(["--only", step]) == 0
    assert ran.steps == [step]


def test_the_settings_are_those_of_that_step_and_of_nothing_else(ran):
    for step in ("8", "9", "11"):
        runner.main(["--only", step])
    assert ran.env == [("off", "home"), ("9", "off"), ("11", "off")]


@pytest.mark.parametrize("argv", UNREADABLE)
@pytest.mark.parametrize("steps,parity", [("off", "off"), ("on", "home")])
def test_anything_unreadable_runs_nothing_and_sets_nothing(ran, monkeypatch, capsys, argv, steps, parity):
    _settings(monkeypatch, steps, parity)
    with pytest.raises(SystemExit) as e:
        runner.main(argv)
    assert e.value.code == 2 and ran.steps == []
    assert "[REFUSED]" in capsys.readouterr().out
    assert (os.environ["ESTATE_STEPS"], os.environ["DRIVE_PARITY"]) == (steps, parity)


def test_step_10_is_in_no_choice():
    assert set(runner.ONLY) == {"8", "9", "11"}
    for steps, _ in runner.ONLY.values():
        assert "10" not in steps and steps in ("off", "9", "11")


@pytest.mark.parametrize("argv", UNREADABLE)
def test_the_real_script_refuses_before_it_imports_anything(argv):
    """In a child whose imports of this repository would end it with another code."""
    code = ("import runpy, sys\n"
            "class No:\n"
            "    def find_spec(self, name, *a):\n"
            "        if name.split('.')[0] in ('app', 'scripts'): sys.exit(99)\n"
            "sys.meta_path.insert(0, No())\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    got = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(SCRIPT), *argv], capture_output=True, text=True, timeout=60)
    assert got.returncode == 2 and "[REFUSED]" in got.stdout, got.stderr


@pytest.mark.parametrize("step", ["8", "9", "11"])
def test_the_settings_are_made_before_anything_is_imported(step):
    """The same child: what it finds in its environment at the first import."""
    code = ("import os, runpy, sys\n"
            "class Look:\n"
            "    def find_spec(self, name, *a):\n"
            "        if name.split('.')[0] in ('app', 'scripts'):\n"
            "            print(os.environ['ESTATE_STEPS'], os.environ['DRIVE_PARITY']); sys.stdout.flush(); os._exit(0)\n"
            "sys.meta_path.insert(0, Look())\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    env = dict(os.environ, ESTATE_STEPS="on", DRIVE_PARITY="on")
    got = subprocess.run([sys.executable, "-c", code, str(SCRIPT), "--only", step], env=env, capture_output=True, text=True, timeout=60)
    assert tuple(got.stdout.split()) == runner.ONLY[step], got.stderr


@pytest.mark.parametrize("step", ["8", "9", "11"])
def test_it_does_nothing_and_says_so_while_a_run_holds_the_lock(ran, capsys, step):
    with pipeline_lock.acquire("manual"):
        assert runner.main(["--only", step]) == 1
        assert pipeline_lock.current_holder().trigger == "manual", "the run's lock is untouched"
    out = capsys.readouterr().out
    assert ran.steps == [] and "in flight" in out
    assert "does these steps itself" not in out, "the container's run does not"


@pytest.mark.parametrize("step", ["8", "9", "11"])
@pytest.mark.parametrize("ends", ["well", "badly"])
def test_it_holds_the_lock_while_it_works_and_lets_go(ran, monkeypatch, step, ends):
    held = []

    def step_itself(*a, **k):
        held.append(pipeline_lock.current_holder().trigger)
        with pytest.raises(pipeline_lock.PipelineLockHeld):
            pipeline_lock.acquire("manual")
        if ends == "badly":
            raise RuntimeError("the step broke")
        return 0

    monkeypatch.setattr(runner, "_run_only", step_itself)
    if ends == "badly":
        with pytest.raises(RuntimeError):
            runner.main(["--only", step])
    else:
        assert runner.main(["--only", step]) == 0
    assert held == [f"estate-step-{step}"] and pipeline_lock.lock_status()[0] == pipeline_lock.LOCK_FREE


def test_a_machine_that_is_not_the_writer_does_nothing(ran, monkeypatch, capsys):
    from app.core import active_writer

    def refuse(*a):
        raise active_writer.NotActiveWriter("another machine writes.")

    monkeypatch.setattr(pipeline_lock, "acquire", refuse)
    assert runner.main(["--only", "9"]) == 1
    assert ran.steps == [] and "[REFUSED]" in capsys.readouterr().out


@pytest.mark.parametrize("step", ["8", "9", "11"])
def test_it_is_non_interactive_and_writes_no_pipeline_status(ran, step):
    runner.main(["--only", step])
    assert run_mode.non_interactive() and sync.NON_INTERACTIVE and isinstance(sync.pstatus, sync._NoStatus)


@pytest.mark.parametrize("state,rc", [("applied", 0), ("in-sync", 0), ("failed", 1), ("skipped", 1), ("fuse-tripped", 1),
                                      ("unknown", 1), ("", 1)])
def test_step_8_that_did_not_reconcile_ends_with_1(ran, capsys, state, rc):
    ran.access = state
    assert runner.main(["--only", "8"]) == rc
    assert ("did not do its work" in capsys.readouterr().out) is bool(rc)


@pytest.mark.parametrize("summary,rc", [
    ({"state": "in-sync"}, 0), ({"state": "in-sync", "estateUnreadable": None, "failed": []}, 0),
    ({"state": "applied", "applied": ["a"]}, 0), ({"state": "in-sync", "estateUnreadable": "no checkout"}, 1),
    ({"state": "applied", "applied": ["a"], "failed": ["b"]}, 1), ({"state": "failed", "failed": ["b"]}, 1),
    ({"state": "fuse-tripped"}, 1), (None, 1),
])
def test_step_8_really_driven_up_to_its_child(ran, monkeypatch, tmp_path, summary, rc):
    """The real STEP 8 with a child that answers: also what it says besides its state."""
    monkeypatch.undo()
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(pipeline_lock.active_writer, "require", lambda: None)  # undone above
    monkeypatch.setattr(sync, "NON_INTERACTIVE", False)
    monkeypatch.setattr(sync, "pstatus", object())
    monkeypatch.setattr(sync, "DRIVE_PARITY_TOKEN", SCRIPT)  # a file that is there
    for name in ("ESTATE_STEPS", "DRIVE_PARITY", "SYNC_NON_INTERACTIVE"):
        monkeypatch.setenv(name, "off")
    seen = []

    def child(cmd, **kw):
        seen.append((cmd[1:], kw["env"]["DRIVE_PARITY"], kw["env"]["ESTATE_STEPS"]))
        out = "" if summary is None else "PARITY_JSON " + json.dumps(summary)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(sync.proc_tree, "run", child)
    real = sync._report_parity_summary
    assert runner.main(["--only", "8"]) == rc
    assert seen == [([str(sync.DRIVE_PARITY_SCRIPT), "--commit", "--apply-to-drive", "--json-summary"], "home", "off")]
    assert sync._report_parity_summary is real


@pytest.mark.parametrize("answer,rc", [(0, 0), (1, 1), (2, 1), (None, 1)])
def test_step_9_that_did_not_publish_ends_with_1(ran, answer, rc):
    ran.docs = answer
    from scripts import publish_docs_snapshot as docs

    real = docs.main
    assert runner.main(["--only", "9"]) == rc
    assert docs.main is real


def test_step_9_whose_publisher_raised_is_not_a_success(ran, monkeypatch):
    """The real step swallows it and prints a warning."""
    from scripts import publish_docs_snapshot as docs

    monkeypatch.setattr(docs, "main", lambda argv=None: 1 / 0)

    def swallowing(*a, **k):
        with pytest.raises(ZeroDivisionError):
            docs.main([])

    monkeypatch.setattr(sync, "_publish_docs_snapshot", swallowing)
    assert runner.main(["--only", "9"]) == 1


def test_the_real_step_9_is_listened_to(ran, monkeypatch):
    """Not only the stand-in above: the function in sync_to_drive looks the publisher up
    at the moment it calls it, which is what listening to it relies on."""
    import inspect

    src = inspect.getsource(sys.modules["scripts.sync_to_drive"]._run_estate_steps)
    assert "_publish_docs_snapshot()" in src
    text = SCRIPT.with_name("sync_to_drive.py").read_text(encoding="utf-8")
    assert "from scripts.publish_docs_snapshot import main as publish_docs_main" in text


@pytest.mark.parametrize("state,rc", [("applied", 0), ("in-sync", 0), ("partial", 1), ("failed", 1), ("skipped", 1), ("", 1)])
def test_step_11_that_did_not_link_ends_with_1(ran, state, rc):
    ran.link = state
    assert runner.main(["--only", "11"]) == rc


@pytest.mark.parametrize("steps,parity,expect", [
    ("9,10,11", "home", ["8", "9", "10", "11"]), ("on", None, ["9", "10", "11"]), ("off", "off", []), ("10", None, ["10"]),
    ("off", "home", ["8"]),
])
@pytest.mark.parametrize("argv", [None, []])
def test_without_an_argument_the_settings_decide_as_before(ran, monkeypatch, steps, parity, expect, argv):
    _settings(monkeypatch, steps, parity)
    ran.docs, ran.link = 1, "failed"  # which change nothing about the answer of this form
    assert runner.main(argv) == 0
    assert ran.steps == expect
    assert (os.environ.get("ESTATE_STEPS"), os.environ.get("DRIVE_PARITY")) == (steps, parity)


@pytest.mark.parametrize("state,rc", [("failed", 1), ("skipped", 1), ("fuse-tripped", 0), ("", 0)])
def test_without_an_argument_step_8_is_judged_as_before(ran, monkeypatch, state, rc):
    _settings(monkeypatch, "9", "home")
    ran.access = state
    assert runner.main() == rc
