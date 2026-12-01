"""app/core/proc_tree.py — a step's timeout ends the whole tree.

The shape that hung STEP 10 (2026-10-25): the started process starts ANOTHER one
that inherits its output and outlives it. Real processes, no mocks. Every sleep
is finite, so a regression is a slow failing test and never a hung suite.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.core import bounded_call, proc_tree
from app.core.pipeline_lock import pid_alive

GRANDCHILD_SECONDS = 40

# parent: start a grandchild that inherits stdout/stderr, record its pid, then
# either wait on it (a shim) or exit at once (an orphaned worker).
PARENT = (
    "import subprocess, sys, pathlib\n"
    f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({GRANDCHILD_SECONDS})'])\n"
    "pathlib.Path(sys.argv[1]).write_text(str(g.pid))\n"
    "print('parent output', flush=True)\n"
    "g.wait() if sys.argv[2] == 'wait' else None\n"
)


def _gone(pid: int, within: float = 8.0) -> bool:
    end = time.time() + within
    while time.time() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


def _end(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def test_a_timeout_kills_the_grandchild_and_returns_promptly(tmp_path):
    pid_file = tmp_path / "pid"
    started = time.time()
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        proc_tree.run([sys.executable, "-c", PARENT, str(pid_file), "wait"], timeout=3, text=True)
    elapsed = time.time() - started
    assert elapsed < 3 + proc_tree.REAP_WAIT_S + 5, f"took {elapsed:.1f}s"
    assert "parent output" in exc.value.output, "what it printed before the kill is kept"
    assert _gone(int(pid_file.read_text())), "the grandchild outlived the timeout"


def test_a_lingering_grandchild_does_not_hold_up_a_parent_that_finished(tmp_path):
    """subprocess.run(capture_output=True) waits for the grandchild here even
    though the process it started has exited."""
    pid_file = tmp_path / "pid"
    started = time.time()
    proc = proc_tree.run([sys.executable, "-c", PARENT, str(pid_file), "exit"], timeout=30, text=True)
    elapsed = time.time() - started
    try:
        assert proc.returncode == 0 and "parent output" in proc.stdout
        assert elapsed < GRANDCHILD_SECONDS / 2, f"waited {elapsed:.1f}s for a grandchild"
    finally:
        _end(int(pid_file.read_text()))


def _spawn_and_wait(pid_path):
    g = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({GRANDCHILD_SECONDS})"])
    Path(pid_path).write_text(str(g.pid))
    g.wait()


def test_a_bounded_call_also_ends_the_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(bounded_call, "IN_CHILD", True)
    pid_file = tmp_path / "pid"
    got = bounded_call.call(_spawn_and_wait, str(pid_file), timeout=4, relay=False)
    assert got.timed_out
    assert _gone(int(pid_file.read_text())), "the grandchild outlived the bounded call"


def test_the_ordinary_contract_matches_subprocess_run():
    ok = proc_tree.run(
        [sys.executable, "-c", "import sys; print(chr(233)); print('e', file=sys.stderr)"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
    )
    assert (ok.returncode, ok.stdout.strip(), ok.stderr.strip()) == (0, chr(233), "e")
    assert proc_tree.run([sys.executable, "-c", "raise SystemExit(7)"]).returncode == 7
    assert isinstance(proc_tree.run([sys.executable, "-c", "print(1)"]).stdout, bytes)
    with pytest.raises(OSError):
        proc_tree.run(["no-such-program-anywhere"], timeout=5)


def test_a_child_has_no_stdin_and_git_may_not_prompt():
    code = "import os, sys; print(repr(sys.stdin.read()), os.environ['GIT_TERMINAL_PROMPT'], os.environ['GCM_INTERACTIVE'])"
    out = proc_tree.run([sys.executable, "-c", code], timeout=30, text=True).stdout.split()
    assert out == ["''", "0", "never"]
