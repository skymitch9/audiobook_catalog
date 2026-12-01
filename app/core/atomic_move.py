"""Move a file into the library so that it is never there half-written.

On one disk a move is a rename and cannot be half done. Across disks — downloads
on an SSD volume, the library on another disk, which is the Linux layout —
``shutil.move`` silently becomes copy-then-delete INTO THE FINAL NAME. A run that
dies during that copy leaves a truncated ``Book.m4b`` in the library, and nothing
downstream can tell: the sorter sees the name and says "already in library", and
once it is old enough STEP 2 uploads it.

Here the copy goes to a ``.moving`` name in the destination folder (an extension
no scan looks at) and is renamed into place only when it is complete and on disk.
The source is removed last, so a kill at any point leaves the source whole.
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path

SUFFIX = ".moving"


def move(src: Path, dest: Path) -> None:
    """Move ``src`` to ``dest`` (which must not exist). Raises OSError."""
    src, dest = Path(src), Path(dest)
    if dest.exists():
        raise FileExistsError(errno.EEXIST, "destination already exists", str(dest))
    try:
        os.rename(src, dest)
        return
    except OSError as e:
        # Windows says EXDEV through winerror 17, which Python maps to EXDEV too.
        if e.errno != errno.EXDEV:
            raise
    part = dest.with_name(dest.name + SUFFIX)
    try:
        shutil.copy2(src, part)
        try:
            with open(part, "rb+") as fh:
                os.fsync(fh.fileno())
        except PermissionError:
            pass  # copied read-only; the size check below still applies
        if part.stat().st_size != src.stat().st_size:
            raise OSError(errno.EIO, "the copy is not the same size as the original", str(part))
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    os.unlink(src)
