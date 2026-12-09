"""
Download a purchased Audible book via audible-cli and convert it to m4b.

Used by auto_acquire to make acquisition fully hands-off: the top-50 audit
finds a missing purchase, this module pulls it with the owning account's
audible-cli profile and drops a tagged m4b into the container books dir,
where the next sync ingests it into the library.

Profiles are registered once per account with scripts/audible_cli_auth.py
(skylar + samantha). AAX files decrypt with the account's activation bytes;
AAXC files decrypt with the per-download voucher key/iv. Both are lossless
remuxes (-c copy) via ffmpeg.
"""

import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from app.config import SITE_DIR
from app.core import active_writer, audible_stage, proc_tree

PROJECT_ROOT = SITE_DIR.parent
DEFAULT_OUT = PROJECT_ROOT / "runtime" / "openaudible" / "books"

# Audible account user_id suffix -> audible-cli profile
PROFILE_BY_USER_SUFFIX = {
    "4I7OE4OQ": "skylar",
    "7QF7NMAA": "samantha",
    # paige (2026-09-21): suffix read off her rows in runtime/openaudible/books.json
    "TNJ4QOQA": "paige",
    # jamie (2026-12-03, owner N30): suffix read off the profile's auth (customer_info.user_id) after the sign-in
    "WC7UMX6Q": "jamie",
}
ALL_PROFILES = ["skylar", "samantha", "paige", "jamie"]


def find_ffmpeg():
    p = shutil.which("ffmpeg")
    if p:
        return p
    hits = glob.glob(str(Path.home() / "AppData/Local/Microsoft/WinGet/Packages/Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"))
    if hits:
        return hits[0]
    raise RuntimeError("ffmpeg not found (winget install Gyan.FFmpeg)")


def _run(args, timeout=7200):
    return proc_tree.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def _audible(profile, *args, timeout=7200):
    return _run([sys.executable, "-m", "audible_cli", "-P", profile, *args], timeout=timeout)


def _clear_readonly_and_retry(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path, ignore_errors=False):
    """shutil.rmtree that also removes READ-ONLY entries.

    ⚠️ This repo lives inside OneDrive, which marks the `_dl_<ASIN>` temp dirs
    read-only. Windows then refuses rmdir with WinError 5, a plain rmtree left
    the dir behind, and the NEXT attempt at the same book died on it before
    contacting Audible (three paige titles blocked for weeks, 38 dirs piled up
    — measured 2026-11-15: plain rmdir fails, rmdir after clearing the
    attribute succeeds)."""
    hook = "onexc" if sys.version_info >= (3, 12) else "onerror"
    try:
        shutil.rmtree(path, **{hook: _clear_readonly_and_retry})
    except OSError:
        if not ignore_errors:
            raise


def profile_for(user_id):
    for suffix, profile in PROFILE_BY_USER_SUFFIX.items():
        if (user_id or "").endswith(suffix):
            return profile
    return None


def activation_bytes(profile):
    r = _audible(profile, "activation-bytes", timeout=120)
    for line in reversed((r.stdout or "").strip().splitlines()):
        line = line.strip()
        if re.fullmatch(r"[0-9a-fA-F]{8}", line):
            return line
    raise RuntimeError(f"activation bytes not found for {profile}: {r.stdout} {r.stderr}")


def natural_key(path):
    """Sort parts the way a person numbers them: 'Day 2' before 'Day 16',
    and 'Bonus …' parts after the numbered ones.

    Filename order is all there is: Audible's own relationship `sort` reads
    999999999 for every part (measured 2026-10-20 on B07NJ92WBN), so plain
    text order put 'Bonus Meditation' ahead of 'Day 1'."""
    name = Path(path).name  # parts are '<Program>_<Part_title>-LC_…'
    bonus = re.search(r"(^|_)bonus_", name.lower()) is not None
    return [bonus] + [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _ffmeta_escape(value):
    """FFMETADATA1 needs '=', ';', '#', '\\' and newlines backslash-escaped."""
    return re.sub(r"([=;#\\\n])", r"\\\1", str(value))


def build_ffmetadata(global_tags, chapters):
    """An FFMETADATA1 document: global tags, then one chapter per
    (title, start_ms, end_ms). Pure, so it is unit-tested."""
    lines = [";FFMETADATA1"]
    lines += [f"{k}={_ffmeta_escape(v)}" for k, v in global_tags.items() if v]
    for ch_title, start, end in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start)}", f"END={int(end)}",
                  f"title={_ffmeta_escape(ch_title)}"]
    return "\n".join(lines) + "\n"


