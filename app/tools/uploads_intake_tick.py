"""Every half hour: books dropped in Drive's !Uploads go into the pipeline's intake.

    python -m app.tools.uploads_intake_tick            # what JOB_UPLOADS_INTAKE says
    python -m app.tools.uploads_intake_tick --shadow   # list only, whatever it says

JOB_UPLOADS_INTAKE = off (default) | shadow | on. The rules are in
app/core/uploads_intake.py; this file only wires them together.

⚠️ The PIPELINE LOCK is taken only when there is something to do, and the tick is
skipped while a run holds it. ⚠️ A run is then ASKED for: the folder watcher takes
this lock for a run that has already ingested the tree, and will not fire.
Exit 0 = fine, nothing to do, or skipped; otherwise the refusal's own code.
"""

from __future__ import annotations

import argparse
import sys

from app.core import active_writer, library_guard, pipeline_lock, pipeline_requests, run_mode
from app.core import uploads_intake as ui

SWITCH = "JOB_UPLOADS_INTAKE"
TRIGGER = "uploads-intake"


def log(line: str) -> None:
    print(f"[uploads-intake] {line}", flush=True)


def build() -> ui.Intake:
    from pathlib import Path

    from app.config import ROOT_DIR
    from scripts import audit_drive_vs_local, sync_to_drive
    from scripts.drive_auth import build_drive_service

    service = build_drive_service()
    ui.check_folder(service, sync_to_drive.DRIVE_PARENT_FOLDER_ID)
    known: dict[str, str] = {}

    def author_ids() -> set[str]:
        if not known:
            known.update(sync_to_drive.fetch_all_drive_folders(service))
        return set(known.values())

    return ui.Intake(service, audit_drive_vs_local.download_file, author_ids,
                     sync_to_drive.ebook_duplicates_dir(Path(ROOT_DIR)), log=log)


def run_on() -> int:
    if pipeline_lock.lock_status()[0] == pipeline_lock.LOCK_HELD:
        log("skipped: a pipeline run is in flight; the next tick retries")
        return 0
    active_writer.require()
    library_guard.check()
    intake = build()
    got = intake.look()
    if not got.fetch and not got.trash:
        intake.note_left()
        return 0
    lock = pipeline_lock.acquire(TRIGGER)
    try:
        intake.note_left()
        taken = intake.act()
    finally:
        lock.release()
    if taken:
        pipeline_requests.request_run(f"{taken} book(s) from the Drive upload folder", source=TRIGGER, log=log)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shadow", action="store_true", help="list what it would do; change nothing")
    mode = "shadow" if ap.parse_args(argv).shadow else run_mode.env_mode(SWITCH)
    try:
        if mode == "shadow":
            intake = build()
            intake.look()
            intake.describe()
            return 0
        if mode == "on":
            return run_on()
    except pipeline_lock.PipelineLockHeld as held:
        log(f"skipped: the pipeline lock is held by {held.holder.describe()}; the next tick retries")
        return 0
    except active_writer.NotActiveWriter as e:
        log(f"skipped: this machine is not the active writer ({e})")
        return 0
    except run_mode.RunRefused as e:
        log(f"REFUSED: {e}")
        return e.exit_code
    log(f"{SWITCH} is off")
    return 0


if __name__ == "__main__":
    sys.exit(main())
