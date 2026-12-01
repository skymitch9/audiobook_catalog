"""scripts/drive_auth.py — an unattended run can never open a browser.

Incident 2026-11-30: the network dropped, the token refresh failed, and the 08:00
run sat in run_local_server() until 23:48 holding the lock, with
SYNC_NON_INTERACTIVE=1 set. Every test here replaces the browser flow with a
recorder and asserts it was never reached, instead of trusting a raise: several
callers swallow exceptions.
"""

from __future__ import annotations

import json
import sys

import pytest
from google.auth.exceptions import RefreshError, TransportError

from app.core import pipeline_lock, pipeline_schedule, run_mode
from scripts import drive_auth
from scripts import sync_to_drive as sync

EXPIRED_TOKEN = {
    "token": "x", "refresh_token": "r", "client_id": "c", "client_secret": "s",
    "token_uri": "https://example.invalid/token", "expiry": "2020-01-01T00:00:00Z",
    "scopes": drive_auth.SCOPES,
}


class _Stdin:
    def __init__(self, tty):
        self._tty = tty

    def isatty(self):
        return self._tty


@pytest.fixture
def browser(tmp_path, monkeypatch):
    """Every attempt to open a sign-in page, recorded. Stdin IS a terminal and
    nothing says non-interactive, so only the code under test can refuse."""
    import google_auth_oauthlib.flow as flow

    opened: list[str] = []

    class Recorder:
        @classmethod
        def from_client_secrets_file(cls, *a, **k):
            opened.append("flow created")
            return cls()

        def run_local_server(self, *a, **k):
            opened.append("browser opened")
            raise AssertionError("a browser flow was started")

    monkeypatch.setattr(flow, "InstalledAppFlow", Recorder)
    monkeypatch.setattr(drive_auth, "TOKEN_PATH", tmp_path / "token.json")
    monkeypatch.setattr(drive_auth, "CREDENTIALS_PATH", tmp_path / "credentials.json")
    (tmp_path / "credentials.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("SYNC_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys, "stdin", _Stdin(True))
    return opened


def _expired(monkeypatch, error=None):
    drive_auth.TOKEN_PATH.write_text(json.dumps(EXPIRED_TOKEN), encoding="utf-8")

    def refresh(self, request):
        if error is not None:
            raise error
        self.token = "fresh"
        self.expiry = None

    monkeypatch.setattr(drive_auth.Credentials, "refresh", refresh)


# ---------------------------------------------------------------------------
# get_credentials / build_drive_service: the path every run takes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error", [
    TransportError("getaddrinfo failed"),
    ConnectionError("network is unreachable"),
    TimeoutError("timed out"),
    RefreshError("server error", retryable=True),
])
def test_an_outage_is_unavailable_and_leaves_the_token_alone(browser, monkeypatch, error):
    _expired(monkeypatch, error)
    before = drive_auth.TOKEN_PATH.read_bytes()
    with pytest.raises(run_mode.DriveUnavailable):
        drive_auth.build_drive_service()
    assert drive_auth.TOKEN_PATH.read_bytes() == before
    assert browser == []


def test_a_revoked_sign_in_needs_a_person_even_at_a_terminal(browser, monkeypatch):
    _expired(monkeypatch, RefreshError("invalid_grant: revoked"))
    with pytest.raises(run_mode.DriveReauthRequired, match="drive_auth.py"):
        drive_auth.get_credentials()
    assert browser == []


@pytest.mark.parametrize("token", [None, "{truncated", "{}"])
def test_a_missing_or_broken_token_needs_a_person(browser, token):
    if token is not None:
        drive_auth.TOKEN_PATH.write_text(token, encoding="utf-8")
    with pytest.raises(run_mode.DriveReauthRequired):
        drive_auth.get_credentials()
    assert browser == []


def test_a_good_refresh_is_saved_whole(browser, monkeypatch, tmp_path):
    _expired(monkeypatch)
    assert drive_auth.get_credentials().token == "fresh"
    assert json.loads(drive_auth.TOKEN_PATH.read_text(encoding="utf-8"))["token"] == "fresh"
    assert list(tmp_path.glob("*.tmp")) == []


