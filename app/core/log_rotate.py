"""Keep a log that only ever grows from filling a disk: one previous file is kept.

The Windows main log reached 166 MB unrotated. Called before the log is opened for a run,
never while one writes. A file that cannot be moved (on Windows: open elsewhere) is left
alone and tried again the next time.
"""

from __future__ import annotations

import os
from pathlib import Path

MAX_BYTES = 20 * 1024 * 1024


def rotate(path: Path, max_bytes: int = MAX_BYTES) -> None:
    try:
        if path.stat().st_size > max_bytes:
            os.replace(path, path.with_suffix(".log.1"))
    except OSError:
        pass
