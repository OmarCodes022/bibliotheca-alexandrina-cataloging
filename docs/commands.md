# Day-to-day commands and publishing

The CLI, how a publish runs, how to roll one back, and how conflicts are handled.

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
