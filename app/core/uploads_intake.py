"""Books dropped in Drive's ``!Uploads`` folder: down, checked, into the intake, then binned.

Owner, 2026-12-26: *"I want the upload folder downloaded onto our local server,
sorted, and then distributed so everything stays in sync"*. Contributors (Drive
writers) drop books in ``!Uploads``; Skunk's mirror and the R2 seed ignore it.

This module sorts, renames and uploads NOTHING itself. It puts a verified copy at
the library root, where the pipeline already picks up new books, and asks for a run:

  .m4b .m4a .mp4  STEP 1  sort_books(): the author folder of the ©ART tag
  .epub           named "Title - Author.epub" by STEP 1a's own functions (as the
                  ebook drop does), then STEP 1c: the OPF author's folder, or set
                  aside when that folder already holds the name
  .pdf            only when STEP 1 or STEP 1c would file it: it has an audiobook's
                  name, or it ends in " - <author who has a folder>"
  anything else   (mp3, zip, Kindle files, Google Docs ...) nothing files these:
                  left in !Uploads and logged once

TWO PHASES, usually two ticks. A file is routed in one; it is binned in a later one,
when its bytes are in the library's author folders (or set aside as a duplicate) AND
in a Drive author folder. Until then !Uploads keeps the contributor's copy.

NEVER: a permanent delete; an overwrite; a bin without both proofs above and a fresh
look at the Drive file (same bytes, still in !Uploads); a removal of a file this
account may not bin (Google lets only the OWNER of a file do that): it stays, is
named once, and is not downloaded again, because the state file remembers it.

``JOB_UPLOADS_INTAKE`` = off | shadow | on. Shadow lists and changes nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from app.config import OUTPUT_DIR, ROOT_DIR
from app.core import atomic_move
from app.core.atomic_json import write_json_atomic
from app.core.drive_pull import is_copy_name, match_key
from app.core.library_layout import EXCLUDED_DIR_NAMES, UPLOADS_FOLDER_NAME
from app.core.run_mode import RunRefused

UPLOADS_FOLDER_ID = "1MCxixAdETmXausvSBnTp1B0W9cyzsFT7"
STATE_PATH: Path = OUTPUT_DIR / "uploads_intake_state.json"
FOLDER_MIME = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,size,md5Checksum,trashed,parents,capabilities(canTrash)"
AUDIO_EXTS = frozenset({".m4b", ".m4a", ".mp4"})  # sync_to_drive.AUDIOBOOK_EXTS; a test keeps them equal

# The tick holds the pipeline lock while it downloads, and a run that comes meanwhile
# waits or is refused. So it starts no new file after this long; the rest is next tick's.
BUDGET_S = 15 * 60
FREE_SPACE_MARGIN = 2 * 1024 ** 3
MAX_NAME_BYTES = 240
# In the library ROOT, like drive_pull's .part: the same disk as the final place, an
# extension no scan reads, and loose files are not archived to R2.
PART_PREFIX, PART_SUFFIX = ".uploads-intake-", ".part"


class IntakeRefused(RunRefused):
    """The tick must not act. Nothing was changed."""


@dataclass
class Upload:
    id: str
    name: str
    path: str       # with its subfolders, for a person
    mime: str
    size: int
    md5: str        # "" when Drive gives none
    can_trash: bool

    @property
    def version(self) -> str:
        return f"{self.size}:{self.md5}"


@dataclass
class Plan:
    trash: list = field(default_factory=list)     # (Upload, why it is safe)
    fetch: list = field(default_factory=list)     # Upload
    leave: list = field(default_factory=list)     # (Upload, why)


# ---------------------------------------------------------------------------
# State: {"routed": {id: ...}, "left": {id: ...}}
# ---------------------------------------------------------------------------


def load_state() -> dict:
    """⚠️ A state that is there but unreadable REFUSES. Read as empty, everything
    already routed would be downloaded a second time."""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"routed": {}, "left": {}}
    except (OSError, ValueError) as e:
        raise IntakeRefused(f"{STATE_PATH.name} is unreadable ({type(e).__name__})")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), dict) for k in ("routed", "left")):
        raise IntakeRefused(f"{STATE_PATH.name} is malformed")
    return data


def save_state(state: dict) -> None:
    write_json_atomic(STATE_PATH, state)


# ---------------------------------------------------------------------------
# Drive
# ---------------------------------------------------------------------------


def _children(service, folder_id: str) -> list[dict]:
    out, token = [], None
    while True:
        got = service.files().list(q=f"'{folder_id}' in parents and trashed=false", pageSize=1000,
                                   fields=f"nextPageToken, files({FILE_FIELDS})", pageToken=token).execute()
        out += got.get("files", [])
        token = got.get("nextPageToken")
        if not token:
            return out


def check_folder(service, parent_id: str) -> None:
    """Is the folder this takes files out of (and bins them from) really !Uploads?"""
    f = service.files().get(fileId=UPLOADS_FOLDER_ID, fields="id,name,parents,trashed").execute()
    if f.get("trashed") or f.get("name") != UPLOADS_FOLDER_NAME or parent_id not in (f.get("parents") or []):
        raise IntakeRefused(f"the Drive folder is not {UPLOADS_FOLDER_NAME} in the library folder any more")


def list_uploads(service) -> tuple[list[Upload], set[str]]:
    """Every file in !Uploads at any depth, and the ids of the folders seen."""
    files, seen, todo = [], {UPLOADS_FOLDER_ID}, [(UPLOADS_FOLDER_ID, "")]
    while todo:
        folder, prefix = todo.pop()
        for f in _children(service, folder):
            path = prefix + f["name"]
            if f.get("mimeType") == FOLDER_MIME:
                if f["id"] not in seen:
                    seen.add(f["id"])
                    todo.append((f["id"], path + "/"))
                continue
            files.append(Upload(f["id"], f["name"], path, f.get("mimeType") or "", int(f.get("size") or 0),
                                f.get("md5Checksum") or "", bool((f.get("capabilities") or {}).get("canTrash"))))
    return sorted(files, key=lambda u: u.path.casefold()), seen


def in_author_folder(service, name: str, md5: str, author_ids: set[str]) -> bool:
    """Do these exact bytes stand in a Drive author folder under this name?"""
    quoted = name.replace("\\", "\\\\").replace("'", "\\'")
    got = service.files().list(q=f"name='{quoted}' and trashed=false", pageSize=100,
                               fields="files(id,md5Checksum,parents)").execute()
    return any(f.get("md5Checksum") == md5 and set(f.get("parents") or ()) & author_ids for f in got.get("files", []))


def trash(service, up: Upload, folders: set[str]) -> str:
    """Move one file to Drive's bin. Returns "" or why it did not."""
    now = service.files().get(fileId=up.id, fields=FILE_FIELDS).execute()
    if now.get("trashed"):
        return "it is already in the bin"
    if f"{int(now.get('size') or 0)}:{now.get('md5Checksum') or ''}" != up.version:
        return "it changed on Drive"
    if not set(now.get("parents") or ()) & folders:
        return "it was moved out of the folder"
    if not (now.get("capabilities") or {}).get("canTrash"):
        return "this account may not bin it"
    service.files().update(fileId=up.id, body={"trashed": True}).execute()
    return ""


