#!/usr/bin/env python3
"""Ebook drop intake — the mapped drive's other half (owner order 2026-12-15:
"Build mapped drive" for "ebooks … that need to be renamed and sorted").

Runs on docker1 as root from ebook-drop-intake.timer (daily 00:00 Phoenix; owner
2026-12-15: Kindle ebooks come monthly or less). Deployed to the server's
bin folder; source of truth is this file in git. Its folders come from the unit's
Environment= lines (EBOOK_DROP_DIR, EBOOK_LIBRARY_DIR) — no server path is written here.

What it does with each file at the TOP of the share (EBOOK_DROP_DIR):

  *.epub          -> renamed "Title - Author.epub" by the pipeline's OWN STEP 1a
                     code (scripts/rename_epubs.get_epub_metadata +
                     sanitize_filename, run inside the audiobook-pipeline
                     container), then moved to the LIBRARY ROOT. The pipeline's
                     STEP 1c (sort_standalone_ebooks) files it into the author
                     folder by the book's own OPF author, creating the folder if
                     needed, and sets aside a same-name duplicate. This script
                     deliberately has NO renamer or author resolver of its own:
                     one canonical implementation of each.
  *_nodrm_<n>.epub, .kfx-zip, .kfx, .azw, .azw3, .azw4, .prc, .mobi
                  -> moved to "_set aside/" in the share (second conversions and
                     DRM'd Kindle sources; the 2026-11-24 precedent). Never
                     deleted — the owner empties that folder.
  anything else   -> left where it is, with a line in "_intake-log.txt".

Rules: never overwrite anything; only touch a file whose mtime is older than
SETTLE_S (Epubor/SMB write in place); skip the whole tick while the pipeline
lock is held; ONE pipeline_requests run per batch, through the one door
(app.core.pipeline_requests.request_run). Every decision is a line in the
share's _intake-log.txt so a failure is never silent.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

DROP = Path(os.environ.get("EBOOK_DROP_DIR", "") or "/nonexistent-ebook-drop")
LIBRARY = Path(os.environ.get("EBOOK_LIBRARY_DIR", "") or "/nonexistent-library")
SET_ASIDE = DROP / "_set aside"
LOG = DROP / "_intake-log.txt"
STATE = Path(os.environ.get("EBOOK_DROP_STATE", "/var/lib/ebook-drop/left.json"))
LOCK = Path("/var/lib/docker/volumes/audiobook-pipeline_output/_data/pipeline.lock")
CONTAINER = "audiobook-pipeline"
SETTLE_S = int(os.environ.get("EBOOK_DROP_SETTLE_S", "120"))
OWNER_UID = OWNER_GID = 2001  # the library's owner (no host account by design)
DRY_RUN = "--dry-run" in sys.argv

SET_ASIDE_EXTS = {".kfx-zip", ".kfx", ".azw", ".azw3", ".azw4", ".prc", ".mobi"}
SECOND_CONVERSION = re.compile(r"_nodrm_\d+\.epub$", re.IGNORECASE)

# Runs INSIDE the container: the pipeline's own STEP 1a naming, nothing else.
# The epub arrives on stdin (the container's root filesystem is read-only, so
# `docker cp` cannot place it) and is written to the container's own temp dir.
NAMER = (
    "import json,sys,tempfile,os; from pathlib import Path; sys.path.insert(0,'/repo');"
    "from scripts.rename_epubs import get_epub_metadata, sanitize_filename;"
    "fd,tmp=tempfile.mkstemp(suffix='.epub'); os.write(fd, sys.stdin.buffer.read()); os.close(fd);"
    "m=get_epub_metadata(Path(tmp)) or {}; os.remove(tmp);"
    "t=(m.get('title') or '').strip(); a=(m.get('author') or '').strip();"
    "print(json.dumps({'title':t,'author':a,"
    "'name': sanitize_filename(f'{t} - {a}.epub' if a else f'{t}.epub') if t else ''}))"
)


def give_to_share(p: Path) -> None:
    """Root makes these; the owner must be able to read/delete them on Z:."""
    try:
        import pwd
        pw = pwd.getpwnam("ebookdrop")
        os.chown(p, pw.pw_uid, pw.pw_gid)
        os.chmod(p, 0o2775 if p.is_dir() else 0o664)
    except (KeyError, OSError):
        pass


def log(line: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    text = f"{stamp}  {line}"
    print(text, flush=True)
    if DRY_RUN:
        return
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(text + "\n")
    give_to_share(LOG)


_left: dict[str, str] = {}


def left(p: Path, why: str) -> None:
    """Leave the file in the share and log WHY — once per version of the file."""
    try:
        st = p.stat()
        key = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return
    if _left.get(p.name) != key:
        log(f"LEFT  {p.name}  ({why})")
    _left[p.name] = key


def settled(p: Path) -> bool:
    try:
        return time.time() - p.stat().st_mtime >= SETTLE_S
    except OSError:
        return False


def unique_in(folder: Path, name: str) -> Path:
    """A free name in folder: name, then 'stem (2).ext', ... Never overwrites."""
    target = folder / name
    stem, ext = os.path.splitext(name)
    n = 2
    while target.exists():
        target = folder / f"{stem} ({n}){ext}"
        n += 1
    return target


def set_aside(p: Path, why: str) -> None:
    if DRY_RUN:
        log(f"WOULD SET ASIDE  {p.name}  ({why})")
        return
    SET_ASIDE.mkdir(exist_ok=True)
    give_to_share(SET_ASIDE)
    dest = unique_in(SET_ASIDE, p.name)
    os.rename(p, dest)
    give_to_share(dest)
    log(f"SET ASIDE  {p.name}  ({why})")


def epub_name(p: Path) -> dict:
    """The pipeline's STEP 1a name for this epub, computed in the container."""
    with open(p, "rb") as f:
        out = subprocess.run(["docker", "exec", "-i", "-w", "/repo", CONTAINER, "python", "-c", NAMER],
                             stdin=f, check=True, capture_output=True, timeout=120)
    return json.loads(out.stdout.decode("utf-8").strip().splitlines()[-1])


