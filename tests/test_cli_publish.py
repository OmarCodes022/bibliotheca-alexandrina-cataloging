"""The two command line paths that touch the share.

`ba publish` and `ba rollback` were both broken while every service-layer test
passed, because nothing exercised the commands themselves. These tests drive
`cli.main` the way an administrator would.
"""

from __future__ import annotations

import json

import pytest

from ba import cli
from ba.errors import Blocked
from ba.platform import posix


@pytest.fixture
def rooted(cfg, svc):
    """An imported workspace, plus the --root argument that reaches it.

    The config must be on disk: the CLI reloads it from the root, and an
    unsaved one would leave `share_path` empty.
    """
    svc.import_share()
    svc.close()
    cfg.save()
    return ["--root", str(cfg.root)]


def run(argv) -> int:
    return cli.main(argv)


def test_publish_requires_confirm(rooted, capsys):
    assert run([*rooted, "publish"]) == 1
    assert "requires --confirm" in capsys.readouterr().err


def test_publish_applies_the_workspace_to_the_share(cfg, rooted, share, capsys):
    from ba.service import Service

    svc = Service.open(cfg)
    root = svc.root()["id"]
    svc.create_file(root, "policy.txt", b"new policy\n", author="admin")
    svc.soft_delete(svc.find_by_path("readme.txt")["id"])
    svc.close()

    assert run([*rooted, "publish", "--confirm"]) == 0

    out = capsys.readouterr().out
    assert "DELETED" in out, "the count of deletes is stated before it happens"
    assert (share / "policy.txt").read_text() == "new policy\n"
    assert not (share / "readme.txt").exists()


def test_publish_refuses_while_a_conflict_is_open(cfg, rooted, share, capsys):
    from ba.service import Service

    svc = Service.open(cfg)
    notes = svc.find_by_path("Acquisitions/notes.md")["id"]
    svc.replace_content(notes, b"# Notes\nmine\n")
    (share / "Acquisitions" / "notes.md").write_text("# Notes\ntheirs\n", encoding="utf-8")
    svc.sync()
    assert svc.get_conflicts()
    svc.close()

    assert run([*rooted, "publish", "--confirm"]) == 1
    assert "error:" in capsys.readouterr().err
    assert (share / "Acquisitions" / "notes.md").read_text() == "# Notes\ntheirs\n"


def test_rollback_restores_the_share(cfg, rooted, share, capsys):
    """SPEC line 166: this is the break-glass path, so it has to actually work."""
    from ba.service import Service

    before = {p.relative_to(share).as_posix(): p.read_bytes()
              for p in share.rglob("*") if p.is_file() and p.name != posix.SIDECAR}

    svc = Service.open(cfg)
    svc.soft_delete(svc.find_by_path("Cataloging Manuals")["id"])
    svc.close()
    assert run([*rooted, "publish", "--confirm"]) == 0
    assert not (share / "Cataloging Manuals").exists()

    svc = Service.open(cfg)
    publish_id = svc.ctx.conn.execute("SELECT MAX(id) AS id FROM publishes").fetchone()["id"]
    svc.close()

    assert run([*rooted, "rollback", "--publish-id", str(publish_id), "--confirm", "--yes"]) == 0

    after = {p.relative_to(share).as_posix(): p.read_bytes()
             for p in share.rglob("*") if p.is_file() and p.name != posix.SIDECAR}
    assert after == before


def test_rollback_requires_confirm(rooted, capsys):
    assert run([*rooted, "rollback", "--publish-id", "1"]) == 1
    assert "requires --confirm" in capsys.readouterr().err


def test_rollback_aborts_when_the_prompt_is_declined(rooted, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_confirm", lambda _msg: False)
    assert run([*rooted, "rollback", "--publish-id", "1", "--confirm"]) == 1
    assert "aborted" in capsys.readouterr().out


def test_status_and_sync_run_clean(rooted, capsys):
    assert run([*rooted, "sync"]) == 0
    assert run([*rooted, "status"]) == 0
    out = capsys.readouterr().out
    assert "backend" in out and "conflicts" in out


def test_publish_is_recorded_for_audit(cfg, rooted):
    from ba.service import Service

    svc = Service.open(cfg)
    svc.create_file(svc.root()["id"], "audit.txt", b"trail\n")
    svc.close()
    assert run([*rooted, "publish", "--confirm"]) == 0

    svc = Service.open(cfg)
    row = svc.ctx.conn.execute("SELECT * FROM publishes ORDER BY id DESC LIMIT 1").fetchone()
    svc.close()
    assert row["ok"] == 1
    assert json.loads(row["result"])["author"] == "cli"


def test_an_unconfigured_share_is_never_the_working_directory(tmp_path, monkeypatch, capsys):
    """Path('') is the cwd, so an empty share path must not look reachable.

    Without this guard, `ba sync` on a half-configured install would scan and
    publish against whatever directory it happened to be started from.
    """
    from ba.config import Config
    from ba.service import Service

    cfg = Config(root=tmp_path / "data", share_path="", backend="posix")
    cfg.ensure_dirs()
    cfg.save()
    assert cfg.has_share is False
    svc = Service.open(cfg)
    try:
        with pytest.raises(Blocked):
            svc.sync()
        assert svc.sync_status()["last_run"]["ok"] == 0
    finally:
        svc.close()


def test_root_before_the_subcommand_is_honoured(cfg, rooted, share, capsys):
    """`ba --root X publish` must use X, not the default data root.

    `--root` lives on a parent parser shared by every subparser, so a plain
    `default=None` on the subparser copy silently overwrote a root given before
    the subcommand and fell back to $BA_ROOT. That pointed destructive commands
    at the wrong install with no warning.
    """
    from ba.service import Service

    svc = Service.open(cfg)
    svc.create_file(svc.root()["id"], "before.txt", b"x\n")
    svc.close()

    # Root first, subcommand second: the order that used to be ignored.
    assert cli.main(["--root", str(cfg.root), "publish", "--confirm"]) == 0
    assert (share / "before.txt").exists()

    # And the other order still works.
    assert cli.main(["status", "--root", str(cfg.root)]) == 0
    assert str(cfg.root) in capsys.readouterr().out