# ---------------------------------------------------------------------------
# The library
# ---------------------------------------------------------------------------


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def walk(root: Path) -> list[Path]:
    out = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d.casefold() not in EXCLUDED_DIR_NAMES]
        out += [Path(folder) / n for n in names]
    return out


def same_bytes(path: Path, entry: dict) -> bool:
    try:
        return path.stat().st_size == entry["size"] and md5_of(path) == entry["md5"]
    except OSError:
        return False


def where_is(entry: dict, root: Path, files: list[Path], duplicates: Path) -> str:
    """"filed" (in an author folder), "duplicate" (set aside), "loose", or "missing"."""
    named = [p for p in files if p.name == entry["name"]]
    if any(p.parent != root and same_bytes(p, entry) for p in named):
        return "filed"
    if any(p.parent == root and same_bytes(p, entry) for p in named):
        return "loose"
    stem, ext = os.path.splitext(entry["name"])  # a second duplicate gets a time in its name
    if any(p.name.startswith(stem) and p.suffix == ext and same_bytes(p, entry) for p in walk(duplicates)):
        return "duplicate"
    return "missing"


# ---------------------------------------------------------------------------
# Deciding (reads only)
# ---------------------------------------------------------------------------


def _pdf_refusal(name: str, root: Path, files: list[Path]) -> str:
    from app.author_names import resolve_shelf_author
    from scripts.sort_ebooks import author_for, existing_folder
    from scripts.sync_to_drive import _companion_norm

    stem = _companion_norm(Path(name).stem)
    beside = [p.parent for p in files if p.suffix.lower() in AUDIO_EXTS and p.parent != root
              and _companion_norm(p.stem) == stem]
    if beside:
        return "" if not (beside[0] / name).exists() else f"{beside[0].name}/ already holds this file"
    author, _ = author_for(Path(name))
    if author and existing_folder(root, resolve_shelf_author(author)).is_dir():
        return ""
    return "a PDF is filed by its audiobook's name or by ' - Author' at the end of its own, and neither fits"


