# app/pipeline_status.py
# Publish live pipeline status to Firestore so the admin panel can show what
# the 8-hourly run is doing without anyone sitting at the machine.
#
# Design rules:
#   1. NEVER raise. The pipeline moves audiobooks and deploys a site; a status
#      backend being down, misconfigured or absent must not cost a run. Every
#      public function swallows its own errors and degrades to a no-op.
#   2. No credentials => silent no-op. A fresh clone with no service account
#      behaves exactly as before this module existed.
#   3. Writes are throttled (see MIN_WRITE_INTERVAL_S) because step 4 reports
#      upload progress per chunk and Firestore bills per write.
#   4. NEVER hold a run up (2026-12-01). One write used to take 44 s when the name
#      did not resolve and 58 s when the server did not answer (measured), so an
#      outage added most of an hour to a run; and a Firestore call that never
#      returned is what wedged a watcher on 2026-10-19. So the write happens in a
#      child (app/core/bounded_call.py, whose header says why not a thread), one at
#      a time, not waited for: a write waits only for the one before it, at most
#      WAIT_S. After a failure nothing is tried for BACKOFF_S. The last write of a
#      run is waited for, at most DEADLINE_S, and is tried even then. This process
#      never builds a Firestore client, so it has no gRPC to tear down at exit.
#
# Collections (lane-suffixed to match site/fb-env.js — the /dev/ Pages lane and
# localhost read *_dev, so a dev run never overwrites the prod status card):
#
#   pipeline_status/current   one doc, overwritten — what is happening NOW
#   pipeline_runs/{run_id}    one doc per run — history for the panel
#
# Credentials: a Firebase service-account JSON at scripts/firebase_service_account.json
# (gitignored), or the path in FIREBASE_SERVICE_ACCOUNT. See docs/access/FIREBASE.md.

from __future__ import annotations

import atexit
import json
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT
from app.core import bounded_call
from app.core.host_identity import host_id

# Step 0-6 mirror scripts/sync_to_drive.py run_pipeline(). Kept here so the UI
# can render the whole list greyed out before the run reaches each one.
#
# ⚠️ `link` is STEP 11 and is the only entry here that is not book-shaped: it
# runs on BOTH cycle paths, and the IDLE one matters more, because the drift it
# repairs arrives when the LIBRARY gains books rather than when this machine
# gains an audiobook. See _run_sibling_link()'s header in
# scripts/sync_to_drive.py.
STEPS: list[tuple[str, str]] = [
    ("audit", "Purchase audit"),
    ("drive-pull", "Pull Drive→local"),
    ("sort", "Sort books"),
    ("detect", "Detect new books"),
    ("folders", "Read Drive folders"),
    ("upload", "Upload to Drive"),
    ("catalog", "Rebuild catalog"),
    ("publish", "Commit & deploy"),
    ("link", "Link sibling catalogues"),
]

DEFAULT_KEY_PATH = PROJECT_ROOT / "scripts" / "firebase_service_account.json"
MIN_WRITE_INTERVAL_S = 15.0  # throttle upload-progress chatter (each write is a process)
DEADLINE_S = 20.0  # one write, from starting its process to killing it (a cold start is slow)
WAIT_S = 3.0       # the longest a write in the middle of a run waits for the one before
REAP_S = 2.0       # ... and the longest killing one may take
RPC_S = 8.0        # the write itself, inside the child, with no retry
BACKOFF_S = 300.0  # after a failure

_db: Any = None
_init_tried = False
_run_id: str | None = None
_run_started: str | None = None
_state: dict[str, Any] = {}
_last_write = 0.0
_disabled_reason: str | None = None
_pending: bounded_call.Pending | None = None  # the write in flight
_down_until = 0.0  # monotonic; no write is started before this


def _lane_suffix() -> str:
    """'' for prod, '_dev' for dev runs — mirrors site/fb-env.js col()."""
    return "_dev" if os.getenv("PIPELINE_LANE", "").lower() == "dev" else ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _key_path() -> Path:
    return Path(os.getenv("FIREBASE_SERVICE_ACCOUNT") or DEFAULT_KEY_PATH)


