"""
Build site/shelf_book_map.json — the data half of the catalog->Audiobookshelf join.

⚠️ THE CODE HALF IS `site/shelf-link.js`, AND IT OWNS THE RULES.
This script only produces data; every decision about what a link LOOKS like
lives there. The one rule that binds both is the slug, and
`tests/test_shelf_map.py` pins `book_id_from_title` here against
`bookIdFromTitle` in `site/reviews.js`.

WHAT CHANGED, 2026-09-02, AND WHY
---------------------------------
This script used to write `{"<slug>": "<abs-item-uuid>"}` and the site turned
those uuids into `/audiobookshelf/item/<uuid>` deep links.

🔴 ABS item ids are NOT stable. Measured 2026-08-21: every id from the
2026-08-20 flat layout returned 404 after the hardlink reshape. Re-measured
2026-09-02: 0 of the shipped 1,077 were stale — which measures only that the
map had been regenerated since the reshape, not that ids became durable.
Nothing in the pipeline regenerates it, so the rot is one
`02-abs-hardlinks.sh` re-run away, and a dead link is worse than an absent one.

So the map no longer carries ids at all. It carries the ABS-side TITLE, and the
site builds an ABS **search**, which cannot 404. Measured 2026-09-02 over a
random 60-item sample: searching the ABS title returned the intended item FIRST
for 57 books and inside the top 10 for the other 3 — nothing was not found.

OUTPUT SHAPE
------------
    {
      "generatedAt":    "2026-09-02T18:00:00Z",   <- staleness is visible
      "libraryId":      "<Audio library id>",
      "ebookLibraryId": "<Ebooks library id>" | null,
      "books": { "<catalog slug>": { "t": "<ABS title>", "m": "audio"|"ebook"|"both" } },
      "ebookAnchors": { "<ebook manifest anchor>": "ebook"|"audio" }
    }

`ebookAnchors` (2026-12-08, the reader port: owner, "move them all to the
shelf and turn off our built in reader") says, for each row of the GATED
ebook manifest `site/ebooks.json`, where that FILE is readable on the shelf:
'ebook' = its own item in the Ebooks library under the same title, 'audio' =
riding on an audiobook item as that item's ebook. `shelfReadLinkFor` in
`site/shelf-link.js` turns it into the card's Read link.

🔴 IT IS KEYED ON THE ANCHOR, NEVER THE TITLE, ON PURPOSE. This file is
tracked in a PUBLIC repo and served without a sign-in, and ebook titles stay
off public pages (the reason `site/ebooks.json` is gitignored). The anchor is
`ebook_anchor()`'s opaque path hash, so the public file names no ebook; the
page takes the title from the gated manifest it already holds. Do not
"simplify" this into title keys.

⚠️ `site/shelf-link.js` also reads the OLD flat shape, so the two deploy
independently and a cached browser does not lose its buttons.

MATCHING
--------
Two passes, unchanged and deliberately kept — they are the expensive part:
  1. exact slug match (`book_id_from_title` on both sides);
  2. fuzzy multi-signal scoring for the rest — cleaned title, author, narrator,
     duration and series, needing a combined score of 5 before it will claim a
     match, and never letting two catalog books claim the same ABS item.

USAGE
-----
    .venv\\Scripts\\python scripts/build_shelf_map.py --dry-run
    .venv\\Scripts\\python scripts/build_shelf_map.py --dry-run --verbose
    .venv\\Scripts\\python scripts/build_shelf_map.py

Exit 0 = success. Exit 1 = fatal (cannot login, missing env vars, no catalog).
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

import requests

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
CATALOG_CSV: Path = PROJECT_ROOT / "site" / "catalog.csv"
SHELF_MAP_PATH: Path = PROJECT_ROOT / "site" / "shelf_book_map.json"
#: The GATED ebook manifest (gitignored). The pipeline's STEP 1b rebuilds it
#: before STEP 5.85 runs this script, so it is current when read here.
EBOOK_MANIFEST_PATH: Path = PROJECT_ROOT / "site" / "ebooks.json"

ABS_BASE_URL: str = os.getenv("ABS_BASE_URL", "")
ABS_USERNAME: str = os.getenv("ABS_USERNAME", "")
ABS_PASSWORD: str = os.getenv("ABS_PASSWORD", "")
ABS_LIBRARY_ID: str = os.getenv("ABS_LIBRARY_ID", "")
ABS_CF_CLIENT_ID: str = os.getenv("ABS_CF_CLIENT_ID", "")
ABS_CF_CLIENT_SECRET: str = os.getenv("ABS_CF_CLIENT_SECRET", "")

#: ⚠️ The Ebooks library does not exist yet — option A (owner's choice,
#: 2026-09-02) creates it over the tree that `04-ebook-hardlinks.sh` builds.
#: Runbook: docs/access/SHELF_EBOOKS_LIBRARY.md. Until the owner creates it and
#: sets this, every ebook stays filed under the Audio library, which is correct
#: rather than degraded: the 132 ebook-only items live there today.
ABS_EBOOK_LIBRARY_ID: str = os.getenv("ABS_EBOOK_LIBRARY_ID", "")

FUZZY_MATCH_THRESHOLD: int = 5


# ---------------------------------------------------------------------------
# book_id_from_title — the cross-language twin of bookIdFromTitle in
# site/reviews.js. ⚠️ Two implementations exist ON PURPOSE (one per language)
# and they must agree exactly, or the map keys stop matching the slugs the site
# computes and every button silently disappears. tests/test_shelf_map.py pins
# them together against a shared table of cases.
# ---------------------------------------------------------------------------
def book_id_from_title(title: str) -> str:
    """Lowercase, non-alphanumerics to hyphens, collapse runs, trim ends."""
    slug = (title or "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug)
    return slug.strip("-")


# ---------------------------------------------------------------------------
# Title cleaning for fuzzy matching
# ---------------------------------------------------------------------------
def clean_title(title: str) -> str:
    """Strip common audiobook title decorations for comparison."""
    t = title
    t = re.sub(r"\s*-\s*[A-Z][a-z]+ [A-Z][a-z]+$", "", t)
    t = re.sub(
        r"\s*[\(\[](Dramatized Adaptation|Unabridged|Abridged|GraphicAudio)[)\]]",
        "", t, flags=re.IGNORECASE,
    )
    t = re.sub(r"\s*-\s*(Dramatized Adaptation|GraphicAudio)$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*[\(\[]?Part \d+( of \d+)?[\)\]]?$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*-\s*.+,\s*Book\s*\d+$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*\(.+#\d+\)$", "", t)
    return t.strip()


# ---------------------------------------------------------------------------
# Fuzzy matching helpers
# ---------------------------------------------------------------------------
def duration_hhmm_to_seconds(hhmm: str) -> Optional[float]:
    """Convert "HH:MM" to seconds; None when it is not that shape."""
    if not hhmm:
        return None
    parts = hhmm.split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60
    except ValueError:
        return None


def normalize_author(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def narrators_set(narrator_str: str) -> set:
    if not narrator_str:
        return set()
    parts = re.split(r"[,&]", narrator_str)
    return {re.sub(r"\s+", " ", n.strip().lower()) for n in parts if n.strip()}


def score_fuzzy_match(catalog_row: Dict[str, str], abs_item: Dict) -> Tuple[int, float, List[str]]:
    """Score an ABS item against a catalog row. Returns (score, dur_diff, signals)."""
    score = 0
    signals: List[str] = []
    duration_diff_pct = 1.0

    metadata = abs_item.get("media", {}).get("metadata", {})

    cat_clean = clean_title((catalog_row.get("title") or "").strip())
    abs_clean = clean_title((metadata.get("title") or "").strip())
    cat_slug = book_id_from_title(cat_clean)
    abs_slug = book_id_from_title(abs_clean)

    if cat_slug and abs_slug and cat_slug == abs_slug:
        score += 5
        signals.append(f"clean_title_slug({cat_slug})")
    elif cat_slug and abs_slug and (cat_slug in abs_slug or abs_slug in cat_slug):
        score += 3
        signals.append(f"title_contains({cat_slug[:30]})")

    cat_author = normalize_author(catalog_row.get("author") or "")
    abs_author = normalize_author(metadata.get("authorName") or "")
    if cat_author and abs_author and cat_author == abs_author:
        score += 3
        signals.append("author")

    cat_narrators = narrators_set(catalog_row.get("narrator") or "")
    abs_narrators = narrators_set(metadata.get("narratorName") or "")
    if cat_narrators and abs_narrators and cat_narrators & abs_narrators:
        score += 2
        signals.append("narrator")

    cat_dur = duration_hhmm_to_seconds(catalog_row.get("duration_hhmm") or "")
    abs_dur = abs_item.get("media", {}).get("duration")
    if cat_dur and abs_dur:
        try:
            abs_dur_f = float(abs_dur)
            if abs_dur_f > 0 and cat_dur > 0:
                duration_diff_pct = abs(cat_dur - abs_dur_f) / max(cat_dur, abs_dur_f)
                if duration_diff_pct <= 0.05:
                    score += 2
                    signals.append(f"duration({duration_diff_pct:.1%})")
        except (ValueError, TypeError):
            pass

    cat_series = (catalog_row.get("series") or "").strip().lower()
    abs_series_list = metadata.get("series") or []
    abs_series_name = ""
    abs_series_seq = ""
    if isinstance(abs_series_list, list) and abs_series_list:
        abs_series_name = (abs_series_list[0].get("name") or "").strip().lower()
        abs_series_seq = str(abs_series_list[0].get("sequence") or "").strip()

    if cat_series and abs_series_name and (
        cat_series in abs_series_name or abs_series_name in cat_series
    ):
        score += 2
        signals.append("series")
        cat_seq = (catalog_row.get("series_index_sort") or "").strip()
        try:
            cat_seq_n = str(int(float(cat_seq))) if cat_seq else ""
        except ValueError:
            cat_seq_n = cat_seq
        try:
            abs_seq_n = str(int(float(abs_series_seq))) if abs_series_seq else ""
        except ValueError:
            abs_seq_n = abs_series_seq
        if cat_seq_n and abs_seq_n and cat_seq_n == abs_seq_n:
            score += 1
            signals.append(f"series_pos({cat_seq_n})")

    return score, duration_diff_pct, signals


def run_fuzzy_pass(
    unmatched_catalog: List[Dict[str, str]],
    unmatched_abs_items: List[Dict],
    verbose: bool = False,
) -> Dict[str, Tuple[Dict, List[str]]]:
    """
    Best-scoring ABS item per unmatched catalog book, above the threshold.

    ⚠️ An ABS item is CLAIMED once matched, so two catalog rows can never both
    point at it — without that, a series' books all collapse onto volume 1.

    Returns {catalog_slug: (abs_item, signals)}.
    """
    fuzzy: Dict[str, Tuple[Dict, List[str]]] = {}
    claimed: set = set()

    pairs = []
    for row in unmatched_catalog:
        slug = book_id_from_title((row.get("title") or "").strip())
        if slug:
            pairs.append((slug, row))

    for cat_slug, cat_row in pairs:
        best_score = 0
        best_dur = 1.0
        best_item: Optional[Dict] = None
        best_signals: List[str] = []

        for abs_item in unmatched_abs_items:
            abs_id = abs_item.get("id", "")
            if not abs_id or abs_id in claimed:
                continue
            score, dur, signals = score_fuzzy_match(cat_row, abs_item)
            if score < FUZZY_MATCH_THRESHOLD:
                continue
            if score > best_score or (score == best_score and dur < best_dur):
                best_score, best_dur, best_item, best_signals = score, dur, abs_item, signals

        if best_item is not None:
            fuzzy[cat_slug] = (best_item, best_signals)
            claimed.add(best_item.get("id", ""))
            if verbose:
                print(f"    ~ fuzzy: {(cat_row.get('title') or '')[:60]}")
                print(f"             -> {best_item.get('id')} score={best_score} [{', '.join(best_signals)}]")

    return fuzzy


# ---------------------------------------------------------------------------
# Media kind
# ---------------------------------------------------------------------------
def media_kind(abs_item: Dict) -> str:
    """
    'audio' when the item has audio tracks, 'ebook' when it has only an ebook
    file, 'both' when one ABS item carries both.

    ⚠️ Read off the LIST endpoint deliberately. `/api/libraries/<id>/items` does
    NOT return `libraryFiles`, so per-file inspection would cost one request per
    item (1,220 of them). `numTracks` + `ebookFormat` are enough: measured
    2026-09-02 on the live shelf, both 31 / audio-only 1,055 / ebook-only 132 /
    neither 2. 'both' ALSO arises across items — an audio item and an ebook item
    sharing a title (Isles of the Emberdark holds two audio editions beside an
    epub) — and `_record` merges those.
    """
    media = abs_item.get("media") or {}
    tracks = media.get("numTracks")
    if not tracks:
        tracks = len(media.get("audioFiles") or [])
    has_ebook = bool(media.get("ebookFormat") or media.get("ebookFile"))
    if tracks and has_ebook:
        return "both"
    return "audio" if tracks else "ebook"


def is_missing(abs_item: Dict) -> bool:
    """
    A 'Missing' husk: ABS keeps the item after its files vanish (the hardlink
    shadow tree gets rebuilt, the folder moves). It still answers a title
    search, but it holds nothing to play — measured 2026-09-02, Arcane
    Pathfinder 4 had a size-0 husk beside the real audio item.
    """
    return bool(abs_item.get("isMissing") or abs_item.get("isInvalid"))


def _item_preference(abs_item: Dict) -> Tuple[int, int]:
    """Sort key: real items before husks, audio before ebook-only."""
    kind = media_kind(abs_item)
    return (1 if is_missing(abs_item) else 0, 0 if kind in ("audio", "both") else 1)


# ---------------------------------------------------------------------------
# ABS API helpers
# ---------------------------------------------------------------------------
def abs_session() -> requests.Session:
    """A session carrying the Cloudflare Access service-token headers."""
    s = requests.Session()
    s.headers.update({
        "CF-Access-Client-Id": ABS_CF_CLIENT_ID,
        "CF-Access-Client-Secret": ABS_CF_CLIENT_SECRET,
    })
    return s


def abs_login(session: requests.Session) -> str:
    resp = session.post(
        f"{ABS_BASE_URL.rstrip('/')}/login",
        json={"username": ABS_USERNAME, "password": ABS_PASSWORD},
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    token = data.get("user", {}).get("token") or data.get("token")
    if not token:
        raise RuntimeError("Login succeeded but no token in response")
    return token


def abs_get_library_items(session: requests.Session, library_id: str) -> List[Dict]:
    resp = session.get(
        f"{ABS_BASE_URL.rstrip('/')}/api/libraries/{library_id}/items?limit=0",
        timeout=300,
    )
    resp.raise_for_status()
    return resp.json().get("results", [])


# ---------------------------------------------------------------------------
# Catalog reading
# ---------------------------------------------------------------------------
def load_catalog_rows() -> List[Dict[str, str]]:
    if not CATALOG_CSV.exists():
        print(f"[ERROR] catalog not found: {CATALOG_CSV}")
        sys.exit(1)
    rows: List[Dict[str, str]] = []
    with CATALOG_CSV.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("title") or "").strip():
                rows.append(dict(row))
    return rows


# ---------------------------------------------------------------------------
# Map assembly
# ---------------------------------------------------------------------------
def abs_title_of(abs_item: Dict) -> str:
    return ((abs_item.get("media") or {}).get("metadata") or {}).get("title") or ""


def _pick_from_group(group: List[Dict]) -> List[Dict]:
    """
    From every ABS item sharing one slug, the one or two worth claiming: the
    best real item, plus the best real item of the OTHER kind when there is
    one (audio edition + epub → 'both').

    ⚠️ Claim NO more than that. ABS titles series volumes identically ("Space
    Knight" ×10, "Soul Gem Collector" ×5) and the fuzzy pass needs the rest of
    the group to find `space-knight-book-3`; claiming the whole group cost 20
    rows their button and shifted three fuzzy claims onto the wrong book
    (measured 2026-09-02 on the first cut of this fix).

    A Missing husk has no tracks, so letting one merge would call an audio
    book 'both'; it stands in only when nothing real shares the title.
    """
    real = sorted([i for i in group if not is_missing(i)], key=_item_preference)
    if not real:
        return sorted(group, key=_item_preference)[:1]
    picked = [real[0]]
    first_kind = media_kind(real[0])
    if first_kind != "both":
        for item in real[1:]:
            kind = media_kind(item)
            if kind != first_kind:
                picked.append(item)
                break
    return picked


def _record(
    books: Dict[str, Dict[str, str]],
    slug: str,
    item: Dict,
    stats: Dict[str, int],
    ids: Optional[Dict[str, List[str]]] = None,
) -> None:
    """
    Write one entry, merging kinds: a second item for the same slug with a
    different kind (or a 'both' item) promotes the entry to 'both'. That covers
    a slug in both libraries AND two same-titled items in one library.
    """
    if ids is not None and item.get("id"):
        # Every ABS item claimed for this slug, in claim order. Consumers that
        # need item ids (scripts/sync_shelf_collections.py) read this; the map
        # file itself never carries ids.
        ids.setdefault(slug, []).append(item["id"])
    kind = media_kind(item)
    existing = books.get(slug)
    if existing is not None:
        if existing["m"] != "both" and (kind == "both" or existing["m"] != kind):
            existing["m"] = "both"
            stats["both"] = stats.get("both", 0) + 1
        return
    title = abs_title_of(item).strip()
    if not title:
        return
    books[slug] = {"t": title, "m": kind}
    if kind == "both":
        stats["both"] = stats.get("both", 0) + 1


def build_books_block(
    catalog_rows: List[Dict[str, str]],
    audio_items: List[Dict],
    ebook_items: List[Dict],
    verbose: bool = False,
    ids: Optional[Dict[str, List[str]]] = None,
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, int]]:
    """
    Join the catalog to whatever ABS holds, and return (books, stats).

    A slug found in BOTH libraries is `both` — the one place that fact is real.
    """
    catalog_row_by_slug: Dict[str, Dict[str, str]] = {}
    for row in catalog_rows:
        slug = book_id_from_title((row.get("title") or "").strip())
        if slug and slug not in catalog_row_by_slug:
            catalog_row_by_slug[slug] = row

    books: Dict[str, Dict[str, str]] = {}
    stats: Dict[str, int] = {"exact": 0, "fuzzy": 0, "unmatched": 0, "both": 0}

    for items in (audio_items, ebook_items):
        if not items:
            continue

        # --- exact pass ------------------------------------------------------
        # ⚠️ ALL items sharing a slug, not the first one seen. The shelf holds
        # several items under one title (two audio editions + an epub of Isles
        # of the Emberdark; a Missing husk beside the real Arcane Pathfinder 4),
        # and taking the first one labelled Emberdark "Read on the shelf"
        # (measured 2026-09-02). Real-and-audio items go first so the entry's
        # title and kind come from the one worth opening; the rest merge in.
        abs_by_slug: Dict[str, List[Dict]] = {}
        for item in items:
            slug = book_id_from_title(abs_title_of(item))
            if slug:
                abs_by_slug.setdefault(slug, []).append(item)

        matched_abs_ids: set = set()
        matched_slugs: set = set()
        for slug in catalog_row_by_slug:
            group = abs_by_slug.get(slug)
            if not group:
                continue
            matched_slugs.add(slug)
            for item in _pick_from_group(group):
                matched_abs_ids.add(item.get("id", ""))
                _record(books, slug, item, stats, ids)
            stats["exact"] += 1

        # --- fuzzy pass ------------------------------------------------------
        unmatched_rows = [
            catalog_row_by_slug[s] for s in catalog_row_by_slug if s not in matched_slugs
        ]
        unmatched_items = [i for i in items if i.get("id") not in matched_abs_ids]
        if unmatched_rows and unmatched_items:
            for slug, (item, _sig) in run_fuzzy_pass(unmatched_rows, unmatched_items, verbose).items():
                _record(books, slug, item, stats, ids)
                stats["fuzzy"] += 1

    stats["unmatched"] = len(catalog_row_by_slug) - len(books)
    stats["catalog_slugs"] = len(catalog_row_by_slug)
    return books, stats


# ---------------------------------------------------------------------------
# The READ join: ebook manifest rows -> where each FILE is readable on the shelf
# ---------------------------------------------------------------------------
def load_ebook_rows(path: Path) -> Optional[List[Dict]]:
    """The gated manifest's rows, or None when it is missing or unreadable.

    None is NOT "no ebooks": main() then carries the previous anchors forward
    rather than publishing a map with every Read link gone.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = payload.get("ebooks") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else None


def _title_key(title: str) -> str:
    """Case-folded, whitespace-collapsed: the EQUALITY the search relies on."""
    return " ".join((title or "").split()).casefold()


def _ebook_format(abs_item: Dict) -> str:
    return str(((abs_item.get("media") or {}).get("ebookFormat")) or "").lower()


def build_ebook_anchors(
    ebook_rows: List[Dict],
    ebook_items: List[Dict],
    audio_items: List[Dict],
    books: Dict[str, Dict[str, str]],
) -> Tuple[Dict[str, str], Dict[str, int]]:
    """Return ({anchor: 'ebook'|'audio'}, stats) for the manifest's rows.

    'ebook' — a real item in the EBOOKS library whose title equals the row's
    own title (case-folded) and whose ebook format matches the file. The
    page searches that library by the row's title, so the equality is the
    guarantee that the search is not empty (constraint 3 in shelf-link.js).
    Slug-equal is the join key, as everywhere else in this file; the stricter
    string equality is the publish condition. Measured 2026-12-08: 206 of 206
    ebook-library matches were string-equal.

    'audio' — otherwise, the row's `audiobook_title` resolves to a `books`
    entry and a real AUDIO-library item under that entry's ABS title carries
    an ebook of the file's format (the companion PDFs: 26 on 2026-12-08). The
    page searches the Audio library by that ABS title, and that item's page
    has a Read button because ABS shows one whenever `media.ebookFile` is set.

    No match: no anchor, so the card shows no shelf Read link.

    ⚠️ Title-keyed on both sides, never an ABS item id (constraint 1), and the
    output carries no title at all (see the header: the map is public).
    """
    ebooks_by_slug: Dict[str, List[Dict]] = {}
    for item in ebook_items:
        if is_missing(item):
            continue
        slug = book_id_from_title(abs_title_of(item))
        if slug:
            ebooks_by_slug.setdefault(slug, []).append(item)

    audio_by_slug: Dict[str, List[Dict]] = {}
    for item in audio_items:
        if is_missing(item) or not _ebook_format(item):
            continue
        slug = book_id_from_title(abs_title_of(item))
        if slug:
            audio_by_slug.setdefault(slug, []).append(item)

    anchors: Dict[str, str] = {}
    stats: Dict[str, int] = {"rows": 0, "ebook": 0, "audio": 0, "none": 0}
    for row in ebook_rows:
        if not isinstance(row, dict):
            continue
        anchor = row.get("anchor")
        title = (row.get("title") or "").strip()
        fmt = str(row.get("format") or "").lower()
        if not anchor or not fmt:
            continue
        stats["rows"] += 1

        where = None
        for item in ebooks_by_slug.get(book_id_from_title(title), []):
            if _ebook_format(item) == fmt and _title_key(abs_title_of(item)) == _title_key(title):
                where = "ebook"
                break

        if where is None and row.get("audiobook_title"):
            entry = books.get(book_id_from_title(row["audiobook_title"]))
            if entry and entry.get("t"):
                for item in audio_by_slug.get(book_id_from_title(entry["t"]), []):
                    if _ebook_format(item) == fmt:
                        where = "audio"
                        break

        if where is None:
            stats["none"] += 1
        else:
            anchors[str(anchor)] = where
            stats[where] += 1
    return anchors, stats


# ---------------------------------------------------------------------------
# The write guard — what the pipeline step (sync_to_drive.py STEP 5.85) runs
# ---------------------------------------------------------------------------
#: How much smaller a new map may be than the one on disk before the pipeline
#: refuses to write it. A shelf that answers but lists half its items (a scan
#: in progress, a disk that went away under ABS, the Ebooks library vanishing)
#: would otherwise publish a site with hundreds of buttons gone. A real shrink
#: (books removed from the catalogue) is a handful at a time; anything larger
#: is written by a person running this script by hand, without the guard.
DEFAULT_MAX_SHRINK: float = 0.05


def read_map(path: Path) -> Optional[Dict]:
    """The map on disk, or None when there is none or it does not parse."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) and isinstance(payload.get("books"), dict) else None


def decide_write(old: Optional[Dict], new: Dict, max_shrink: Optional[float]) -> Tuple[bool, str]:
    """Should `new` replace `old`? Returns (write, reason).

    ⚠️ "Unchanged" ignores generatedAt ON PURPOSE. The pipeline runs this every
    cycle; a write on every cycle would make every run — idle ones included —
    commit and promote a file whose only change is its time stamp.
    """
    if old is None:
        return True, "no readable map on disk"
    # ⚠️ ebookAnchors is part of "changed" (2026-12-08). Leave it out and the
    # pipeline's guarded run calls a map whose only news is the Read links
    # "unchanged", and never ships them.
    same = (
        old.get("books") == new.get("books")
        and old.get("libraryId") == new.get("libraryId")
        and old.get("ebookLibraryId") == new.get("ebookLibraryId")
        and (old.get("ebookAnchors") or {}) == (new.get("ebookAnchors") or {})
    )
    if same:
        return False, "unchanged"
    before, after = len(old.get("books") or {}), len(new.get("books") or {})
    if max_shrink is not None and before and after < before * (1 - max_shrink):
        return False, (
            f"REFUSED: the map would shrink from {before} to {after} entries "
            f"(more than {max_shrink:.0%}); the old map was kept. Check the shelf, "
            f"then run scripts/build_shelf_map.py by hand if the shrink is real."
        )
    # The same guard for the Read links: an Ebooks library that answers empty
    # mid-scan would otherwise take every ebook's Read away in one cycle.
    a_before = len(old.get("ebookAnchors") or {})
    a_after = len(new.get("ebookAnchors") or {})
    if max_shrink is not None and a_before and a_after < a_before * (1 - max_shrink):
        return False, (
            f"REFUSED: the ebook Read links would shrink from {a_before} to {a_after} "
            f"(more than {max_shrink:.0%}); the old map was kept. Check the Ebooks "
            f"library and site/ebooks.json, then run scripts/build_shelf_map.py by "
            f"hand if the shrink is real."
        )
    reason = f"{before} -> {after} entries"
    if a_before != a_after:
        reason += f", {a_before} -> {a_after} ebook read links"
    return True, reason


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build site/shelf_book_map.json from ABS.")
    ap.add_argument("--dry-run", action="store_true", help="report without writing the file")
    ap.add_argument("--verbose", action="store_true", help="print fuzzy match signals")
    ap.add_argument(
        "--guarded", action="store_true",
        help="the pipeline's mode: write only when the map changed, and refuse a shrink "
             f"of more than {DEFAULT_MAX_SHRINK:.0%} (see decide_write)",
    )
    ap.add_argument(
        "--json-summary", action="store_true",
        help="end with one 'SHELF_MAP_JSON {...}' line for the pipeline log",
    )
    ap.add_argument(
        "--ebooks-manifest", type=Path, default=EBOOK_MANIFEST_PATH,
        help="the gated ebook manifest to build the Read links from "
             "(default: site/ebooks.json)",
    )
    args = ap.parse_args(argv)

    missing = [
        v for v in (
            "ABS_BASE_URL", "ABS_USERNAME", "ABS_PASSWORD",
            "ABS_LIBRARY_ID", "ABS_CF_CLIENT_ID", "ABS_CF_CLIENT_SECRET",
        ) if not os.getenv(v)
    ]
    if missing:
        print(f"[ERROR] missing env vars: {', '.join(missing)}")
        return 1

    print(f"Reading catalog: {CATALOG_CSV}")
    catalog_rows = load_catalog_rows()
    print(f"  {len(catalog_rows)} books in catalog")

    session = abs_session()
    print("\nLogging in to Audiobookshelf...")
    try:
        session.headers["Authorization"] = f"Bearer {abs_login(session)}"
    except Exception as e:
        print(f"[ERROR] ABS login failed: {e}")
        return 1
    print("  logged in OK")

    print("Fetching Audio library items...")
    try:
        audio_items = abs_get_library_items(session, ABS_LIBRARY_ID)
    except Exception as e:
        print(f"[ERROR] failed to fetch library items: {e}")
        return 1
    print(f"  {len(audio_items)} items")

    ebook_items: List[Dict] = []
    if ABS_EBOOK_LIBRARY_ID:
        print("Fetching Ebooks library items...")
        try:
            ebook_items = abs_get_library_items(session, ABS_EBOOK_LIBRARY_ID)
            print(f"  {len(ebook_items)} items")
        except Exception as e:
            # ⚠️ Soft: a missing Ebooks library must not cost the audio half its
            # map. It is a NAMED skip, never a silent one.
            print(f"[WARN] Ebooks library {ABS_EBOOK_LIBRARY_ID} unreachable ({e}) — skipping it")
            ebook_items = []
    else:
        print("Ebooks library: not configured (ABS_EBOOK_LIBRARY_ID unset) — "
              "ebooks stay filed under the Audio library.")

    books, stats = build_books_block(catalog_rows, audio_items, ebook_items, args.verbose)

    # --- the Read links (2026-12-08) ----------------------------------------
    ebook_rows = load_ebook_rows(args.ebooks_manifest)
    if ebook_rows is None:
        # ⚠️ A NAMED carry-forward, never a silent drop: a missing manifest is
        # a fault on this machine, not "the shelf has no ebooks".
        anchors = dict((read_map(SHELF_MAP_PATH) or {}).get("ebookAnchors") or {})
        anchor_stats = {"rows": 0, "ebook": 0, "audio": 0, "none": 0}
        print(f"[WARN] ebook manifest unreadable ({args.ebooks_manifest}) — "
              f"keeping the previous map's {len(anchors)} ebook read links")
    else:
        anchors, anchor_stats = build_ebook_anchors(ebook_rows, ebook_items, audio_items, books)

    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    payload = {
        "generatedAt": now.isoformat().replace("+00:00", "Z"),
        "libraryId": ABS_LIBRARY_ID,
        "ebookLibraryId": ABS_EBOOK_LIBRARY_ID or None,
        "books": dict(sorted(books.items())),
        "ebookAnchors": dict(sorted(anchors.items())),
    }

    kinds: Dict[str, int] = {"audio": 0, "ebook": 0, "both": 0}
    for v in books.values():
        kinds[v["m"]] = kinds.get(v["m"], 0) + 1

    print("\n--- Results ---")
    print(f"  catalog slugs   : {stats['catalog_slugs']}")
    print(f"  matched         : {len(books)}  (exact {stats['exact']}, fuzzy {stats['fuzzy']})")
    print(f"  unmatched       : {stats['unmatched']}   <- these render NO shelf button")
    print(f"  by kind         : audio {kinds['audio']}, ebook {kinds['ebook']}, both {kinds['both']}")
    print(f"  ebook read links: {len(anchors)} of {anchor_stats['rows']} manifest rows "
          f"(Ebooks library {anchor_stats['ebook']}, riding an audiobook {anchor_stats['audio']}); "
          f"{anchor_stats['none']} unlinked   <- these render NO Read action while the built-in reader is off")

    write, reason = True, "unguarded run"
    if args.guarded:
        write, reason = decide_write(read_map(SHELF_MAP_PATH), payload, DEFAULT_MAX_SHRINK)

    written = False
    if args.dry_run:
        print(f"\n[DRY RUN] would {'write' if write else 'NOT write'} {len(books)} entries "
              f"to {SHELF_MAP_PATH} ({reason})")
    elif not write:
        print(f"\nNot written ({reason}): {SHELF_MAP_PATH}")
    else:
        SHELF_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
        with SHELF_MAP_PATH.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, sort_keys=False, ensure_ascii=False)
            f.write("\n")
        written = True
        print(f"\nWrote {len(books)} entries to {SHELF_MAP_PATH} ({reason})")
        print(f"  stamped generatedAt={payload['generatedAt']}")

    if args.json_summary:
        print("SHELF_MAP_JSON " + json.dumps({
            "written": written,
            "refused": reason.startswith("REFUSED"),
            "reason": reason,
            "entries": len(books),
            "unmatched": stats["unmatched"],
            "ebook_read_links": len(anchors),
            "ebook_unlinked": anchor_stats["none"],
        }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