def valid_epub(p: Path) -> bool:
    try:
        with zipfile.ZipFile(p) as z:
            return any(n.lower().endswith(".opf") for n in z.namelist())
    except (zipfile.BadZipFile, OSError):
        return False


def request_run(count: int) -> None:
    code = ("import app.config; from app.core import pipeline_requests as p;"
            f"print('queued' if p.request_run('ebook drop: {count} ebook(s) to file', source='ebook-drop') else 'NOT queued')")
    out = subprocess.run(["docker", "exec", "-w", "/repo", CONTAINER, "python", "-c", code],
                         capture_output=True, text=True, timeout=300)
    log(f"pipeline run: {(out.stdout or out.stderr).strip().splitlines()[-1] if (out.stdout or out.stderr) else 'no answer'}")


def main() -> int:
    if not DROP.is_dir() or not LIBRARY.is_dir():
        print(f"missing {DROP} or {LIBRARY}", file=sys.stderr)
        return 1
    if LOCK.exists():
        return 0  # a run is filing/uploading; next tick
    global _left
    try:
        _left = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _left = {}
    filed = 0
    for p in sorted(DROP.iterdir()):
        if not p.is_file() or p.name.startswith(("_", ".", "~$")) or p.name.lower() == "desktop.ini":
            continue
        if not settled(p):
            continue
        low = p.name.lower()
        ext = ".kfx-zip" if low.endswith(".kfx-zip") else p.suffix.lower()
        if ext in SET_ASIDE_EXTS:
            set_aside(p, "Kindle source, not an ebook to publish")
            continue
        if SECOND_CONVERSION.search(p.name):
            set_aside(p, "second conversion of the same book")
            continue
        if ext != ".epub":
            left(p, f"only .epub files are filed automatically")
            continue
        if not valid_epub(p):
            left(p, f"not a readable epub")
            continue
        try:
            meta = epub_name(p)
        except Exception as e:  # container down, docker error: leave it, say so
            left(p, f"could not read its title: {type(e).__name__}")
            continue
        if not meta.get("name") or not meta.get("author"):
            left(p, f"the file has no {'title' if not meta.get('title') else 'author'} inside it")
            continue
        target = LIBRARY / meta["name"]
        if target.exists():
            left(p, f"the library root already holds {meta['name']}")
            continue
        if DRY_RUN:
            log(f"WOULD FILE  {p.name}  ->  {meta['name']}  (author {meta['author']})")
            continue
        shutil.move(str(p), str(target))  # same filesystem: an atomic rename
        os.chown(target, OWNER_UID, OWNER_GID)
        os.chmod(target, 0o664)
        log(f"FILED  {p.name}  ->  {meta['name']}  (author {meta['author']})")
        filed += 1
    if filed and not DRY_RUN:
        request_run(filed)
    if not DRY_RUN:
        present = {q.name for q in DROP.iterdir()}
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps({k: v for k, v in _left.items() if k in present}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