def _client():
    """Lazily build the Firestore client. Returns None if unavailable. ⚠️ Only in a
    bounded child: see rule 4 above."""
    global _db, _init_tried, _disabled_reason
    if _init_tried:
        return _db
    _init_tried = True

    key_path = _key_path()
    if not key_path.exists():
        _disabled_reason = f"no service account at {key_path}"
        return None

    try:
        import firebase_admin
        from firebase_admin import credentials, firestore

        if not firebase_admin._apps:
            firebase_admin.initialize_app(credentials.Certificate(str(key_path)))
        _db = firestore.client()
    except ImportError:
        _disabled_reason = "firebase-admin not installed (pip install firebase-admin)"
    except Exception as e:  # bad key, no network, project mismatch …
        _disabled_reason = f"{type(e).__name__}: {e}"
    return _db


def _write_docs(docs: list) -> str:
    """The Firestore writes themselves, [collection, document, data] each. Runs in
    the bounded child (or, under test, in this process)."""
    db = _client()
    if db is None:
        return f"unavailable ({_disabled_reason})"
    for collection, document, data in docs:
        db.collection(collection).document(document).set(data, retry=None, timeout=RPC_S)
    return "ok"


def _settle(wait_s: float) -> bool:
    """Look at the write in flight; True when there is none any more."""
    global _pending, _down_until, _disabled_reason
    if _pending is None:
        return True
    got = _pending.wait(wait_s, reap_s=REAP_S)
    if got is None:
        return False
    _pending = None
    if not got.ok or got.value != "ok":
        _disabled_reason = got.error or str(got.value)
        _down_until = time.monotonic() + BACKOFF_S
        print(f"  [status] not published: {_disabled_reason[:200]} (next attempt in {BACKOFF_S / 60:g} min)", flush=True)
    return True


def _send(docs: list, *, last: bool = False, wait_s: float = WAIT_S) -> None:
    """Start writing ``docs``; never raises, never takes long (rule 4). A write that
    is not started is not lost: the next one carries the whole, newer state.
    ``last``: nothing follows, so it is tried whatever happened and waited for."""
    global _pending
    try:
        if bounded_call.IN_CHILD and not _key_path().exists():
            return
        if not last and time.monotonic() < _down_until:
            return
        if not _settle(DEADLINE_S if last else wait_s):
            return
        if not last and time.monotonic() < _down_until:
            return
        # A value that is not JSON (a Path, a datetime) must not cost every later card.
        docs = json.loads(json.dumps(docs, default=str))
        _pending = bounded_call.start(_write_docs, docs, timeout=DEADLINE_S, relay=False)
        if last or not bounded_call.IN_CHILD:
            _settle(DEADLINE_S)
    except Exception:
        pass  # never let telemetry break a run


@atexit.register
def _settle_at_exit() -> None:
    try:
        _settle(DEADLINE_S)
    except Exception:
        pass


def _current() -> list:
    return [f"pipeline_status{_lane_suffix()}", "current", _state]


def _history(run_id: str) -> list:
    return [f"pipeline_runs{_lane_suffix()}", run_id, _state]


def _push(force: bool = False, last: bool = False) -> None:
    """Write _state to pipeline_status/current. Throttled unless force."""
    global _last_write
    if not force and (time.time() - _last_write) < MIN_WRITE_INTERVAL_S:
        return
    _last_write = time.time()
    _send([_current()], last=last, wait_s=WAIT_S if force else 0.0)


