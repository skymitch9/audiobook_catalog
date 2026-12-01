"""Run one function in a CHILD process that is killed at a hard deadline.

Why this exists (incident 2026-10-19): Firestore DNS failures began 12:31 and
one call inside a watcher tick never returned. The ``.bat`` launchers append
with ``>>`` and Task Scheduler refuses a new instance while one is running, so
ONE hung call blocked every later tick for hours. Worse, after the owner
allowed a kill, the python process reported ``HasExited: True`` while its
teardown stayed stuck (a pending network I/O) and it STILL held the log file
open — only a reboot released it.

⚠️ WHY A CHILD PROCESS AND NOT A THREAD OR A FUTURE. A thread cannot be
abandoned honestly: ``concurrent.futures`` joins its workers at interpreter
exit, and grpc/httplib2 register their own exit work, so a "timed out" future
still keeps the process alive — the very wedge this module removes. A child
process CAN be abandoned: the parent kills it, stops waiting, and exits.

⚠️ WHY TEMP FILES AND NOT PIPES. ``subprocess.run(timeout=)`` on Windows kills
the child and then calls ``communicate()`` with NO timeout, which waits for the
pipes to close — and a child whose teardown is stuck (the 2026-10-19 shape)
never closes them. Output goes to temp files instead, and the child's stdin is
DEVNULL, so the child never inherits the ``.bat``'s ``>>`` log handle either:
even a zombie child cannot hold the watcher's log open.

Contract: ``fn`` must be a module-level function whose arguments and return
value are JSON-serialisable. The child imports it fresh by module and name, so
it runs exactly the code the parent would have run.

``start()`` is the same without the waiting: the caller looks again later, and the
deadline still holds. ⚠️ The child also ends ITSELF a little after its deadline
(faulthandler, a C thread that needs neither the GIL nor a working interpreter), so
a caller that died or never looked again leaves nothing running.

Tests: ``IN_CHILD = False`` runs ``fn`` in-process (with the same JSON round
trip, so the two modes cannot drift). ``tests/conftest.py`` sets that for every
test, so no test can reach the real network through a child that its
monkeypatches do not reach; the tests that prove the deadline switch it back on.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.config import PROJECT_ROOT
from app.core import proc_tree

IN_CHILD = True

# The one line in the child's stdout that carries the result. Everything else
# the child prints is relayed to the parent's stdout (i.e. its log).
RESULT_MARKER = "BOUNDED_RESULT "

# How long to wait for a KILLED child to be reaped before abandoning it. A
# child stuck in kernel I/O may never be reaped; the parent must not wait on it.
REAP_WAIT_S = proc_tree.REAP_WAIT_S

_CHILD_SRC = (
    "import faulthandler, importlib, json, sys\n"
    "mod_name, fn_name, args_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "faulthandler.dump_traceback_later(float(sys.argv[4]), exit=True)\n"
    "with open(args_path, encoding='utf-8') as fh:\n"
    "    args = json.load(fh)\n"
    "fn = getattr(importlib.import_module(mod_name), fn_name)\n"
    "result = fn(*args['args'], **args['kwargs'])\n"
    "sys.stdout.flush()\n"
    f"print({RESULT_MARKER!r} + json.dumps(result), flush=True)\n"
)


@dataclass(frozen=True)
class BoundedResult:
    """What happened. ``ok`` is True only when the function returned."""

    ok: bool
    value: Any = None
    timed_out: bool = False
    error: str = ""          # one line: why it is not ok
    output: str = ""         # what the child printed (result line removed)


def _relay(text: str) -> None:
    """Pass the child's own prints through to the parent's log, unchanged."""
    text = text.rstrip()
    if text:
        print(text, flush=True)


def _in_process(fn: Callable, args: tuple, kwargs: dict) -> BoundedResult:
    try:
        value = fn(*args, **kwargs)
        return BoundedResult(True, json.loads(json.dumps(value)))
    except Exception as e:  # same shape a child crash reports
        return BoundedResult(False, error=f"{type(e).__name__}: {e}")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _module_name(fn: Callable) -> str:
    """The importable name of ``fn``'s module.

    ⚠️ Every watcher runs as ``python -m app.tools.<name>``, so a function
    defined there reports ``__module__ == "__main__"`` — and a child told to
    import ``__main__`` gets its own empty ``-c`` script. The real name is on
    the main module's spec."""
    name = fn.__module__
    if name == "__main__":
        spec = getattr(sys.modules.get("__main__"), "__spec__", None)
        if spec is not None and spec.name:
            return spec.name
    return name


