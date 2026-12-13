# Setup and first run

Installing on the administrator's Windows PC, the first import, and the one rule everyone must know.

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
