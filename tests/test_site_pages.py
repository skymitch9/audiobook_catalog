"""
The verbatim template pages (guess-game.html, ebooks.html) and their wiring.

These pages are copied AS-IS from app/web/templates/ into site/ by
app/writers.py on every build — no substitution, unlike index.html. The tests
pin the copy step and the contracts the ebooks page (ebook-split design,
phase 1) must keep:

  - data at RUNTIME: every book arrives from the gated manifest endpoint with
    a bearer, so a manifest refresh updates the page with NO html rebuild and
    a view-source of the page holds no book, no filename and no file link.
    (⚠️ This bullet used to say "display-only … offers no downloads". That
    stopped being true on 2026-09-06, PHASE 4b: the reading card now grows a
    "Download file" button — but ONLY for a caller the Worker said holds the
    ladder's `download` capability, floor `admin`. The tests below pin the
    conditional, the transport and the refusal wording; the old assertion is
    kept in spirit as "no `<a download>` anywhere", which is still true and
    for a load-bearing reason: the route needs an Authorization header that
    no plain link can carry.)
  - honesty: the manifest's `source` field distinguishes metadata read out of
    the file ('opf') from metadata guessed off the filename ('filename');
    the page must keep the provisional rows visibly provisional
  - own identity (owner, 2026-08-17): the ebooks page is ITS OWN THING —
    its parent is the estate front door (heygabi.ai), not the audiobook
    catalog. It stays out of the audiobook nav family in both directions,
    carries its own title/favicon, and wears its own paper-and-ink theme
    (light and dark both defined) instead of the estate theme stylesheets.
"""

from pathlib import Path

from app.web.html_builder import TEMPLATE_DIR
from app.writers import STATIC_TEMPLATE_PAGES, _copy_template_pages_to_site


def _template(name: str) -> str:
    return (TEMPLATE_DIR / name).read_text(encoding="utf-8")


class TestTemplatePageCopy:
    def test_both_pages_are_registered(self):
        # Order is unimportant; membership is the contract. Dropping either
        # name silently un-ships that page on the next full build.
        assert "guess-game.html" in STATIC_TEMPLATE_PAGES
        assert "ebooks.html" in STATIC_TEMPLATE_PAGES

    def test_registered_templates_exist(self):
        for name in STATIC_TEMPLATE_PAGES:
            assert (TEMPLATE_DIR / name).is_file(), f"missing template: {name}"

    def test_copy_is_verbatim(self, tmp_path):
        _copy_template_pages_to_site(tmp_path)
        for name in STATIC_TEMPLATE_PAGES:
            copied = (tmp_path / name).read_bytes()
            assert copied == (TEMPLATE_DIR / name).read_bytes(), (
                f"{name} must be copied byte-for-byte — these pages take no "
                "substitution; edit the template, never site/"
            )


