"""Hourly: rebuild the shelf links map, and publish it only when it changed.

Owner, 2026-12-08 ~23:1x: "yes add the hourly job". Why: STEP 5.85 rebuilds
site/shelf_book_map.json on every 8-hourly sync, but a new book or ebook reaches
the shelf on the shelf's own schedule (Drive -> Skunk's hourly pull -> ABS), so
it could sit for up to ~9 h with no "on the shelf" / "Read on the shelf" link.
This tick closes that gap to about an hour.

It is STEP 5.85 and STEP 6 as they already exist in scripts/sync_to_drive.py,
nothing new: `_run_shelf_map()` (build_shelf_map.py --guarded: writes only when
the entries changed, refuses a shrink over 5%) and, when it wrote,
`_auto_commit_and_push()` (the allowlist commit with the auto-update marker, so
auto-promote carries it to prod by itself).

⚠️ It takes the PIPELINE LOCK and skips the hour when it is held: it must never
commit beside a sync. The scheduler also keeps it in the "acquire" group, so it
never starts while a sync, the purchase audit or a run-now is running.
Exit 0 = fine or nothing to do (a skipped hour included), 1 = the commit/push failed.
"""

from __future__ import annotations

import sys

from app.core import active_writer, pipeline_lock

TRIGGER = "shelf-map"


def main() -> int:
    from scripts import sync_to_drive as sync

    try:
        lock = pipeline_lock.acquire(TRIGGER)
    except pipeline_lock.PipelineLockHeld as held:
        print(f"[shelf-map] skipped: the pipeline lock is held by {held.holder.describe()}; the next hour retries")
        return 0
    except active_writer.NotActiveWriter as e:
        print(f"[shelf-map] skipped: this machine is not the active writer ({e})")
        return 0
    try:
        if not sync._run_shelf_map():
            return 0
        print("[shelf-map] the map changed: committing it (auto-promote takes it to prod)")
        return 0 if sync._auto_commit_and_push() else 1
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