def _ffprobe(ffmpeg):
    p = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    if p.exists():
        return str(p)
    found = shutil.which("ffprobe")
    if found:
        return found
    raise RuntimeError("ffprobe not found next to ffmpeg")


def _probe(ffprobe, path):
    r = _run([ffprobe, "-v", "error", "-show_entries",
              "format=duration:format_tags:stream=codec_type,codec_name,sample_rate,channels",
              "-of", "json", str(path)], timeout=300)
    return json.loads(r.stdout or "{}")


def _decrypt_input(src, profile, ab_cache):
    """ffmpeg input args that decrypt one .aax/.aaxc file."""
    if src.suffix == ".aax":
        if profile not in ab_cache:
            ab_cache[profile] = activation_bytes(profile)
        return ["-activation_bytes", ab_cache[profile], "-i", str(src)]
    voucher = json.loads(src.with_suffix(".voucher").read_text(encoding="utf-8"))
    lic = voucher["content_license"]["license_response"]
    return ["-audible_key", lic["key"], "-audible_iv", lic["iv"], "-i", str(src)]


def _join_parts(ffmpeg, parts, profile, title, narrator, tmp, dest):
    """Join a multi-part title into ONE m4b, losslessly (-c copy), with one
    chapter per part named from that part's own title tag. Global tags come
    from the first part, with title/album set to the program's title, so the
    catalog reads it exactly like a single-file book. The cover is the first
    part's. Refuses rather than guesses if the parts' audio formats differ,
    because a stream-copy concat of mismatched AAC produces broken audio."""
    ffprobe = _ffprobe(ffmpeg)
    work = tmp / "_join"
    work.mkdir(exist_ok=True)
    ab_cache = {}
    decrypted, chapters, formats = [], [], set()
    t = 0.0
    for i, part in enumerate(parts):
        out = work / f"{i:03d}.m4a"
        r = _run([ffmpeg, "-y", *_decrypt_input(part, profile, ab_cache),
                  "-map", "0:a", "-c", "copy", str(out)], timeout=3600)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"decrypt failed for part {part.name}: {(r.stderr or '')[-300:]}")
        info = _probe(ffprobe, out)
        dur = float(info.get("format", {}).get("duration") or 0)
        if dur <= 0:
            raise RuntimeError(f"part {part.name} has no duration after decrypt")
        a = next(s for s in info.get("streams", []) if s.get("codec_type") == "audio")
        formats.add((a.get("codec_name"), a.get("sample_rate"), a.get("channels")))
        part_tags = _probe(ffprobe, part).get("format", {}).get("tags", {})
        if i == 0:
            first_tags = part_tags
        chapters.append((part_tags.get("title") or part.stem, round(t * 1000), round((t + dur) * 1000)))
        t += dur
        decrypted.append(out)
    if len(formats) != 1:
        raise RuntimeError(f"parts have mixed audio formats {sorted(formats)}; not joining")

    keep = ("artist", "album_artist", "genre", "date", "copyright", "comment", "description")
    tags = {k: first_tags.get(k) for k in keep}
    tags.update(title=title, album=title, composer=narrator or first_tags.get("composer"))
    meta = work / "meta.txt"
    meta.write_text(build_ffmetadata(tags, chapters), encoding="utf-8")
    listing = work / "list.txt"
    listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in decrypted), encoding="utf-8")

    cover = work / "cover.jpg"
    _run([ffmpeg, "-y", *_decrypt_input(parts[0], profile, ab_cache),
          "-map", "0:v:0", "-c", "copy", "-frames:v", "1", str(cover)], timeout=300)
    cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(meta)]
    if cover.exists() and cover.stat().st_size > 0:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "2:v",
                "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a"]
    cmd += ["-map_metadata", "1", "-map_chapters", "1", "-c:a", "copy", str(dest)]
    r = _run(cmd, timeout=3600)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg join failed: {(r.stderr or '')[-400:]}")


