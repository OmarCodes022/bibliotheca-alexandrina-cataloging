"""Content-addressed blob store.

Blobs are sha256-named and deduplicated, so identical files and unchanged
re-saves cost nothing. Disk layout: `blobstore/<hash[:2]>/<hash>`.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path
from typing import BinaryIO

from .db import now

CHUNK = 1 << 20
EMPTY_HASH = hashlib.sha256(b"").hexdigest()


def hash_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BlobStore:
    """Owns both the on-disk blobs and their `blobs` table rows."""

    def __init__(self, root: str | Path, conn: sqlite3.Connection):
        self.root = Path(root)
        self.conn = conn

    def path_for(self, digest: str) -> Path:
        return self.root / digest[:2] / digest

    def has(self, digest: str) -> bool:
        return bool(digest) and self.path_for(digest).exists()

    def put_file(self, src: str | Path) -> tuple[str, int]:
        """Store the contents of `src`. Returns (hash, size)."""
        src = Path(src)
        digest = hash_file(src)
        size = src.stat().st_size
        dest = self.path_for(digest)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
        self._record(digest, size)
        return digest, size

    def put_bytes(self, data: bytes) -> tuple[str, int]:
        digest = hash_bytes(data)
        dest = self.path_for(digest)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        self._record(digest, len(data))
        return digest, len(data)

    def put_stream(self, stream: BinaryIO) -> tuple[str, int]:
        """Stream to a temp file first so large uploads never sit in memory."""
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f".incoming-{os.getpid()}-{id(stream):x}"
        h, size = hashlib.sha256(), 0
        try:
            with open(tmp, "wb") as out:
                for chunk in iter(lambda: stream.read(CHUNK), b""):
                    h.update(chunk)
                    size += len(chunk)
                    out.write(chunk)
            digest = h.hexdigest()
            dest = self.path_for(digest)
            if dest.exists():
                tmp.unlink()
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, dest)
            self._record(digest, size)
            return digest, size
        finally:
            if tmp.exists():
                tmp.unlink()

    def read(self, digest: str) -> bytes:
        return self.path_for(digest).read_bytes()

    def open(self, digest: str) -> BinaryIO:
        return open(self.path_for(digest), "rb")

    def materialize(self, digest: str, dest: str | Path) -> None:
        """Write a blob out to `dest`, replacing whatever is there."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".ba-tmp")
        shutil.copyfile(self.path_for(digest), tmp)
        os.replace(tmp, dest)

    def size(self, digest: str) -> int:
        row = self.conn.execute("SELECT size FROM blobs WHERE hash = ?", (digest,)).fetchone()
        if row:
            return row["size"]
        p = self.path_for(digest)
        return p.stat().st_size if p.exists() else 0

    def _record(self, digest: str, size: int) -> None:
        # Re-storing content clears a previous prune: the bytes are back.
        self.conn.execute(
            "INSERT INTO blobs(hash, size, stored_at, pruned) VALUES(?,?,?,0) "
            "ON CONFLICT(hash) DO UPDATE SET pruned = 0",
            (digest, size, now()),
        )

    # ---- retention ---------------------------------------------------------
    def prune(self, keep_days: int) -> int:
        """Drop the content of blobs no version newer than `keep_days` needs.

        The `blobs` row stays and is marked `pruned`: `versions.blob_hash`
        references it, so deleting it would mean deleting history. The version
        remains listed, with its content reported as no longer retained.

        Returns the number of blobs pruned. A no-op when keep_days <= 0.
        """
        if keep_days <= 0:
            return 0
        cutoff = self.conn.execute(
            "SELECT datetime('now', ?)", (f"-{int(keep_days)} days",)
        ).fetchone()[0].replace(" ", "T") + "Z"
        # Never prune a blob that is some item's current content, however old.
        doomed = [
            r["hash"]
            for r in self.conn.execute(
                "SELECT hash FROM blobs WHERE pruned = 0 AND hash NOT IN ("
                "  SELECT blob_hash FROM versions WHERE blob_hash IS NOT NULL AND created_at >= ?"
                ") AND hash NOT IN ("
                "  SELECT v.blob_hash FROM versions v"
                "   WHERE v.blob_hash IS NOT NULL"
                "     AND v.id = (SELECT MAX(id) FROM versions w WHERE w.item_id = v.item_id)"
                ") AND hash NOT IN (SELECT base_hash FROM sync_base WHERE base_hash IS NOT NULL)",
                (cutoff,),
            )
        ]
        # Mark first, unlink second: a failure then leaves content on disk that
        # the database says is gone, which is recoverable. The reverse is not.
        for digest in doomed:
            self.conn.execute("UPDATE blobs SET pruned = 1 WHERE hash = ?", (digest,))
        for digest in doomed:
            p = self.path_for(digest)
            if p.exists():
                p.unlink()
        return len(doomed)

    def is_pruned(self, digest: str) -> bool:
        row = self.conn.execute(
            "SELECT pruned FROM blobs WHERE hash = ?", (digest,)
        ).fetchone()
        return bool(row and row["pruned"])