def test_a_token_that_cannot_be_saved_still_serves_this_run(browser, monkeypatch, tmp_path):
    _expired(monkeypatch)
    before = drive_auth.TOKEN_PATH.read_bytes()

    def busy(*a):
        raise PermissionError("in use")

    monkeypatch.setattr(drive_auth.os, "replace", busy)
    assert drive_auth.get_credentials().token == "fresh"
    assert drive_auth.TOKEN_PATH.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# The one command that may sign in
# ---------------------------------------------------------------------------


def test_the_command_itself_refuses_when_told_nobody_is_there(browser, monkeypatch):
    monkeypatch.setenv("SYNC_NON_INTERACTIVE", "1")
    assert drive_auth.main() == run_mode.EXIT_AUTH
    assert browser == []


def test_the_command_itself_refuses_without_a_terminal(browser, monkeypatch):
    monkeypatch.setattr(sys, "stdin", _Stdin(False))
    assert drive_auth.main() == run_mode.EXIT_AUTH
    assert browser == []


def test_the_command_does_not_sign_in_over_a_mere_outage(browser, monkeypatch):
    _expired(monkeypatch, TransportError("down"))
    assert drive_auth.main() == run_mode.EXIT_AUTH
    assert browser == []


def test_the_command_signs_in_for_a_person_at_a_terminal(browser):
    """The recorder is real: this is the one case that reaches it."""
    with pytest.raises(AssertionError, match="browser flow"):
        drive_auth.main()
    assert browser == ["flow created", "browser opened"]


def test_nothing_else_in_the_repository_can_start_a_browser_flow():
    root = drive_auth.SCRIPTS_DIR.parent
    hits = [
        p.relative_to(root).as_posix()
        for folder in ("app", "scripts")
        for p in (root / folder).rglob("*.py")
        if "run_local_server(" in p.read_text(encoding="utf-8").replace("run_local_server()", "")
    ]
    assert hits == ["scripts/drive_auth.py"]


# ---------------------------------------------------------------------------
# The run itself: distinct exit code, lock released
# ---------------------------------------------------------------------------


class _Status:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*a, **k):
            self.calls.append((name, a, k))
            return ""
        return call


@pytest.fixture
def run(tmp_path, monkeypatch):
    status = _Status()
    monkeypatch.setattr(sync, "pstatus", status)
    monkeypatch.setattr(pipeline_schedule, "pstatus", status)
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(pipeline_schedule, "DEFER_MARKER_PATH", tmp_path / "defer.json")
    return status


@pytest.mark.parametrize("trigger", ["scheduled", "manual", "reactive"])
def test_a_run_whose_drive_sign_in_fails_exits_3_and_releases_the_lock(run, monkeypatch, capsys, trigger):
    held = []

    def body(**_k):
        held.append(pipeline_lock.LOCK_PATH.exists())
        raise run_mode.DriveUnavailable("could not reach Google")

    monkeypatch.setattr(sync, "_run_pipeline_body", body)
    monkeypatch.setenv("PIPELINE_TRIGGER", trigger)
    monkeypatch.setattr(sys, "argv", ["sync_to_drive.py"])
    with pytest.raises(SystemExit) as exc:
        sync.main()
    assert exc.value.code == run_mode.EXIT_AUTH
    assert held == [True] and not pipeline_lock.LOCK_PATH.exists()
    assert [c[0] for c in run.calls].count("fail_run") == 1
    assert "[REFUSED] could not reach Google" in capsys.readouterr().out


def test_the_non_interactive_flag_reaches_everything_this_process_starts(run, monkeypatch):
    monkeypatch.setenv("SYNC_NON_INTERACTIVE", "")
    monkeypatch.setattr(sync, "NON_INTERACTIVE", False)
    monkeypatch.setattr(sync, "run_pipeline", lambda **k: None)
    monkeypatch.setattr(sys, "argv", ["sync_to_drive.py", "--non-interactive"])
    sync.main()
    assert run_mode.non_interactive()
