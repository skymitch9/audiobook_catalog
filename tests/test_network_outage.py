"""A network outage must not hold the pipeline up (2026-12-01).

Two real outages, both on this machine: a server that accepts and never answers,
and a name that does not resolve. The real Firestore and Drive libraries run
against them, in real child processes where production uses one.
"""

from __future__ import annotations

import ast
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime

import pytest

from app import pipeline_status as ps
from app.config import PROJECT_ROOT
from app.core import bounded_call, run_mode
from app.core.pipeline_lock import pid_alive

# Generous for a slow machine, and far below what one write cost before (44 s and
# 58 s, measured). A child needs about 1 s to import the libraries.
DEADLINE = 6.0


@pytest.fixture
def silent_server():
    """Accepts every connection and never answers. Yields (port, connections)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(100)
    conns: list = []

    def accept():
        while True:
            try:
                conns.append(srv.accept()[0])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    yield srv.getsockname()[1], conns
    srv.close()
    for c in conns:
        c.close()


@pytest.fixture
def account(tmp_path, monkeypatch):
    """A service account that belongs to nobody, made now."""
    serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    path = tmp_path / "nobody.json"
    path.write_text(json.dumps({
        "type": "service_account", "project_id": "nobody", "private_key_id": "x", "private_key": pem,
        "client_email": "x@nobody.invalid", "client_id": "1", "token_uri": "http://127.0.0.1:9/token"}))
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", str(path))
    monkeypatch.setattr(bounded_call, "IN_CHILD", True)
    monkeypatch.setattr(ps, "DEADLINE_S", DEADLINE)
    monkeypatch.setattr(ps, "_state", {})
    monkeypatch.setattr(ps, "_last_write", 0.0)
    yield path
    ps._settle(DEADLINE)


@pytest.fixture(params=["server never answers", "name does not resolve"])
def outage(request, silent_server, account, monkeypatch):
    port, conns = silent_server
    hang = request.param == "server never answers"
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", f"127.0.0.1:{port}" if hang else "no-such-host.invalid:8080")
    return conns if hang else None


# ---------------------------------------------------------------------------
# The status writes of a run
# ---------------------------------------------------------------------------


def test_fifty_status_writes_in_an_outage_cost_seconds_and_never_raise(outage):
    took = []

    def timed(fn, *a, **k):
        t = time.monotonic()
        fn(*a, **k)
        took.append(time.monotonic() - t)

    timed(ps.start_run, "scheduled")
    for i in range(48):
        timed(ps.step, ps.STEPS[i % len(ps.STEPS)][0], f"detail {i}")
        if i == 3:
            time.sleep(DEADLINE)  # an ordinary step: the write in flight runs out of time meanwhile
    timed(ps.finish_run)
    most = ps.WAIT_S + 2 * ps.REAP_S + 2
    assert max(took[:-1]) < most, "a write in the middle of a run"
    assert took[-1] < DEADLINE + 2 * ps.REAP_S + 2, "the last one"
    assert sum(took) < DEADLINE * 3 + 10, f"all fifty took {sum(took):.0f}s"
    if outage is not None:
        assert outage, "the write really reached the silent server"


def test_after_a_failure_nothing_is_tried_until_the_back_off_is_over(account, monkeypatch):
    started = []
    monkeypatch.setattr(bounded_call, "start", lambda *a, **k: started.append(a) or bounded_call.Pending(
        bounded_call.BoundedResult(False, error="down")))
    ps.start_run("scheduled")
    for i in range(20):
        ps.step_detail("sort", str(i))
    assert len(started) == 1
    monkeypatch.setattr(ps, "_down_until", time.monotonic() - 1)
    ps.step_detail("sort", "again")
    assert len(started) == 2, "tried again once the time is up"
    ps.step_detail("sort", "and failed again")
    assert len(started) == 2
    ps.finish_run()
    assert len(started) == 3, "the end of a run is always tried"
    assert [d[0] for d in started[-1][1]] == ["pipeline_status", "pipeline_runs"]


def _slow_write(docs):
    time.sleep(2.5)
    return "ok"


def test_a_slow_write_is_not_waited_for(account, monkeypatch):
    monkeypatch.setattr(ps, "_write_docs", _slow_write)
    t = time.monotonic()
    ps.start_run("scheduled")
    assert time.monotonic() - t < 1.5
    t = time.monotonic()
    ps.upload_progress("a.m4b", 5, 1, 1)
    monkeypatch.setattr(ps, "_last_write", 0.0)
    ps.upload_progress("a.m4b", 10, 1, 1)
    assert time.monotonic() - t < 0.5, "progress chatter never waits, it is dropped"


def _log_write(docs):
    if docs[0][2].get("stepKey") is None:
        time.sleep(1.0)  # the first is the slowest: started together, they would arrive out of order
    with open(os.environ["STATUS_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps([d[:2] + [d[2].get("state"), d[2].get("stepKey")] for d in docs]) + "\n")
    return "ok"


def test_the_writes_arrive_in_order_and_the_last_one_is_there_when_the_run_ends(account, monkeypatch, tmp_path):
    log = tmp_path / "log"
    monkeypatch.setenv("STATUS_LOG", str(log))
    monkeypatch.setattr(ps, "_write_docs", _log_write)
    ps.start_run("scheduled")
    ps.step("audit")
    ps.step("sort")
    ps.finish_run()
    got = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [g[0][2:] for g in got] == [["running", None], ["running", "audit"], ["running", "sort"], ["success", "sort"]]
    assert [d[0] for d in got[-1]] == ["pipeline_status", "pipeline_runs"]


@pytest.mark.parametrize("broken", [OSError("no process"), ValueError("x"), RuntimeError("x")])
def test_a_write_that_cannot_even_be_started_never_raises(account, monkeypatch, broken):
    def start(*_a, **_k):
        raise broken

    monkeypatch.setattr(bounded_call, "start", start)
    ps.start_run("scheduled")
    ps.step("sort")
    ps.finish_run()
    ps.force_upload_result(True, True, True, "x")
    ps._send([])
    ps.blocked_run("manual", "x")


def test_a_run_with_no_credentials_starts_no_process(monkeypatch):
    monkeypatch.setattr(bounded_call, "IN_CHILD", True)
    monkeypatch.setattr(bounded_call, "start", lambda *a, **k: pytest.fail("started a process"))
    monkeypatch.setattr(ps, "_state", {})
    ps.start_run("scheduled")
    ps.finish_run()
    assert "disabled" in ps.status_note()


def test_the_pipelines_own_process_never_loads_grpc(account, silent_server):
    """What is not there cannot hang at exit. A whole run of status calls."""
    code = (
        "import sys\n"
        "from app import pipeline_status as ps\n"
        "ps.DEADLINE_S = 3\n"
        "print(ps.status_note()); ps.start_run('x'); ps.step('sort'); ps.upload_progress('f', 1, 1, 1)\n"
        "ps.finish_run(); ps.blocked_run('x', 'y')\n"
        "print('LOADED', [m for m in ('grpc', 'firebase_admin', 'google.cloud.firestore') if m in sys.modules])\n"
    )
    env = dict(os.environ, FIRESTORE_EMULATOR_HOST=f"127.0.0.1:{silent_server[0]}", PYTHONIOENCODING="utf-8")
    t = time.monotonic()
    out = subprocess.run([sys.executable, "-c", code], cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True,
                         timeout=60)
    assert "LOADED []" in out.stdout, out.stdout + out.stderr
    assert time.monotonic() - t < 40


def _hang_forever(pid_path):
    with open(pid_path, "w") as fh:
        fh.write(str(os.getpid()))
    time.sleep(600)


def test_a_write_nobody_waits_for_any_more_ends_by_itself(monkeypatch, tmp_path):
    """The run was killed: no finish, no atexit, nobody to enforce the deadline."""
    monkeypatch.setattr(bounded_call, "IN_CHILD", True)
    monkeypatch.setattr(bounded_call, "REAP_WAIT_S", 1)
    pid_path = tmp_path / "pid"
    bounded_call.start(_hang_forever, str(pid_path), timeout=2, relay=False)
    end = time.monotonic() + 20
    while time.monotonic() < end and not (pid_path.exists() and pid_path.read_text()):
        time.sleep(0.1)
    pid = int(pid_path.read_text())
    while time.monotonic() < end and pid_alive(pid):
        time.sleep(0.1)
    assert not pid_alive(pid)


# ---------------------------------------------------------------------------
# "Nobody knows who the writer is" is visible; "it is not me" is silent
# ---------------------------------------------------------------------------


def _refused_run(monkeypatch, tmp_path, record, argv=(), trigger="scheduled"):
    """sync_to_drive.py's own main() with this active-writer record; its exit code."""
    from app.core import pipeline_lock, pipeline_schedule
    from scripts import sync_to_drive as sync

    path = tmp_path / "active_writer.json"
    if record is not None:
        path.write_text(record, encoding="utf-8")
    monkeypatch.setenv("ACTIVE_WRITER_FILE", str(path))
    monkeypatch.setenv("PIPELINE_TRIGGER", trigger)
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(pipeline_schedule, "DEFER_MARKER_PATH", tmp_path / "defer.json")
    monkeypatch.setattr(sync, "_run_pipeline_body", lambda **k: pytest.fail("the run started"))
    monkeypatch.setattr(sync, "_run_rebuild_only_body", lambda **k: pytest.fail("the run started"))
    monkeypatch.setattr(sync, "_run_step_body", lambda *a, **k: pytest.fail("the run started"))
    monkeypatch.setattr(sys, "argv", ["sync_to_drive.py", *argv])
    with pytest.raises(SystemExit) as exc:
        sync.main()
    assert not pipeline_lock.LOCK_PATH.exists()
    return exc.value.code


