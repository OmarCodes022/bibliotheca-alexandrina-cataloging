"""The publish review screen, the confirm step, and the snapshot list.

The service layer is tested in test_publish.py and test_publish_acls.py. What
is pinned here is what the screen has to communicate before a human clicks:
the four sections, the deletes loudest, the permission warnings first, the
state of the rights probe, and the absence of a confirm button whenever
confirming would be wrong.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ba.errors import BackendError
from ba.platform import posix
from ba.web import auth, create_app

PASSWORD = "workspace-pass"
TOKEN_RE = re.compile(r'name="confirm_token" value="([0-9a-f]+)"')
RUN_FORM = 'action="/publish/run"'
DRY_FORM = 'action="/publish/dry-run"'


@pytest.fixture
def app(cfg):
    """A wired app with a known admin password and its own Service."""
    auth.reset_rate_limits()
    auth.set_admin_password(cfg, PASSWORD)
    application = create_app(cfg)
    application.config["TESTING"] = True
    yield application
    application.extensions["ba_service"].close()


@pytest.fixture
def svc(app):
    return app.extensions["ba_service"]


@pytest.fixture
def imported(svc):
    """The fixture share imported through the app's own service."""
    svc.import_share()
    return svc


@pytest.fixture
def client(app):
    c = app.test_client()
    c.post("/login", data={"password": PASSWORD})
    return c


def body(response) -> str:
    return response.get_data(as_text=True)


def flat(html: str) -> str:
    """One line, single spaces: a sentence the template wrapped is still one."""
    return " ".join(html.split())


def tree_of(root: Path) -> dict[str, bytes | None]:
    """Every path under `root`, files mapped to their bytes.

    The posix backend's descriptor sidecar stands in for NTFS metadata, not for
    content, so comparing it would compare the wrong thing.
    """
    return {p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.relative_to(root).as_posix() != posix.SIDECAR}


def restructure(svc) -> None:
    """A mixed changeset: a create, a move, a rename, an edit and a delete."""
    svc.create_file(svc.root()["id"], "new-policy.txt", b"policy v1\n")
    manuals = svc.find_by_path("Cataloging Manuals")
    svc.move_item(svc.find_by_path("Acquisitions/2024")["id"], manuals["id"])
    svc.rename_item(svc.find_by_path("Cataloging Manuals/rda.txt")["id"], "rda-2024.txt")
    svc.replace_content(svc.find_by_path("Acquisitions/notes.md")["id"],
                        b"# Notes\nrevised\n", author="admin")
    svc.soft_delete(svc.find_by_path("Restricted/salaries.txt")["id"])


def token_from(client) -> str:
    """The confirm token as an administrator would have it: off the page."""
    found = TOKEN_RE.search(body(client.get("/publish/")))
    assert found, "the review screen offered no confirm token"
    return found.group(1)


def published_rows(svc) -> int:
    return svc.ctx.conn.execute("SELECT COUNT(*) n FROM publishes").fetchone()["n"]


# --------------------------------------------------------- the four sections --
def test_the_review_page_shows_all_four_sections(client, imported):
    restructure(imported)
    html = body(client.get("/publish/"))
    counts = imported.diff_vs_share(resync=False)["meta"]["counts"]

    for heading in ("1. Structure", "2. Content", "3. Permissions", "4. Link rewrites"):
        assert heading in html

    assert (counts["creates"], counts["renames"], counts["content"]) == (1, 1, 1)
    assert f"{counts['creates']} created, {counts['moves']} moved, " \
           f"{counts['renames']} renamed, {counts['deletes']} deleted" in flat(html)
    assert f"{counts['content']} modified file" in html

    # Structure: the create, the move and the rename, each with both paths.
    assert "new-policy.txt" in html
    assert "Cataloging Manuals/2024" in html
    assert "rda-2024.txt" in html
    # Content: the edited file with the provenance of the version being sent.
    assert "Acquisitions/notes.md" in html
    assert "workspace edit" in html and "by admin" in html
    # Links: nothing in this share links anywhere, and the page says so.
    assert "No published document links anywhere" in html