class Pending:
    """A call that was started and not waited for. Never raises, like call()."""

    def __init__(self, result: BoundedResult | None = None):
        self._result = result
        self._proc: subprocess.Popen | None = None
        self._timeout = self._end = 0.0
        self._tmp = Path()
        self._relay = False

    def wait(self, seconds: float | None = None, reap_s: float | None = None) -> BoundedResult | None:
        """The result, after at most ``seconds`` (None: as long as it takes). None
        while it is still running and still has time. Once its deadline has passed
        it is killed here, and that is the result. ``reap_s`` bounds the kill."""
        if self._result is not None:
            return self._result
        left = max(0.0, self._end - time.monotonic())
        try:
            rc = self._proc.wait(timeout=left if seconds is None else min(left, seconds))
            proc_tree.forget(self._proc)
        except subprocess.TimeoutExpired:
            if time.monotonic() < self._end:
                return None
            # The child AND anything it started.
            proc_tree.kill_tree(self._proc, REAP_WAIT_S if reap_s is None else reap_s)
            rc = None
        self._result = _collect(rc, self._tmp, self._timeout, self._relay)
        return self._result


def call(fn: Callable, *args, timeout: float, python: str | None = None,
         relay: bool = True, **kwargs) -> BoundedResult:
    """Run ``fn(*args, **kwargs)`` in a child under ``python`` (default: this
    interpreter) and give up after ``timeout`` seconds. Never raises; never
    blocks past ``timeout + REAP_WAIT_S``.

    ``relay`` prints the child's own output into this process's stdout, so a
    child's log lines land where the tick's lines land.
    """
    pending = start(fn, *args, timeout=timeout, python=python, relay=relay, **kwargs)
    while True:
        got = pending.wait()
        if got is not None:  # a wait can end a hair before its deadline
            return got


def start(fn: Callable, *args, timeout: float, python: str | None = None,
          relay: bool = True, **kwargs) -> Pending:
    """call(), without waiting for the answer."""
    if not IN_CHILD:
        return Pending(_in_process(fn, args, kwargs))

    tmp = Path(tempfile.mkdtemp(prefix="bounded_"))
    args_path, out_path, err_path = tmp / "args.json", tmp / "out.txt", tmp / "err.txt"
    try:
        args_path.write_text(json.dumps({"args": list(args), "kwargs": kwargs}), encoding="utf-8")
    except (TypeError, ValueError) as e:
        return Pending(BoundedResult(False, error=f"arguments are not JSON-serialisable: {e}"))

    cmd = [python or sys.executable, "-c", _CHILD_SRC, _module_name(fn), fn.__name__, str(args_path),
           str(timeout + REAP_WAIT_S)]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        try:
            proc = proc_tree.popen(cmd, cwd=str(PROJECT_ROOT), env=env, stdin=subprocess.DEVNULL,
                                   stdout=out, stderr=err)
        except OSError as e:
            return Pending(BoundedResult(False, error=f"could not start the child: {e}"))
    pending = Pending()
    pending._proc, pending._tmp, pending._relay = proc, tmp, relay
    pending._timeout, pending._end = timeout, time.monotonic() + timeout
    return pending


def _collect(rc: int | None, tmp: Path, timeout: float, relay: bool) -> BoundedResult:
    """What an ended (rc) or killed (None) child left in its folder."""
    stdout, stderr = _read(tmp / "out.txt"), _read(tmp / "err.txt")
    kept = [ln for ln in stdout.splitlines() if not ln.startswith(RESULT_MARKER)]
    output = "\n".join(kept + [ln for ln in stderr.splitlines() if ln.strip()])
    if relay:
        _relay(output)
    _cleanup(tmp)

    if rc is None:
        return BoundedResult(False, timed_out=True, output=output,
                             error=f"no answer after {timeout:g}s — the call was abandoned and its process killed")
    results = [ln[len(RESULT_MARKER):] for ln in stdout.splitlines() if ln.startswith(RESULT_MARKER)]
    if rc != 0 or not results:
        last = (stderr.strip().splitlines() or ["(no output)"])[-1][:300]
        return BoundedResult(False, output=output, error=f"child exited {rc}: {last}")
    try:
        return BoundedResult(True, json.loads(results[-1]), output=output)
    except json.JSONDecodeError as e:
        return BoundedResult(False, output=output, error=f"unreadable result: {e}")


def _cleanup(tmp: Path) -> None:
    """Best effort: a killed-but-unreaped child may still hold the files."""
    for p in tmp.glob("*"):
        try:
            p.unlink()
        except OSError:
            pass
    try:
        tmp.rmdir()
    except OSError:
        pass
