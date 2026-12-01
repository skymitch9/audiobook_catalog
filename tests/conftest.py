"""Suite-wide safety seams.

⚠️ ``bounded_call`` runs network calls in a CHILD process, and a child imports
the real modules fresh — so a test's monkeypatched Drive/Firestore fakes would
NOT reach it, and a test could quietly talk to the real services. Every test
therefore runs bounded calls in-process unless it explicitly turns the child
back on (``tests/test_bounded_call.py`` does, with functions that never touch
the network). ⚠️ This only makes the monkeypatches REACH the call; it does not
stub anything. A function no test replaced still runs for real in-process, so
each test module must still stub its own network seams (the purchase-audit
``tick`` fixture makes both report-only extras raise if reached).

``DISCORD_WEBHOOK`` is blanked for the same reason: nothing in the suite may
post to Discord, whatever the developer's shell has set.
"""

import pytest

from app.core import bounded_call


@pytest.fixture(autouse=True)
def _bounded_calls_in_process(monkeypatch):
    monkeypatch.setattr(bounded_call, "IN_CHILD", False)
    monkeypatch.setenv("DISCORD_WEBHOOK", "")


@pytest.fixture(autouse=True)
def _status_isolated(tmp_path_factory, monkeypatch):
    """No test finds the real service account (the production checkout has one),
    and one test's failed write must not silence the next test's."""
    from app import pipeline_status

    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", str(tmp_path_factory.getbasetemp() / "no-service-account.json"))
    monkeypatch.setattr(pipeline_status, "_pending", None)
    monkeypatch.setattr(pipeline_status, "_down_until", 0.0)
    monkeypatch.setattr(pipeline_status, "_disabled_reason", None)


@pytest.fixture(autouse=True)
def _library_guard_isolated(tmp_path, monkeypatch):
    """No test may read or write the real machine's library baseline: its mark
    would refuse every three-book test library, and a test's count would become
    the real run's mark. No sentinel is required either; the tests of that rule
    ask for it."""
    from app.core import library_guard

    monkeypatch.setattr(library_guard, "STATE_PATH", tmp_path / "_guard" / "library_guard.json")
    monkeypatch.setattr(library_guard, "CATALOG_CSV", tmp_path / "_guard" / "catalog.csv")
    monkeypatch.setattr(library_guard, "EBOOKS_JSON", tmp_path / "_guard" / "ebooks.json", raising=False)
    monkeypatch.setenv("LIBRARY_SENTINEL", "optional")


@pytest.fixture(autouse=True)
def _this_machine_is_the_writer(tmp_path_factory, monkeypatch):
    """Name this machine in a record of the test's own, so a test that takes the
    lock can, and no test reads or writes the real one. An env var, not an
    attribute: the lock tests start real child processes."""
    import json

    from app.core.host_identity import host_id

    monkeypatch.delenv("ACTIVE_WRITER_MODE", raising=False)
    monkeypatch.delenv("PIPELINE_HOST_ID", raising=False)
    # Not under tmp_path: several tests assert exactly what their folder holds.
    record = tmp_path_factory.mktemp("writer") / "active_writer.json"
    record.write_text(json.dumps({"host": host_id(), "epoch": 1}), encoding="utf-8")
    monkeypatch.setenv("ACTIVE_WRITER_FILE", str(record))


@pytest.fixture(autouse=True)
def _kernel_locks_isolated(tmp_path_factory, monkeypatch):
    """No test may hold, or be stopped by, a lock file of the real machine."""
    from app.core import audible_stage, instance_lock

    folder = tmp_path_factory.mktemp("kernel_locks")
    monkeypatch.setattr(audible_stage, "LOCK_PATH", folder / "audible_acquire.lock")
    monkeypatch.setattr(instance_lock, "PATH", folder / "pipeline_container.lock")
    monkeypatch.setattr(instance_lock, "DOCKER_MARK", folder / "not-in-docker")
    monkeypatch.delenv("PIPELINE_CONTAINER", raising=False)


# ---------------------------------------------------------------------------
# The offline tripwire (2026-11-30, homelab port).
#
# ⚠️ RECORD, then refuse — and fail the test at TEARDOWN if anything was
# recorded. A fake that only raises is not a guard in this repo: almost every
# pipeline step is wrapped in `except Exception`, so the raise is swallowed, the
# step prints one WARN and the test goes green having reached for the cloud.
#
# Watched, in the test process: starting a tool that talks to a cloud account
# (several are logged in on the development machine), a connection or a name lookup
# outside this machine, a gRPC channel to it. In every PYTHON process a test starts,
# at any depth: the same without gRPC (tests/_tripwire/sitecustomize.py).
#
# NOT watched: a process that is not Python, one started with -I, -S or -E or with
# an environment of its own, gRPC inside a child (a child has no service account to
# use), grpc.aio, UDP without connect(), and a child still running at teardown.
# ---------------------------------------------------------------------------
import os  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

TRIPWIRE_DIR = Path(__file__).resolve().parent / "_tripwire"
sys.path.insert(0, str(TRIPWIRE_DIR))
import outside_world as _outside  # noqa: E402

cloud_command = _outside.cloud_command
OutsideWorldTouched = _outside.OutsideWorldTouched


class Touched(list):
    """Everything a test tried to reach. ``collect()`` adds what its children did."""

    def __init__(self, log: Path):
        super().__init__()
        self._log = log

    def collect(self) -> None:
        if self._log.exists():
            self.extend(self._log.read_text(encoding="utf-8").splitlines())
            self._log.write_text("", encoding="utf-8")


@pytest.fixture(autouse=True)
def outside_world(monkeypatch, tmp_path_factory):
    """The list of everything this test tried to reach. Must end empty."""
    log = tmp_path_factory.mktemp("outside") / "children.log"
    touched = Touched(log)
    monkeypatch.setenv("OUTSIDE_WORLD_LOG", str(log))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(p for p in (str(TRIPWIRE_DIR), os.getenv("PYTHONPATH")) if p))
    _outside.guard(touched.append, monkeypatch.setattr)
    _outside.guard_grpc(touched.append, monkeypatch.setattr)
    yield touched
    touched.collect()
    assert not touched, f"this test reached the outside world: {touched}"