# --------------------------------------------------------------------------
# Public API — all no-ops when Firestore is unavailable
# --------------------------------------------------------------------------
def start_run(trigger: str = "scheduled") -> str:
    """Begin a run. trigger: 'scheduled' | 'manual' | 'cli' | 'reactive'
    ('reactive' = app/tools/fs_watcher.py fired on a settled library
    change; like every non-scheduled trigger it fails immediately when the
    pipeline lock is held rather than deferring)."""
    global _run_id, _run_started, _state
    try:
        _run_started = _now()
        _run_id = _run_started.replace(":", "").replace("-", "")[:15]
        _state = {
            "runId": _run_id,
            "state": "running",
            "trigger": trigger,
            "startedAt": _run_started,
            "updatedAt": _run_started,
            "host": host_id(),
            "stepIndex": -1,
            "stepKey": None,
            "stepLabel": None,
            "steps": [{"key": k, "label": lbl, "state": "pending", "detail": ""} for k, lbl in STEPS],
            "progress": None,
            "error": None,
            "summary": {},
        }
        _push(force=True)
    except Exception:
        pass
    return _run_id or ""


def step(key: str, detail: str = "") -> None:
    """Mark a step active; everything before it becomes done."""
    try:
        if not _state:
            return
        idx = next((i for i, (k, _) in enumerate(STEPS) if k == key), None)
        if idx is None:
            return
        for i, s in enumerate(_state["steps"]):
            if i < idx and s["state"] in ("pending", "active"):
                s["state"] = "done"
            elif i == idx:
                s["state"] = "active"
                if detail:
                    s["detail"] = detail
        _state.update(
            stepIndex=idx, stepKey=key, stepLabel=STEPS[idx][1],
            progress=None, updatedAt=_now(),
        )
        _push(force=True)
    except Exception:
        pass


def step_detail(key: str, detail: str) -> None:
    """Update a step's one-line detail ('3 sorted', '397 folders cached')."""
    try:
        if not _state:
            return
        for s in _state["steps"]:
            if s["key"] == key:
                s["detail"] = detail
        _state["updatedAt"] = _now()
        _push(force=True)
    except Exception:
        pass


def upload_progress(file_name: str, pct: int, index: int, total: int, size_mb: float = 0.0) -> None:
    """Per-file upload progress. Throttled — safe to call every chunk."""
    try:
        if not _state:
            return
        _state["progress"] = {
            "file": file_name, "pct": int(pct), "index": index,
            "total": total, "sizeMb": round(size_mb, 1),
        }
        _state["updatedAt"] = _now()
        _push()  # throttled
    except Exception:
        pass


def set_summary(**fields: Any) -> None:
    """Accumulate run totals (uploaded, sorted, books, newBooks …)."""
    try:
        if not _state:
            return
        _state.setdefault("summary", {}).update(fields)
        _state["updatedAt"] = _now()
        _push(force=True)
    except Exception:
        pass


# --------------------------------------------------------------------------
# STEP 1b's own verdict — B18, 2026-09-07
#
# ⚠️ THE FALSE AMBER THAT WOULD NOT DIE. heygabi.ai/status's ebook row had to
# answer "should the published manifest have moved?" and nothing said so, so it
# GUESSED — first from wall-clock freshness, then from the run's `trigger`
# string, then from `steps[].publish.state`. Each guess was right about the case
# that prompted it and wrong about the next; the owner reported the same false
# amber THREE separate times.
#
# 2026-08-16 fixed half of it: STEP 1b started recording `ebookManifestAt` +
# `ebookCount`, so a run that DID build a manifest says so. What stayed a guess
# is the other half — **the absence of those fields**, which is four different
# facts wearing one appearance:
#
#     a. 1b ran and the read-back of ebooks.json failed   (a real, quiet fault)
#     b. 1b was skipped by design      (--rebuild-only, a single-step run)
#     c. 1b ran and the BUILD failed                       (a real fault)
#     d. the run predates the 2026-08-16 change
#
# The status page could only tell (b) — the harmless one — from (a) and (c) by
# reading the trigger string, i.e. a CROSS-REPO STRING CONTRACT: rename a
# trigger in `sync_pipeline_8h.bat` or `pipeline_watcher.py` and the row
# silently degrades with no error anywhere.
#
# `ebookManifestState` ends that by STATING the fact. It deliberately mirrors
# `summary.driveParityState`, which the status page already singles out as the
# pattern to copy — *"It is a READ, not an inference … No trigger strings, no
# step-state archaeology, nothing this page could be wrong about on its own."*
#
# ⚠️ A `steps[]` entry for 1b was the other option and was NOT taken. `STEPS`
# above is mirrored BY HAND in five places across two repos (see
# `scripts/sync_to_drive.py`'s STEP_INFO note), so adding a tenth step would be
# a five-file cross-repo change that renumbers every existing index — a much
# larger blast radius than one summary field, for the same information.
EBOOK_MANIFEST_BUILT = "built"
EBOOK_MANIFEST_SKIPPED = "skipped"
EBOOK_MANIFEST_FAILED = "failed"


