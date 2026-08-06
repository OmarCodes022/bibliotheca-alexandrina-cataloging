-- BA Cataloging Workspace schema.
-- Everything is keyed by item id. Paths are a mutable property, never a key.

CREATE TABLE IF NOT EXISTS items (
  -- AUTOINCREMENT, not a bare rowid: item ids are published as /id/<n> links and
  -- get rewritten into documents, so a recycled id would silently resolve to the
  -- wrong file after a forced re-import. Ids must never be reused.
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_id   INTEGER REFERENCES items(id),
  name        TEXT    NOT NULL,
  is_dir      INTEGER NOT NULL,
  status      TEXT    NOT NULL DEFAULT 'active',   -- 'active' | 'deleted'
  path        TEXT    NOT NULL,                    -- cached relpath, '' for root
  del_batch   INTEGER,                             -- groups one cascade, so restore
                                                   -- resurrects exactly what it took down
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_items_parent  ON items(parent_id, status);
CREATE INDEX IF NOT EXISTS ix_items_path    ON items(path);
CREATE INDEX IF NOT EXISTS ix_items_name    ON items(name);
CREATE UNIQUE INDEX IF NOT EXISTS ux_items_sibling
  ON items(parent_id, name) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS acl_records (
  item_id      INTEGER PRIMARY KEY REFERENCES items(id),
  sddl         TEXT    NOT NULL,
  has_explicit INTEGER NOT NULL,
  captured_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS blobs (
  hash      TEXT PRIMARY KEY,
  size      INTEGER NOT NULL,
  stored_at TEXT    NOT NULL,
  -- Pruning removes the file but keeps this row: `versions.blob_hash` references
  -- it, and history should record that a version existed with its content gone
  -- rather than lose the version row itself.
  pruned    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS versions (
  id         INTEGER PRIMARY KEY,
  item_id    INTEGER NOT NULL REFERENCES items(id),
  blob_hash  TEXT    REFERENCES blobs(hash),   -- NULL marks a delete tombstone
  origin     TEXT    NOT NULL,                 -- import|workspace_edit|share_sync|restore|conflict_resolution
  author     TEXT,
  note       TEXT,
  created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_versions_item ON versions(item_id, id DESC);

CREATE TABLE IF NOT EXISTS sync_base (
  item_id      INTEGER PRIMARY KEY REFERENCES items(id),
  base_hash    TEXT,
  base_mtime   TEXT,
  base_relpath TEXT NOT NULL,
  base_is_dir  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS ix_sync_base_relpath ON sync_base(base_relpath);
CREATE INDEX IF NOT EXISTS ix_sync_base_hash    ON sync_base(base_hash);

CREATE TABLE IF NOT EXISTS nav_pages (
  id         INTEGER PRIMARY KEY,
  title      TEXT NOT NULL,
  slug       TEXT NOT NULL UNIQUE,
  body       TEXT NOT NULL DEFAULT '',    -- markdown, [[17]] tokens reference item ids
  publish_to INTEGER REFERENCES items(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS links (
  id            INTEGER PRIMARY KEY,
  source_item   INTEGER REFERENCES items(id),
  source_page   INTEGER REFERENCES nav_pages(id),
  target_item   INTEGER REFERENCES items(id),
  external_url  TEXT,
  anchor_text   TEXT,
  location_hint TEXT,
  updated_at    TEXT NOT NULL,
  CHECK ((source_item IS NULL) <> (source_page IS NULL))
);

CREATE INDEX IF NOT EXISTS ix_links_target ON links(target_item);
CREATE INDEX IF NOT EXISTS ix_links_source ON links(source_item);
CREATE INDEX IF NOT EXISTS ix_links_page   ON links(source_page);

CREATE TABLE IF NOT EXISTS conflicts (
  id             INTEGER PRIMARY KEY,
  item_id        INTEGER NOT NULL REFERENCES items(id),
  kind           TEXT    NOT NULL,   -- both_modified|delete_vs_modify|modify_vs_delete|both_moved|add_vs_add
  share_hash     TEXT,
  workspace_hash TEXT,
  share_relpath  TEXT,
  detail         TEXT,
  detected_at    TEXT    NOT NULL,
  resolved_at    TEXT,
  resolution     TEXT               -- kept_share | kept_workspace
);

CREATE INDEX IF NOT EXISTS ix_conflicts_open ON conflicts(resolved_at, item_id);

CREATE TABLE IF NOT EXISTS sync_runs (
  id          INTEGER PRIMARY KEY,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  ok          INTEGER,
  summary     TEXT,     -- json
  error       TEXT
);

CREATE TABLE IF NOT EXISTS publishes (
  id            INTEGER PRIMARY KEY,
  snapshot_path TEXT NOT NULL,
  summary       TEXT,   -- json diff that was approved
  result        TEXT,   -- json outcome
  ok            INTEGER,
  published_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at TEXT NOT NULL
);
