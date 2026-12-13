<h1 align="center">Bibliotheca Alexandrina Cataloging Workspace</h1>

<p align="center"><b>Git-style safety for the cataloging department of the Bibliotheca Alexandrina, which lives on a shared Windows drive.</b><br>
Every file keeps its identity, its permissions and its history. Nothing reaches the share without a reviewed, reversible publish.</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-blue.svg">
  <img alt="Flask and waitress" src="https://img.shields.io/badge/web-Flask%20%2B%20waitress-black.svg">
  <img alt="SQLite" src="https://img.shields.io/badge/storage-SQLite-0f80cc.svg">
  <img alt="Windows share" src="https://img.shields.io/badge/target-Windows%20share-0078d4.svg">
  <img alt="MCP server" src="https://img.shields.io/badge/AI-MCP%20server-7c3aed.svg">
</p>

<p align="center">
  <img src="docs/screenshots/publish-review.png" alt="The publish review page: a rename, a move and a new file, one modified document and one link rewrite, with deletions shown loudest" width="900">
</p>

I built this for my mother's team, the cataloging department of the Bibliotheca Alexandrina (the Library of Alexandria, Egypt), where colleagues
edit the same network share every day and one wrong drag-and-drop can silently lose a folder, its
permissions or its history.

## Highlights

- **Permanent identity per item**: files keep their ID, history and links across renames and moves.
- **Version history and rollback** for every document, browsable from a web UI.
- **Permissions preserved**: Windows security descriptors are captured on import and reapplied on publish.
- **Two-way sync** that re-identifies colleagues' direct edits on the share, including moves, and surfaces conflicts.
- **Reviewed, reversible publishing**: nothing touches the live share until a human approves, and every publish can be undone.
- **Link tracking inside documents**: links in Word, Excel and PDF files follow the items they point to.
- **MCP server** so an AI assistant can read the tree, items, history and conflicts, with no way to publish.
- **One Windows PC** runs it all: Python, Flask and waitress, no database server.

## A look around

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/sync.png" alt="Sync result: one file pulled, one folder added and one file moved on the share by a colleague, no conflicts"><br><sub><b>Sync catches colleagues' edits.</b> A file edited and another moved directly on the share are pulled in and re-identified.</sub></td>
    <td width="50%"><img src="docs/screenshots/publish-link-rewrites.png" alt="Publish review, link rewrites: three links in the manual rewritten to their new paths, then the dry run and publish buttons"><br><sub><b>Links follow the files.</b> The manual's link to a file a colleague moved is rewritten to its new path at publish.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/version-history.png" alt="Version history of the cataloging manual: import, two replacements and three link edits, each with download and restore"><br><sub><b>Full version history.</b> Every change appends a version; a restore is itself a new version.</sub></td>
    <td width="50%"><img src="docs/screenshots/link-editor.png" alt="Link editor listing three hyperlinks in a Word document, each pointing to a workspace item by id"><br><sub><b>Link editor.</b> Hyperlinks inside Word files point at items by id, so they survive later moves.</sub></td>
  </tr>
</table>

<sub>Screenshots are from a real run on Linux with the POSIX backend and a small sample share of generic cataloging files.</sub>

## Quickstart

On the administrator's Windows PC, with Python 3.10 or newer:

```
python -m venv .venv && .venv\Scripts\pip install -e .
.venv\Scripts\ba init --root C:\ba-workspace --share "\\fileserver\Departments\Cataloging\..."
.venv\Scripts\ba import && .venv\Scripts\ba serve --host 0.0.0.0 --port 8080
```

> **The one rule: never edit the workspace folder in Explorer.** Editing the share directly is fine; sync picks it up.
> Why, and what `init` and `import` do: [Setup and first run](docs/setup.md).

## Learn more

| | |
| --- | --- |
| [Setup and first run](docs/setup.md) | install, first import, the rights probe, the one rule |
| [Commands and publishing](docs/commands.md) | `ba status`, `sync`, `probe`, `prune`, how publish runs, rollback, conflicts |
| [Architecture](docs/architecture.md) | the three stores, data root layout, MCP server, development and running off Windows |
| [Windows validation](docs/WINDOWS-VALIDATION.md) | runbook to validate robocopy and icacls on the real host |
| [SPEC.md](SPEC.md) | the full design |