def refusal(up: Upload, root: Path, files: list[Path]) -> str:
    """Why this file cannot be taken in, from its name alone. "" = it can be tried."""
    ext = Path(up.name).suffix.lower()
    if ext not in AUDIO_EXTS | {".epub", ".pdf"}:
        return f"the pipeline does not sort {ext or 'this kind of'} files"
    if up.mime.startswith("application/vnd.google-apps") or up.size <= 0:
        return "there is no file to download (a shortcut, a Google document, or empty)"
    if ext == ".epub":
        return ""  # its real name comes from inside it, and STEP 1c sets a duplicate aside
    name = safe_name(up.name)
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        return "its name is too long"
    if (root / name).exists():
        return f"the library root already holds {name}"
    if ext == ".pdf":
        return _pdf_refusal(name, root, files)
    if is_copy_name(name):
        return "it is named like a copy ('Copy of ...' or '(1)')"
    key = match_key(name)
    have = next((p for p in files if p.suffix.lower() in AUDIO_EXTS and match_key(p.name) == key), None)
    return f"already in the library: {have.relative_to(root).as_posix()}" if have else ""


def safe_name(name: str) -> str:
    """STEP 1a's rule for a legal file name. It cuts at 240, so never through the extension."""
    from scripts.rename_epubs import sanitize_filename

    stem, ext = os.path.splitext(name)
    return f"{sanitize_filename(stem) or 'untitled'}{ext.lower()}"


def _settled_left(state: dict, up: Upload, root: Path) -> str:
    """Why a file that was already looked INSIDE need not be downloaded again."""
    old = state["left"].get(up.id) or {}
    if old.get("version") != up.version or not old.get("inside"):
        return ""
    target = old.get("target")  # only waiting for a name to come free at the root
    return "" if target and not (root / target).exists() else old["why"]


def plan(service, state: dict, uploads: list[Upload], author_ids: Callable[[], set[str]], root: Path,
         duplicates: Path) -> Plan:
    got, files = Plan(), walk(root) if uploads else []
    for up in uploads:
        entry = state["routed"].get(up.id)
        if entry and entry["version"] == up.version:
            proved = entry.get("done") and not up.can_trash  # it stays anyway; proved again before a bin
            place = "filed" if proved else where_is(entry, root, files, duplicates)
            if place != "missing" or entry["placed"]:
                wait = _why_not_yet(service, up, entry, place, author_ids, proved)
                if wait:
                    got.leave.append((up, wait))
                else:
                    got.trash.append((up, "a duplicate, set aside" if place == "duplicate" else
                                      "in the library and in its Drive author folder"))
                continue
            # The process died between writing this down and moving the file: start over.
        why = _settled_left(state, up, root) or refusal(up, root, files)
        if why:
            got.leave.append((up, why))
        else:
            got.fetch.append(up)
    return got