class TestEbooksPageContracts:
    def test_fetches_the_GATED_manifest_with_a_bearer(self):
        """⚠️ SUPERSEDES test_fetches_manifest_same_origin_relative (2026-08-17).

        The page used to fetch the RELATIVE 'ebooks.json' so each lane read
        its own manifest. That file left the deployment AND left git with the
        permission gate (owner directive: "ebooks should be like the other
        site where we grant permission to view it. I don't want people
        scraping my books"), so a relative fetch would now 404 on both lanes.

        What replaced it, and what this pins: the absolute gated endpoint,
        called with a bearer. A same-origin relative fetch reappearing here
        would mean someone put the manifest back in the deployment.
        """
        html = _template("ebooks.html")
        assert "https://audiobook-api.heygabi.ai/api/ebooks/manifest" in html
        assert "Authorization" in html and "Bearer" in html, (
            "the manifest is bearer-gated — a fetch without one is a 401"
        )
        assert "fetch('ebooks.json'" not in html, (
            "the relative manifest fetch is gone; it would 404 and, if it did "
            "not, it would mean the shelf is public again"
        )

    def test_the_gate_has_a_distinct_sentence_for_each_cause(self):
        # §1e: not signed in ≠ awaiting approval ≠ no grant ≠ an outage.
        # One message for four causes sends people to ask for access they
        # already hold. The Worker writes the specific sentences; the page
        # must carry the signed-out one and must tell 401 from 403 from the
        # rest rather than collapsing them.
        html = _template("ebooks.html")
        assert "res.status === 401" in html
        assert "res.status === 403" in html
        outage = "Can’t reach the shelf. Try again soon."
        assert outage in html, "an outage must not read as a permission problem"
        assert "Ebooks are closed to you. Ask Mitch." in html, "the 403 fallback"
        assert "Sign in with Google" in html

    def test_no_book_data_and_no_direct_file_links_in_the_page_source(self):
        # The page is a SHIM: every book arrives at runtime, behind the gate.
        # A view-source of the signed-out page must be a shelf with no books.
        html = _template("ebooks.html")
        for ext in (".epub'", '.epub"', ".pdf'", '.pdf"'):
            assert ext not in html, "no direct file links — and no filenames at all"

    def test_the_download_control_is_rendered_ONLY_on_can_download(self):
        # PHASE 4b, 2026-09-06. ROLES.md §1e: a control the role cannot use is
        # NOT RENDERED — not greyed, not refusing on click. The page's own
        # answer for that question is the gated manifest's `can_download`,
        # which is the Worker's `can(role, 'download')` (floor `admin`).
        #
        # Mutation that reddens: drawing the button unconditionally, or
        # loosening the strict-true read so an older Worker's missing field
        # renders a button.
        html = _template("ebooks.html")
        assert "manifest.can_download === true" in html, (
            "can_download must be read STRICTLY true — a manifest from an "
            "older Worker carries no such field and must draw no button"
        )
        assert "if (canDownload && typeof downloader === 'function' && b.anchor)" in html, (
            "the Download button must be behind BOTH the capability answer "
            "and a registered transport"
        )

    def test_download_is_a_button_because_a_link_cannot_carry_a_bearer(self):
        # The old "display-only" assertion, kept and re-aimed. `<a download>`
        # is still forbidden — not for modesty but because
        # GET /api/download/:anchor needs an Authorization header, and a plain
        # cross-origin link would send an anonymous request and meet a 401:
        # a dead button that looks like a broken site.
        html = _template("ebooks.html")
        assert "<a download" not in html.lower()
        assert '<button type="button" class="eb-download"' in html
        assert "/api/download/" in html
        assert "Authorization: 'Bearer ' + token" in html

    def test_a_download_refusal_shows_the_workers_own_sentence(self):
        # §1e: never a bare status, never a raw body. The Worker's `detail` is
        # already worded and is passed through verbatim; a transport failure is
        # worded as an OUTAGE, because a network error is not a permission
        # decision. Mutation that reddens: rendering res.status anywhere.
        html = _template("ebooks.html")
        assert "typeof body.detail === 'string'" in html, (
            "the Worker's own worded refusal must be passed through"
        )
        assert "Can’t reach the server. Try again soon." in html
        # ⚠️ Branching ON a status is fine and the gate does it (401 -> "sign
        # in again"); what is forbidden is a status reaching a person's EYES.
        # So the assertion is about CONCATENATION, not about the word.
        assert "+ res.status" not in html, "a person must never see a bare status"
        assert "res.status +" not in html, "a person must never see a bare status"
        assert "${res.status}" not in html, "a person must never see a bare status"

    def test_filename_sourced_rows_are_marked_provisional(self):
        html = _template("ebooks.html")
        assert "b.source === 'filename'" in html
        assert "unverified metadata" in html

    def test_page_is_outside_the_audiobook_nav_family(self):
        # Own identity: the page's parent is the estate front door, so it
        # must NOT link into the audiobook site's page family. The single
        # allowed cross-reference is the quiet absolute "also in the pool"
        # link to the audiobooks hostname.
        html = _template("ebooks.html")
        for target in ("index.html", "community.html", "clubs.html",
                       "stats.html", "guess-game.html"):
            assert f'href="{target}"' not in html, (
                f"ebooks.html must not link the audiobook nav family ({target})"
            )
        assert 'href="https://heygabi.ai"' in html, (
            "the masthead/footer must point at the estate front door"
        )
        assert 'href="https://audiobooks.heygabi.ai"' in html, (
            "the one quiet cross-link to the audiobook pool"
        )

    def test_own_title_and_favicon(self):
        html = _template("ebooks.html")
        title = html.split("<title>")[1].split("</title>")[0]
        assert "Audiobook Catalog" not in title, (
            "the page's <title> must stand alone, no audiobook-site suffix"
        )
        assert "Ebooks" in title
        assert 'href="data:image/svg+xml,' in html, (
            "own inline-SVG favicon, not the audiobook site's favicon.png"
        )
        assert "favicon.png" not in html

    def test_own_theme_not_the_estate_stylesheets(self):
        # The look is self-contained: no estate-theme.css / ab-bridge.css.
        # theme.js alone is kept so the shared account modal's Appearance
        # controls stay live (the page honours data-mode, ignores data-theme).
        # Match the <link> hrefs, not bare names — the template's own comments
        # are allowed to TALK about the stylesheets it refuses to load.
        html = _template("ebooks.html")
        assert 'href="static/css/estate-theme.css"' not in html
        assert 'href="static/css/ab-bridge.css"' not in html
        assert '<link rel="stylesheet"' not in html, (
            "the whole look is inline — no external stylesheets at all"
        )
        assert 'src="static/js/theme.js"' in html
        # Dark mode must be complete both ways: the estate mode stamp and the
        # scriptless OS-preference fallback.
        assert 'html[data-mode="dark"]' in html
        assert "prefers-color-scheme: dark" in html

    def test_index_template_does_not_link_the_ebooks_page(self):
        # The 📖 Ebooks nav button was removed on the owner's word
        # (2026-08-17): the ebooks page is not part of the audiobook nav.
        assert 'href="ebooks.html"' not in _template("index.html")

    def test_read_template_does_not_link_back_to_the_audiobook_site(self):
        """Owner, 2026-08-17: "ebooks has a link to audiobooks on the reader
        page. remove that we dont need to go back to audiobnook page".

        The SAME decision as the removed 📖 Ebooks button above, pointing the
        other way: the two are deliberately different sites now, and the way
        out of the reader is the ebook SHELF. This is a string-pin because the
        link is one convenient-looking anchor away from coming back, and
        nothing else would notice.

        ⚠️ Phrased about the audiobook HOST, not about the word "audiobooks" —
        the page's own comments explain this rule at length and would trip a
        naive substring search. `audiobook-api.heygabi.ai` is the gated Worker
        and is a different thing entirely; only the SITE is forbidden.
        """
        html = _template("read.html")
        assert 'href="https://audiobooks.heygabi.ai' not in html, (
            "the reader must not link back to the audiobook site — the way out "
            "is the ebook shelf (owner, 2026-08-17)"
        )
        # And the way home still exists, or removing the link would just have
        # made a page with no exit.
        assert 'href="ebooks"' in html

    def test_the_reader_page_offers_three_reading_modes(self):
        """Owner, 2026-08-17: "we need to be able to set the pages white and
        the font black or vice versa as well as make it match the theme".

        ⚠️ The mode blocks are pinned WITH their `[data-mode]` twin, because
        that second selector is the whole reason the feature works. A lone
        `html[data-read-mode="paper"]` scores (0,1,1) and LOSES to the dark
        fallback's `html:not([data-mode="light"])` at (0,2,1) — so "paper"
        would appear selected and change nothing for anybody whose OS is dark
        and who never touched the theme cog.
        """
        html = _template("read.html")
        assert 'src="read-mode.js"' in html, "the mode must be stamped before first paint"
        assert 'id="rd-mode"' in html
        for mode in ("paper", "ink"):
            assert f'html[data-read-mode="{mode}"]' in html
            assert f'html[data-read-mode="{mode}"][data-mode]' in html, (
                "without the [data-mode] twin this mode loses to the "
                "prefers-color-scheme block and silently does nothing"
            )
        # ⚠️ The <option>s are built by read-mode.js from its own registry —
        # markup carrying its own list is how theme.js's theme list drifted
        # across four sites. The element must ship EMPTY.
        assert '<select id="rd-mode" aria-label="Page colours"></select>' in html


