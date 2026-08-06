"""Exception hierarchy shared by every layer.

Web routes and the MCP server map these to status codes / tool errors; the
service layer raises nothing else.
"""


class BAError(Exception):
    """Base for all expected application errors."""

    code = "error"
    http_status = 400


class NotFound(BAError):
    code = "not_found"
    http_status = 404


class Invalid(BAError):
    """Bad argument: illegal name, wrong item kind, nonsense request."""

    code = "invalid"
    http_status = 400


class Conflict(BAError):
    """Operation refused because it would clash with existing state."""

    code = "conflict"
    http_status = 409


class PathSafety(BAError):
    """A materialized path escaped its root. Always a bug or an attack."""

    code = "path_safety"
    http_status = 400


class Blocked(BAError):
    """Precondition failed: unresolved conflicts, stale sync, failed probe."""

    code = "blocked"
    http_status = 409


class BackendError(BAError):
    """An external tool (robocopy, icacls, rsync) failed."""

    code = "backend"
    http_status = 500