def ebook_manifest(
    state: str,
    generated_at: str | None = None,
    count: int | None = None,
    detail: str = "",
) -> None:
    """Record what STEP 1b did, so the status page reads it instead of guessing.

    `state` is one of the three constants above:

      built    the manifest was rebuilt this run. `generated_at` is the file's
               OWN `generated_at`, read back from `site/ebooks.json` — never a
               clock reading invented here, because that is the stamp the
               status page compares the published heartbeat against and an
               invented one could differ from it.
      skipped  1b was not run, BY DESIGN (`--rebuild-only`, a single-step run).
               ⚠️ This is the whole point of the field: it turns "no ebook
               fields in the summary" from an ambiguity into a statement.
      failed   1b ran and could not produce a manifest. Previously invisible —
               it looked exactly like `skipped` from the outside.

    ⚠️ `built` WITHOUT a `generated_at` is legitimate and must stay
    representable: the build can succeed while reading the file back fails.
    That is case (a) above, and saying "it ran, but I cannot tell you when" is
    strictly more than the page could know before.

    ⚠️ This says the manifest was BUILT, never PUBLISHED. The gap between the
    two is the 2026-08-16 bug (publish gated on `uploaded_count > 0`, so a
    quiet run built a manifest the site never received). The page needs this
    field AND the published heartbeat; do not let a later change treat `built`
    alone as "the site is up to date".

    Never raises — `set_summary` force-pushes and swallows its own errors.
    """
    fields: dict[str, Any] = {"ebookManifestState": state}
    if generated_at:
        fields["ebookManifestAt"] = generated_at
    if count is not None:
        fields["ebookCount"] = count
    if detail:
        fields["ebookManifestDetail"] = detail[:300]
    set_summary(**fields)


def finish_run(state: str = "success", error: str | None = None) -> None:
    """Close the run: flip the status doc and append to pipeline_runs history."""
    try:
        if not _state:
            return
        for s in _state["steps"]:
            if s["state"] == "active":
                s["state"] = "done" if state == "success" else "failed"
        # An idle run legitimately stops at step 2. Leaving the rest "pending"
        # on a SUCCESS card reads as though the run stalled, so distinguish
        # "never reached, and that's fine" from "still to come".
        if state != "running":
            for s in _state["steps"]:
                if s["state"] == "pending":
                    s["state"] = "skipped"
        _state.update(
            state=state, error=error, progress=None,
            finishedAt=_now(), updatedAt=_now(),
        )
        if _run_started:
            try:
                started = datetime.fromisoformat(_run_started)
                _state["durationSec"] = round(
                    (datetime.now(timezone.utc) - started).total_seconds()
                )
            except Exception:
                pass
        _send([_current()] + ([_history(_run_id)] if _run_id else []), last=True)
    except Exception:
        pass


def fail_run(exc: BaseException) -> None:
    """Record a crash, including the traceback tail, then close the run."""
    try:
        tail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        finish_run(state="failed", error=tail[:500])
    except Exception:
        pass


