"""The weekly cover look: see and settle PDFs whose cover is a page of text.

Owner, 2026-12-29: "have a Claude task to check the covers and if there is a
heavy text one we resolve them weekly". Run it where the library and the covers
folder are (the pipeline container). Steps: docs/access/PIPELINE.md.

    python scripts/pick_ebook_cover.py list
    python scripts/pick_ebook_cover.py look "Author/File.pdf" --pages 12 --out /tmp/look.jpg
    python scripts/pick_ebook_cover.py use  "Author/File.pdf" --page 3

`look` draws the first pages on one sheet, numbered from 1. `use` stages that
page and prints the entry to add to scripts/ebook_cover_overrides.json; it does
not edit the file, because that change is committed from a checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import build_ebook_manifest as bem  # noqa: E402

THUMB_PX, SHEET_COLUMNS = 480, 4


def find_pdf(rel: str) -> Path:
    root = Path(bem.ROOT_DIR).resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
        raise SystemExit(f"no such PDF in the library: {rel}")
    return path


def look(pdf: Path, pages: int, out: Path) -> int:
    import pymupdf
    from PIL import Image, ImageDraw

    thumbs = []
    with pymupdf.open(pdf) as doc:
        for number in range(min(pages, doc.page_count)):
            data = bem.render_pdf_page(doc[number], THUMB_PX, 80)
            image = Image.open(io.BytesIO(data)).convert("RGB") if data else Image.new("RGB", (THUMB_PX, THUMB_PX))
            image.thumbnail((THUMB_PX, THUMB_PX))
            thumbs.append(image)
    cell = THUMB_PX + 30
    rows = -(-len(thumbs) // SHEET_COLUMNS)
    sheet = Image.new("RGB", (cell * min(len(thumbs), SHEET_COLUMNS), cell * rows), "white")
    for i, image in enumerate(thumbs):
        x, y = cell * (i % SHEET_COLUMNS), cell * (i // SHEET_COLUMNS)
        ImageDraw.Draw(sheet).text((x + 6, y + 6), f"page {i + 1}", fill="red")
        sheet.paste(image, (x + 6, y + 24))
    sheet.save(out, "JPEG", quality=80)
    print(f"{len(thumbs)} page(s) -> {out}")
    return 0


def use(rel: str, pdf: Path, page: int) -> int:
    import pymupdf

    with pymupdf.open(pdf) as doc:
        if not 1 <= page <= doc.page_count:
            raise SystemExit(f"{rel} has {doc.page_count} page(s); page {page} does not exist")
        data = bem.render_pdf_page(doc[page - 1], bem.PDF_RENDER_LONGEST_PX, bem.PDF_RENDER_JPEG_QUALITY)
    if data and len(data) > bem.MAX_COVER_BYTES:
        data = bem.downscale_cover(data)
    key = bem._stage_cover_bytes(data, ".jpg", bem.EBOOK_COVERS_DIR, pdf.name) if data else None
    if not key:
        raise SystemExit(f"page {page} of {rel} could not be rendered as a cover")
    entry = {"key": key, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
             "fetched_from": f"page {page} of the PDF itself, staged by scripts/pick_ebook_cover.py",
             "why": f"Weekly cover look {date.today()}: page 1 is a page of text."}
    print(json.dumps({rel: entry}, indent=2, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_look = sub.add_parser("look")
    p_look.add_argument("path")
    p_look.add_argument("--pages", type=int, default=12)
    p_look.add_argument("--out", type=Path, required=True)
    p_use = sub.add_parser("use")
    p_use.add_argument("path")
    p_use.add_argument("--page", type=int, required=True)
    args = ap.parse_args(argv)

    if args.cmd == "list":
        manifest = json.loads(bem.OUT_PATH.read_text(encoding="utf-8"))
        if "text_page_covers" not in manifest:
            print("[ERROR] this manifest was built before the list existed; run the pipeline once")
            return 1
        print(json.dumps({"built": manifest["generated_at"], "text_pages": manifest["text_page_covers"],
                          "no_cover_at_all": manifest[bem.NEEDS_HUMAN_COVER_KEY]}, indent=2, ensure_ascii=False))
        return 0
    pdf = find_pdf(args.path)
    return look(pdf, args.pages, args.out) if args.cmd == "look" else use(args.path, pdf, args.page)


if __name__ == "__main__":
    sys.exit(main())
