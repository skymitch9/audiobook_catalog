"""STEP 8d — scripts/set_shelf_ebook_covers.py (owner, 2026-12-29: 100% covers)."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import set_shelf_ebook_covers as sec  # noqa: E402

ROWS = [
    {"path": "A. Writer/Guide v1.2.pdf", "cover_url": "https://covers.example/ebooks/1.jpg"},
    {"path": "B/Has One.epub", "cover_url": "https://covers.example/ebooks/2.jpg"},
    {"path": "C/Coverless.pdf", "cover_url": None},
    {"path": "D/Gone.pdf", "cover_url": "https://covers.example/ebooks/4.jpg"},
]


def item(iid, folder, cover=None, missing=False):
    return {"id": iid, "relPath": folder, "isMissing": missing, "media": {"coverPath": cover}}


ITEMS = [
    item("i1", "A. Writer/Guide v1.2"),  # dots in both names must survive the match
    item("i2", "B/Has One", cover="/metadata/items/i2/cover.jpg"),
    item("i3", "C/Coverless"),
    item("i4", "D/Gone", missing=True),
]


def test_only_blank_present_entries_with_a_known_cover_are_set():
    todo, unmatched, had = sec.plan(ITEMS, sec.covers_by_folder(ROWS))
    assert todo == [("i1", "A. Writer/Guide v1.2", "https://covers.example/ebooks/1.jpg")]
    assert unmatched == ["C/Coverless"]  # named, never a silent gap
    assert had == 1


@pytest.fixture
def world(monkeypatch, tmp_path):
    posts = []
    answer = SimpleNamespace(status_code=200, text="")

    class Session:
        headers = {}

        def post(self, url, json=None, timeout=None):
            posts.append((url, json))
            return answer

    manifest = tmp_path / "ebooks.json"
    manifest.write_text(json.dumps({"ebooks": ROWS}), encoding="utf-8")
    monkeypatch.setattr(sec, "MANIFEST", manifest)
    monkeypatch.setattr(sec, "RATE_LIMIT_SECONDS", 0)
    for name in sec.REQUIRED_ENV:
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(sec.shelf, "ABS_BASE_URL", "https://shelf.example/")
    monkeypatch.setattr(sec.shelf, "abs_session", Session)
    monkeypatch.setattr(sec.shelf, "abs_login", lambda s: "t")
    monkeypatch.setattr(sec.shelf, "abs_get_library_items", lambda s, lib: ITEMS)
    return SimpleNamespace(posts=posts, answer=answer, manifest=manifest)


def test_a_run_sets_the_blank_one_and_names_the_one_it_cannot(world, capsys):
    assert sec.main([]) == 0
    assert world.posts == [("https://shelf.example/api/items/i1/cover", {"url": ROWS[0]["cover_url"]})]
    out = capsys.readouterr().out
    assert "C/Coverless" in out and "set 1, already covered 1, no cover known 1, failed 0" in out


def test_replace_touches_only_the_named_entry(world):
    assert sec.main(["--replace", "B/Has One"]) == 0
    assert [u.split("/")[-2] for u, _ in world.posts] == ["i1", "i2"]


def test_a_mistyped_replace_changes_nothing_and_says_so(world, capsys):
    assert sec.main(["--replace", "B/Has Onee"]) == 1
    assert world.posts == [] and "B/Has Onee" in capsys.readouterr().out


def test_a_dry_run_writes_nothing(world):
    assert sec.main(["--dry-run"]) == 0
    assert world.posts == []


def test_a_refused_write_is_a_named_failure(world, capsys):
    world.answer.status_code, world.answer.text = 500, "no"
    assert sec.main([]) == 1
    assert "[FAIL] A. Writer/Guide v1.2 — HTTP 500" in capsys.readouterr().out


def test_an_unreadable_manifest_touches_nothing(world, capsys):
    world.manifest.write_text("{}", encoding="utf-8")
    assert sec.main([]) == 1
    assert world.posts == [] and "manifest unreadable" in capsys.readouterr().out