_UNABRIDGED = re.compile(r"\s*\(\s*unabridged\s*\)\s*$", re.IGNORECASE)
_SUBTITLE_SERIES = re.compile(r"^([^:,()]+?),\s*Book\s+(\d+(?:\.\d+)?)$", re.IGNORECASE)


def audible_tags(asin, meta, existing_title="", known_genre_paths=(), summary=""):
    """The tags this converter writes into the NEW m4b, from the audible-cli
    library export row (``meta``). Pure, so it is unit-tested.

    ⚠️ WHY (2026-11-24): a bare ``ffmpeg -c copy`` keeps Audible's CONTAINER
    tags, which are placeholders — ``©gen = "Audiobook"``, sometimes
    ``©day = "2000"`` (or the export's own "2200"), a title ending
    "(Unabridged)" — and writes no ASIN or series at all. 132 library files
    came out like that before this existed, and each needed a catalogue-side
    backfill (scripts/audible_backfill.json). OpenAudible, which tagged the
    rest of the library, writes Audible's real product data; this brings the
    converter level with it:

    * ``CDEK`` = ASIN (the corrections layer's preferred key);
    * ``SRNM``/``SRSQ`` = Audible's series and sequence, when it has one;
    * ``©gen`` = one Audible category ladder (``Top:Sub:Leaf``, OpenAudible's
      shape), only when it is a ladder the library already knows;
    * ``©day`` = the release date, unless Audible's is a placeholder;
    * ``©nam``/``©alb`` = the container title minus "(Unabridged)";
    * ``ldes`` = Audible's publisher summary as plain text (2026-11-24), when
      one was fetched — the container carries none, which is how 136 library
      files ended up with no description.

    Returns {atom: str}. Atoms with nothing real to say are left out, so the
    container's own value stays rather than being replaced by a guess."""
    from app.core import audible_backfill as ab

    meta = meta or {}
    out = {}
    if asin:
        out["CDEK"] = asin
    # Series: the export's ``series_title`` is Audible's FIRST series, which is
    # sometimes the umbrella ("The Cosmere", "Realm of the Elderlings 4") rather
    # than the series the book is numbered in. Measured 2026-11-24 against the
    # 728 OpenAudible files that carry both: equal 685 times; most of the 43
    # misses are umbrellas, and those come with NO sequence. So: a subtitle of
    # the exact form "Series, Book N" wins (it is how Audible numbers the book
    # on its own page); otherwise the export series is written only WITH a
    # sequence, never bare.
    m = _SUBTITLE_SERIES.match((meta.get("subtitle") or "").strip())
    if m:
        out["SRNM"], out["SRSQ"] = m.group(1).strip(), m.group(2)
    elif (meta.get("series_title") or "").strip() and str(meta.get("series_sequence") or "").strip():
        out["SRNM"] = meta["series_title"].strip()
        out["SRSQ"] = str(meta["series_sequence"]).strip()
    genre = ab.first_known_ladder(meta.get("genres") or "", list(known_genre_paths))
    if genre:
        out["\xa9gen"] = genre
    rd = (meta.get("release_date") or "").strip()
    if rd and not ab.is_placeholder_year(rd):
        out["\xa9day"] = rd
    t = _UNABRIDGED.sub("", existing_title or "").strip()
    if t and t != (existing_title or "").strip():
        out["\xa9nam"] = t
        out["\xa9alb"] = t
    if (summary or "").strip():
        out["ldes"] = summary.strip()
    return out


