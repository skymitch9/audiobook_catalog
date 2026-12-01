"""Several Drive files of one name (incident 2026-11-22 to 2026-12-01).

A 0-byte copy of a cover archive reached Drive. The mirror remembered one copy
per name, the oldest, so the size never matched and every run uploaded 396 MB
again; a pruned name lost one copy per run instead of all. The fake Drive below
lists newest first, as the real one does.
"""

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT), str(ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

from scripts import mirror_to_drive as m  # noqa: E402

FOLDER = m.FOLDER_MIME


class Drive:
    """Folders and files with ids; duplicates allowed; list is newest first."""

    def __init__(self):
        self.items, self.n, self.fail_uploads, self.cut, self.no_md5, self.log = [], 0, False, None, False, []

    def add(self, name, parent, data=None):
        self.n += 1
        f = {"id": f"id{self.n}", "name": name, "parent": parent, "trashed": False,
             "mimeType": FOLDER if data is None else "application/octet-stream"}
        if data is not None:
            f.update(size=str(len(data)), md5Checksum=hashlib.md5(data).hexdigest(), data=data)
        self.items.append(f)
        return f

    def live(self, name):
        return [f for f in self.items if f["name"] == name and not f["trashed"]]

    def files(self):
        return self

    def list(self, q, fields="", pageSize=10, pageToken=None):
        hits = [f for f in reversed(self.items) if not f["trashed"]]
        if "mimeType=" in q:
            name = q.split("name='")[1].split("'")[0]
            parent = q.split(" and '")[1].split("'")[0]
            hits = [f for f in hits if f["name"] == name and f["parent"] == parent and f["mimeType"] == FOLDER]
        else:
            parent = q.split("'")[1]
            hits = [f for f in hits if f["parent"] == parent]
        start = int(pageToken or 0)
        page = {"files": hits[start:start + pageSize]}
        if start + pageSize < len(hits):
            page["nextPageToken"] = str(start + pageSize)
        return _Run(page)

    def create(self, body, media_body=None, fields=""):
        return _Run({"id": self.add(body["name"], body["parents"][0])["id"]})

    def update(self, fileId, body):
        f = next(x for x in self.items if x["id"] == fileId)
        f["trashed"] = body["trashed"]
        self.log.append(("trash", f["name"], f.get("size")))
        return _Run({})


class _Run:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


@pytest.fixture
def world(tmp_path, monkeypatch):
    drive = Drive()
    root = drive.add(m.DRIVE_FOLDER_NAME, "root")
    store = drive.add("covers", drive.add("r2", root["id"])["id"])
    mirror = tmp_path / "mirror"
    (mirror / "r2" / "covers").mkdir(parents=True)

    def upload(service, path, folder_id):
        if drive.fail_uploads:
            return None
        drive.log.append(("upload", path.name, str(path.stat().st_size)))
        f = drive.add(path.name, folder_id, path.read_bytes()[:drive.cut])
        return {k: f[k] for k in ("id", "size", "md5Checksum") if not (drive.no_md5 and k == "md5Checksum")}

    monkeypatch.setattr(m, "upload_file", upload)
    monkeypatch.setitem(sys.modules, "drive_auth", type("A", (), {"build_drive_service": staticmethod(lambda: drive)}))

    def put(name, data):
        (mirror / "r2" / "covers" / name).write_bytes(data)

    def run(*extra):
        return m.main(["--mirror-dir", str(mirror), "--no-training-data", *extra])

    drive.put, drive.run, drive.store, drive.mirror = put, run, store["id"], mirror
    return drive


def test_an_old_empty_copy_does_not_cause_an_upload_every_run(world):
    world.put("a.tar.gz", b"archive")
    world.add("a.tar.gz", world.store, b"")          # the 2026-11-22 copy, oldest
    world.add("a.tar.gz", world.store, b"archive")
    for _ in range(3):
        assert world.run() == 0
    assert world.log == []
    assert len(world.live("a.tar.gz")) == 2


def test_identical_extra_copies_are_left_alone(world):
    world.put("a", b"data")
    for _ in range(40):
        world.add("a", world.store, b"data")
    assert world.run() == 0
    assert world.log == [] and len(world.live("a")) == 40


def test_the_matching_copy_is_found_whatever_its_place_in_the_list(world):
    world.put("a", b"data")
    for data in (b"old1", b"data", b"old2!", b""):
        world.add("a", world.store, data)
    assert world.run() == 0
    assert world.log == []


def test_same_size_other_bytes_is_not_the_same_file(world):
    world.put("a", b"data")
    world.add("a", world.store, b"DATA")
    assert world.run() == 0
    assert b"data" in [f["data"] for f in world.live("a")]


def test_a_differing_generation_is_uploaded_once_and_the_old_copy_is_kept(world, capsys):
    world.put("a", b"new data")
    world.add("a", world.store, b"old")
    world.add("a", world.store, b"")
    assert world.run() == 0
    assert [x[0] for x in world.log] == ["upload"]
    assert "differing older Drive copies kept" in capsys.readouterr().out
    world.log.clear()
    assert world.run() == 0 and world.log == []


def test_a_truncated_local_file_never_costs_the_good_drive_copy(world):
    world.put("a", b"good fu")
    world.add("a", world.store, b"good full archive")
    assert world.run() == 0
    assert b"good full archive" in [f["data"] for f in world.live("a")]


@pytest.mark.parametrize("cut, no_md5", [(7, False), (None, True)])
def test_an_upload_drive_did_not_store_whole_counts_as_failed(world, tmp_path, cut, no_md5):
    t = tmp_path / "training"
    (t / "transcripts").mkdir(parents=True)
    (t / "transcripts" / "t.json").write_bytes(b"first text")
    world.put("a", b"data")
    args = ["--mirror-dir", str(world.mirror), "--training-dir", str(t)]
    assert m.main(args) == 0
    (t / "transcripts" / "t.json").write_bytes(b"second, longer text")
    world.cut, world.no_md5 = cut, no_md5
    assert m.main(args) == 1
    assert b"first text" in [f["data"] for f in world.live("t.json")]
    assert b"first text" in [f["data"] for f in world.live("t.json")]
    for _ in range(4):
        assert m.main(args) == 1
    assert [f["data"] for f in world.live("t.json")] == [b"first text"]  # bad uploads do not pile up


def test_a_retranscribed_file_replaces_the_old_one_after_the_upload(world, tmp_path):
    t = tmp_path / "training"
    (t / "transcripts").mkdir(parents=True)
    (t / "transcripts" / "t.json").write_bytes(b"first text")
    world.put("a", b"data")
    args = ["--mirror-dir", str(world.mirror), "--training-dir", str(t)]
    assert m.main(args) == 0
    world.log.clear()
    (t / "transcripts" / "t.json").write_bytes(b"second, longer text")
    assert m.main(args) == 0
    assert [x[0] for x in world.log] == ["upload", "trash"]
    assert [f["data"] for f in world.live("t.json")] == [b"second, longer text"]


def test_a_failed_upload_trashes_nothing(world):
    world.put("a", b"new data")
    world.add("a", world.store, b"old")
    world.fail_uploads = True
    assert world.run() == 1
    assert [f["data"] for f in world.live("a")] == [b"old"]


def test_a_pruned_name_loses_all_its_copies_in_one_run(world):
    world.put("keep", b"k")
    world.add("keep", world.store, b"k")
    for _ in range(5):
        world.add("gone", world.store, b"g")
    assert world.run() == 0
    assert world.live("gone") == [] and len(world.live("keep")) == 1


def test_an_empty_local_file_is_refused_and_drive_is_left_alone(world):
    world.put("a", b"")
    world.put("b", b"fine")
    world.add("a", world.store, b"good old copy")
    assert world.run() == 1
    assert [f["data"] for f in world.live("a")] == [b"good old copy"]
    assert [f["data"] for f in world.live("b")] == [b"fine"]


def test_a_dry_run_changes_nothing(world):
    world.put("a", b"new")
    world.add("a", world.store, b"old")
    world.add("gone", world.store, b"g")
    assert world.run("--dry-run") == 0
    assert world.log == []


def test_copies_across_list_pages_are_all_seen(world):
    world.put("a", b"data")
    world.add("a", world.store, b"data")             # oldest: on the last page
    for i in range(450):
        world.put(f"x{i}", b"x")
        world.add(f"x{i}", world.store, b"x")
    world.add("a", world.store, b"stale")
    assert world.run() == 0
    assert world.log == []


def test_the_training_data_path_is_the_same_code(world, tmp_path):
    world.put("a", b"data")
    t = tmp_path / "training"
    (t / "receipts").mkdir(parents=True)
    (t / "receipts" / "r.json").write_bytes(b"{}")
    for _ in range(3):
        assert m.main(["--mirror-dir", str(world.mirror), "--training-dir", str(t)]) == 0
    assert len(world.live("r.json")) == 1 and len(world.live("a")) == 1