# --------------------------------------------------------------------------
# Fine-grained manual step controls (owner ask 2026-08-16, catalog-platform
# /status Operations section: "give us fine control over each part of the
# pipeline in case we need to do part way steps"). See
# scripts/sync_to_drive.py's run_step()/STEP_INFO for the dispatcher this
# backs.
# --------------------------------------------------------------------------
def start_step_run(step_key: str, step_label: str, trigger: str) -> str:
    """Begin a STANDALONE single-step run. Deliberately NOT start_run(): that
    function scaffolds the full 8-entry STEPS list and its companion step()
    marks every entry BEFORE the given index 'done' on the assumption of
    sequential progression through the whole pipeline — true for a full run,
    false for an isolated step. Running 'upload' alone must never make the
    status page claim 'sort' also ran just now. So this scaffolds only the
    ONE step that is actually running, already 'active' (no separate call to
    step() needed). finish_run() itself needs no change: it walks
    _state['steps'] generically by state, not by position, so closing a
    single-step card correctly marks that one step done/failed and leaves
    nothing 'pending' to fall through to 'skipped'."""
    global _run_id, _run_started, _state
    try:
        _run_started = _now()
        _run_id = _run_started.replace(":", "").replace("-", "")[:15]
        _state = {
            "runId": _run_id,
            "state": "running",
            "trigger": trigger,
            "startedAt": _run_started,
            "updatedAt": _run_started,
            "host": host_id(),
            "stepIndex": 0,
            "stepKey": step_key,
            "stepLabel": step_label,
            "steps": [{"key": step_key, "label": step_label, "state": "active", "detail": ""}],
            "progress": None,
            "error": None,
            "summary": {},
        }
        _push(force=True)
    except Exception:
        pass
    return _run_id or ""


def force_upload_result(ok: bool, configured: bool, reachable: bool | None, message: str) -> None:
    """Publish the standalone 'force full upload to the shelf server' result
    (owner ask 2026-08-16; see scripts/sync_to_server.py) to ITS OWN doc,
    `shelf_upload_status/current` — deliberately NOT `pipeline_status/current`.
    That doc is the pipeline's own health signal (the /status page's primary
    'Automated Book Pipeline' row); overwriting it here would make a
    force-upload run masquerade as a pipeline outcome. Same never-raise,
    silent-no-op-without-credentials contract as every other function in this
    module — a status-backend outage must never cost the underlying transfer.
    """
    try:
        state = (
            "not_configured" if not configured
            else "unreachable" if not reachable
            else "success" if ok
            else "failed"
        )
        doc = {
            "ok": ok,
            "state": state,
            "message": message,
            "updatedAt": _now(),
            "host": host_id(),
        }
        _send([[f"shelf_upload_status{_lane_suffix()}", "current", doc]], last=True)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Single-flight lock reporting (2026-08-16, docs/info/ROLES.md §1c/§1d) —
# "a blocked run must FAIL LOUDLY AND VISIBLE, never silently no-op — print
# who holds the lock and since when, and write it to pipeline_status so the
# /status page can show it." These write pipeline_status/current directly
# (self-contained snapshots; they don't go through start_run()/_state since
# no run actually began) and, for the abandon case, a pipeline_runs history
# entry too — a skipped scheduled slot must be as visible in history as a
# failed run, never a silent gap. Same "never raise" contract as the rest of
# this module.
# --------------------------------------------------------------------------
def blocked_run(trigger: str, holder_desc: str) -> None:
    """A run refused to start outright because app/core/pipeline_lock is
    held by someone else. Used by every non-scheduled entry point (manual,
    --rebuild-only, the watcher's manual trigger, fs_watcher's 'reactive'
    trigger) — none of them retry in-process, they fail immediately
    (fs_watcher then retries on its own next tick, holding its pending
    state). See deferral_abandoned() for the scheduled trigger, which
    retries for up to 2h before giving up."""
    global _state
    try:
        now = _now()
        _state = {
            "runId": None,
            "state": "blocked",
            "trigger": trigger,
            "startedAt": now,
            "updatedAt": now,
            "finishedAt": now,
            "host": host_id(),
            "stepIndex": -1,
            "stepKey": None,
            "stepLabel": None,
            "steps": [],
            "progress": None,
            "error": f"Blocked: pipeline lock held by {holder_desc}. Refused to start (trigger={trigger} does not retry).",
            "summary": {},
        }
        _push(force=True, last=True)
    except Exception:
        pass


