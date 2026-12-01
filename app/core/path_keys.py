"""Library-relative path keys — the ONE rule for a path that gets PERSISTED.

Why this exists: ``upload_manifest.json`` was keyed with
``str(path.relative_to(root))``, which is a backslash path on Windows and a
forward-slash path on Linux. Run on Linux against the stored manifest, every
already-uploaded book matched nothing and looked NEW. The same shape was in
``chapter_tag_cache.json`` (absolute Windows paths).

The rule:

* a WRITTEN key is POSIX-style: ``/`` separators, no leading ``/`` or ``./``;
* a READ accepts either separator — old keys keep working where they are, so no
  conversion has to happen before the first run on either system;
* nothing here folds case or Unicode form. The manifest's existing comparison is
  exact and stays exact (measured 2026-11-30 on the live manifest: no key is
  non-NFC, and no two keys collide once the separators are unified).

⚠️ Converting the stored keys is a MIGRATION and is never a side effect of a
normal save: see app/tools/migrate_path_keys.py (dry-run by default). The reason
is the way back — code older than this module only understands backslash keys,
so a manifest rewritten by accident would make a rolled-back Windows machine see
every book as new.

⚠️ The one assumption: no library file name contains a literal backslash. Such a
name cannot exist on Windows, which is where every name in this library came
from.
"""

from __future__ import annotations

import unicodedata
from pathlib import PurePath
from typing import Any, Iterable, Mapping


def posix_key(rel: str | PurePath) -> str:
    """``rel`` (library-relative) as a persisted key, from either separator."""
    key = str(rel).replace("\\", "/")
    while key.startswith("./"):
        key = key[2:]
    return key.lstrip("/")


def relative_key(path: PurePath, root: PurePath) -> str:
    """The persisted key of ``path`` under ``root``. Raises ValueError when it
    is not under it — a key for a file outside the library must not exist."""
    return posix_key(path.relative_to(root))


def key_set(mapping: Iterable[str]) -> frozenset[str]:
    """Every key of a persisted mapping in POSIX form, old or new."""
    return frozenset(posix_key(k) for k in mapping)


def not_in(paths: Iterable[PurePath], root: PurePath, mapping: Iterable[str]) -> list:
    """The paths whose key is not recorded in ``mapping`` — STEP 2's question
    ("what has not been uploaded yet?"), separator-blind."""
    known = key_set(mapping)
    return [p for p in paths if relative_key(p, root) not in known]


def near_misses(keys: Iterable[str], mapping: Iterable[str]) -> list[str]:
    """The keys that are not recorded, but would be if Unicode form and letter case
    did not count. A copy made by a tool or a file system that changes either makes
    an uploaded book look new; not_in() is exact on purpose, so this only reports."""
    def fold(key: str) -> str:
        return unicodedata.normalize("NFC", unicodedata.normalize("NFC", key).casefold())

    known = key_set(mapping)
    folded = {fold(k) for k in known}
    return [k for k in map(posix_key, keys) if k not in known and fold(k) in folded]


def put(mapping: dict, rel: str | PurePath, entry: Any) -> None:
    """Record ``entry`` under the POSIX key, dropping the old spelling of the
    SAME key so one file can never end up with two entries."""
    key = posix_key(rel)
    old = key.replace("/", "\\")
    if old != key:
        mapping.pop(old, None)
    mapping[key] = entry


def _better(a: Any, b: Any) -> Any:
    """Which of two entries for one file to keep: the one that records a Drive
    file id, then the later upload. Never drops an id for a blank."""
    def rank(e: Any) -> tuple:
        if not isinstance(e, Mapping):
            return (False, "")
        return (bool(e.get("drive_file_id")), str(e.get("uploaded_at") or ""))

    return b if rank(b) > rank(a) else a


def convert_keys(mapping: Mapping[str, Any], *, to: str = "posix") -> tuple[dict, int, list[str]]:
    """``(converted, changed, merged)`` — every key rewritten to POSIX (or, with
    ``to="windows"``, back to backslashes for a rollback). Pure and idempotent.

    ``merged`` names the files that had BOTH spellings; the better entry is kept
    (see ``_better``) and the count of distinct files never changes."""
    if to not in ("posix", "windows"):
        raise ValueError(f"unknown key style {to!r}")
    out: dict[str, Any] = {}
    merged: list[str] = []
    changed = 0
    for key, entry in mapping.items():
        new = posix_key(key)
        if to == "windows":
            new = new.replace("/", "\\")
        changed += new != key
        if new in out:
            merged.append(posix_key(new))
            entry = _better(out[new], entry)
        out[new] = entry
    return out, changed, merged
