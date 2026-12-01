"""What is in the library folder but is not the library. ONE definition.

``zzzz_Books_to_be_Converted`` is a staging pile of part-files waiting to be made
into an m4b. Every sweep ignores it (standing rule): the folder watcher, the R2
archive and, since 2026-12-01, the library guard, which had been counting 68 of
its files as audiobooks.
"""

from __future__ import annotations

# Compared case-folded against every FOLDER name on a path, never a file name.
EXCLUDED_DIR_NAMES = frozenset({"zzzz_books_to_be_converted"})
