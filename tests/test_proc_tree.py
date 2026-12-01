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


# ---------------------------------------------------------------------------
# The same answer subprocess.run gives
# ---------------------------------------------------------------------------

BYTES_CHILD = "import sys; sys.stdout.buffer.write(bytes.fromhex(sys.argv[1])); sys.stderr.buffer.write(bytes([101, 13, 10]))"


@pytest.mark.parametrize("kw", [
    dict(text=True), dict(text=True, encoding="utf-8"), dict(encoding="cp1252"), dict(errors="replace"),
    dict(text=True, encoding="utf-8", errors="replace"), dict(text=True, encoding="ascii", errors="backslashreplace"),
    dict(universal_newlines=True), dict(),
])
def test_text_is_decoded_exactly_as_subprocess_run_decodes_it(kw):
    raw = b"a\r\nb\rc\n" + ("caf" + chr(233)).encode("cp1252" if kw.get("encoding") == "cp1252" else "utf-8")
    cmd = [sys.executable, "-c", BYTES_CHILD, raw.hex()]
    want, got = subprocess.run(cmd, capture_output=True, **kw), proc_tree.run(cmd, **kw)
    assert want.returncode == 0
    assert (got.stdout, got.stderr, got.returncode) == (want.stdout, want.stderr, want.returncode)


def test_bytes_the_encoding_cannot_read_are_an_error_and_not_silently_replaced():
    with pytest.raises(UnicodeDecodeError):
        proc_tree.run([sys.executable, "-c", BYTES_CHILD, "ff"], text=True, encoding="utf-8")


def test_a_timeout_is_a_timeout_even_when_the_partial_output_cannot_be_read():
    code = "import sys, time; sys.stdout.buffer.write(bytes([99, 255])); sys.stdout.flush(); time.sleep(30)"
    with pytest.raises(subprocess.TimeoutExpired):
        proc_tree.run([sys.executable, "-c", code], text=True, encoding="utf-8", timeout=3)


def test_check_raises_like_subprocess_run():
    with pytest.raises(subprocess.CalledProcessError) as exc:
        proc_tree.run([sys.executable, "-c", "print('why'); raise SystemExit(3)"], check=True, text=True)
    assert exc.value.returncode == 3 and exc.value.stdout.strip() == "why"
    assert proc_tree.run([sys.executable, "-c", "pass"], check=True).returncode == 0


@pytest.mark.parametrize("kw,value", [(dict(), b"a\x00b"), (dict(text=True, encoding="utf-8"), "line " + chr(233) + "\n")])
def test_input_reaches_the_child(kw, value):
    code = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    cmd = [sys.executable, "-c", code]
    assert proc_tree.run(cmd, input=value, **kw).stdout == subprocess.run(cmd, input=value, capture_output=True, **kw).stdout


@pytest.mark.parametrize("name", ["stdin", "stdout", "stderr", "bufsize"])
def test_an_argument_it_cannot_honour_is_refused_by_name(name):
    with pytest.raises(TypeError, match=name):
        proc_tree.run([sys.executable, "-c", "pass"], **{name: 1})


def test_every_call_that_wants_text_says_how_to_decode_it():
    """The decoding is strict now, as subprocess.run's is. A console code page or
    one odd byte must not turn a push that worked into an exception."""
    import ast

    from app.config import PROJECT_ROOT

    bad = []
    for folder in ("app", "scripts"):
        for path in (PROJECT_ROOT / folder).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "proc_tree.run":
                    names = {k.arg for k in node.keywords}
                    if "text" in names and not {"encoding", "errors"} <= names:
                        bad.append(f"{path.name}:{node.lineno}")
    assert bad == []
