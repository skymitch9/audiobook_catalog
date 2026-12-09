"""The built-in reader switch — site/reader-config.js (2026-12-08).

Owner, verbatim: "yes, move them all to the shelf and turn off our built in
reader. dont delete any code yet tho for our built in reader".

These pin the WIRING, not the setting: the switch must stay flippable both
ways, so no test here asserts which way it currently points. What they pin:

  * one switch, read by both pages, loaded the only way both can read it;
  * while it is OFF, nothing on the ebooks card links to /read, and the shelf
    link opens in a new tab;
  * while it is OFF, /read opens no book and signs nobody in;
  * the reader code itself is still there (nothing deleted).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "site" / "reader-config.js"
READ_TEMPLATE = REPO / "app" / "web" / "templates" / "read.html"
SHELF_TEMPLATE = REPO / "app" / "web" / "templates" / "ebooks.html"
READER_JS = REPO / "site" / "reader.js"


def read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_there_is_exactly_one_switch_and_it_is_a_boolean() -> None:
    src = read(CONFIG)
    sets = re.findall(r"^window\.ESTATE_BUILT_IN_READER\s*=\s*(true|false);\s*$", src, re.M)
    assert len(sets) == 1, "reader-config.js must set the switch exactly once, to true or false"
    assert not re.search(r"^\s*export\b", src, re.M), (
        "a classic script, not a module: the plain half of ebooks.html cannot import one"
    )


def test_both_pages_load_the_switch_relatively_in_head() -> None:
    """Relative so /dev/read and /dev/ebooks load the DEV copy; a file because
    /read's CSP forbids inline script; in <head> so it runs before every module."""
    for page in (READ_TEMPLATE, SHELF_TEMPLATE):
        html = read(page)
        head = html[: html.index("</head>")]
        assert '<script src="reader-config.js"></script>' in head, page.name


def test_the_site_copies_match_their_templates() -> None:
    """writers.py copies these verbatim; a site/ copy that drifted would be
    wiped by the next build, or would ship something no template says."""
    for name in ("read.html", "ebooks.html"):
        assert read(REPO / "site" / name) == read(REPO / "app" / "web" / "templates" / name), name


def test_every_reader_of_the_switch_treats_only_true_as_on() -> None:
    """A missing reader-config.js must read as OFF (the current setting), never
    as a half-on state."""
    assert "window.ESTATE_BUILT_IN_READER === true" in read(SHELF_TEMPLATE)
    assert "window.ESTATE_BUILT_IN_READER !== true" in read(READER_JS)


def _read_block(shelf: str) -> str:
    return shelf[shelf.index("var read ="): shelf.index("cardInfoEl.innerHTML =")]


def test_while_off_the_card_never_links_to_read_and_opens_the_shelf_in_a_new_tab() -> None:
    block = _read_block(read(SHELF_TEMPLATE))
    off = block[block.index("if (!builtInReader) {"): block.index("} else if (")]
    assert "read?b=" not in off, "the switched-off /read must not be linked while the reader is off"
    assert "shelfReadLinkForBook(b)" in off
    assert 'target="_blank"' in off and 'rel="noopener"' in off
    # The ON branch is the pre-switch card, untouched.
    on = block[block.index("} else if ("):]
    assert "href=\"read?b=' + encodeURIComponent(b.anchor)" in on


def test_while_off_reader_js_signs_nobody_in_and_opens_no_book() -> None:
    src = read(READER_JS)
    boot = src[src.index("const READER_OFF"):]
    # Firebase is initialised only in the ON branch.
    off_branch = boot[boot.index("if (READER_OFF) {"): boot.index("} else {")]
    assert "initializeApp" not in off_branch
    assert "closed(" in off_branch
    # The sign-in flow and the book open only when the reader is on.
    assert "if (!READER_OFF) handleRedirectResult(app)" in src


def test_no_reader_code_was_deleted() -> None:
    """Owner: "dont delete any code yet tho for our built in reader"."""
    for rel in (
        "site/read.html", "site/reader.js", "site/epub-loader.js", "site/epub-range.js",
        "site/ebook-notes.js", "site/static/pdfjs",
    ):
        assert (REPO / rel).exists(), rel


def test_the_switch_is_TRACKED_IN_GIT_not_merely_on_disk() -> None:
    """deploy.yml ships the COMMITTED site/ tree. An untracked reader-config.js
    would 404 in production, which reads as OFF — and flipping it back would
    then do nothing there."""
    import subprocess

    out = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "site/reader-config.js"],
        cwd=REPO, capture_output=True, text=True,
    )
    assert out.returncode == 0, "site/reader-config.js is not tracked in git"
