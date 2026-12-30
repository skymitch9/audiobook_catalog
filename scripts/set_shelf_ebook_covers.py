"""Give every Shelf ebook without a cover the cover the ebook site shows.

Owner, 2026-12-29: "we need 100% covers". Shelf (Audiobookshelf) reads a cover
out of an EPUB by itself but finds none in a PDF: that day 81 of its 399 ebook
entries were blank, all PDFs. The ebook manifest already resolves a cover for
every book, so this copies that answer and never picks a picture of its own.

An entry is matched to its manifest row by FOLDER: 04-ebook-hardlinks.sh on the
Shelf box names it <Author>/<file name without extension>, the same author
folder and file name the manifest row's `path` carries.

* Only blanks are filled. An existing cover, hand-set ones included, is kept,
  except the ones named with --replace "Author/File name" (the weekly cover look).
* Shelf fetches the picture itself from the public covers host, so this must
  run after the covers upload (STEP 5.7). Those object names are hashes, so no
  ebook title reaches a public host.
* A blank entry with no manifest cover is NAMED, never skipped silently.

    python scripts/set_shelf_ebook_covers.py --dry-run
    python scripts/set_shelf_ebook_covers.py

Exit 0 = every blank was filled or named. Exit 1 = a write failed, or the
manifest, the settings or the login did.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import build_shelf_map as shelf  # noqa: E402 — loads .env, owns the Shelf API helpers
from set_author_images import RATE_LIMIT_SECONDS, say  # noqa: E402

MANIFEST: Path = PROJECT_ROOT / "site" / "ebooks.json"
REQUIRED_ENV = ("ABS_BASE_URL", "ABS_USERNAME", "ABS_PASSWORD", "ABS_EBOOK_LIBRARY_ID",
                "ABS_CF_CLIENT_ID", "ABS_CF_CLIENT_SECRET")


def covers_by_folder(rows: List[Dict]) -> Dict[str, str]:
    """`Author/File name` -> cover URL, for every manifest row that has one."""
    return {r["path"].rsplit(".", 1)[0]: r["cover_url"] for r in rows if r.get("cover_url")}


def plan(items: List[Dict], covers: Dict[str, str], replace: FrozenSet[str] = frozenset()) -> Tuple[List[Tuple[str, str, str]], List[str], int]:
    """(to set as (item id, folder, url), blank folders with no cover, already covered)."""
    todo: List[Tuple[str, str, str]] = []
    unmatched: List[str] = []
    had = 0
    for item in items:
        if shelf.is_missing(item):
            continue
        folder = (item.get("relPath") or "").replace("\\", "/")
        if (item.get("media") or {}).get("coverPath") and folder not in replace:
            had += 1
            continue
        if folder in covers:
            todo.append((item["id"], folder, covers[folder]))
        else:
            unmatched.append(folder)
    return sorted(todo, key=lambda t: t[1]), sorted(unmatched), had


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    ap.add_argument("--replace", action="append", default=[], metavar="AUTHOR/FILE NAME",
                    help="also re-set this entry's existing cover (repeatable)")
    args = ap.parse_args(argv)

    missing = [v for v in REQUIRED_ENV if not os.getenv(v)]
    if missing:
        say(f"[ERROR] missing env vars: {', '.join(missing)}")
        return 1
    try:
        covers = covers_by_folder(json.loads(MANIFEST.read_text(encoding="utf-8"))["ebooks"])
    except (OSError, ValueError, KeyError) as e:
        say(f"[ERROR] ebook manifest unreadable: {type(e).__name__}: {e}")
        return 1

    session = shelf.abs_session()
    try:
        session.headers["Authorization"] = f"Bearer {shelf.abs_login(session)}"
        items = shelf.abs_get_library_items(session, os.environ["ABS_EBOOK_LIBRARY_ID"])
    except Exception as e:  # noqa: BLE001 — one named line, not a traceback
        say(f"[ERROR] Shelf could not be read: {type(e).__name__}: {e}")
        return 1
    todo, unmatched, had = plan(items, covers, frozenset(args.replace))
    unknown = sorted(set(args.replace) - {folder for _, folder, _ in todo})
    if unknown:
        say(f"[ERROR] --replace names no Shelf entry with a known cover: {', '.join(unknown)}")
        return 1

    done = failed = 0
    for item_id, folder, url in todo:
        if args.dry_run:
            say(f"  [DRY] {folder}")
            continue
        try:
            resp = session.post(f"{shelf.ABS_BASE_URL.rstrip('/')}/api/items/{item_id}/cover",
                                json={"url": url}, timeout=120)
            problem = "" if resp.status_code == 200 else f"HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as e:  # noqa: BLE001 — one book must not stop the rest
            problem = f"{type(e).__name__}: {e}"
        if problem:
            failed += 1
            say(f"  [FAIL] {folder} — {problem}")
        else:
            done += 1
            say(f"  [SET] {folder}")
        time.sleep(RATE_LIMIT_SECONDS)
    if unmatched:
        say(f"  [WARN] no cover known for {len(unmatched)}: {', '.join(unmatched[:15])}"
            + (" ..." if len(unmatched) > 15 else ""))
    say(f"  {'DRY RUN: would set ' + str(len(todo)) if args.dry_run else 'set ' + str(done)}, "
        f"already covered {had}, no cover known {len(unmatched)}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    from app.core import active_writer

    active_writer.require_cli(unless="--dry-run")
    sys.exit(main())
