"""Content-addressed blob store.

Dedup is what makes "keep every version forever" affordable, and prune is the
only code in the system that deletes content, so both get exercised hard here.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from ba.blobs import EMPTY_HASH, BlobStore, hash_bytes, hash_file
from ba.db import connect, migrate, now

BIG = 5 * 1024 * 1024 + 1234        # a few MB, deliberately not a chunk multiple


@pytest.fixture
def conn(tmp_path: Path):
    c = connect(tmp_path / "ba.db")
    migrate(c)
    yield c
    c.close()


@pytest.fixture
def store(tmp_path: Path, conn):
    return BlobStore(tmp_path / "blobstore", conn)


def blob_files(store: BlobStore) -> list[Path]:
    return sorted(p for p in store.root.rglob("*") if p.is_file())


def chunks(total: int, chunk: int = 64 * 1024):
    """Generator so the big-file tests never hold the payload in memory."""
    pattern = bytes(range(256)) * (chunk // 256 + 1)
    made = 0
    while made < total:
        n = min(chunk, total - made)
        yield pattern[:n]
        made += n


# ---- storing ---------------------------------------------------------------
def test_dedup_same_content_stored_once(store):
    data = b"department share\n"
    h1, s1 = store.put_bytes(data)
    h2, s2 = store.put_bytes(data)
    assert (h1, s1) == (h2, s2)
    assert len(blob_files(store)) == 1
    assert store.has(h1)


def test_put_bytes_file_and_stream_agree(tmp_path, store):
    data = b"id,title\n1,Book\n"
    src = tmp_path / "orders.csv"
    src.write_bytes(data)

    from_bytes = store.put_bytes(data)
    from_file = store.put_file(src)
    with open(src, "rb") as fh:
        from_stream = store.put_stream(fh)

    assert from_bytes == from_file == from_stream
    assert from_bytes[0] == hashlib.sha256(data).hexdigest()
    assert from_bytes[0] == hash_bytes(data) == hash_file(src)
    assert len(blob_files(store)) == 1


def test_blobs_row_records_size(store, conn):
    data = b"x" * 1234
    digest, size = store.put_bytes(data)
    row = conn.execute("SELECT * FROM blobs WHERE hash = ?", (digest,)).fetchone()
    assert row is not None
    assert row["size"] == 1234 == size
    assert row["stored_at"]
    assert store.size(digest) == 1234


def test_empty_file(tmp_path, store):
    digest, size = store.put_bytes(b"")
    assert (digest, size) == (EMPTY_HASH, 0)
    assert store.read(digest) == b""

    dest = tmp_path / "out" / "empty.txt"
    store.materialize(digest, dest)
    assert dest.read_bytes() == b""

    empty_file = tmp_path / "also-empty"
    empty_file.write_bytes(b"")
    assert store.put_file(empty_file) == (EMPTY_HASH, 0)


def test_read_and_open_return_stored_bytes(store):
    data = b"RDA guidance\n"
    digest, _ = store.put_bytes(data)
    assert store.read(digest) == data
    with store.open(digest) as fh:
        assert fh.read() == data


# ---- materialize -----------------------------------------------------------
def test_materialize_writes_exact_bytes_and_overwrites(tmp_path, store):
    old, new = b"first version", b"second version, longer"
    h_old, _ = store.put_bytes(old)
    h_new, _ = store.put_bytes(new)

    dest = tmp_path / "ws" / "notes.md"
    store.materialize(h_old, dest)
    assert dest.read_bytes() == old

    store.materialize(h_new, dest)
    assert dest.read_bytes() == new
    assert not (dest.parent / (dest.name + ".ba-tmp")).exists()


# ---- large content ---------------------------------------------------------
def test_multi_megabyte_file_streams(tmp_path, store):
    src = tmp_path / "big.bin"
    expected = hashlib.sha256()
    with open(src, "wb") as out:
        for chunk in chunks(BIG):
            expected.update(chunk)
            out.write(chunk)
    want = expected.hexdigest()

    assert hash_file(src) == want
    digest, size = store.put_file(src)
    assert (digest, size) == (want, BIG)

    with open(src, "rb") as fh:
        assert store.put_stream(fh) == (want, BIG)
    assert len(blob_files(store)) == 1
    assert store.path_for(want).stat().st_size == BIG


def test_put_stream_leaves_no_incoming_temp_file(tmp_path, store):
    src = tmp_path / "big.bin"
    with open(src, "wb") as out:
        for chunk in chunks(2 * 1024 * 1024):
            out.write(chunk)
    with open(src, "rb") as fh:
        digest, _ = store.put_stream(fh)
    assert [p.name for p in blob_files(store)] == [digest]


# ---- prune -----------------------------------------------------------------
def add_item(conn, item_id: int, name: str) -> None:
    conn.execute(
        "INSERT INTO items(id, parent_id, name, is_dir, status, path, created_at, updated_at)"
        " VALUES(?, NULL, ?, 0, 'active', ?, ?, ?)",
        (item_id, name, name, now(), now()),
    )


def add_version(conn, item_id: int, digest: str, created_at: str) -> None:
    conn.execute(
        "INSERT INTO versions(item_id, blob_hash, origin, created_at) VALUES(?,?,'import',?)",
        (item_id, digest, created_at),
    )


OLD = "2001-01-01T00:00:00Z"


@pytest.fixture
def pruneable(store, conn):
    """Four old blobs, each protected (or not) by a different rule."""
    orphan, _ = store.put_bytes(b"superseded content")
    current, _ = store.put_bytes(b"current content")
    only_child, _ = store.put_bytes(b"sole version content")
    based, _ = store.put_bytes(b"share base content")

    add_item(conn, 1, "a.txt")
    add_version(conn, 1, orphan, OLD)        # older, superseded
    add_version(conn, 1, current, OLD)       # latest version of item 1, still old

    add_item(conn, 2, "b.txt")
    add_version(conn, 2, only_child, OLD)    # item 2's only, current, content

    add_item(conn, 3, "c.txt")
    add_version(conn, 3, based, OLD)         # superseded by the next row
    add_version(conn, 3, current, OLD)
    conn.execute(
        "INSERT INTO sync_base(item_id, base_hash, base_mtime, base_relpath) VALUES(3,?,?,'c.txt')",
        (based, OLD),
    )
    return {"orphan": orphan, "current": current, "only_child": only_child, "based": based}


def test_prune_is_a_noop_for_non_positive_keep_days(store, pruneable):
    for days in (0, -1, -30):
        assert store.prune(days) == 0
    assert len(blob_files(store)) == 4


def test_prune_deletes_only_the_genuine_orphan(store, conn, pruneable):
    """The orphan's content goes; its row stays so history keeps its version.

    `versions.blob_hash REFERENCES blobs(hash)` with foreign keys ON, so
    deleting the row would mean deleting the version that made the blob
    prunable in the first place. Pruning marks the row instead.
    """
    removed = store.prune(1)
    assert removed == 1

    orphan = pruneable["orphan"]
    assert not store.has(orphan)
    assert store.is_pruned(orphan)
    assert conn.execute(
        "SELECT COUNT(*) FROM blobs WHERE hash = ?", (orphan,)
    ).fetchone()[0] == 1, "the row survives to keep history intact"
    assert conn.execute(
        "SELECT COUNT(*) FROM versions WHERE blob_hash = ?", (orphan,)
    ).fetchone()[0] == 1, "the version it belonged to is still listed"

    # current content of an item survives however old it is
    assert store.has(pruneable["current"])
    assert store.has(pruneable["only_child"])
    # so does anything the share base still points at
    assert store.has(pruneable["based"])


def test_prune_keeps_recent_blobs_even_when_unreferenced(store, conn):
    recent, _ = store.put_bytes(b"just written")
    add_item(conn, 1, "a.txt")
    add_version(conn, 1, recent, now())
    other, _ = store.put_bytes(b"older but also referenced recently")
    add_version(conn, 1, other, now())

    assert store.prune(30) == 0
    assert store.has(recent) and store.has(other)


def test_prune_is_idempotent(store, pruneable):
    """A second pass finds nothing left to do rather than re-reporting the same blob."""
    assert store.prune(1) == 1
    assert store.prune(1) == 0


def test_restoring_pruned_content_returns_it_to_the_store(store, pruneable):
    """The pruned mark is not permanent: the same bytes arriving again clear it."""
    orphan = pruneable["orphan"]
    store.prune(1)
    assert store.is_pruned(orphan)

    digest, _ = store.put_bytes(b"superseded content")
    assert digest == orphan
    assert store.has(orphan) and not store.is_pruned(orphan)