@pytest.fixture
def sent(monkeypatch):
    docs: list = []
    monkeypatch.setattr(ps, "_write_docs", lambda d: docs.extend(d) or "ok")
    return docs


@pytest.mark.parametrize("argv", [(), ("--upload-only",), ("--rebuild-only",), ("--step", "upload")])
@pytest.mark.parametrize("record", [None, "{half", "[]", "{}"])
def test_a_run_refused_because_nobody_is_named_shows_a_blocked_card(sent, monkeypatch, tmp_path, record, argv):
    assert _refused_run(monkeypatch, tmp_path, record, argv) == run_mode.EXIT_NOT_WRITER
    assert [(d[0], d[1], d[2]["state"]) for d in sent] == [("pipeline_status", "current", "blocked")]
    card = sent[0][2]
    assert card["error"].startswith("Blocked: not the active writer") and "active-writer record" in card["error"]
    assert card["finishedAt"] and card["host"]


@pytest.mark.parametrize("record", ['{"host": "the-server"}', '{"host": "", "released_to": "the-server"}'])
@pytest.mark.parametrize("argv", [(), ("--rebuild-only",), ("--step", "upload")])
def test_a_machine_that_knows_it_is_not_the_writer_leaves_the_card_alone(sent, monkeypatch, tmp_path, record, argv):
    assert _refused_run(monkeypatch, tmp_path, record, argv) == run_mode.EXIT_NOT_WRITER
    assert sent == []