def fetch_publisher_summary(asin, profile, timeout=90):
    """Audible's public publisher summary for one ASIN, as plain text, or ''.

    A read-only catalogue call (``audible api 1.0/catalog/products/<asin>``).
    Any failure — no profile, network, a changed response — returns '' so a
    download never fails for want of a blurb; the catalogue backfill
    (scripts/audible_backfill.json) is the second chance."""
    if not (asin and profile):
        return ""
    try:
        r = _audible(profile, "api", f"1.0/catalog/products/{asin}",
                     "-p", "response_groups=product_desc,product_extended_attrs", timeout=timeout)
        if r.returncode != 0:
            return ""
        from app.metadata import _html_to_plain_text

        product = json.loads(r.stdout or "{}").get("product") or {}
        return _html_to_plain_text(product.get("publisher_summary") or "")
    except Exception:  # noqa: BLE001 — a missing blurb is never fatal
        return ""


def write_audible_tags(dest, asin, meta, summary=""):
    """Write ``audible_tags`` into the m4b this converter just CREATED.

    Only ever called on our own fresh output file, never on a library file —
    purchased media in the library is not retagged."""
    from mutagen.mp4 import MP4

    from app.core import audible_backfill as ab

    mp4 = MP4(str(dest))
    if mp4.tags is None:
        mp4.add_tags()
    current = mp4.tags.get("\xa9nam")
    current_title = str(current[0]) if current else ""
    # A description the container already carries is kept, never replaced.
    if any(str((mp4.tags.get(k) or [""])[0]).strip() for k in ("ldes", "desc", "\xa9cmt")):
        summary = ""
    tags = audible_tags(asin, meta, current_title, ab.genre_paths(), summary)
    for atom, value in tags.items():
        mp4.tags[atom] = [value]
    mp4.save()
    return tags


AAX_FIRST = "--aax-fallback"
AAXC_ONLY = "--aaxc"


def download_attempts(profiles):
    """The (profile, mode) pairs to try, in order: every profile the old way
    first, then every profile with AAXC.

    ⚠️ Why the second pass (owner, 2026-12-08: "Yes, build it"). With
    `--aax-fallback` audible-cli 0.3.3 asks the LEGACY AAX link first and only
    falls back to AAXC on NotDownloadableAsAAX. For some purchases that link
    answers HTML "No Library Record Found", which raises nothing of the kind, so
    no file and no fallback: Savannah, Torith and Bronze Rank Brewer (jamie)
    failed every tick, and Savannah's failures walked the purchase audit back to
    one tick an hour. Measured that evening: all three are Active Purchases, and
    `--aaxc` (the licence request) downloaded every one of them at once.

    Old way first, because it is what every other book in the library came
    through, and a book's first attempt should not change route. AAXC is the
    retry, tried only after the old way found no file under ANY profile."""
    return [(p, AAX_FIRST) for p in profiles] + [(p, AAXC_ONLY) for p in profiles]