def test_the_delete_block_is_loud_and_names_every_deletion(client, imported):
    """SPEC line 157: deletes listed loudest. Counted, named, and unmissable."""
    imported.soft_delete(imported.find_by_path("Restricted")["id"])
    html = body(client.get("/publish/"))

    assert 'id="deletes"' in html
    assert "2 items will be deleted from the share" in html
    assert "salaries.txt" in html and "Restricted/salaries.txt" in html
    assert "folder and everything in it" in html
    assert "the only way back is the snapshot" in html
    # The count is stated plainly in the summary too, not only in the block.
    assert "Deletions" in html


def test_a_permissions_warning_is_surfaced_above_the_rest(client, imported):
    """SPEC line 159: a restricted item moving under different permissions."""
    imported.move_item(imported.find_by_path("Restricted")["id"],
                       imported.find_by_path("Acquisitions")["id"])
    html = body(client.get("/publish/"))

    assert "restricted item landing under different permissions" in html
    assert "Explicit permissions differ from the destination folder" in html
    assert "Confirm who will be able to read this after publish." in html
    # Flagged first, then the routine rows: salaries.txt travels with its folder
    # and carries no warning, so it must not be what the eye lands on.
    assert html.index('id="permissions-warnings"') < html.index('id="permissions-routine"')
    assert "salaries.txt" in html.split('id="permissions-routine"')[1]


def test_a_failed_rights_probe_says_acls_will_not_be_reapplied(client, imported):
    posix.PROBE_SHOULD_FAIL = True
    assert imported.rights_probe()["ok"] is False
    restructure(imported)

    html = body(client.get("/publish/"))
    assert "Permissions will NOT be reapplied by this publish" in html
    assert "inherit permissions from wherever" in html
    assert "can become readable by anyone who can read its" in html
    # And it is said before the confirm buttons, not after them.
    assert html.index("Permissions will NOT be reapplied") < html.index(RUN_FORM)


# ------------------------------------------------------------- no button ------
def test_an_open_conflict_blocks_the_page_and_removes_the_button(client, imported, share):
    """A disabled button is still a form. When blocked there must be neither."""
    imported.replace_content(imported.find_by_path("Acquisitions/notes.md")["id"],
                             b"# Notes\nmine\n")
    (share / "Acquisitions/notes.md").write_text("# Notes\ntheirs\n", encoding="utf-8")

    html = body(client.get("/publish/"))      # the page syncs first, so the conflict appears here
    assert "Publish is blocked" in html
    assert "must be resolved before publishing" in html
    assert RUN_FORM not in html and DRY_FORM not in html
    assert "confirm_token" not in html
    assert "/sync/conflicts" in html


def test_nothing_to_publish_says_so_and_offers_no_button(client, imported):
    html = body(client.get("/publish/"))
    assert "There is nothing to publish" in html
    assert "No creates, moves, renames or deletes." in html
    assert RUN_FORM not in html and DRY_FORM not in html


def test_a_diff_that_cannot_be_built_is_blocked_not_a_crash(client, imported, monkeypatch):
    """An unreachable share is a sentence on the page, never a 500."""
    def unreachable(**_kw):
        raise BackendError("The share is not reachable: \\\\fileserver")

    monkeypatch.setattr(imported, "diff_vs_share", unreachable)
    resp = client.get("/publish/")

    assert resp.status_code == 200
    html = body(resp)
    assert "Publish is blocked" in html
    assert "not reachable" in html
    assert RUN_FORM not in html


# ---------------------------------------------------------------- publish -----
def test_a_publish_through_the_ui_applies_to_the_share(client, imported, share):
    restructure(imported)
    resp = client.post("/publish/run", data={"confirm_token": token_from(client)})

    assert resp.status_code == 200
    html = body(resp)
    assert "Published as publish 1" in html
    assert "1 created" in html and "descriptors reapplied" in html
    assert tree_of(share) == tree_of(imported.cfg.workspace)
    assert (share / "new-policy.txt").read_text() == "policy v1\n"
    assert not (share / "Restricted/salaries.txt").exists()
    # The rebase is what keeps the next sync quiet.
    assert imported.sync()["changes"] == 0


