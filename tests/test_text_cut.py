"""The 2026-12-31 text cut: one pin per generated page, and the footer date.

`rebuild_site_html` finds the build date by the footer's own words, so the day
that wording changed the parser had to change with it. If the two part ways the
next rebuild silently stamps "now" on a page whose data is older.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.tools.rebuild_site_html import _existing_generated_at

REPO = Path(__file__).resolve().parents[1]
TEMPLATES = REPO / "app" / "web" / "templates"
SITE = REPO / "site"
STAMP = "2026-12-31 01:08:15"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("words", ["Generated at: ", "Updated "])
def test_the_build_date_is_read_from_old_and_new_footers(tmp_path, words) -> None:
    page = tmp_path / "index.html"
    page.write_text(f"<footer>\n {words}{STAMP} ·</footer>", encoding="utf-8")
    assert _existing_generated_at(page) == STAMP


def test_the_templates_own_footer_is_one_the_parser_can_read(tmp_path) -> None:
    page = tmp_path / "index.html"
    page.write_text(read(TEMPLATES / "index.html").replace("{{GENERATED_AT}}", STAMP), encoding="utf-8")
    assert _existing_generated_at(page) == STAMP


def test_the_committed_page_still_carries_a_date() -> None:
    assert _existing_generated_at(SITE / "index.html")


@pytest.mark.parametrize(
    "name, now, before",
    [
        ("index.html", "All universes", "All Books (clear Universe filter)<"),
        ("stats.html", "Books per author:", "You have an average of"),
        ("guess-game.html", "How many hours?", "faq-content h4"),
        ("ebooks.html", "Sign in to see the ebooks", "not public"),
        ("read.html", "Checking your sign-in…", "rd-mode-note"),
    ],
)
def test_each_generated_page_ships_the_short_version(name, now, before) -> None:
    html = read(SITE / name)
    assert now in html
    assert before not in html


def test_no_page_prints_a_link_title_the_shelf_link_no_longer_has() -> None:
    """`shelf-link.js` stopped returning `title`; a leftover read of it would
    put the word "undefined" in a tooltip."""
    for name in ("index.html", "ebooks.html"):
        assert not re.search(r"(?:shelf|read|library)Link\.(?:title|note)\b", read(TEMPLATES / name)), name