def download_and_convert(asin, title, profile=None, out_dir=DEFAULT_OUT, narrator=None, meta=None):
    """Download one book and place <safe title>.m4b in out_dir.
    Returns the m4b Path. Raises on failure.

    Audible AAX/AAXC files don't tag the narrator, but the catalog reads it
    from the m4b's composer (\\xa9wrt) tag — so when we know the narrator (from
    the audible-cli library export) we write it in during the remux. Without
    this the promote guard's core-features audit rejects the book for a
    missing narrator.

    ``meta`` is the audible-cli library export row for this ASIN; when given,
    the new file also gets the ASIN, series, genre, release date and a clean
    title (``write_audible_tags``). A tagging failure is reported, not fatal:
    the audio is fine and the catalogue backfill still covers it."""
    ffmpeg = find_ffmpeg()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / f"_dl_{asin}"
    if tmp.exists():
        _rmtree(tmp)
    tmp.mkdir()

    profiles = [profile] if profile else ALL_PROFILES
    errors = []
    got = False
    audio = []
    for prof, mode in download_attempts(profiles):
        if any(tmp.iterdir()):  # a failed attempt's leftovers must not count as audio
            _rmtree(tmp)
            tmp.mkdir()
        r = _audible(prof, "download", "--asin", asin, mode,
                     "--output-dir", str(tmp), "--timeout", "0")
        # ⚠️ rglob, not glob: a MULTI-PART title (Audible's fitness/meditation
        # programs, Letters From Camp) lands as a SUBFOLDER of parts, and a
        # top-level glob found nothing, so all 8 such purchases failed
        # (2026-10-20) after downloading every part.
        audio = list(tmp.rglob("*.aax")) + list(tmp.rglob("*.aaxc"))
        if audio:
            profile = prof
            got = True
            if mode == AAXC_ONLY:
                print(f"  [AAXC] {title}: the legacy AAX link gave no file; the AAXC licence did")
            break
        errors.append(f"[{prof} {mode}] {(r.stderr or r.stdout or '').strip()[-300:]}")
    if not got:
        _rmtree(tmp, ignore_errors=True)
        # Every attempt's text, not just the last: license_refused looks for
        # audible-cli's AAXC refusal wording anywhere in this message.
        raise RuntimeError(f"download failed for {asin} ({title}): {' | '.join(errors)[-1200:]}")

    safe_title = re.sub(r'[<>:"/\\|?*]', "-", title).strip() or asin
    dest = out_dir / f"{safe_title}.m4b"

    if len(audio) > 1:
        _join_parts(ffmpeg, sorted(audio, key=natural_key), profile, title, narrator, tmp, dest)
        _rmtree(tmp, ignore_errors=True)
        _tag_new_file(dest, asin, meta, profile)
        return dest

    src = audio[0]
    # ⚠️ NOT `meta`: that name is the export row, and reusing it here (as this
    # line did until 2026-11-24 evening) handed ffmpeg's argument list to
    # _tag_new_file, so a single-file download got no Audible tags at all.
    ff_meta = ["-metadata", f"composer={narrator}"] if narrator else []
    if src.suffix == ".aax":
        ab = activation_bytes(profile)
        cmd = [ffmpeg, "-y", "-activation_bytes", ab, "-i", str(src),
               "-c", "copy", *ff_meta, str(dest)]
    else:  # .aaxc — voucher json sits next to it
        voucher = json.loads(src.with_suffix(".voucher").read_text(encoding="utf-8"))
        lic = voucher["content_license"]["license_response"]
        cmd = [ffmpeg, "-y", "-audible_key", lic["key"], "-audible_iv", lic["iv"],
               "-i", str(src), "-c", "copy", *ff_meta, str(dest)]
    r = _run(cmd, timeout=3600)
    if r.returncode != 0 or not dest.exists():
        raise RuntimeError(f"ffmpeg convert failed: {(r.stderr or '')[-400:]}")
    _rmtree(tmp, ignore_errors=True)
    _tag_new_file(dest, asin, meta, profile)
    return dest


def _tag_new_file(dest, asin, meta, profile=None):
    try:
        written = write_audible_tags(dest, asin, meta, fetch_publisher_summary(asin, profile))
        print(f"  [TAGS] {dest.name}: wrote {', '.join(sorted(written)) or 'nothing'}")
    except Exception as e:  # noqa: BLE001 — the audio is good; the catalogue backfill still covers it
        print(f"  [WARN] could not write Audible tags into {dest.name}: {e}")


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--asin", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--profile", choices=ALL_PROFILES)
    parser.add_argument("--narrator", default=None, help="write as composer/narrator tag")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    with audible_stage.running():
        why = active_writer.refusal()
        if why:  # one machine downloads, and one machine owns the Audible sign-in
            print(f"[REFUSED] {why}")
            return active_writer.EXIT_NOT_WRITER
        dest = download_and_convert(args.asin, args.title, args.profile,
                                    Path(args.out_dir), narrator=args.narrator)
    print(f"OK: {dest} ({dest.stat().st_size/1e6:.0f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
