/*
 * reader-config.js — THE ONE SWITCH for our built-in ebook reader (`/read`).
 *
 * Owner, 2026-12-08 ~19:15 Phoenix, verbatim: "yes, move them all to the
 * shelf and turn off our built in reader. dont delete any code yet tho for
 * our built in reader".
 *
 *   false (today) — every "Read" on the ebooks page opens the book in
 *                   Audiobookshelf (shelf.heygabi.ai) in a NEW TAB, through
 *                   site/shelf-link.js `shelfReadLinkFor`. A book with no
 *                   counterpart on the shelf shows NO Read action. `/read`
 *                   does not open a book; it says where reading went.
 *   true          — exactly the behaviour before 2026-12-08: the card's
 *                   "Read: Native | Shelf" group (or "Read →" when the shelf
 *                   has no counterpart) and a working `/read`.
 *
 * ⚠️ HOW TO FLIP IT BACK: change `false` to `true` on the one line below,
 * commit, and deploy. Nothing else changes — no reader code was deleted
 * (read.html, reader.js, the vendored pdf.js / foliate / zip.js,
 * epub-loader.js, epub-range.js, ebook-notes.js all still ship and keep their
 * tests).
 *
 * ⚠️ WHY A CLASSIC SCRIPT SETTING A GLOBAL, AND NOT A MODULE EXPORT. Two pages
 * read it and neither can take a module export the simple way:
 *   * `/read`'s CSP is `script-src 'self'` with NO 'unsafe-inline', so the
 *     flag cannot be an inline stamp — it has to be a same-origin FILE.
 *   * the rendering half of ebooks.html is a plain script that deliberately
 *     cannot import a module (it must survive a module failure).
 * Both pages load this with a RELATIVE `<script src="reader-config.js">` in
 * <head> (relative so `/dev/read` loads the dev copy), and classic scripts run
 * before every module, so reader.js and the ebooks module see it set.
 *
 * ⚠️ Readers test `=== true`. A missing or broken file therefore means OFF,
 * which is the current setting — never a half-on state.
 */
window.ESTATE_BUILT_IN_READER = false;