class TestBookshelfContracts:
    """The cover-first redesign (owner, 2026-08-17: "it can't be a raw list").

    Grid of covers -> reading card -> chips, wearing the page's own
    paper-and-ink identity. String-pins in the file's idiom: each assert names
    a behaviour the page must keep, not an implementation detail for its own
    sake.
    """

    def test_shelf_is_a_cover_grid_not_a_list(self):
        html = _template("ebooks.html")
        assert 'class="eb-shelf"' in html
        assert ".eb-shelf{" in html and "display:grid" in html
        assert 'class="eb-tile"' in html.replace("'eb-tile'", "")  # rendered tiles

    def test_cover_images_lazy_load(self):
        html = _template("ebooks.html")
        assert 'loading="lazy"' in html
        assert 'decoding="async"' in html

    def test_placeholder_spine_is_the_designed_default_not_an_error(self):
        # The spine is ALWAYS rendered under the (optional) image, so zero
        # resolved covers — or a failed image load — still looks like a
        # deliberate bookcase. cover_url is optional per row, never required.
        html = _template("ebooks.html")
        assert 'class="eb-spine"' in html
        assert "eb-spine-title" in html and "eb-spine-author" in html
        assert "b.cover_url" in html  # image only when the manifest has one
        assert "addEventListener('error'" in html  # broken art -> spine, not glyph
        assert "classList.remove('has-img')" in html

    def test_cover_url_is_escaped_into_the_img_src(self):
        assert "esc(b.cover_url)" in _template("ebooks.html")

    def test_format_badge_rides_the_cover(self):
        html = _template("ebooks.html")
        assert 'class="eb-fmt"' in html
        assert ".eb-fmt{" in html and "position:absolute" in html

    def test_reading_card_is_a_dialog_in_the_pages_idiom(self):
        html = _template("ebooks.html")
        assert 'role="dialog"' in html and 'aria-modal="true"' in html
        assert 'aria-labelledby="eb-card-title"' in html
        assert "'Escape'" in html  # Esc closes
        assert 'aria-label="Close"' in html

    def test_reading_card_keeps_the_provisional_pill(self):
        # The honesty contract follows the row into the card.
        html = _template("ebooks.html")
        assert "b.source === 'filename'" in html
        assert "unverified metadata" in html

    def test_also_on_audio_links_the_audiobook_hash_search(self):
        # Matched rows link the audiobook catalog's own #q= search — the
        # catalog's only book anchor (same contract as index_push's
        # detail_url_for), URLSearchParams-encoded.
        html = _template("ebooks.html")
        assert "Also on audio" in html
        assert "https://audiobooks.heygabi.ai/#" in html
        assert "URLSearchParams" in html

    def test_also_on_audio_is_gated_on_a_resolved_audiobook_not_a_folder(self):
        # 🔴 THE DEAD-BUTTON FIX, 2026-09-02. `beside_audiobook` is the name of
        # the FOLDER the file sits in, which every ebook in an author/series
        # folder carries whether or not an audiobook was ever matched — gating
        # on it drew "Also on audio →" for rows with nothing behind them, and
        # searched the ebook's own (third) spelling of the title so even a
        # matched row could land on an empty result. `audiobook_title` is the
        # conservative join's answer: a raw title of a real site/catalog.csv
        # row. Absent means absent, and the honest rendering of absent is no
        # control at all (ROLES.md §1e).
        html = _template("ebooks.html")
        assert "var audio = b.audiobook_title" in html, (
            "the Also-on-audio control must be gated on a RESOLVED audiobook"
        )
        assert "q: String(b.audiobook_title)" in html, (
            "it must search the catalog's own spelling, never the ebook's"
        )
        assert "q: String(b.title || '')" not in html

    def test_multiple_audio_editions_are_said_out_loud(self):
        # The ebook echo of the library's "You own N audiobooks", off the
        # manifest's measured `audio_edition_count` (scripts/
        # build_ebook_manifest.py::_edition_pick). Rendered only above 1: "1
        # audiobook" is what the Also-on-audio link already says.
        html = _template("ebooks.html")
        assert "Number(b.audio_edition_count)" in html
        assert "editions > 1" in html
        assert "audiobooks</span>" in html
        assert "Audio editions" in html

    def test_spine_cloth_tones_exist_in_both_schemes(self):
        # Placeholders must look right in light AND dark — no colour may live
        # in only one scheme (the file's own rule).
        html = _template("ebooks.html")
        for var in ("--cloth-1", "--cloth-2", "--cloth-3", "--cloth-4", "--cloth-ink"):
            assert html.count(var + ":") >= 3, (
                f"{var} must be defined on :root, the data-mode stamp, and the "
                "prefers-color-scheme fallback"
            )

    def test_sort_offers_title_author_newest_size(self):
        html = _template("ebooks.html")
        for value in ("title", "author", "modified", "size"):
            assert f'<option value="{value}">' in html

    def test_search_and_format_chips_survive_the_redesign(self):
        html = _template("ebooks.html")
        assert 'id="eb-search"' in html
        assert "format-chip" in html
        assert "activeFormats" in html


