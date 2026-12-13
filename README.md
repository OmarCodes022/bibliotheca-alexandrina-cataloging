# BA Cataloging Workspace & Publish System

**Git-style safety for a library department that lives on a shared Windows drive.**

I built this for my mother's team: the cataloging department of a large
library, where colleagues edit the same network share every day and one
wrong drag-and-drop can silently lose a folder, its permissions or its history.

This tool gives them an editable staging copy of that share where every item
keeps a permanent identity, its permissions and its full version history, and
changes only reach the real share through a reviewed, reversible publish step.

## Highlights

- **Permanent identity per item**: files keep their ID, history and links across renames and moves.
- **Version history and rollback** for every document, browsable from a web UI.
- **Permissions preserved**: Windows security descriptors are captured on import and reapplied on publish.
- **Two-way sync** that re-identifies colleagues' direct edits on the share, including moves, and surfaces conflicts.
- **Reviewed, reversible publishing**: nothing touches the live share until a human approves, and every publish can be undone.
- **Link tracking inside documents**: links in Word, Excel and PDF files follow the items they point to.
- **MCP server** so an AI assistant can read the tree, items, history and conflicts.
- Runs on a single Windows PC: Python, Flask and waitress, no database server.

See `SPEC.md` for the full design. The rest of this file covers running it.

## The one rule

**Never edit the workspace folder in Explorer.**

Every item carries a permanent integer ID, and its ACL record, version history,
inbound links and sync base are keyed by that ID. An out-of-band write to the
workspace orphans all of it. Put the workspace somewhere non-obvious
(`C:\ba-workspace\`) and treat it as off-limits.

Editing the *share* directly is fine and expected. Colleagues do it, and sync
re-identifies their changes, including moves.

## Install

On the administrator's Windows PC, with Python 3.10 or newer:

```
python -m venv .venv
.venv\Scripts\pip install -e .
```

## First run

```
.venv\Scripts\ba init --root C:\ba-workspace ^
    --share "\\fileserver\Departments\Cataloging\..."
.venv\Scripts\ba import
.venv\Scripts\ba serve --host 0.0.0.0 --port 8080
```

`ba init` prompts for the admin password. `ba import` copies the share, hashes
every file, captures security descriptors, and runs the rights probe.

### The rights probe

Import ends by creating a scrap file on the share, writing a security
descriptor onto it, and deleting it. If that fails, the system records it and
shows a permanent banner: **publish will skip ACL reapplication until IT grants
the account the right to write descriptors.** Import and everything else still
work. Check it any time with `ba probe` or on the Settings page.

## Day to day

| Command | What it does |
|---|---|
| `ba serve` | Runs the web UI under waitress. Sync runs on a schedule in-process. |
| `ba status` | Share path, item counts, last sync, probe status, open conflicts. |
| `ba sync --once` | One reconciliation pass now. Never writes to the share. |
| `ba probe` | Re-run the rights probe. |
| `ba prune --days N` | Drop blobs no version newer than N days references. |

Publishing is deliberately **not** a command you can automate. It happens from
the web UI, after a diff review, with an explicit confirmation.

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

## Publish

Publish always runs a fresh sync first and refuses while any conflict is open.
It then shows four sections for review: structure changes (deletes loudest),
content changes with version provenance, permissions to be reapplied, and link
rewrites. On confirmation it snapshots the share, applies changes (creates,
copies, moves, then deletes last), reapplies explicit ACLs, rewrites links in
the published documents, and rebases the sync state.

### Rollback

Break-glass only, not a button:

```
.venv\Scripts\ba rollback --publish-id 12 --confirm
```

This mirrors a snapshot back over the share and restores its saved descriptors.

## Conflicts

When a file changed on both sides since the last sync, the system records a
conflict and **freezes that one item**. Everything else keeps syncing. The
administrator picks a side in the UI with both versions viewable. The losing
version stays in history either way and can be restored later.

Office files are pick-a-side, never merged.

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
