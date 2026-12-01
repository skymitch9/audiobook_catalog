"""The catalogue's row order is the order walk_library lists the files in. It must be the
same on every machine: Windows lists by name, a Linux file system in no order at all."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from app import metadata

# As Windows lists them: names without case; all folders of one level under a folder
# before anything below them.
EXPECTED = [
    "a root book.m4b", "Root Book 2.m4b",
    "A. J. Finn/The Woman in the Window.m4b",
    "A.J. Vanderpoel/Aaa.m4b", "A.J. Vanderpoel/aab.m4b", "A.J. Vanderpoel/ABC.m4b",
    "Aaptiv/Everyday Meditation.m4b",
    "bell Hooks/All About Love.m4b", "Bella Forrest/The Gender Game.m4b",
    "brandon Sanderson/Mitosis.m4b",
    "Zogarth/The Primal Hunter 9.m4b", "Zogarth/The Primal Hunter 10.m4b",
    "\u308a\u3085\u3046\u305b\u3093/Vol. 1.m4b", "\u732b\u5b50/Vol. 1.m4b",
    "Bella Forrest/Extras/Interview.mp3", "Bella Forrest/Extras/Deep/Z.mp3",
    "Zogarth/Extras/A.mp3",
]


@pytest.fixture
def library(tmp_path):
    names = list(EXPECTED)
    random.Random(7).shuffle(names)
    for n in names:
        (tmp_path / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "Zogarth" / "cover.jpg").write_bytes(b"x")
    return tmp_path


def _rel(files, root):
    return [p.relative_to(root).as_posix() for p in files]


def _expected():
    # 9 comes after 10 by name; the list above is written as a person reads it
    out = list(EXPECTED)
    i, j = out.index("Zogarth/The Primal Hunter 9.m4b"), out.index("Zogarth/The Primal Hunter 10.m4b")
    out[i], out[j] = out[j], out[i]
    return out


def test_the_sorted_order_is_the_one_windows_lists(library):
    files = [p for p in library.rglob("*") if p.suffix in (".m4b", ".mp3")]
    random.Random(3).shuffle(files)
    files.sort(key=lambda p: metadata._windows_order(p, library))
    assert _rel(files, library) == _expected()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_off_windows_the_listing_does_not_depend_on_the_file_system(library, monkeypatch, seed):
    real = list(library.rglob("*"))

    class Root(type(library)):
        def rglob(self, pattern):
            shuffled = list(real)
            random.Random(seed).shuffle(shuffled)
            return iter(shuffled)

    monkeypatch.setattr(metadata, "os", type("OS", (), {"name": "posix"}))
    got = metadata.walk_library(Root(library), {".m4b", ".mp3"})
    assert _rel(got, library) == _expected()


def test_on_windows_nothing_is_reordered(library, monkeypatch):
    shuffled = [p for p in library.rglob("*")]
    random.Random(5).shuffle(shuffled)

    class Root(type(library)):
        def rglob(self, pattern):
            return iter(shuffled)

    monkeypatch.setattr(metadata, "os", type("OS", (), {"name": "nt"}))
    got = metadata.walk_library(Root(library), {".m4b", ".mp3"})
    assert got == [p for p in shuffled if p.is_file() and p.suffix in (".m4b", ".mp3")]


@pytest.mark.skipif(Path(__file__).drive == "", reason="needs a file system that lists by name")
def test_the_key_agrees_with_what_this_windows_machine_really_lists(library):
    real = [p for p in library.rglob("*") if p.suffix in (".m4b", ".mp3")]
    assert _rel(real, library) == _expected()
