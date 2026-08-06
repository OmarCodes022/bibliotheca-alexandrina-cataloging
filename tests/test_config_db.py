"""Config persistence and the database contract.

The schema's guarantees (foreign keys, the active-sibling unique index) are
what let the service layer stay simple, so they are asserted directly rather
than through the layers above.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ba.config import Config
from ba.db import SCHEMA_VERSION, connect, get_setting, migrate, set_setting, tx

BA_ENV = [
    "BA_ROOT", "BA_SHARE_PATH", "BA_BACKEND", "BA_SYNC_INTERVAL",
    "BA_SYNC_ENABLED", "BA_MCP_TOKEN", "BA_SECRET_KEY", "BA_PUBLIC_READ",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """The host's own BA_* variables must not leak into config assertions."""
    for name in BA_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def conn(tmp_path: Path):
    c = connect(tmp_path / "ba.db")
    migrate(c)
    yield c
    c.close()


def add_root(conn) -> int:
    conn.execute(
        "INSERT INTO items(id, parent_id, name, is_dir, status, path, created_at, updated_at)"
        " VALUES(1, NULL, '', 1, 'active', '', '2024-01-01T00:00:00Z', '2024-01-01T00:00:00Z')"
    )
    return 1


def add_child(conn, name: str, status: str = "active") -> None:
    conn.execute(
        "INSERT INTO items(parent_id, name, is_dir, status, path, created_at, updated_at)"
        " VALUES(1, ?, 0, ?, ?, '2024-01-01T00:00:00Z', '2024-01-01T00:00:00Z')",
        (name, status, name),
    )


# ---- config ----------------------------------------------------------------
def test_save_load_round_trip(tmp_path):
    cfg = Config(
        root=tmp_path / "data",
        share_path="//fileserver/Departments/Cataloging",
        sync_interval_minutes=30,
        sync_enabled=False,
        backend="posix",
        admin_password_hash="scrypt$abc",
        public_read=True,
        blob_retention_days=90,
    )
    cfg.save()
    assert cfg.config_file.exists()

    again = Config.load(tmp_path / "data")
    assert again.to_dict() == cfg.to_dict()
    assert again.root == cfg.root
    assert again.mcp_token == cfg.mcp_token
    assert again.secret_key == cfg.secret_key


def test_load_of_a_missing_root_yields_defaults(tmp_path):
    cfg = Config.load(tmp_path / "never-created")
    assert cfg.share_path == ""
    assert cfg.sync_interval_minutes == 15
    assert cfg.backend == "auto"
    assert not cfg.config_file.exists()


def test_unknown_keys_in_config_json_are_ignored(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "config.json").write_text(
        json.dumps({"share_path": "/srv/share", "legacy_portal_url": "x", "nonsense": [1, 2]}),
        encoding="utf-8",
    )
    cfg = Config.load(root)
    assert cfg.share_path == "/srv/share"
    assert not hasattr(cfg, "legacy_portal_url")


def test_env_overrides_file_and_defaults(tmp_path, monkeypatch):
    root = tmp_path / "data"
    Config(root=root, share_path="/from/file", sync_interval_minutes=15).save()

    monkeypatch.setenv("BA_SHARE_PATH", "/from/env")
    monkeypatch.setenv("BA_SYNC_INTERVAL", "45")
    monkeypatch.setenv("BA_PUBLIC_READ", "1")

    cfg = Config.load(root)
    assert cfg.share_path == "/from/env"
    assert cfg.sync_interval_minutes == 45
    assert cfg.public_read is True


def test_public_read_env_is_opt_in_only(tmp_path, monkeypatch):
    monkeypatch.setenv("BA_PUBLIC_READ", "no")
    assert Config.load(tmp_path).public_read is False


def test_secrets_are_generated_and_unique(tmp_path):
    a, b = Config(root=tmp_path / "a"), Config(root=tmp_path / "b")
    assert a.mcp_token and a.secret_key
    assert a.mcp_token != b.mcp_token
    assert a.secret_key != b.secret_key
    assert a.secret_key != a.mcp_token
    assert len(a.secret_key) == 64