def test_a_stale_confirm_token_is_refused_with_the_reason(client, imported, share):
    restructure(imported)
    stale = token_from(client)
    imported.soft_delete(imported.find_by_path("readme.txt")["id"])   # reviewed by nobody
    before = tree_of(share)

    resp = client.post("/publish/run", data={"confirm_token": stale})
    assert resp.status_code == 409
    html = body(resp)
    assert "Nothing was published" in html
    assert "changed since this diff was reviewed" in html
    assert tree_of(share) == before
    assert published_rows(imported) == 0


def test_a_missing_confirm_token_is_refused(client, imported, share):
    restructure(imported)
    before = tree_of(share)

    resp = client.post("/publish/run", data={})
    assert resp.status_code == 400
    assert "no confirm token" in body(resp)
    assert tree_of(share) == before
    assert published_rows(imported) == 0


def test_a_dry_run_writes_nothing_and_says_it_was_a_dry_run(client, imported, share):
    restructure(imported)
    before = tree_of(share)

    resp = client.post("/publish/dry-run", data={"confirm_token": token_from(client)})
    assert resp.status_code == 200
    html = body(resp)
    assert "Dry run: nothing was written" in html
    assert "This was a dry run." in html
    assert "new-policy.txt" in html            # the plan it would have applied
    assert "Restricted/salaries.txt" in html
    assert tree_of(share) == before
    assert published_rows(imported) == 0


# -------------------------------------------------------------- snapshots -----
def test_the_snapshots_page_lists_a_snapshot_and_the_rollback_command(client, imported):
    restructure(imported)
    client.post("/publish/run", data={"confirm_token": token_from(client)})

    html = body(client.get("/publish/snapshots"))
    assert "Publish 1" in html
    assert "ba rollback --publish-id 1 --confirm" in html
    assert "Rollback is not a button, and will not become one." in html
    assert "Nothing has been published yet" not in html


def test_the_snapshots_page_is_honest_when_there_is_nothing(client, imported):
    assert "Nothing has been published yet" in body(client.get("/publish/snapshots"))


def test_a_past_publish_can_be_read_back(client, imported):
    restructure(imported)
    client.post("/publish/run", data={"confirm_token": token_from(client)})

    html = body(client.get("/publish/1"))
    assert "Published as publish 1" in html
    assert "1 created" in html
    assert "descriptors reapplied" in html
    assert client.get("/publish/9999").status_code == 404


# ------------------------------------------------------------------ shape -----
def test_there_is_no_rollback_route_anywhere(app):
    """SPEC line 166: rollback is break-glass, so the web layer cannot do it."""
    for rule in app.url_map.iter_rules():
        assert "rollback" not in rule.rule.lower(), rule.rule
        assert "rollback" not in rule.endpoint.lower(), rule.endpoint


def test_no_route_publishes_without_a_confirm_token(app, client, imported):
    """Every write here is authorized by a reviewed diff, never by a URL."""
    restructure(imported)
    posts = {r.rule for r in app.url_map.iter_rules()
             if r.endpoint.startswith("publish.") and "POST" in r.methods}
    assert posts == {"/publish/run", "/publish/dry-run"}

    forms = re.findall(r'<form[^>]*action="(/publish/[^"]*)"[^>]*>(.*?)</form>',
                       body(client.get("/publish/")), re.S)
    assert {action for action, _ in forms} == posts
    for action, inner in forms:
        assert 'name="confirm_token"' in inner, action

    for path in sorted(posts):
        assert client.post(path, data={}).status_code == 400
    assert published_rows(imported) == 0


@pytest.mark.parametrize("path", ["/publish/run", "/publish/dry-run"])
def test_mutating_routes_require_login(app, imported, path):
    resp = app.test_client().post(path, data={"confirm_token": "x" * 32})
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
