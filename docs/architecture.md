# Architecture

The three stores, the layout of the data root, the MCP server and how development works off Windows. The full design is in [SPEC.md](../SPEC.md).

## The three stores

- **Share** the live network folder. The system reads it and, only at publish,
  writes to it.
- **Workspace** a full local copy. All web and MCP edits land here. Colleagues
  never see it until publish.
- **Database** SQLite at `<root>\ba.db`. Item identity, ACLs, versions, links,
  sync base, config. The database is the memory; the workspace folder is just
  its current materialization.

## Layout of the data root

```
C:\ba-workspace\
  ba.db              sqlite database
  config.json        share path, schedule, tokens
  workspace\         the editable copy (do not touch in Explorer)
  blobstore\         content-addressed file contents, deduplicated
  snapshots\         dated pre-publish backups of the share
```

## MCP

An MCP server runs in the same process, streamable HTTP, bearer token from
`config.json`. It exposes reads and workspace writes only.

There is no publish tool, no conflict-resolution tool, and no share write of
any kind. That is enforced by those tools not existing, not by instruction.

## Development

Tests run on any platform. Windows specifics (robocopy, icacls) sit behind
`ba/platform/`, and `PosixBackend` stands in for them with real SDDL strings in
a sidecar file, so import, sync, publish and ACL reapplication are all exercised
for real off Windows.

```
.venv/bin/python -m pytest -q
```

The web UI runs off Windows too, which is handy for a demo or for UI work. Point
`--share` at any local folder and pick the POSIX backend:

```
ba init --root /tmp/ba-demo/root --share /tmp/ba-demo/share --backend posix
ba import --root /tmp/ba-demo/root
ba serve --root /tmp/ba-demo/root
```

The screenshots in the README were taken this way, against a small sample share.
Before going live on the real host, work through
[WINDOWS-VALIDATION.md](WINDOWS-VALIDATION.md).