def test_derived_paths(tmp_path):
    root = tmp_path / "data"
    cfg = Config(root=root, share_path=str(tmp_path / "share"))
    assert cfg.db_path == root / "ba.db"
    assert cfg.workspace == root / "workspace"
    assert cfg.blobstore == root / "blobstore"
    assert cfg.snapshots == root / "snapshots"
    assert cfg.config_file == root / "config.json"
    assert cfg.share == tmp_path / "share"


def test_ensure_dirs_is_repeatable(tmp_path):
    cfg = Config(root=tmp_path / "data")
    cfg.ensure_dirs()
    cfg.ensure_dirs()
    for p in (cfg.root, cfg.workspace, cfg.blobstore, cfg.snapshots):
        assert p.is_dir()


# ---- migrate ---------------------------------------------------------------
def test_migrate_is_idempotent_and_stamps_user_version(tmp_path):
    c = connect(tmp_path / "ba.db")
    migrate(c)
    add_root(c)
    migrate(c)          # startup runs it every time
    migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"items", "versions", "blobs", "sync_base", "conflicts",
            "sync_runs", "publishes", "settings", "links", "nav_pages"} <= tables
    c.close()


def test_foreign_keys_are_enforced(conn):
    add_root(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO versions(item_id, blob_hash, origin, created_at)"
            " VALUES(9999, NULL, 'import', '2024-01-01T00:00:00Z')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO versions(item_id, blob_hash, origin, created_at)"
            " VALUES(1, 'deadbeef', 'import', '2024-01-01T00:00:00Z')"
        )


def test_active_siblings_must_have_unique_names(conn):
    add_root(conn)
    add_child(conn, "orders.csv")
    with pytest.raises(sqlite3.IntegrityError):
        add_child(conn, "orders.csv")


def test_a_deleted_sibling_may_share_a_name_with_an_active_one(conn):
    """Soft delete must not block re-creating a file under the same name."""
    add_root(conn)
    add_child(conn, "orders.csv", status="deleted")
    add_child(conn, "orders.csv", status="active")
    add_child(conn, "orders.csv", status="deleted")
    assert conn.execute(
        "SELECT COUNT(*) FROM items WHERE name='orders.csv'"
    ).fetchone()[0] == 3


# ---- settings --------------------------------------------------------------
def test_settings_get_default_and_upsert(conn):
    assert get_setting(conn, "probe") is None
    assert get_setting(conn, "probe", "missing") == "missing"

    set_setting(conn, "probe", "ok")
    assert get_setting(conn, "probe") == "ok"

    set_setting(conn, "probe", "failed")
    assert get_setting(conn, "probe") == "failed"
    assert conn.execute("SELECT COUNT(*) FROM settings WHERE key='probe'").fetchone()[0] == 1

    set_setting(conn, "interval", 15)
    assert get_setting(conn, "interval") == "15"
    set_setting(conn, "interval", None)
    assert get_setting(conn, "interval") is None


# ---- transactions ----------------------------------------------------------
def test_tx_commits(conn):
    with tx(conn):
        add_root(conn)
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert not conn.in_transaction


def test_tx_rolls_back_on_exception(conn):
    with pytest.raises(RuntimeError):
        with tx(conn):
            add_root(conn)
            raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert not conn.in_transaction


def test_tx_nests_without_committing_early(conn):
    with tx(conn):
        add_root(conn)
        with tx(conn):
            add_child(conn, "notes.md")
        assert conn.in_transaction, "inner tx must not commit the outer one"
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2


def test_nested_tx_failure_rolls_back_the_whole_outer_block(conn):
    with pytest.raises(RuntimeError):
        with tx(conn):
            add_root(conn)
            with tx(conn):
                add_child(conn, "notes.md")
                raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert not conn.in_transaction
