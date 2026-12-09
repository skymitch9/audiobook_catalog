"""STEP 5.85 — the pipeline rebuilds site/shelf_book_map.json (owner, 2026-12-08:
"Yes, build it"). Until then nothing did: the map went seven weeks stale and
103 catalogue books had no "on the shelf" button."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts import sync_to_drive as sync


def _proc(summary=None, rc=0, extra=""):
    out = extra
    if summary is not None:
        out += "SHELF_MAP_JSON " + json.dumps(summary) + "\n"
    return SimpleNamespace(returncode=rc, stdout=out, stderr="")


@pytest.fixture
def run_with(monkeypatch):
    seen = {}

    def _set(result):
        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(sync.proc_tree, "run", fake_run)
        return seen
    return _set


def test_it_runs_the_script_in_its_guarded_mode(run_with):
    seen = run_with(_proc({"written": False, "refused": False, "reason": "unchanged", "entries": 5, "unmatched": 0}))
    assert sync._run_shelf_map() is False
    assert "--guarded" in seen["cmd"] and "--json-summary" in seen["cmd"]


def test_true_only_when_the_file_was_written(run_with, capsys):
    run_with(_proc({"written": True, "refused": False, "reason": "1115 -> 1218 entries", "entries": 1218, "unmatched": 0}))
    assert sync._run_shelf_map() is True
    assert "1218 entries, 0 unmatched; written (1115 -> 1218 entries)" in capsys.readouterr().out


def test_a_refused_shrink_warns_and_commits_nothing(run_with, capsys):
    run_with(_proc({"written": False, "refused": True, "reason": "REFUSED: the map would shrink", "entries": 600, "unmatched": 618}))
    assert sync._run_shelf_map() is False
    assert "[WARN] REFUSED" in capsys.readouterr().out


@pytest.mark.parametrize("result", [
    _proc(None, rc=1, extra="[ERROR] ABS login failed: 403\n"),
    _proc(None, rc=0, extra="no summary line\n"),
    TimeoutError("300s"),
])
def test_a_failure_warns_and_never_raises(run_with, capsys, result):
    run_with(result)
    assert sync._run_shelf_map() is False
    assert "[WARN] Shelf links map" in capsys.readouterr().out


def test_both_cycle_paths_run_it_and_the_idle_path_commits_on_a_change():
    """Busy path: before STEP 6, so a changed map rides that commit. Idle path:
    the one that matters (the shelf gets a book a cycle AFTER its upload), and
    it must commit when the map changed or the change never ships."""
    src = (sync.SCRIPTS_DIR / "sync_to_drive.py").read_text(encoding="utf-8")
    calls = [ln.strip() for ln in src.splitlines() if not ln.strip().startswith("#")]
    assert calls.count("_run_shelf_map()") == 1          # busy path
    assert calls.count("if _run_shelf_map():") == 1      # idle path
    idle = src[src.index("if _run_shelf_map():"):]
    assert idle.index("_auto_commit_and_push()") < idle.index("_push_pending_commits()")
    busy = src[src.index("\n        _run_shelf_map()\n"):]
    assert "publish_ok = _auto_commit_and_push()" in busy


def test_the_map_is_in_the_pipeline_commit_allowlist():
    src = (sync.SCRIPTS_DIR / "sync_to_drive.py").read_text(encoding="utf-8")
    start = src.index("_ALLOWLIST = [")
    assert '"site/shelf_book_map.json"' in src[start: src.index("]", start)]
