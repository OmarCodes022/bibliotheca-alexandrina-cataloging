"""The context object every service function takes as its first argument.

Holds the four things an operation can need: configuration, the database
connection, the filesystem backend, and the blob store. Nothing else in the
system reaches around it to touch disk.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

from ..blobs import BlobStore
from ..config import Config
from ..db import connect, migrate
from ..platform.base import FsBackend, get_backend


@dataclass
class Ctx:
    cfg: Config
    conn: sqlite3.Connection
    fs: FsBackend
    blobs: BlobStore
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def workspace(self) -> Path:
        return self.cfg.workspace

    @property
    def share(self) -> Path:
        return self.cfg.share

    def close(self) -> None:
        self.conn.close()


def build_ctx(cfg: Config) -> Ctx:
    cfg.ensure_dirs()
    conn = connect(cfg.db_path)
    migrate(conn)
    fs = get_backend(cfg.backend)
    return Ctx(cfg=cfg, conn=conn, fs=fs, blobs=BlobStore(cfg.blobstore, conn))
