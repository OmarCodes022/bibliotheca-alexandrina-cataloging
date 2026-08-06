"""Configuration: one JSON file under the data root, env-overridable.

The data root holds everything the system owns:

    <root>/ba.db          sqlite database
    <root>/workspace/     the editable copy (never touched in Explorer)
    <root>/blobstore/     content-addressed blobs
    <root>/snapshots/     dated pre-publish backups
    <root>/config.json
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_ROOT = Path(os.environ.get("BA_ROOT", "C:/ba-workspace" if os.name == "nt" else "~/.ba-workspace"))


@dataclass
class Config:
    root: Path
    share_path: str = ""
    sync_interval_minutes: int = 15
    sync_enabled: bool = True
    backend: str = "auto"            # auto | windows | posix
    admin_password_hash: str = ""    # scrypt, see ba.web.auth
    mcp_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    secret_key: str = field(default_factory=lambda: secrets.token_hex(32))
    public_read: bool = False        # colleague read access to the workspace portal
    blob_retention_days: int = 0     # 0 = keep everything

    # ---- derived locations -------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.root / "ba.db"

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def blobstore(self) -> Path:
        return self.root / "blobstore"

    @property
    def snapshots(self) -> Path:
        return self.root / "snapshots"

    @property
    def config_file(self) -> Path:
        return self.root / "config.json"

    @property
    def share(self) -> Path:
        return Path(self.share_path)

    @property
    def has_share(self) -> bool:
        """False on a half-configured install.

        Worth its own property because `Path('')` is the current working
        directory, so an unset share path silently becomes a real, readable
        one. Anything that reads or writes the share checks this first.
        """
        return bool(self.share_path and self.share_path.strip())

    # ---- persistence -------------------------------------------------------
    def ensure_dirs(self) -> None:
        for p in (self.root, self.workspace, self.blobstore, self.snapshots):
            p.mkdir(parents=True, exist_ok=True)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["root"] = str(self.root)
        return d

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.config_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(self.config_file)

    @classmethod
    def load(cls, root: str | Path | None = None) -> "Config":
        root = Path(root or DEFAULT_ROOT).expanduser()
        cfg_file = root / "config.json"
        data: dict = {}
        if cfg_file.exists():
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        data["root"] = root
        known = {f for f in cls.__dataclass_fields__}
        cfg = cls(**{k: v for k, v in data.items() if k in known})
        cfg.root = root
        _apply_env(cfg)
        return cfg


_ENV = {
    "BA_SHARE_PATH": ("share_path", str),
    "BA_BACKEND": ("backend", str),
    "BA_SYNC_INTERVAL": ("sync_interval_minutes", int),
    "BA_SYNC_ENABLED": ("sync_enabled", lambda v: v.lower() not in ("0", "false", "no")),
    "BA_MCP_TOKEN": ("mcp_token", str),
    "BA_SECRET_KEY": ("secret_key", str),
    "BA_PUBLIC_READ": ("public_read", lambda v: v.lower() in ("1", "true", "yes")),
}


def _apply_env(cfg: Config) -> None:
    for env, (attr, cast) in _ENV.items():
        if env in os.environ:
            setattr(cfg, attr, cast(os.environ[env]))
