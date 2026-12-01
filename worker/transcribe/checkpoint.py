"""One file per finished chunk, in the folder the queue keeps between attempts.

``plan.json`` is written first and says what the chunks are and what they were made from.
A folder whose plan is not this job's, for any reason, is emptied: a transcript half made
with other settings or from another file is worse than one started again.

The ready worker uploads the folder when it sees ``.commit`` and then removes that file.
Between the two nothing here is touched: a chunk finished meanwhile waits in memory, and is
written as soon as the folder is free again.
"""

from __future__ import annotations

import json
from pathlib import Path

from .audio import Chunk
from .errors import Stopped
from .files import TMP, canonical, sha256_bytes, write_atomic

PLAN = "plan.json"
COMMIT = ".commit"


def chunk_name(index: int) -> str:
    return f"chunk-{index:05d}.json"


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class Checkpoint:
    def __init__(self, folder: Path, handshake: bool):
        """``handshake``: there is a ready worker, so use ``.commit``. Without one (a run by
        hand) nobody would ever remove it."""
        self.folder, self.handshake = folder, handshake
        self.pending: dict[str, bytes] = {}
        self.plan_id = ""
        folder.mkdir(parents=True, exist_ok=True)
        # Left by an attempt that was killed. Nobody is reading the folder now.
        (folder / COMMIT).unlink(missing_ok=True)
        for tmp in folder.glob("*" + TMP):
            tmp.unlink(missing_ok=True)

    # -- resume
    def resume(self, fingerprint: dict) -> list[Chunk] | None:
        """The chunks of an earlier attempt at exactly this job, or None."""
        doc = _load(self.folder / PLAN)
        try:
            body = {"fingerprint": doc["fingerprint"], "chunks": doc["chunks"]}
            if doc["fingerprint"] != fingerprint or doc["plan_id"] != sha256_bytes(canonical(body)):
                return None
            chunks = [Chunk(**c) for c in doc["chunks"]]
        except (TypeError, KeyError, ValueError):
            return None
        self.plan_id = doc["plan_id"]
        return chunks

    def start(self, fingerprint: dict, chunks: list[Chunk]) -> None:
        for old in (*self.folder.glob("chunk-*.json"), self.folder / PLAN):
            old.unlink(missing_ok=True)
        body = {"fingerprint": fingerprint, "chunks": [c.to_dict() for c in chunks]}
        self.plan_id = sha256_bytes(canonical(body))
        write_atomic(self.folder / PLAN, canonical({**body, "plan_id": self.plan_id}))

    def done(self, chunk: Chunk) -> dict | None:
        """The finished chunk, or None when it is missing, damaged or of another plan."""
        doc = _load(self.folder / chunk_name(chunk.index))
        if not isinstance(doc, dict):
            return None
        body = {k: v for k, v in doc.items() if k != "sha256"}
        try:
            whole = doc.get("sha256") == sha256_bytes(canonical(body))
        except ValueError:
            return None
        if not whole or doc.get("plan_id") != self.plan_id or doc.get("chunk") != chunk.to_dict():
            return None
        return body

    # -- writing
    def save(self, chunk: Chunk, segments: list[dict], wall_s: float) -> dict:
        body = {"plan_id": self.plan_id, "chunk": chunk.to_dict(), "wall_s": wall_s, "segments": segments}
        # Not canonical(): the fields of a segment keep their order, in here and so in the result.
        doc = {**body, "sha256": sha256_bytes(canonical(body))}
        self.pending[chunk_name(chunk.index)] = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        try:
            self.flush()
        except Stopped:
            self.flush()
            raise
        return body

    def flush(self) -> bool:
        """Write what is waiting, if the folder is ours right now. Called after a chunk, and
        at every segment while something waits, so a kill costs little."""
        if not self.pending:
            return False
        commit = self.folder / COMMIT
        if self.handshake and commit.exists():
            return False
        for name in sorted(self.pending):
            write_atomic(self.folder / name, self.pending[name])
            del self.pending[name]
        if self.handshake:
            # Last, and empty: there is no half of it.
            commit.touch()
        return True
