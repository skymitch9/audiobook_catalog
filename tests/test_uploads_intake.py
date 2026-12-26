"""Drive's !Uploads into the pipeline's intake (owner, 2026-12-26: "yes start on the
uploads processing"). Drive is a small fake that holds real bytes; the library is a
real folder; the audio author tag and the shelf aliases are the only things stubbed."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from types import SimpleNamespace

import pytest

from app import author_names
from app.core import active_writer, library_guard, pipeline_lock, pipeline_requests, run_mode
from app.core import uploads_intake as ui
from app.core.library_layout import is_author_folder
from app.tools import uploads_intake_tick as tick
from scripts import audit_drive_vs_local, drive_audit, drive_dedup, sync_to_drive as sync

GABI = sync.DRIVE_PARENT_FOLDER_ID
UP = ui.UPLOADS_FOLDER_ID


def _md5(data):
    return hashlib.md5(data).hexdigest()


class Drive:
    """files().list / get / update over a dict. A delete does not exist, so it would fail."""

    def __init__(self):
        self.items, self.updates, self.n = {}, [], 0
        self.folder("GABI", None, GABI)
        self.folder("!Uploads", GABI, UP)

    def folder(self, name, parent=GABI, fid=None):
        self.n += 1
        fid = fid or f"folder{self.n}"
        self.items[fid] = {"id": fid, "name": name, "mimeType": ui.FOLDER_MIME, "trashed": False,
                           "parents": [parent] if parent else []}
        return fid

    def put(self, name, data=b"bytes", parent=UP, can_trash=True, mime="application/octet-stream"):
        self.n += 1
        fid = f"file{self.n}"
        self.items[fid] = {"id": fid, "name": name, "mimeType": mime, "trashed": False, "parents": [parent],
                           "size": str(len(data)), "md5Checksum": _md5(data), "data": data,
                           "capabilities": {"canTrash": can_trash}}
        return fid

    def files(self):
        return self

    def list(self, q, **_):
        got = [f for f in self.items.values() if not f["trashed"]]
        assert "trashed=false" in q
        parent = re.search(r"'([^']*)' in parents", q)
        if parent:
            got = [f for f in got if parent[1] in f["parents"]]
        if "mimeType='" in q:
            got = [f for f in got if f["mimeType"] == ui.FOLDER_MIME]
        if "mimeType!='" in q:
            got = [f for f in got if f["mimeType"] != ui.FOLDER_MIME]
        name = re.search(r"^name='((?:\\.|[^'\\])*)'", q)
        if name:
            want = re.sub(r"\\(.)", r"\1", name[1])
            got = [f for f in got if f["name"] == want]
        return SimpleNamespace(execute=lambda: {"files": [dict(f) for f in got]})

    def get(self, fileId, **_):
        return SimpleNamespace(execute=lambda: dict(self.items[fileId]))

    def update(self, fileId, body):
        def go():
            self.updates.append((fileId, body))
            self.items[fileId].update(body)
        return SimpleNamespace(execute=go)

    def binned(self):
        return [f["name"] for f in self.items.values() if f["trashed"]]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "books"
    (root / "Jane Doe").mkdir(parents=True)
    (root / "Jane Doe" / "Old One.m4b").write_bytes(b"old")
    drive = Drive()
    r = SimpleNamespace(root=root, dup=tmp_path / "dups", drive=drive, lines=[], downloads=[], requests=[],
                        corrupt=lambda data: data, author="Jane Doe")
    r.author_id = drive.folder("Jane Doe")

    def download(service, fid, dest):
        r.downloads.append(drive.items[fid]["name"])
        data = r.corrupt(drive.items[fid]["data"])
        if data is None:
            return False
        dest.write_bytes(data)
        return True

    monkeypatch.setattr(ui, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(pipeline_lock, "LOCK_PATH", tmp_path / "pipeline.lock")
    monkeypatch.setattr(ui, "FREE_SPACE_MARGIN", 0)
    monkeypatch.setattr(author_names, "get_author_name", lambda p: r.author)
    monkeypatch.setattr(author_names, "load_shelf_aliases", lambda: {})
    monkeypatch.setattr(library_guard, "check", lambda root=None: None)
    monkeypatch.setattr(pipeline_requests, "request_run", lambda reason, **kw: r.requests.append(reason) or True)
    monkeypatch.setattr(tick, "build", lambda: ui.Intake(
        drive, download, lambda: set(sync.fetch_all_drive_folders(drive).values()), r.dup, root=root,
        log=r.lines.append))
    monkeypatch.setenv(tick.SWITCH, "on")
    return r


def _epub(tmp_path, title="A: Book", author="Jane Doe"):
    p = tmp_path / "made.epub"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="c.opf"/></rootfiles></container>')
        z.writestr("c.opf", '<package xmlns="http://www.idpf.org/2007/opf"><metadata '
                   f'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title>'
                   f"<dc:creator>{author}</dc:creator></metadata></package>")
    return p.read_bytes()


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _said(r, word):
    return [ln for ln in r.lines if ln.startswith(word)]


# -- routing by type


@pytest.mark.parametrize("ext", sorted(sync.AUDIOBOOK_EXTS))
def test_audio_goes_to_the_library_root_under_its_own_name(rig, ext):
    rig.drive.put(f"New Book{ext}", b"audio")
    assert tick.main([]) == 0
    assert (rig.root / f"New Book{ext}").read_bytes() == b"audio"
    assert rig.requests == ["1 book(s) from the Drive upload folder"]


def test_the_audio_kinds_are_the_ones_the_sorter_sorts():
    assert ui.AUDIO_EXTS == sync.AUDIOBOOK_EXTS


def test_an_epub_gets_the_pipelines_name_and_a_subfolder_is_searched(rig, tmp_path):
    data = _epub(tmp_path)
    sub = rig.drive.folder("from Bob", UP)
    rig.drive.put("B0XYZ_nodrm.epub", data, parent=rig.drive.folder("deeper", sub))
    tick.main([])
    assert (rig.root / "A- Book - Jane Doe.epub").read_bytes() == data


@pytest.mark.parametrize("name,kept", [("Notes - Jane Doe.pdf", False), ("Old One.pdf", False), ("Scan 004.pdf", True),
                                       ("Notes - Nobody Known.pdf", True)])
def test_a_pdf_is_taken_only_when_the_pipeline_would_file_it(rig, monkeypatch, name, kept):
    rig.drive.put(name, b"pdf")
    tick.main([])
    assert (rig.root / name).exists() is not kept
    assert bool(_said(rig, "LEFT")) is kept


@pytest.mark.parametrize("name", ["a.mp3", "a.zip", "a.mobi", "a.azw3", "a.kfx", "a.txt", "no extension"])
def test_what_the_pipeline_cannot_sort_stays_and_is_named_once(rig, name):
    rig.drive.put(name)
    before = _tree(rig.root)
    for _ in range(3):
        assert tick.main([]) == 0
    assert _tree(rig.root) == before and rig.downloads == [] and rig.drive.updates == []
    assert len(rig.lines) == 1 and rig.lines[0].startswith(f"LEFT  {name}")
    assert not pipeline_lock.LOCK_PATH.exists() and rig.requests == []


@pytest.mark.parametrize("author,data", [(None, b"no tag")])
def test_audio_nobody_could_sort_is_downloaded_once_and_stays_on_drive(rig, author, data):
    rig.author = author
    rig.drive.put("Untagged.m4b", data)
    for _ in range(3):
        tick.main([])
    assert rig.downloads == ["Untagged.m4b"] and not (rig.root / "Untagged.m4b").exists()
    assert len(_said(rig, "LEFT")) == 1 and rig.drive.updates == []


def test_an_unreadable_epub_stays_and_a_new_version_is_tried(rig, tmp_path):
    fid = rig.drive.put("x.epub", b"not a zip")
    tick.main([])
    tick.main([])
    assert rig.downloads == ["x.epub"]
    data = _epub(tmp_path)
    rig.drive.items[fid].update(data=data, size=str(len(data)), md5Checksum=_md5(data))
    tick.main([])
    assert (rig.root / "A- Book - Jane Doe.epub").exists()


def test_the_pipelines_own_sorters_file_what_was_placed(rig, tmp_path, monkeypatch):
    """The whole point of the library root: STEP 1 and STEP 1c, unchanged, take it from there."""
    import app.config

    epub = _epub(tmp_path, author="Wight, Will")  # a new author, in the publisher's sort form
    for name, data in (("New.m4b", b"audio"), ("x.epub", epub), ("Notes - Jane Doe.pdf", b"pdf"), ("Old One.pdf", b"map"),
                       ("again.epub", _epub(tmp_path, title="Twice"))):
        rig.drive.put(name, data)
    (rig.root / "Jane Doe" / "Twice - Jane Doe.epub").write_bytes(b"the filed copy")
    tick.main([])
    monkeypatch.setattr(app.config, "ROOT_DIR", rig.root)
    monkeypatch.setattr(sync, "OPENAUDIBLE_BOOKS_DIR", rig.root)
    monkeypatch.setattr(sync, "CONTAINER_BOOKS_DIR", tmp_path / "none")
    monkeypatch.setattr(sync, "EBOOK_SORT_LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setenv("EBOOK_DUPLICATES_DIR", str(rig.dup))
    sync.sort_books()
    sync.sort_companion_files()
    sync.sort_standalone_ebooks()
    assert _tree(rig.root) == {
        "Jane Doe/Old One.m4b": b"old", "Jane Doe/New.m4b": b"audio", "Will Wight/A- Book - Will Wight.epub": epub,
        "Jane Doe/Notes - Jane Doe.pdf": b"pdf", "Jane Doe/Old One.pdf": b"map",
        "Jane Doe/Twice - Jane Doe.epub": b"the filed copy"}
    assert list(_tree(rig.dup)) == ["Jane Doe/Twice - Jane Doe.epub"]
    for folder in ("Jane Doe", "Will Wight"):  # STEP 4
        fid = rig.author_id if folder == "Jane Doe" else rig.drive.folder(folder)
        for p in (rig.root / folder).iterdir():
            rig.drive.put(p.name, p.read_bytes(), parent=fid)
    tick.main([])
    assert sorted(rig.drive.binned()) == ["New.m4b", "Notes - Jane Doe.pdf", "Old One.pdf", "again.epub", "x.epub"]


# -- verify before trash


def test_the_drive_copy_is_binned_only_when_filed_and_on_drive(rig):
    fid = rig.drive.put("It's New.m4b", b"audio")
    tick.main([])
    tick.main([])
    assert rig.drive.updates == [], "still loose at the root"
    (rig.root / "It's New.m4b").rename(rig.root / "Jane Doe" / "It's New.m4b")  # STEP 1
    tick.main([])
    assert rig.drive.updates == [], "filed, but not in a Drive author folder"
    rig.drive.put("It's New.m4b", b"audio", parent=rig.author_id)  # STEP 4
    tick.main([])
    assert rig.drive.updates == [(fid, {"trashed": True})]
    assert rig.downloads == ["It's New.m4b"] and len(rig.requests) == 1
    assert json.loads(ui.STATE_PATH.read_text()) == {"routed": {}, "left": {}}


def test_a_duplicate_the_pipeline_set_aside_may_be_binned(rig, tmp_path):
    rig.drive.put("x.epub", _epub(tmp_path))
    tick.main([])
    (rig.dup / "Jane Doe").mkdir(parents=True)
    (rig.root / "A- Book - Jane Doe.epub").rename(rig.dup / "Jane Doe" / "A- Book - Jane Doe (2026-12-26T00-00-00).epub")
    tick.main([])
    assert rig.drive.binned() == ["x.epub"]


def _placed_and_filed(rig, **kw):
    fid = rig.drive.put("New.m4b", b"audio", **kw)
    tick.main([])
    (rig.root / "New.m4b").rename(rig.root / "Jane Doe" / "New.m4b")
    return fid


def test_other_bytes_on_drive_are_not_proof(rig):
    _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"AUDIO", parent=rig.author_id)
    tick.main([])
    assert rig.drive.updates == []


def test_the_same_file_in_a_bak_folder_or_elsewhere_is_not_proof(rig):
    _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"audio", parent=rig.drive.folder("Jane Doe_bak"))
    rig.drive.put("New.m4b", b"audio", parent="somebody's own drive")
    tick.main([])
    assert rig.drive.updates == []


def test_a_library_copy_that_changed_or_went_is_not_proof(rig):
    _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"audio", parent=rig.author_id)
    (rig.root / "Jane Doe" / "New.m4b").write_bytes(b"auDio")
    tick.main([])
    (rig.root / "Jane Doe" / "New.m4b").unlink()
    tick.main([])
    assert rig.drive.updates == [] and rig.downloads == ["New.m4b"]


@pytest.mark.parametrize("change", [{"md5Checksum": "0" * 32}, {"parents": ["elsewhere"]}, {"trashed": True},
                                    {"capabilities": {"canTrash": False}}])
def test_the_file_is_looked_at_again_just_before_the_bin(rig, change):
    fid = _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"audio", parent=rig.author_id)
    real = rig.drive.get
    rig.drive.get = lambda fileId, **kw: SimpleNamespace(execute=lambda: {**real(fileId).execute(), **change})
    tick.main([])
    assert rig.drive.updates == [] and fid in rig.drive.items
    assert "not binned" in rig.lines[-1]


def test_a_file_only_its_owner_may_bin_stays_is_said_once_and_is_not_fetched_again(rig):
    fid = _placed_and_filed(rig, can_trash=False)
    rig.drive.put("New.m4b", b"audio", parent=rig.author_id)
    for _ in range(4):
        tick.main([])
    assert rig.drive.updates == [] and rig.downloads == ["New.m4b"]
    assert len([ln for ln in rig.lines if "belongs to someone else" in ln]) == 1
    # When it may be binned after all, the proofs are asked for again.
    rig.drive.items[fid]["capabilities"] = {"canTrash": True}
    (rig.root / "Jane Doe" / "New.m4b").unlink()
    tick.main([])
    assert rig.drive.updates == []


# -- never on failure


@pytest.mark.parametrize("corrupt", [lambda d: None, lambda d: d[:-1], lambda d: d[::-1]], ids=["failed", "short", "md5"])
def test_a_bad_download_places_nothing_bins_nothing_and_is_tried_again(rig, corrupt):
    rig.drive.put("New.m4b", b"audio")
    before, rig.corrupt = _tree(rig.root), corrupt
    tick.main([])
    tick.main([])
    assert _tree(rig.root) == before and rig.drive.updates == [] and rig.requests == []
    assert len(rig.downloads) == 2 and len(_said(rig, "LEFT")) == 1
    rig.corrupt = lambda d: d
    tick.main([])
    assert (rig.root / "New.m4b").exists()


def test_a_drive_that_refuses_the_bin_stops_nothing_else(rig):
    _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"audio", parent=rig.author_id)
    rig.drive.put("Second.m4b", b"two")

    def refuse(**_):
        raise RuntimeError("403")

    rig.drive.update = refuse
    assert tick.main([]) == 0
    assert (rig.root / "Second.m4b").exists() and not pipeline_lock.LOCK_PATH.exists()


def test_a_kill_between_the_note_and_the_move_starts_over(rig, monkeypatch):
    rig.drive.put("New.m4b", b"audio")

    def die(src, dest):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(ui.atomic_move, "move", die)
        with pytest.raises(KeyboardInterrupt):
            tick.main([])
    assert _said(rig, "TAKEN") == [] and not list(rig.root.glob("*.part"))
    tick.main([])
    assert (rig.root / "New.m4b").exists()


def test_an_unreadable_state_refuses(rig):
    rig.drive.put("New.m4b", b"audio")
    ui.STATE_PATH.write_text("{", encoding="utf-8")
    assert tick.main([]) != 0
    assert rig.downloads == []


# -- never overwrite


def test_a_book_the_library_has_is_not_downloaded(rig):
    rig.drive.put("Old - One.M4B", b"another recording")
    tick.main([])
    assert rig.downloads == [] and (rig.root / "Jane Doe" / "Old One.m4b").read_bytes() == b"old"
    assert "already in the library: Jane Doe/Old One.m4b" in rig.lines[0]


def test_a_taken_name_at_the_root_is_waited_for_and_never_replaced(rig, tmp_path):
    (rig.root / "A- Book - Jane Doe.epub").write_bytes(b"first")
    rig.drive.put("x.epub", _epub(tmp_path))
    tick.main([])
    tick.main([])
    assert (rig.root / "A- Book - Jane Doe.epub").read_bytes() == b"first" and len(rig.downloads) == 1
    (rig.root / "A- Book - Jane Doe.epub").unlink()
    tick.main([])
    assert (rig.root / "A- Book - Jane Doe.epub").exists()


def test_two_uploads_of_one_name_never_meet(rig):
    rig.drive.put("New.m4b", b"one")
    rig.drive.put("New.m4b", b"two")
    tick.main([])
    assert (rig.root / "New.m4b").read_bytes() == b"one" and rig.drive.updates == []


def test_a_name_cannot_leave_the_library_root(rig):
    rig.drive.put("../../evil/x.m4b", b"audio")
    tick.main([])
    assert [p.name for p in rig.root.iterdir() if p.is_file()] == ["-..-evil-x.m4b"]


# -- the switch, the lock


def test_shadow_lists_everything_and_does_nothing(rig, monkeypatch):
    fid = _placed_and_filed(rig)
    rig.drive.put("New.m4b", b"audio", parent=rig.author_id)
    rig.drive.put("Next.m4b", b"next", can_trash=False)
    rig.drive.put("song.mp3")
    monkeypatch.setenv(tick.SWITCH, "shadow")
    monkeypatch.setattr(pipeline_lock, "acquire", lambda t: pytest.fail("no lock in shadow"))
    before, state, rig.lines[:], rig.downloads[:] = _tree(rig.root), ui.STATE_PATH.read_bytes(), [], []
    assert tick.main([]) == 0
    assert _tree(rig.root) == before and ui.STATE_PATH.read_bytes() == state
    assert rig.downloads == [] and rig.drive.updates == [] and len(rig.requests) == 1
    assert [ln.split("  ")[:2] for ln in rig.lines[:3]] == [["WOULD TAKE IN", "Next.m4b"], ["WOULD BIN", "New.m4b"],
                                                           ["WOULD LEAVE", "song.mp3"]]
    assert "only its owner may" in rig.lines[0] and fid


@pytest.mark.parametrize("value,mode", [(None, "off"), ("", "off"), ("off", "off"), ("shadwo", "off"), ("shadow", "shadow"),
                                        (" ON ", "on"), ("1", "on")])
def test_the_switch(monkeypatch, value, mode):
    monkeypatch.delenv(tick.SWITCH, raising=False)
    if value is not None:
        monkeypatch.setenv(tick.SWITCH, value)
    assert run_mode.env_mode(tick.SWITCH) == mode


def test_off_does_not_even_look_and_the_flag_can_only_make_it_a_shadow(rig, monkeypatch):
    rig.drive.put("New.m4b", b"audio")
    assert tick.main(["--shadow"]) == 0  # with the switch ON
    assert rig.downloads == []
    monkeypatch.setenv(tick.SWITCH, "off")
    monkeypatch.setattr(tick, "build", lambda: pytest.fail("Drive was asked"))
    assert tick.main([]) == 0


def test_a_held_lock_skips_the_tick(rig, monkeypatch):
    rig.drive.put("New.m4b", b"audio")
    with pipeline_lock.acquire("manual"):
        assert tick.main([]) == 0
    assert rig.downloads == []


def test_the_run_is_asked_for_after_the_lock_is_free(rig, monkeypatch):
    rig.drive.put("New.m4b", b"audio")
    held = []
    monkeypatch.setattr(pipeline_requests, "request_run",
                        lambda reason, **kw: held.append(pipeline_lock.LOCK_PATH.exists()) or True)
    tick.main([])
    assert held == [False]


def test_another_writer_or_a_missing_library_stops_it(rig, monkeypatch):
    rig.drive.put("New.m4b", b"audio")

    def gone(root=None):
        raise library_guard.LibraryRefused("not mounted")

    with monkeypatch.context() as m:
        m.setattr(library_guard, "check", gone)
        assert tick.main([]) == run_mode.EXIT_LIBRARY

    def elsewhere():
        raise active_writer.NotActiveWriter("elsewhere")

    monkeypatch.setattr(active_writer, "require", elsewhere)
    assert tick.main([]) == 0
    assert rig.downloads == []


def test_no_new_file_is_started_when_the_time_is_up(rig, monkeypatch):
    monkeypatch.setattr(ui, "BUDGET_S", 0)
    rig.drive.put("New.m4b", b"audio")
    tick.main([])
    assert rig.downloads == [] and "time is up" in rig.lines[-1]


@pytest.mark.parametrize("change", [{"name": "Uploads"}, {"parents": ["x"]}, {"trashed": True}])
def test_a_folder_that_is_not_the_upload_folder_is_refused(change):
    drive = Drive()
    ui.check_folder(drive, GABI)
    drive.items[UP].update(change)
    with pytest.raises(ui.IntakeRefused):
        ui.check_folder(drive, GABI)


# -- "!Uploads" and "*_bak" are nobody's author folder


@pytest.mark.parametrize("name,want", [("!Uploads", False), ("Jane Doe_bak", False), ("Jane Doe_BAK ", False),
                                       ("Jane Doe", True), ("Bakker", True), ("Who!", True)])
def test_what_an_author_folder_is(name, want):
    assert is_author_folder(name) is want


def _library_with_the_two(drive):
    jane = drive.folder("Jane Doe")
    drive.put("Mine.m4b", parent=jane)
    drive.put("Dropped.m4b", parent=UP)
    drive.put("Old.m4b", parent=drive.folder("Jane Doe_bak"))
    return jane


def test_no_book_is_matched_to_them(monkeypatch, tmp_path):
    drive = Drive()
    jane = _library_with_the_two(drive)
    folders = sync.fetch_all_drive_folders(drive)
    assert folders == {"Jane Doe": jane}
    monkeypatch.setattr(sync, "CLAUDE_API_KEY", None)
    monkeypatch.setattr(sync, "NON_INTERACTIVE", True)
    assert sync.resolve_author_to_drive_folder("Uploads", folders) is None
    assert sync.resolve_author_to_drive_folder("Jane Doe", folders) == ("Jane Doe", jane)
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"!Uploads": UP, "Jane Doe_bak": "b", "Jane Doe": jane}), encoding="utf-8")
    monkeypatch.setattr(sync, "DRIVE_FOLDERS_CACHE_PATH", cache)
    assert sync.load_drive_folders_cache() == {"Jane Doe": jane}


def test_the_pull_and_the_audits_do_not_see_them():
    drive = Drive()
    _library_with_the_two(drive)
    got = audit_drive_vs_local.get_all_drive_files(drive)  # what drive_pull and STEP 0b read
    assert {k: [f["name"] for f in v] for k, v in got.items()} == {"Jane Doe": ["Mine.m4b"]}
    for mod in (drive_audit, drive_dedup):
        assert [f["name"] for f in mod.fetch_all_folders(drive)] == ["Jane Doe"]


def test_the_drive_poll_does_not_wake_for_an_upload():
    from app.tools import drive_poll

    drive = Drive()
    jane = _library_with_the_two(drive)
    ids = drive_poll.library_folder_ids(drive)
    assert ids == {GABI, jane}
    change = {"file": {"name": "Dropped.m4b", "parents": [UP]}}
    assert drive_poll.new_book_files([change], ids) == []
