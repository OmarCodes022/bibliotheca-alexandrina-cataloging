# SPEC — BA Cataloging Workspace & Publish System

## What This Is

A web application that maintains an editable staging copy of a departmental network share, tracks every file's identity, permissions, and version history, and publishes changes back to the share through a reviewed, reversible pipeline. It replaces the earlier read-only portal concept.

Users: the administrator (primary editor) plus colleagues in the Cataloging department at Bibliotheca Alexandrina. Colleagues may also edit the live share directly, subject to their existing NTFS permissions. The system reconciles both editing surfaces.

Host: the administrator's Windows PC, always on while the system is in use. Stack: Python 3.10+, Flask, waitress, SQLite. No external services, no internet dependency.

## Core Concepts

### The three stores

1. **Share** — the live network folder (`\\fileserver\Departments\Cataloging\...`). Colleagues read and edit here with their normal permissions. The system treats it as an external surface it syncs with, never as its own storage.
2. **Workspace** — a full local copy on the host disk. All website and MCP edits happen here. Colleagues never see workspace state until publish.
3. **Database** — SQLite. Holds item identity, ACLs, version history, link graph, sync base state, and configuration. The database is the system's memory; the workspace folder is just the current materialization of it.

### Item identity

Every file and folder receives a permanent integer ID at first import. All metadata (ACL record, versions, inbound links, sync base) is keyed by ID, never by path. Paths are a mutable property of an item.

This is a structural requirement, not a convenience: the entire system exists to restructure paths, so nothing may depend on them.

