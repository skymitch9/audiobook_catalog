"""Archived clubs count as gone for the club tools.

The site archives clubs instead of deleting them (2026-12-25), so the club doc
and its subcollections stay in Firestore and every tool that lists clubs has
to skip them itself. The announcements engine's own case lives in
test_club_announcements.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.tools import club_books, club_discord_notify


def _doc(path, **strings):
    return {"name": path, "fields": {k: {"stringValue": v} for k, v in strings.items()}}


@pytest.fixture
def fake_fetch():
    archived = _doc("x/clubs/old", name="Old")
    archived["fields"]["archived"] = {"booleanValue": True}
    comment = _doc("x/c1", text="hi", displayName="Zed")
    comment["fields"]["createdAt"] = {"timestampValue": "2026-12-25T00:00:00Z"}
    docs = {"clubs": [archived, _doc("x/clubs/live", name="Live")]}
    for club in ("old", "live"):
        docs[f"clubs/{club}/reads"] = [_doc("x/r1", bookTitle=f"{club} read", status="active")]
        docs[f"clubs/{club}/tbr"] = [_doc("x/t1", bookTitle=f"{club} tbr")]
        docs[f"clubs/{club}/reads/r1/comments"] = [comment]
    return lambda path: docs.get(path, [])


def test_club_books_skips_archived(monkeypatch, fake_fetch):
    monkeypatch.setattr(club_books, "fetch", fake_fetch)
    assert club_books.club_book_titles() == {("live read", ""), ("live tbr", "")}


def test_comment_notifier_skips_archived(monkeypatch, fake_fetch):
    monkeypatch.setattr(club_discord_notify, "fetch", fake_fetch)
    monkeypatch.setattr(club_discord_notify, "COLLECTIONS", ["clubs"])
    cutoff = datetime(2026, 12, 24, tzinfo=timezone.utc)
    assert [c[1] for c in club_discord_notify.collect_new_comments(cutoff)] == ["Live"]