def test_the_blocked_card_cannot_hang_the_refusal(outage, monkeypatch, tmp_path):
    t = time.monotonic()
    assert _refused_run(monkeypatch, tmp_path, None) == run_mode.EXIT_NOT_WRITER
    assert time.monotonic() - t < DEADLINE + 2 * ps.REAP_S + 2
    if outage is not None:
        assert outage, "it did try"


# ---------------------------------------------------------------------------
# Drive
# ---------------------------------------------------------------------------


def test_a_token_refresh_against_a_silent_server_gives_up_and_is_an_outage(silent_server, tmp_path, monkeypatch):
    from google.oauth2.credentials import Credentials

    from scripts import drive_auth

    token = tmp_path / "token.json"
    token.write_text("{}")
    before = token.read_bytes()
    # ⚠️ Built here and not read from the file: from_authorized_user_file ignores the
    # file's token_uri and would ask the real one.
    expired = Credentials("x", refresh_token="x", client_id="x", client_secret="x",
                          token_uri=f"http://127.0.0.1:{silent_server[0]}/token", expiry=datetime(2020, 1, 1))
    monkeypatch.setattr(drive_auth.Credentials, "from_authorized_user_file", lambda *a, **k: expired)
    monkeypatch.setattr(drive_auth, "TOKEN_PATH", token)
    assert 0 < drive_auth.REFRESH_TIMEOUT_S <= 60
    monkeypatch.setattr(drive_auth, "REFRESH_TIMEOUT_S", 2)
    t = time.monotonic()
    with pytest.raises(run_mode.DriveUnavailable):
        drive_auth.get_credentials()
    assert time.monotonic() - t < 15
    assert silent_server[1], "it really reached the silent server"
    assert token.read_bytes() == before