class TestShowPdfsCheckbox:
    """PDFs are hidden by default behind a checkbox (owner, 2026-08-17).

    The owner's decision instead of a cover hunt for them: they are game
    handbooks and household documents, and they are the one format with no
    embedded art to extract. The contract that matters is that HIDDEN MEANS
    HIDDEN — the grid, this page's search, and the format chips must all agree,
    because a "168 ebooks" count that includes rows you cannot reach is the
    kind of quiet lie that costs an afternoon.
    """

    def test_the_checkbox_exists_and_is_unticked_in_the_markup(self):
        html = _template("ebooks.html")
        assert 'id="eb-show-pdfs"' in html
        assert "Show PDFs" in html
        # DEFAULT OFF: no `checked` attribute anywhere on the input.
        checkbox = html.split('id="eb-show-pdfs"')[0].rsplit("<input", 1)[1] + html.split(
            'id="eb-show-pdfs"'
        )[1].split(">")[0]
        assert "checked" not in checkbox, "the PDF checkbox must ship unticked"

    def test_the_preference_persists_in_localstorage(self):
        html = _template("ebooks.html")
        assert "eb:showPdfs" in html
        assert "localStorage.getItem" in html and "localStorage.setItem" in html

    def test_storage_failure_cannot_take_the_shelf_down(self):
        # Private-mode Safari and locked-down profiles throw on localStorage.
        html = _template("ebooks.html")
        prefs = html.split("function readPdfPref")[1].split("function isHiddenFormat")[0]
        assert "try {" in prefs and "catch" in prefs

    def test_hidden_means_hidden_in_the_search_and_the_chips_too(self):
        html = _template("ebooks.html")
        assert "function eligibleBooks" in html
        # The search filter and the chip census both read the eligible pool,
        # never allBooks — that is what makes "hidden" mean hidden.
        search_fn = html.split("function visibleBooks")[1].split("function render(")[0]
        assert "eligibleBooks()" in search_fn and "allBooks.filter" not in search_fn
        chips_fn = html.split("function renderChips")[1].split("function renderPdfToggle")[0]
        assert "eligibleBooks()" in chips_fn

    def test_the_count_describes_the_pool_the_reader_can_actually_reach(self):
        render_fn = _template("ebooks.html").split("function render(")[1].split("function renderChips")[0]
        assert "eligibleBooks()" in render_fn
        assert "allBooks.length" not in render_fn


