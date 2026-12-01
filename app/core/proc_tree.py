"""``subprocess.run`` whose timeout ends the WHOLE process tree.

Why this exists (2026-10-25): a pipeline step with ``timeout=1800`` was still
waiting 2.5 hours later. ``subprocess.run`` kills only the process it started,
then reads its pipes to the end with no timeout — and the tools this pipeline
starts are shims (``npx`` -> ``cmd`` -> ``node`` -> a worker). The grandchild is
not killed, it inherited the pipes, so the read never ends and the run keeps the
single-flight lock.

Two changes, both needed:

* **The tree dies, not just the parent.** Windows: the process tree is ended by
  its parent links, then the job object the child was put in is terminated.
  POSIX: the child leads its own session and the whole group gets SIGKILL.
* **No pipes.** Output goes to temp files and stdin is DEVNULL, so even a
  process that cannot be killed has nothing this process waits on. The same
  choice app/core/bounded_call.py made, for the same reason.

Output is decoded as ``subprocess.run`` decodes it: the encoding asked for (else
the locale's), strict unless ``errors`` says otherwise, newlines made ``
``. So a
call site that wants text names both; tests/test_proc_tree.py checks that.

After a timeout the call returns within ``REAP_WAIT_S``, always, by raising
``subprocess.TimeoutExpired`` exactly as ``subprocess.run`` does.

Not covered: a descendant that deliberately leaves the job or session
(CREATE_BREAKAWAY_FROM_JOB, setsid). It is not killed, but it cannot hang the
caller either.
"""

from __future__ import annotations

import io
import os
import signal
import subprocess
import tempfile

# How long to wait for a killed child to be reaped before abandoning it.
REAP_WAIT_S = 10

# Set on every child: git must fail, never ask. A credential prompt on an
# unattended machine is the same hang as a browser.
NO_PROMPT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


class _WinJob:
    """A Windows job object holding one child and everything it starts."""

    def __init__(self, proc: subprocess.Popen):
        import ctypes
        import ctypes.wintypes as wt

        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k.CreateJobObjectW.restype = wt.HANDLE
        self._k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        self._k.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        self._k.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
        self._k.CloseHandle.argtypes = [wt.HANDLE]
        self._job = self._k.CreateJobObjectW(None, None)
        if self._job and not self._k.AssignProcessToJobObject(self._job, int(proc._handle)):
            self.close()

    def terminate(self) -> bool:
        return bool(self._job and self._k.TerminateJobObject(self._job, 1))

    def close(self) -> None:
        if self._job:
            self._k.CloseHandle(self._job)
            self._job = None


def popen(cmd, **kw) -> subprocess.Popen:
    """``subprocess.Popen`` as the head of a tree ``kill_tree`` can end."""
    if os.name != "nt":
        kw.setdefault("start_new_session", True)
    proc = subprocess.Popen(cmd, **kw)
    proc._tree_job = None
    if os.name == "nt":
        try:
            proc._tree_job = _WinJob(proc)
        except (OSError, AttributeError):  # no job: kill_tree still walks the tree
            pass
    return proc


def forget(proc: subprocess.Popen) -> None:
    """Release the job handle of a child that ended by itself."""
    job = getattr(proc, "_tree_job", None)
    if job is not None:
        job.close()


def _kill_windows(proc: subprocess.Popen, wait_s: float) -> None:
    """Both ways, in this order.

    Measured 2026-12-01: the job ALONE left a grandchild running. The likely
    cause, not measured: a venv's python.exe is a launcher that puts the real
    interpreter in its own job with silent breakaway allowed (and the Store Python
    is a packaged app). Walking the parent links first (taskkill /T) gets
    those; the job then gets anything whose parent has already exited, which the
    walk cannot see."""
    try:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=wait_s,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    job = getattr(proc, "_tree_job", None)
    if job is not None:
        job.terminate()


def _kill_posix(proc: subprocess.Popen, _wait_s: float) -> None:
    # The child led its own session (see popen), so its pid IS the group id,
    # even when the child itself has already exited.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def kill_tree(proc: subprocess.Popen, wait_s: float = REAP_WAIT_S) -> None:
    """End the child and its descendants; wait a SHORT time to reap. Never raises."""
    (_kill_windows if os.name == "nt" else _kill_posix)(proc, wait_s)
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=wait_s)
    except subprocess.TimeoutExpired:
        pass
    forget(proc)


def _decoded(raw: bytes, encoding: str | None, errors: str | None) -> str:
    """Bytes as text exactly as subprocess's own pipe reader makes it."""
    return io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, errors=errors).read()


def _input_file(value, decode: bool, encoding: str | None, errors: str | None):
    """What the child reads as stdin: a file, never a pipe (see the header)."""
    fh = tempfile.TemporaryFile()
    if decode:
        text = io.TextIOWrapper(fh, encoding=encoding, errors=errors, write_through=True)
        text.write(value)
        fh = text.detach()
    else:
        fh.write(value)
    fh.seek(0)
    return fh


# What this function decides itself. Passing one on would be a confusing
# TypeError from Popen, or (bufsize) would silently mean nothing.
_OURS = frozenset({"stdin", "stdout", "stderr", "bufsize", "pipesize"})


def run(cmd, *, timeout: float | None = None, capture_output: bool = True, text: bool = False,
        universal_newlines: bool = False, encoding: str | None = None, errors: str | None = None,
        env: dict | None = None, check: bool = False, input=None, **kw) -> subprocess.CompletedProcess:
    """``subprocess.run`` for a step that must end. Output is always captured;
    ``capture_output`` is accepted so a call site reads the same."""
    refused = sorted(_OURS & kw.keys())
    if refused:
        raise TypeError(f"proc_tree.run does not take {', '.join(refused)}: output goes to temp files and stdin "
                        "comes from input= or is empty")
    decode = bool(text or universal_newlines or encoding or errors)
    child_env = dict(os.environ if env is None else env)
    for key, value in NO_PROMPT_ENV.items():
        child_env.setdefault(key, value)

    given = None if input is None else _input_file(input, decode, encoding, errors)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = popen(cmd, stdin=subprocess.DEVNULL if given is None else given, stdout=out, stderr=err,
                         env=child_env, **kw)
        finally:
            if given is not None:
                given.close()
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
        except BaseException:
            kill_tree(proc)
            raise

        def read(fh):
            fh.seek(0)
            raw = fh.read()
            if not decode:
                return raw
            # A timeout must stay a timeout, so its partial output never raises.
            return _decoded(raw, encoding, errors or ("replace" if timed_out else None))

        stdout, stderr = read(out), read(err)
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
    forget(proc)
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
