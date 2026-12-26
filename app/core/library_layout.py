"""What is in the library folder but is not the library. ONE definition.

``zzzz_Books_to_be_Converted`` is a staging pile of part-files waiting to be made
into an m4b. Every sweep ignores it (standing rule): the folder watcher, the R2
archive and, since 2026-12-01, the library guard, which had been counting 68 of
its files as audiobooks.
"""

from __future__ import annotations

# Compared case-folded against every FOLDER name on a path, never a file name.
EXCLUDED_DIR_NAMES = frozenset({"zzzz_books_to_be_converted"})

# The contributors' drop folder in the Drive library folder (app/core/uploads_intake.py).
UPLOADS_FOLDER_NAME = "!Uploads"


def is_author_folder(name: str) -> bool:
    """Is this child of the Drive library folder an author's? Owner, 2026-12-25: not
    "!Uploads" (books nobody sorted yet) and not "<name>_bak" (emptied, other-owned
    originals). Everything that lists the library folder's children asks here."""
    name = name.strip()
    return not (name.startswith("!") or name.casefold().endswith("_bak"))
