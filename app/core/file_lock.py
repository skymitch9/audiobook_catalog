"""A kernel lock on a file, shared or exclusive, held by an open file object.

Unlike a file whose EXISTENCE is the lock, the kernel drops this one when the
process ends, however it ends. So "held" always means "somebody is alive", even
across containers, where a pid means nothing.

    fh = file_lock.lock(path, exclusive=False)   # raises Busy
    ...
    fh.close()                                   # or the process ends

POSIX: flock. Windows: LockFileEx on one byte far past the end, so the file's
content stays readable. The file object is not inherited by child processes.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

POLL_S = 0.1


class Busy(OSError):
    """Somebody alive holds a lock this one conflicts with."""


def _windows(fh, exclusive: bool | None) -> bool:
    """Lock (or, for None, unlock). False when it conflicts with another holder."""
    import ctypes
    import ctypes.wintypes as wt
    import msvcrt

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD), ("hEvent", wt.HANDLE)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.LockFileEx.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(Overlapped)]
    k.UnlockFileEx.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(Overlapped)]
    where = Overlapped(Offset=0x7FFF0000)
    handle = msvcrt.get_osfhandle(fh.fileno())
    if exclusive is None:
        return bool(k.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(where)))
    if k.LockFileEx(handle, 1 | (2 if exclusive else 0), 0, 1, 0, ctypes.byref(where)):
        return True
    err = ctypes.get_last_error()
    if err in (33, 997):  # ERROR_LOCK_VIOLATION, ERROR_IO_PENDING
        return False
    raise OSError(err, "LockFileEx failed")


def _try(fh, exclusive: bool) -> bool:
    if os.name == "nt":
        return _windows(fh, exclusive)
    import fcntl

    try:
        fcntl.flock(fh.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def lock(path: Path, *, exclusive: bool, wait_s: float = 0.0):
    """The open file that holds the lock; keep it. Raises Busy after ``wait_s``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    end = time.monotonic() + wait_s
    try:
        while not _try(fh, exclusive):
            if time.monotonic() >= end:
                raise Busy(f"{path.name} is locked by another process")
            time.sleep(POLL_S)
    except BaseException:
        fh.close()
        raise
    return fh


def downgrade(fh) -> None:
    """Exclusive to shared. NOT atomic on either system: somebody else may get in
    between, and then this raises Busy and nothing is held."""
    if os.name == "nt":
        _windows(fh, None)
    if not _try(fh, False):
        raise Busy("the lock was lost while it was being shared")
