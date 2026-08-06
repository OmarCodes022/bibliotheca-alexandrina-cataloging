"""Jinja filters and globals.

Presentation only: nothing here touches the service layer, so templates cannot
smuggle in database work. `has_endpoint` lets a template reference routes that
later build phases will add, without editing the template when they arrive.
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import current_app, url_for

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")

# Extension -> short institutional tag. Deliberately text, not emoji: the badge
# has to read the same on an offline Windows PC with no font fallbacks.
_KINDS = {
    "doc": ("doc", "docx", "odt", "rtf"),
    "xls": ("xls", "xlsx", "csv", "ods"),
    "pdf": ("pdf",),
    "img": ("png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "svg", "webp"),
    "txt": ("txt", "md", "log", "ini", "json", "xml", "yml", "yaml"),
    "zip": ("zip", "7z", "rar", "gz", "tar"),
}
_EXT_KIND = {ext: kind for kind, exts in _KINDS.items() for ext in exts}


def filesizeformat(value) -> str:
    """Bytes as a short human string. Blank for folders, which pass None."""
    if value in (None, ""):
        return ""
    size = float(value)
    for unit in _UNITS:
        if size < 1024 or unit == _UNITS[-1]:
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def timestamp(value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    dt = _parse(value)
    return dt.strftime(fmt) if dt else (value or "")


def timeago(value) -> str:
    dt = _parse(value)
    if not dt:
        return ""
    seconds = (datetime.now(timezone.utc) - dt).total_seconds()
    for limit, div, label in ((60, 1, "s"), (3600, 60, "min"), (86400, 3600, "h")):
        if seconds < limit:
            return f"{int(seconds // div)}{label} ago"
    days = int(seconds // 86400)
    return f"{days}d ago" if days < 30 else timestamp(value, "%Y-%m-%d")


def icon(item) -> str:
    """Three-letter kind tag for an item row."""
    if isinstance(item, dict):
        if item.get("is_dir"):
            return "dir"
        name = item.get("name") or ""
    else:
        name = str(item or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _EXT_KIND.get(ext, "file")


def has_endpoint(name: str) -> bool:
    return name in current_app.view_functions


def endpoint_url(name: str, **values) -> str:
    """url_for that degrades to '#' so later-phase links can be rendered now."""
    if not has_endpoint(name):
        return "#"
    try:
        return url_for(name, **values)
    except Exception:  # pragma: no cover - a signature change in a later phase
        return "#"


def register(app) -> None:
    app.jinja_env.filters.update(
        filesizeformat=filesizeformat, timestamp=timestamp, timeago=timeago, icon=icon
    )
    app.jinja_env.globals.update(has_endpoint=has_endpoint, endpoint_url=endpoint_url)