def test_a_drive_call_against_a_silent_server_gives_up(silent_server, monkeypatch):
    from google.oauth2.credentials import Credentials

    from scripts import drive_auth

    assert 0 < drive_auth.HTTP_TIMEOUT_S <= 120
    monkeypatch.setattr(drive_auth, "HTTP_TIMEOUT_S", 2)
    monkeypatch.setattr(drive_auth, "get_credentials", lambda: Credentials("not-a-token"))
    service = drive_auth.build_drive_service()
    request = service.files().list(q="x")
    request.uri = f"http://127.0.0.1:{silent_server[0]}/drive"
    t = time.monotonic()
    with pytest.raises(OSError):
        request.execute()
    assert time.monotonic() - t < 20
    assert silent_server[1], "it really reached the silent server"


# ---------------------------------------------------------------------------
# Every other call a run makes in its own process
# ---------------------------------------------------------------------------

# What sync_to_drive, purchase_audit, drive_poll, fs_watcher, pipeline_watcher and
# the archive import and run in their own process, as opposed to in a subprocess.
MAIN_PROCESS = (
    "scripts/sync_to_drive.py", "scripts/drive_auth.py", "scripts/build_ebook_manifest.py", "scripts/rename_epubs.py",
    "scripts/upload_covers_r2.py", "scripts/upload_ebooks_r2.py", "scripts/publish_ebooks_manifest.py",
    "scripts/publish_docs_snapshot.py", "scripts/archive_audio_r2.py", "scripts/mirror_to_drive.py",
    "scripts/sort_ebooks.py", "app/main.py", "app/metadata.py",
    "app/writers.py", "app/index_push.py", "app/library_link.py", "app/pipeline_status.py",
    "app/tools/audit_new_purchases.py", "app/tools/extract_chapters.py", "app/tools/fetch_content_warnings.py",
    "app/tools/club_books.py", "app/tools/purchase_audit.py", "app/tools/drive_poll.py", "app/tools/fs_watcher.py",
    "app/tools/pipeline_watcher.py", "app/tools/auto_acquire.py", "app/tools/audible_download.py",
    "app/core/pipeline_requests.py", "app/core/pipeline_schedule.py", "app/club_announcements.py",
)
_NEEDS_TIMEOUT = ("requests.get", "requests.post", "requests.put", "requests.request", "urllib.request.urlopen",
                  "urlopen", "proc_tree.run", "bounded_call.call", "bounded_call.start", "socket.create_connection")


