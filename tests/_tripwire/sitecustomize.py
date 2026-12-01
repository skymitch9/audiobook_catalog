"""Python imports this by itself at start, in every process a test starts (see
tests/conftest.py). It does nothing unless the test suite asked for it."""

import os

_log = os.environ.get("OUTSIDE_WORLD_LOG")
if _log:
    import outside_world

    def _report(why, path=_log):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"in a child process: {why}\n")

    outside_world.guard(_report)