**Consequence: the workspace folder must never be edited directly in Explorer.** Every workspace write goes through the service layer (web UI or MCP, same code). An out-of-band edit orphans identity, ACL, version, and link records. The workspace directory should be somewhere non-obvious (e.g. `C:\ba-workspace\`) and documented as off-limits.

Share-side edits are the exception by design and are re-identified during sync (see Move Detection).

### Single service layer

One Python module owns every operation: tree reads, moves, renames, uploads, deletes, link edits, sync, diff, publish. The Flask routes and the MCP server are both thin callers into it. No operation exists in only one surface.

## Data Model

```sql
items (
  id            INTEGER PRIMARY KEY,
  parent_id     INTEGER REFERENCES items,      -- NULL for root
  name          TEXT NOT NULL,
  is_dir        INTEGER NOT NULL,
  status        TEXT NOT NULL,                 -- 'active' | 'deleted'
  created_at    TEXT, updated_at TEXT
)
-- current path is derived by walking parent_id; cached in a path column
-- maintained by the service layer if profiling ever demands it

acl_records (
  item_id       INTEGER PRIMARY KEY REFERENCES items,
  sddl          TEXT NOT NULL,                 -- full descriptor as captured
  has_explicit  INTEGER NOT NULL,              -- 1 if explicit ACEs or inheritance broken
  captured_at   TEXT
)

blobs (
  hash          TEXT PRIMARY KEY,              -- sha256 of content
  size          INTEGER,
  stored_at     TEXT
)
-- content lives on disk at blobstore/<hash[:2]>/<hash>, deduplicated

versions (
  id            INTEGER PRIMARY KEY,
  item_id       INTEGER REFERENCES items,
  blob_hash     TEXT REFERENCES blobs,
  origin        TEXT NOT NULL,                 -- 'workspace_edit' | 'share_sync' | 'import'
  author        TEXT,                          -- session user for workspace edits, NULL for share
  created_at    TEXT
)

sync_base (
  item_id       INTEGER PRIMARY KEY REFERENCES items,
  base_hash     TEXT,                          -- content state at last sync/publish
  base_mtime    TEXT,
  base_relpath  TEXT                           -- path on share at last sync/publish
)

links (
  id            INTEGER PRIMARY KEY,
  source_item   INTEGER REFERENCES items,      -- document containing the link, NULL for nav pages
  source_page   INTEGER REFERENCES nav_pages,  -- exactly one of source_item/source_page set
  target_item   INTEGER REFERENCES items,      -- NULL for external URLs
  external_url  TEXT,
  anchor_text   TEXT,
  location_hint TEXT                           -- e.g. docx relationship id, pdf page+rect
)

nav_pages (
  id            INTEGER PRIMARY KEY,
  title         TEXT, slug TEXT UNIQUE,
  body          TEXT,                          -- markdown; [[17]] tokens reference item ids
  publish_to    INTEGER REFERENCES items,      -- folder that receives the rendered index.html, NULL = portal-only
  updated_at    TEXT
)

conflicts (
  id            INTEGER PRIMARY KEY,
  item_id       INTEGER REFERENCES items,
  kind          TEXT NOT NULL,                 -- 'both_modified' | 'delete_vs_modify' | 'both_moved' ...
  share_hash    TEXT, workspace_hash TEXT,
  detected_at   TEXT,
  resolved_at   TEXT, resolution TEXT          -- 'kept_share' | 'kept_workspace'
)

publishes (
  id            INTEGER PRIMARY KEY,
  snapshot_path TEXT NOT NULL,                 -- dated backup location
  summary       TEXT,                          -- json diff that was approved
  published_at  TEXT
)
```

## Flows

### Import (once)

1. Verify share reachable and workspace directory empty.
2. `robocopy <share> <workspace> /E /R:2 /W:2` for content.
3. `icacls <share> /save <tmp> /t /c` for security descriptors.
4. Walk the workspace: create an `items` row per entry, hash every file, store blobs, write version rows (`origin='import'`), write `sync_base` from the share state just copied.
5. Parse the icacls dump, match by relative path, write `acl_records`. Flag `has_explicit` by inspecting the SDDL for non-inherited ACEs or the protected-inheritance bit.
6. **Rights probe:** create a scrap file on the share, `icacls /restore` a descriptor onto it, delete it. If this fails, record it and surface a permanent banner: publish will skip ACL reapplication until resolved with IT. Import proceeds regardless.

### Workspace editing

Operations: create folder, upload file, replace file content, rename, move, delete (soft: `status='deleted'`, restorable), restore version.

Every content write: hash, store blob if new, append version row. Every structural change: update `items`, nothing else moves because nothing else is path-keyed.

Path safety carries over from the portal v1: every materialized path is resolved and verified inside the workspace root before any filesystem call. Same guarantee, both stores: publish/sync operations verify against the share root identically.

### Sync (share → reconciliation)

Runs on a schedule (default every 15 minutes) and on demand. Never writes to the share. For every item, compare share state and workspace state against `sync_base`:

| Share vs base | Workspace vs base | Action |
|---|---|---|
| unchanged | unchanged | nothing |
| changed | unchanged | pull: new version (`origin='share_sync'`), update workspace file and base |
| unchanged | changed | nothing (queued for publish, visible in diff) |
| changed | changed | conflict row, kind `both_modified` |
| deleted | changed | conflict, `delete_vs_modify` |
| changed | deleted | conflict, `modify_vs_delete` |
| deleted | unchanged | soft-delete in workspace, update base |
| new on share | — | new item: assign ID, hash, pull, base |

**Move detection:** before classifying share-side delete+add pairs, match by content hash (and name as tiebreak for duplicate-content files). A match is a share-side move: update the item's parent/name and `base_relpath`, identity preserved, ACL and link records intact. Unmatched adds become new items; unmatched deletes proceed as deletes.

**Conflicts are never auto-resolved.** The UI lists them with both versions viewable/downloadable; the administrator picks a side per item. The losing version remains in history either way. Sync pauses pulls only for conflicted items; everything else continues.

### Publish (workspace → share)

Strictly human-initiated from the web UI. Pipeline:

1. **Sync first.** A publish always begins with a fresh sync pass; publishing against stale share knowledge is refused. Open conflicts block publish until resolved.
2. **Diff review screen**, four sections:
   - Structure: creates, moves, renames, deletes (deletes listed loudest)
   - Content: modified files with version provenance
   - Permissions: items whose explicit ACLs will be reapplied, highlighting any restricted item moving under a differently-permissioned parent
   - Link rewrites: which published documents will have hyperlinks rewritten, and to what paths
3. **Snapshot:** robocopy the current share to `snapshots\<timestamp>\` plus an icacls save. Recorded in `publishes`.
4. **Apply:** materialize the workspace structure onto the share. Order: create dirs, copy/replace files, apply moves/renames, deletes last.
5. **ACLs:** for items with `has_explicit`, reapply the explicit descriptor at the item's current share path via icacls restore. Inherited-only items receive nothing and inherit naturally at their new location. Skipped entirely (with a warning in the summary) if the rights probe failed.
6. **Link rewriting:** for every published document containing portal-ID links, rewrite each link target to the target item's new share-relative path (docx/xlsx relationship targets, pdf link annotations). Nav pages with `publish_to` set are rendered to `index.html` with relative path links. Workspace copies keep ID links; only the published artifacts are rewritten.
7. **Rebase:** update `sync_base` for every item to the just-published state.

Rollback path: any snapshot can be restored wholesale via a management command (robocopy back + icacls restore). Not exposed as a one-click button; it is a break-glass operation.

### Links

- Canonical target form everywhere in the system: item ID. `GET /id/<n>` resolves to the item's current location (file: serve; folder: browse). Stable across every restructure.
- **Nav pages:** markdown with `[[<id>]]` tokens (an editor picker inserts them). Rendered in the portal; optionally rendered into the share at publish as static `index.html` with relative links, so they work in Explorer with the portal off.
- **In-document links:** the link editor loads a docx/xlsx/pdf, lists existing hyperlinks, and lets the administrator retarget them to items (stored as portal-ID URLs in the workspace copy) or external URLs. Implementation order: docx (python-docx relationship rewriting), xlsx (openpyxl), pdf last (pypdf annotation objects; fiddliest, acceptable to defer).
- The `links` table is maintained on every link edit and consulted by move operations to warn: "3 documents link to this item; publish will rewrite them."

### Versions

- Every content change from any origin appends a version. Blobs are content-addressed, so unchanged re-saves and identical files cost nothing.
- Per-item history view: timestamp, origin, author, size, restore button. Restore is itself a new version.
- Retention: keep everything by default; a config knob prunes blobs unreferenced by any version newer than N days if disk ever matters. At the stated scale it will not.

## Web UI

Carries the v1 portal visual system. Pages:

- **Browse** — workspace tree, breadcrumbs, filter; per-row actions (rename, move, delete, history, links-to-this)
- **Upload / new folder** in-place
- **Nav pages** — list, edit (markdown + item picker), preview
- **Sync** — status, last run, pending pulls, conflict queue with side-by-side resolution
- **Publish** — the four-section diff, confirm step, result summary
- **History** — per item, reached from browse
- **Settings** — share path, schedule, rights-probe status, snapshot list

Auth: the v1 single admin password gates all write surfaces. Colleague read access to the workspace portal is optional and off by default (colleagues have the share; the staging copy is the administrator's draft space). Multi-user accounts are out of scope for v1.

## MCP Server

FastMCP, streamable HTTP, same process, bearer token from config. Wraps the service layer only.

| Tool | Kind |
|---|---|
| `get_tree(path?, depth?)` | read |
| `get_item(id)` / `find_items(query)` | read |
| `get_history(id)` | read |
| `get_conflicts()` | read |
| `diff_vs_share()` | read |
| `create_folder(parent_id, name)` | write (workspace) |
| `move_item(id, new_parent_id)` | write (workspace) |
| `rename_item(id, new_name)` | write (workspace) |
| `soft_delete(id)` / `restore(id)` | write (workspace) |
| `set_nav_page(slug, title, body)` | write (workspace) |
| `retarget_link(link_id, target_item_id)` | write (workspace) |

**No publish tool. No conflict-resolution tool. No share-write of any kind.** The AI can restructure the draft and produce the diff; overwriting the department's share and adjudicating conflicts are human actions, enforced by the tools not existing rather than by instruction.

## Build Phases

- **P0 Foundation** — schema, service layer skeleton, import pipeline, rights probe, read-only browse over the workspace. *Exit test: import the real share, browse it, probe result recorded.*
- **P1 Editing + versions** — all write operations, blob store, history + restore UI. *Exit test: restructure a folder tree, restore an old version, DB and disk agree throughout.*
- **P2 Sync** — scheduler, three-way comparison, hash move detection, conflict UI. *Exit test: edit a file on both sides, see one conflict, resolve it both ways.*
- **P3 Publish** — diff screen, snapshot, apply, ACL reapplication, rebase. *Exit test: publish a restructure to a scrap subtree of the share; explicit ACLs survive at new paths; snapshot restores cleanly.*
- **P4 Links** — nav pages + rendered indexes, then in-document editing docx → xlsx → pdf, publish-time rewriting. *Exit test: a docx linking item 17 by ID publishes with a working relative path after 17 was moved.*
- **P5 MCP** — server, token auth, the tool set above. *Exit test: an AI session restructures a folder and the diff screen shows exactly its changes; no tool can touch the share.*

P4 nav pages may be pulled forward to any point after P1 if visible value is wanted sooner; in-document rewriting genuinely depends on P3.

## Known Limitations (accepted)

- Availability of ID links equals availability of the host PC. Published artifacts survive downtime because publish rewrites them to paths; the workspace portal and MCP do not.
- The portal serves workspace content with the host account's access; NTFS restrictions are preserved for the share but not enforced on portal readers. Mitigated by keeping colleague portal access off.
- Owner and SACL fields are not restored, DACLs only.
- Office files in conflict are pick-a-side, never merged.
- Simultaneous editing of the same file on the share by two colleagues is Windows' problem, not this system's; sync sees whatever won.
