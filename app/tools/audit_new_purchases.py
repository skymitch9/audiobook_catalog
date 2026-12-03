"""
Are any recent Audible purchases missing from the local library?

Book sorting into author folders breaks OpenAudible's own file tracking, so
its to-download list is meaningless (it marks nearly everything). This tool
is the replacement: take the newest N purchases from OpenAudible's
books.json, diff them against site/catalog.csv by normalized title, and
report anything we don't actually have. Those (and anything newer) are the
only books worth downloading — everything else would be a dupe.

books.json is found in the first of: $OPENAUDIBLE_DATA_DIR, the Docker
scratch dir (runtime/openaudible), the desktop install
(C:/Users/<user>/OpenAudible).

Usage:
    python -m app.tools.audit_new_purchases            # top 50, report
    python -m app.tools.audit_new_purchases --top 100
Exit code: 0 = library current, 1 = purchases missing locally, 2 = no data.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from app.config import SITE_DIR
from app.core import proc_tree

CATALOG_PATH = SITE_DIR / "catalog.csv"
PROJECT_ROOT = SITE_DIR.parent


# One entry per audible-cli profile (`python -m audible_cli manage profile list`).
# ⚠️ Every name here MUST have an auth file, or every tick prints an export
# failure for it. paige added 2026-09-21 (third household account; export
# measured at 5 rows the day it was registered).
AUDIBLE_PROFILES = ("skylar", "samantha", "paige", "jamie")


def audible_cli_books():
    """FRESH library rows straight from Audible via audible-cli exports for
    every registered profile. Returns [] when no profile works (fall back to
    the container's books.json then). Each row carries the owning profile,
    which the auto-downloader uses directly."""
    books = []
    for prof in AUDIBLE_PROFILES:
        try:
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "lib.tsv"
                r = proc_tree.run(
                    [sys.executable, "-m", "audible_cli", "-P", prof,
                     "library", "export", "--output", str(out)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
                if r.returncode != 0 or not out.exists():
                    print(f"  [audible-cli] export failed for {prof}: {(r.stderr or '')[:150]}")
                    continue
                with open(out, encoding="utf-8", newline="") as f:
                    for row in csv.DictReader(f, delimiter="	"):
                        books.append({
                            "title_short": row.get("title") or "",
                            "title": row.get("title") or "",
                            "author": row.get("authors") or "",
                            "narrator": row.get("narrators") or "",
                            "purchase_date": row.get("purchase_date") or "",
                            "release_date": row.get("release_date") or "",
                            "asin": row.get("asin") or "",
                            "profile": prof,
                            # Product data the converter writes into a new
                            # m4b (app/tools/audible_download.audible_tags).
                            "subtitle": row.get("subtitle") or "",
                            "genres": row.get("genres") or "",
                            "series_title": row.get("series_title") or "",
                            "series_sequence": row.get("series_sequence") or "",
                        })
        except Exception as e:
            print(f"  [audible-cli] export error for {prof}: {e}")
    return books


def books_json_path():
    candidates = []
    env = os.getenv("OPENAUDIBLE_DATA_DIR")
    if env:
        candidates.append(Path(env) / "books.json")
    candidates.append(PROJECT_ROOT / "runtime" / "openaudible" / "books.json")
    candidates.append(Path.home() / "OpenAudible" / "books.json")
    for p in candidates:
        if p.exists():
            return p
    return None


def norm(title):
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def newest_purchases(books, top):
    real = [b for b in books if (b.get("author") or "") != "OpenAudible"]

    def key(b):
        return b.get("purchase_date") or b.get("release_date") or ""

    return sorted(real, key=key, reverse=True)[:top]


def title_matches(n, c):
    """Is one normalized title contained in the other as WHOLE WORDS?

    ⚠️ Was a bare substring test (`n in c or c in n`) until 2026-10-20, and
    that hid real purchases: the book "Bound" matched "Bog Standard Isekai:
    Warbound", and "Mine" matched "The Eminence in Shadow, Vol. 6", so both
    read as owned and never downloaded. Measured over all 1,077 purchases on
    the three profiles: whole-word containment changes exactly 4 verdicts,
    all of them those false matches."""
    a, b = (c, n) if len(c) <= len(n) else (n, c)
    return re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", b) is not None


def _series_index(value):
    """A series position as a float, or None when there is none or it is not one
    number (Audible writes box sets as "1-5")."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _authors_agree(purchase_authors, catalog_author):
    """Do the purchase's authors and the catalog row's author name a common
    person? Whole-word containment of a full name, or a shared surname. Either
    side blank means it cannot be checked, so it does not veto."""
    cat_names = [norm(x) for x in (catalog_author or "").split(",") if norm(x)]
    buy_names = [norm(x) for x in (purchase_authors or "").split(",") if norm(x)]
    if not cat_names or not buy_names:
        return True
    for p in buy_names:
        for c in cat_names:
            if title_matches(p, c) or p.split()[-1] == c.split()[-1]:
                return True
    return False


def _shorter_catalog_title_is_this_book(b, metas):
    """The catalog title is SHORTER than the purchase's and sits inside it: is
    that catalog row really this purchase?

    ⚠️ Whole-word containment alone said yes until 2026-11-25, and that hid
    real purchases. "Portal to Nova Roma: Empire" (book 5) matched the
    catalog's "Portal to Nova Roma" (book 1), and "Fall into You", "Mage
    Tank", "Prey for Me" and five more matched one-word catalog titles by
    other authors. Measured over all 1,139 purchases on the three profiles:
    9 purchases matched only a shorter catalog title; this guard flips the 8
    that were false and keeps "Where the Crawdads Sing: Reese's Book Club".

    Owned only when SOME catalog row with that title has an agreeing author
    and, where both sides carry a series position, the SAME position."""
    want = _series_index(b.get("series_sequence"))
    for m in metas:
        if not _authors_agree(b.get("author"), m.get("author")):
            continue
        have = m.get("index")
        if want is not None and have is not None and want != have:
            continue
        return True
    return False


def _owned_by(b, n, c, catalog_titles):
    """Does catalog title ``c`` account for purchase ``b`` (normalized ``n``)?

    ``catalog_titles`` is what ``load_catalog_titles()`` returns: a dict of
    title -> [{author, index}]. A plain set of titles (older callers and the
    match tests) has no metadata, so the shorter-title guard cannot run and the
    old whole-word rule decides alone."""
    if not title_matches(n, c):
        return False
    if len(c) >= len(n) or not isinstance(catalog_titles, dict):
        return True
    return _shorter_catalog_title_is_this_book(b, catalog_titles.get(c) or [])


def missing_purchase_rows(books, catalog_titles, top=50, skip_asins=()):
    """The library ROWS (asin, profile and all) of recent purchases with no
    local match — the one "is it missing" decision. ``missing_purchases`` is
    this, shaped as (date, title); the daily full-library report needs the
    asin and profile too, and must not grow a second matcher to get them.
    Rows whose ASIN is in skip_asins (titles Audible no longer licenses, see
    app/tools/license_refused.py) are left out: they cannot be downloaded."""
    out = []
    for b in newest_purchases(books, top):
        if b.get("asin") and b.get("asin") in skip_asins:
            continue
        n = norm(b.get("title_short") or b.get("title") or "")
        have = any(_owned_by(b, n, c, catalog_titles) for c in catalog_titles) if n else False
        if not have:
            out.append(b)
    return out


def purchase_date(b):
    return (b.get("purchase_date") or b.get("release_date") or "")[:10]


def missing_purchases(books, catalog_titles, top=50, skip_asins=()):
    """[(purchase_date, title)] of recent purchases with no local match."""
    return [(purchase_date(b), b.get("title_short") or b.get("title") or "")
            for b in missing_purchase_rows(books, catalog_titles, top, skip_asins)]


def load_catalog_titles():
    """Normalized catalog title -> [{"author", "index"}], one entry per row.

    A dict, not a set (2026-11-25): ``in`` and iteration behave exactly as the
    old set did, and the author + series position are what let
    ``_shorter_catalog_title_is_this_book`` tell book 5 from book 1."""
    titles = {}
    with open(CATALOG_PATH, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            n = norm(row.get("title"))
            if n:
                titles.setdefault(n, []).append({
                    "author": row.get("author") or "",
                    "index": _series_index(row.get("series_index_sort")),
                })
    return titles


def run_audit(top=50, books=None):
    """Report missing recent purchases. Prefers FRESH audible-cli exports;
    falls back to the container/desktop books.json. Returns the missing
    list, or None when no source is available."""
    src = "audible-cli exports"
    if books is None:
        books = audible_cli_books()
    if not books:
        path = books_json_path()
        if path is None:
            print("no audible-cli profiles and no books.json — skipping purchase audit")
            return None
        books = json.loads(path.read_text(encoding="utf-8"))
        src = str(path)
    from app.tools.license_refused import load as load_refused
    refused = load_refused()
    missing = missing_purchases(books, load_catalog_titles(), top, skip_asins=refused)
    print(f"newest {top} purchases in {src} vs catalog: {len(missing)} missing")
    for b in newest_purchases(books, top):
        if b.get("asin") in refused:
            print(f"  [NO LICENCE] {b.get('title_short') or b.get('title')} — Audible refuses the "
                  f"licence; not retried (python -m app.tools.license_refused --forget {b.get('asin')})")
    for date, title in missing:
        print(f"  [MISSING] {date} | {title}")
    if not missing:
        print("  library is current — nothing to download")
    return missing


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--top", type=int, default=50, help="how many recent purchases to check")
    args = parser.parse_args()
    missing = run_audit(args.top)
    if missing is None:
        return 2
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