def _why_not_yet(service, up: Upload, entry: dict, place: str, author_ids: Callable[[], set[str]],
                 proved: bool = False) -> str:
    """Why a routed file is not binned (yet). "" = both proofs hold."""
    if place == "loose":
        return "taken in; waiting for a pipeline run to file it"
    if place == "missing":
        return "taken in, but its copy is not in the library under that name any more: not binned"
    if place == "filed" and not proved and not in_author_folder(
            service, entry["name"], entry["md5"], author_ids()):
        return "taken in and filed; waiting for the same file in a Drive author folder"
    if not up.can_trash:
        entry["done"] = place == "filed"  # no need to prove it again every half hour
        return "taken in, but it belongs to someone else and Google lets only its owner bin it: a person must remove it"
    return ""


# ---------------------------------------------------------------------------
# Taking one file in
# ---------------------------------------------------------------------------


@dataclass
class Inside:
    """What the downloaded bytes say: a target name, or why it is refused."""

    name: str = ""
    why: str = ""
    target: str = ""  # refused only while this name is taken at the root


def look_inside(up: Upload, part: Path, root: Path) -> Inside:
    from app.author_names import get_author_name, resolve_shelf_author
    from scripts.rename_epubs import get_epub_metadata, sanitize_filename

    ext = Path(up.name).suffix.lower()
    name = safe_name(up.name)
    if ext == ".epub":
        meta = get_epub_metadata(part) or {}
        if not meta.get("title") or not meta.get("author"):
            return Inside(why="it is not a readable epub with a title and an author inside")
        name = sanitize_filename(f"{meta['title']} - {meta['author']}.epub")
        if not name.endswith(".epub") or len(name.encode("utf-8")) > MAX_NAME_BYTES:
            return Inside(why="its title is too long for a file name")
    elif ext in AUDIO_EXTS:
        author = get_author_name(part)
        if not author:
            return Inside(why="it has no author tag, and audio is sorted by that")
        if (root / resolve_shelf_author(author) / name).exists():
            return Inside(why=f"{resolve_shelf_author(author)}/ already holds {name}")
    if (root / name).exists():
        return Inside(why=f"the library root already holds {name}", target=name)
    return Inside(name=name)


def verify(up: Upload, path: Path) -> str:
    """"" when the local copy is what Drive has; otherwise what differs."""
    size = path.stat().st_size
    if size != up.size:
        return f"the download is {size} bytes, Drive says {up.size}"
    if up.md5 and md5_of(path) != up.md5:
        return "the download's md5 is not Drive's"
    return ""


def take_in(service, up: Upload, root: Path, state: dict, download: Callable) -> Inside:
    """Download, verify, look inside, place at the library root. Never overwrites."""
    part = root / f"{PART_PREFIX}{up.id}{PART_SUFFIX}"
    try:
        if shutil.disk_usage(root).free < up.size + FREE_SPACE_MARGIN:
            return Inside(why="there is not enough free space on the library disk")
        if not download(service, up.id, part):
            return Inside(why="the download failed; it is tried again")
        bad = verify(up, part)
        if bad:
            return Inside(why=f"{bad}; it is tried again")
        got = look_inside(up, part, root)
        if got.why:
            state["left"][up.id] = {"version": up.version, "why": got.why, "inside": True, "target": got.target}
            return got
        # Written down BEFORE the move: a kill in between is seen as "not placed".
        entry = {"version": up.version, "name": got.name, "size": up.size, "md5": up.md5 or md5_of(part),
                 "placed": False, "at": datetime.now().isoformat(timespec="seconds")}
        state["routed"][up.id] = entry
        save_state(state)
        atomic_move.move(part, root / got.name)
        entry["placed"] = True
        state["left"].pop(up.id, None)
        save_state(state)
        return got
    finally:
        part.unlink(missing_ok=True)


