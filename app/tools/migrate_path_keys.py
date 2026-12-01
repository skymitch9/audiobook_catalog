"""Convert the stored path keys to the POSIX form (or back). DRY-RUN by default.

Nothing NEEDS this before a Linux run: every reader accepts both spellings
(app/core/path_keys.py). It exists so the conversion can be done once,
deliberately, with a backup, and undone.

    python -m app.tools.migrate_path_keys                   # report only
    python -m app.tools.migrate_path_keys --commit          # convert, with a backup
    python -m app.tools.migrate_path_keys --to windows --commit
                                                            # the way back
    python -m app.tools.migrate_path_keys --check-names     # read-only, after a copy

--check-names lists library files that would look NEW only because a copy changed
the Unicode form or the letter case of their name. Run it on the new machine before
its first run; exit 1 when there are any.

⚠️ Run ``--to windows`` BEFORE putting code older than path_keys back on the
Windows machine: that code only matches backslash keys and would see every
converted book as new.

What it converts:
  * ``upload_manifest.json`` ($SYNC_DATA_DIR, default scripts/);
  * ``output_files/chapter_tag_cache.json`` — only with ``--old-root``, because
    its older keys are ABSOLUTE paths and the folder they were under has to be
    said. Optional: an unmatched entry only costs re-reading that file's tags.

Guarantees: the number of distinct files never drops (checked before writing),
no Drive id is lost, a file already in the wanted form is not rewritten, the
original is copied beside itself first, and the write is atomic. Refuses while a
pipeline run holds the lock, because that run would save its own copy over it.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

from app.config import OUTPUT_DIR, PROJECT_ROOT, ROOT_DIR
from app.core import path_keys, pipeline_lock
from app.core.atomic_json import write_json_atomic


def manifest_path() -> Path:
    return Path(os.getenv("SYNC_DATA_DIR", str(PROJECT_ROOT / "scripts"))) / "upload_manifest.json"


def cache_path() -> Path:
    return OUTPUT_DIR / "chapter_tag_cache.json"


class Refused(Exception):
    """The conversion would lose something, or cannot be done safely now."""


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise Refused(f"{path.name} is unreadable ({e}) - nothing was changed")
    if not isinstance(data, dict):
        raise Refused(f"{path.name} is not a JSON object - nothing was changed")
    return data


def _ids(mapping: dict) -> set:
    return {e.get("drive_file_id") for e in mapping.values() if isinstance(e, dict) and e.get("drive_file_id")}


def plan_manifest(data: dict, to: str) -> tuple[dict, int, list[str]]:
    """The converted manifest, checked: same distinct files, no id lost for a
    file that had only one entry."""
    new, changed, merged = path_keys.convert_keys(data, to=to)
    if path_keys.key_set(new) != path_keys.key_set(data):
        raise Refused("the conversion would change which files are recorded")
    lost = _ids(data) - _ids(new)
    if len(lost) > len(merged):
        raise Refused("the conversion would lose a Drive file id")
    return new, changed, merged


def rebase_cache(cache: dict, old_root: str) -> tuple[dict, int]:
    """Absolute tag-cache keys under ``old_root`` made library-relative."""
    prefix = path_keys.posix_key(old_root).rstrip("/").casefold() + "/"
    out: dict = {}
    changed = 0
    for key, entry in cache.items():
        posix = path_keys.posix_key(key)
        if posix.casefold().startswith(prefix):
            key, changed = posix[len(prefix):], changed + 1
        out.setdefault(key, entry)
    return out, changed


def check_names() -> int:
    """Report only: which files look new because of their name's form or case."""
    root, mpath = Path(ROOT_DIR), manifest_path()
    if not root.is_dir() or not mpath.exists():
        raise Refused("needs the library and the upload history, and one of them is not here")
    keys = [path_keys.relative_key(p, root) for p in root.rglob("*") if p.is_file()]
    found = path_keys.near_misses(keys, _load(mpath))
    print(f"{len(keys)} files, {len(found)} that look new only because of Unicode form or letter case")
    for key in found:
        print(f"  {key}")
    return 1 if found else 0


def _write(path: Path, data: dict, indent: int) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, backup)
    write_json_atomic(path, data, indent=indent, ensure_ascii=False)
    return backup


def run(to: str = "posix", commit: bool = False, old_root: str = "") -> int:
    state, holder = pipeline_lock.lock_status()
    if commit and state == pipeline_lock.LOCK_HELD:
        raise Refused("a pipeline run is in flight ("
                      + (holder.describe() if holder else "unreadable lock") + ") - try again when it ends")

    mpath = manifest_path()
    if not mpath.exists():
        print(f"{mpath.name}: not present - nothing to convert")
    else:
        data = _load(mpath)
        new, changed, merged = plan_manifest(data, to)
        print(f"{mpath.name}: {len(data)} entries, {changed} to rewrite as {to}, "
              f"{len(merged)} duplicate spelling(s) merged, {len(new)} after")
        if changed and commit:
            print(f"  converted; the original is {_write(mpath, new, 2).name}")
        elif changed:
            print("  DRY RUN - nothing written. Re-run with --commit.")

    cpath = cache_path()
    if old_root and to == "posix" and cpath.exists():
        cache = _load(cpath)
        rebased, n = rebase_cache(cache, old_root)
        print(f"{cpath.name}: {len(cache)} entries, {n} to make library-relative")
        if n and commit:
            print(f"  converted; the original is {_write(cpath, rebased, 1).name}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--to", choices=("posix", "windows"), default="posix")
    ap.add_argument("--commit", action="store_true", help="write (default: report only)")
    ap.add_argument("--old-root", default="", help="library folder the absolute tag-cache keys were under")
    ap.add_argument("--check-names", action="store_true", help="report names a copy changed; writes nothing")
    args = ap.parse_args(argv)
    try:
        if args.check_names:
            return check_names()
        return run(args.to, args.commit, args.old_root)
    except Refused as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