def _calls(rel):
    for node in ast.walk(ast.parse((PROJECT_ROOT / rel).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            yield node, ast.unparse(node.func)


@pytest.mark.parametrize("rel", MAIN_PROCESS)
def test_every_network_call_and_every_child_in_the_main_process_has_a_limit(rel):
    bad = [f"{rel}:{node.lineno} {name}" for node, name in _calls(rel)
           if name in _NEEDS_TIMEOUT and "timeout" not in {k.arg for k in node.keywords}]
    assert bad == []


def test_a_firestore_client_is_only_built_where_a_child_runs_it():
    """_client() may be called by the functions the watchers run bounded, by the
    status write, and by the watcher's --status report, which a person runs."""
    found = {}
    for rel in MAIN_PROCESS:
        for node in ast.walk(ast.parse((PROJECT_ROOT / rel).read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef):
                calls = {ast.unparse(c.func) for c in ast.walk(node) if isinstance(c, ast.Call)}
                if calls & {"_client", "_firestore_client", "firestore.client", "firestore.Client"}:
                    found.setdefault(rel, set()).add(node.name)
    assert found == {
        "app/pipeline_status.py": {"_client", "_write_docs"},
        "app/club_announcements.py": {"_firestore_client", "announce_after_build", "main"},
        "app/core/pipeline_requests.py": {"add_request"},
        "app/tools/pipeline_watcher.py": {"claim_request", "main"},
    }


def test_the_s3_clients_say_how_long_they_wait():
    for rel in ("scripts/archive_audio_r2.py", "scripts/upload_ebooks_r2.py", "scripts/publish_docs_snapshot.py"):
        configs = [{k.arg for k in node.keywords} for node, name in _calls(rel) if name in ("BotoConfig", "Config")]
        assert configs and all({"connect_timeout", "read_timeout", "retries"} <= c for c in configs), rel


def test_the_claude_client_says_how_long_it_waits_and_how_often_it_tries():
    """Its own defaults are 10 minutes and two more tries: half an hour per book."""
    clients = {}
    for rel in MAIN_PROCESS:
        for node, name in _calls(rel):
            if name == "anthropic.Anthropic":
                clients[rel] = {k.arg: k.value.value for k in node.keywords if isinstance(k.value, ast.Constant)}
    assert set(clients) == {"app/tools/extract_chapters.py", "app/tools/fetch_content_warnings.py",
                            "scripts/build_ebook_manifest.py"}
    for rel, kw in clients.items():
        assert 0 < kw.get("timeout", 0) <= 300 and kw.get("max_retries") in (0, 1), rel


def test_the_build_announces_in_a_child_with_a_deadline():
    """The build runs inside the sync, which holds the pipeline lock, and the club
    pass reads Firestore with no limit of its own (second Fable review)."""
    tree = ast.parse((PROJECT_ROOT / "app/main.py").read_text(encoding="utf-8"))
    calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call)]
    assert not [c for c in calls if ast.unparse(c.func) == "announce_after_build"]
    bounded = [c for c in calls if ast.unparse(c.func) == "bounded_call.call"
               and c.args and ast.unparse(c.args[0]) == "announce_after_build"]
    assert len(bounded) == 1 and "timeout" in {k.arg for k in bounded[0].keywords}


def test_a_value_that_is_not_json_does_not_cost_the_card(monkeypatch):
    sent = []
    monkeypatch.setattr(ps, "_write_docs", lambda docs: sent.append(docs) or "ok")
    monkeypatch.setattr(ps, "_pending", None)
    monkeypatch.setattr(ps, "_down_until", 0.0)
    ps._send([["c", "d", {"where": PROJECT_ROOT, "when": datetime(2026, 12, 1)}]], last=True)
    assert sent == [[["c", "d", {"where": str(PROJECT_ROOT), "when": "2026-12-01 00:00:00"}]]]