def clear_parts(root: Path) -> None:
    """What a killed tick left half-downloaded. Only under the pipeline lock."""
    for p in root.glob(f"{PART_PREFIX}*{PART_SUFFIX}"):
        p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# One tick
# ---------------------------------------------------------------------------


class Intake:
    """``log`` is where every decision goes; ``download`` is audit_drive_vs_local's."""

    def __init__(self, service, download: Callable, author_ids: Callable[[], set[str]], duplicates: Path,
                 root: Path | None = None, log: Callable[[str], None] = print, clock=time.monotonic):
        self.service, self.download, self.author_ids, self.duplicates = service, download, author_ids, duplicates
        self.root, self.log, self.clock = Path(ROOT_DIR if root is None else root), log, clock

    def look(self) -> Plan:
        """Reads Drive, the library and the state. Changes nothing anywhere."""
        self.state = load_state()
        self.uploads, self.folders = list_uploads(self.service)
        self.plan = plan(self.service, self.state, self.uploads, self.author_ids, self.root, self.duplicates)
        return self.plan

    def describe(self) -> None:
        """Shadow: exactly what `on` would do."""
        for up in self.plan.fetch:
            end = "binned once it is filed and on Drive" if up.can_trash else "NOT binned: only its owner may"
            self.log(f"WOULD TAKE IN  {up.path}  ({up.size / 1e6:.1f} MB) -> library root, for STEP "
                     f"{'1' if Path(up.name).suffix.lower() in AUDIO_EXTS else '1a/1c'}; then {end}")
        for up, why in self.plan.trash:
            self.log(f"WOULD BIN  {up.path}  ({why})")
        for up, why in self.plan.leave:
            self.log(f"WOULD LEAVE  {up.path}  ({why})")
        self.log(f"shadow: {len(self.plan.fetch)} to take in, {len(self.plan.trash)} to bin, "
                 f"{len(self.plan.leave)} to leave; nothing was changed")

    def note_left(self) -> None:
        """Name what stays, once per file version and reason; forget what is gone."""
        for up, why in self.plan.leave:
            self._left(up, why)
        here = {u.id for u in self.uploads}
        for part in self.state.values():
            for gone in set(part) - here:
                del part[gone]
        save_state(self.state)

    def _left(self, up: Upload, why: str) -> None:
        old = self.state["left"].get(up.id) or {}
        said = old.get("said") == [up.version, why]
        if not said:
            self.log(f"LEFT  {up.path}  ({why})")
        keep = old if old.get("version") == up.version else {}
        self.state["left"][up.id] = {**keep, "version": up.version, "why": keep.get("why", why),
                                     "said": [up.version, why]}

    def act(self) -> int:
        """Under the pipeline lock. Returns how many files went to the library root."""
        clear_parts(self.root)
        for up, why in self.plan.trash:
            self._bin(up, why)
        taken, start = 0, self.clock()
        for n, up in enumerate(self.plan.fetch):
            if self.clock() - start >= BUDGET_S:
                self.log(f"time is up: {len(self.plan.fetch) - n} file(s) wait for the next tick")
                break
            try:
                got = take_in(self.service, up, self.root, self.state, self.download)
            except OSError as e:
                got = Inside(why=f"it could not be placed: {type(e).__name__}")
            if got.why:
                self._left(up, got.why)
            else:
                taken += 1
                self.log(f"TAKEN IN  {up.path}  ->  {got.name}")
            save_state(self.state)
        return taken

    def _bin(self, up: Upload, why: str) -> None:
        try:
            no = trash(self.service, up, self.folders)
        except Exception as e:  # noqa: BLE001 - one refusal must not stop the rest
            no = f"Drive refused: {type(e).__name__}"
        if no:
            self._left(up, f"not binned: {no}")
        else:
            self.log(f"BINNED  {up.path}  ({why})")
            self.state["routed"].pop(up.id, None)
            self.state["left"].pop(up.id, None)
        save_state(self.state)