def blocked_not_writer(trigger: str, why: str) -> None:
    """A run was refused because NOBODY is named as the active writer here (no
    record, or one that cannot be read). Without this it would be quiet: exit 5 in a
    log and the last good run still on the card. ⚠️ Never call it on a machine that
    knows another one is the writer: the card belongs to that one."""
    global _state
    try:
        now = _now()
        _state = {
            "runId": None,
            "state": "blocked",
            "trigger": trigger,
            "startedAt": now,
            "updatedAt": now,
            "finishedAt": now,
            "host": host_id(),
            "stepIndex": -1,
            "stepKey": None,
            "stepLabel": None,
            "steps": [],
            "progress": None,
            "error": f"Blocked: not the active writer. {why}"[:500],
            "summary": {},
        }
        _push(force=True, last=True)
    except Exception:
        pass


def deferring(trigger: str, holder_desc: str, deferring_since: str, attempt: int, note: str = "") -> None:
    """Heartbeat published while the SCHEDULED trigger retries against a
    held lock (app/core/pipeline_schedule.py). Overwrites
    pipeline_status/current on every attempt; no history entry yet — one is
    written only once the deferral resolves, either here-adjacent via
    deferral_abandoned() or by the normal start_run()/finish_run() pair once
    the lock clears and the real run begins."""
    global _state
    try:
        now = _now()
        _state = {
            "runId": None,
            "state": "deferred",
            "trigger": trigger,
            "startedAt": deferring_since,
            "updatedAt": now,
            "finishedAt": None,
            "host": host_id(),
            "stepIndex": -1,
            "stepKey": None,
            "stepLabel": None,
            "steps": [],
            "progress": None,
            "error": f"Deferred (attempt {attempt}): blocked by {holder_desc}. {note}".strip(),
            "summary": {"deferringSince": deferring_since, "attempt": attempt},
        }
        _push(force=True)
    except Exception:
        pass


def deferral_abandoned(trigger: str, holder_desc: str, deferring_since: str, attempts: int, recovered: bool = False) -> None:
    """The 2h defer window elapsed still blocked (or — 'recovered' — a
    crashed deferral's overdue abandonment is being surfaced late by a
    later invocation, so it is never silently lost). Writes BOTH the live
    card and a real pipeline_runs history entry: a skipped scheduled slot
    must be as visible in history as a failed run."""
    global _state
    try:
        now = _now()
        run_id = deferring_since.replace(":", "").replace("-", "")[:15] + "-deferred"
        if recovered:
            prefix = "RECOVERED (an earlier deferral crashed without logging its own abandonment): "
        else:
            prefix = ""
        error = (
            f"{prefix}ABANDONED after {attempts} retr{'y' if attempts == 1 else 'ies'} "
            f"over up to 2h: still blocked by {holder_desc} when the defer window "
            f"elapsed (deferring since {deferring_since}). This scheduled slot was "
            "skipped — the NEXT 8h slot proceeds normally on its original schedule."
        )
        _state = {
            "runId": run_id,
            "state": "skipped",
            "trigger": trigger,
            "startedAt": deferring_since,
            "updatedAt": now,
            "finishedAt": now,
            "host": host_id(),
            "stepIndex": -1,
            "stepKey": None,
            "stepLabel": None,
            "steps": [],
            "progress": None,
            "error": error,
            "summary": {"deferringSince": deferring_since, "attempts": attempts},
        }
        try:
            started = datetime.fromisoformat(deferring_since)
            _state["durationSec"] = round((datetime.now(timezone.utc) - started).total_seconds())
        except Exception:
            pass
        _send([_current(), _history(run_id)], last=True)
    except Exception:
        pass


def status_note() -> str:
    """One line for the console so a silent no-op is visible in the log. Whether
    Firestore answers is only known after the first write, which says so itself."""
    if _key_path().exists():
        return f"[status] publishing to pipeline_status{_lane_suffix()}/current"
    return f"[status] disabled (no service account at {_key_path()})"
