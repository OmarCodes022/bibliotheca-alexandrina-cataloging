# Windows validation runbook

Everything in this system is covered by tests, but those tests run against
`PosixBackend`, a stand-in. On the real host the two commands that matter,
`robocopy` and `icacls`, have never executed. This runbook validates them.

Work through it in order. Each step says what good output looks like, and how
to tell a real failure from a benign one.

**Do not point any of this at the live Cataloging folders until step 6.**
Steps 1 to 5 use a scrap subtree you create and can delete.

---

## Before you start

- Python 3.10 or newer on the administrator's PC
- The account you will run as has the same access to the share as it will in
  production. Validating as a domain admin and running as someone else proves
  nothing.
- A scrap folder on the share you are free to destroy, for example
  `\\fileserver\Departments\Cataloging\_ba-test`

Put a few files in the scrap folder, including at least one with a non-ASCII
name and one folder with broken inheritance (right click, Properties,
Security, Advanced, Disable inheritance). That last one is the whole point of
the ACL half of this exercise.

```
.venv\Scripts\pip install -e .
```

---

## Step 1: does icacls read descriptors at all

Before involving the application, check the raw command by hand.

```
icacls "\\fileserver\Departments\Cataloging\_ba-test" /save %TEMP%\ba-probe.acl /t /c /q
type %TEMP%\ba-probe.acl
```

**Expect:** a file containing alternating lines, a relative path then a
descriptor beginning `D:` or `O:`. It is UTF-16, so `type` may render it with
spacing artifacts. That is fine.

**The parser assumes exactly that alternating layout.** If your output
interleaves anything else, or paths appear with a leading `.\` or a drive
prefix, `ba/platform/windows.py::load_acl_dump` needs adjusting before you go
further. Save a copy of the file and it can be matched exactly.

**If icacls reports `Access is denied`:** you cannot read descriptors, which
means ACL capture at import will be empty. Note it and continue; the system
still works, it just will not reapply permissions.

---

## Step 2: does icacls write descriptors back

This is the single most important question in the whole exercise, because it
decides whether publish can preserve permissions.

```
cd /d "\\fileserver\Departments\Cataloging\_ba-test"
echo probe > scrap.txt
icacls scrap.txt /save %TEMP%\one.acl /c /q
icacls . /restore %TEMP%\one.acl /c /q
del scrap.txt
```

**Expect:** `Successfully processed 1 files; Failed processing 0 files`.

**If you get `Access is denied` on the `/restore` line:** the account lacks
`WRITE_DAC` on the share. This is common and is an IT request, not a bug.
Until it is granted, publish will skip ACL reapplication and say so loudly.
Everything else works. Record the exact message.

Note the shape of the restore: it targets the **parent directory** and is
keyed by the child name inside the save file. That is what
`WindowsBackend.restore_acl` does. If your icacls disagrees with that
convention, this is where you will find out.

---

## Step 3: initialize against the scrap subtree

```
.venv\Scripts\ba init --root C:\ba-test --share "\\fileserver\Departments\Cataloging\_ba-test"
.venv\Scripts\ba status --root C:\ba-test
```

**Expect** `backend windows` and `reachable True`. If it says `posix`, the
backend was forced somewhere; check `C:\ba-test\config.json`.

---

## Step 4: import, and read the probe result

```
.venv\Scripts\ba import --root C:\ba-test
```

**Expect** a summary naming a plausible file and directory count, and a
`probe:` line.

- `probe: {'ok': True, ...}` means step 2 worked and publish will reapply
  ACLs.
- `probe: {'ok': False, ...}` is not a failure of the import. The import
  completes either way, by design. It means publish will skip ACLs and show a
  permanent banner until resolved.

The import summary also prints `acls:` and `explicit_acls:`. **If
`explicit_acls` is 0 but you deliberately created a folder with inheritance
disabled, stop here.** The SDDL parse is not recognizing the protected flag,
so publish would silently reapply nothing. `ba/acl.py::parse_dacl` needs to
be matched against your real descriptor strings, which step 1 saved.

Then confirm the tree landed:

```
.venv\Scripts\ba status --root C:\ba-test
```

**Expect** the item count to match roughly what is in the scrap folder, and
the `probe` line to agree with the import summary.

**Watch for robocopy trouble here.** Its exit codes below 8 are success, and
the backend treats them so. If import fails with a `robocopy exit N` message
where N is 8 or above, read the tail of the message: 8 is usually a file in
use, 16 a path or permission problem.

Long paths are the other classic failure. If the scrap subtree has paths near
260 characters, enable long path support before blaming the application.

---

## Step 5: the real exit test, on the scrap subtree

This is SPEC's P3 exit test. Restructure, publish, verify permissions
survived, then verify a snapshot restores.

```
.venv\Scripts\ba serve --root C:\ba-test --host 127.0.0.1 --port 8080
```

In a browser at `http://127.0.0.1:8080`:

1. Move the folder with broken inheritance somewhere else in the tree.
2. Rename a file, edit or replace another, and delete one.
3. Open **Publish**. Check all four sections read correctly, that the delete
   is listed prominently, and that the moved restricted folder appears in
   **Permissions** with a warning.
4. Publish.

Then verify from Explorer and the command line:

```
icacls "\\...\_ba-test\<new location>\<restricted folder>"
```

**Expect** the same explicit entries it had before the move, and still showing
inheritance disabled. This is the assertion the whole ACL design exists for.

Then confirm the rebase is exact:

```
.venv\Scripts\ba sync --root C:\ba-test
```

**Expect** `changes: 0`. Anything else means publish did not rebase correctly
and every future diff will show phantom changes.

Finally test the break-glass path:

```
.venv\Scripts\ba status --root C:\ba-test
.venv\Scripts\ba rollback --root C:\ba-test --publish-id 1 --confirm
```

**Expect** the scrap subtree back exactly as it was before the publish, with
its descriptors restored.

---

## Step 6: only now, the real share

If steps 1 to 5 all passed, repeat step 3 and 4 against the real share, into
the real data root:

```
.venv\Scripts\ba init --root C:\ba-workspace --share "\\fileserver\Departments\Cataloging\..."
.venv\Scripts\ba import --root C:\ba-workspace
```

The first import copies the whole share and hashes every file, so give it
time and disk. `blobstore\` will be roughly the size of the share, plus the
workspace copy: budget about twice the share size.

**Do not publish on day one.** Let sync run for a few days first and watch
that it stays quiet and that conflicts appear only when you expect them. The
first publish should still be a small, deliberate change you can verify by
eye.

---

## Things that will bite, in likelihood order

**The account cannot write descriptors.** Most likely outcome of step 2. Not
fatal, but decide early whether to pursue it with IT, because publishing
without it means restricted folders inherit from wherever they land.

**Owner and SACL are not restored, DACLs only.** Accepted in the spec. If a
folder's ownership matters to somebody, it will not survive a move.

**The workspace folder must never be edited in Explorer.** Every item's
identity, ACL record, version history and inbound links are keyed by an
integer id, not a path. An out-of-band write orphans all of it. Keep
`C:\ba-workspace\workspace\` out of any indexing, backup-restore or antivirus
quarantine flow that might write into it.

**Antivirus on the blob store.** `blobstore\` holds thousands of
extension-less files. Some scanners are slow or hostile toward that. If import
crawls, exclude the data root.

**A colleague holding a file open.** robocopy retries twice then moves on
(`/R:2 /W:2`). A publish that could not write a file reports it rather than
failing silently, but check the result summary rather than assuming.

**Link-carrying documents always appear as modified** in the diff. That is
inherent: the sync base has to hold the published, path-rewritten bytes, or
sync would pull the rewritten copy over the workspace original and destroy
the id links.

---

## What to report back

If something fails, the useful details are:

- the exact command and its full output
- for icacls problems, a copy of the `.acl` save file
- `C:\ba-test\config.json`
- the output of `ba status`

Those four are enough to fix the backend without guessing.