class TestDeepLinkAnchors:
    """Per-book anchors, so estate search lands on the book (2026-08-17).

    ⚠️ ONE implementation of the anchor id, in
    scripts/build_ebook_manifest.ebook_anchor(); the page READS the manifest's
    `anchor` field and app/index_push.py builds detail_url from the same value.
    A recomputation here would break every deep link SILENTLY — the page would
    simply not scroll, with no error anywhere — which is exactly why this is
    pinned by a test rather than left to a comment.
    """

    def test_tiles_carry_the_manifests_anchor_as_their_element_id(self):
        html = _template("ebooks.html")
        assert "b.anchor" in html
        assert "esc(b.anchor)" in html, "the id must be escaped like every other field"

    def test_the_page_never_recomputes_the_anchor(self):
        html = _template("ebooks.html")
        for hint in ("sha256", "createHash", "crypto.subtle"):
            assert hint not in html, (
                f"'{hint}' suggests the page is deriving the anchor itself — it must "
                "read the manifest's value (build_ebook_manifest.ebook_anchor is the "
                "one implementation)"
            )

    def test_a_hash_on_load_scrolls_to_the_book_and_opens_its_card(self):
        html = _template("ebooks.html")
        assert "function goToAnchor" in html
        assert "scrollIntoView" in html
        assert "goToAnchor();" in html.split("renderChips();")[-1], (
            "deep links must resolve AFTER the manifest loads — the tiles do not "
            "exist before that, which is why the browser's own fragment scroll cannot do it"
        )
        assert "addEventListener('hashchange'" in html

    def test_a_deep_link_to_a_pdf_is_not_a_dead_link(self):
        # Arriving at a hidden PDF reveals it rather than silently doing
        # nothing...
        goto = _template("ebooks.html").split("function goToAnchor")[1].split("function openCard")[0]
        assert "isHiddenFormat(b)" in goto
        assert "showPdfs = true" in goto

    def test_a_deep_link_does_not_rewrite_the_stored_preference(self):
        # ...but FOR THIS VISIT ONLY. The owner asked for default-off, and
        # following one search result is not the same as ticking the box;
        # silently flipping a stored default is a surprise nobody asked for.
        goto = _template("ebooks.html").split("function goToAnchor")[1].split("function openCard")[0]
        assert "writePdfPref" not in goto, (
            "a deep link must reveal PDFs without persisting the preference"
        )

    def test_opening_a_card_makes_the_url_copyable_without_re_scrolling(self):
        html = _template("ebooks.html")
        assert "history.replaceState" in html
        assert "location.hash = " not in html, (
            "assigning location.hash re-scrolls the page mid-dialog; replaceState does not"
        )
