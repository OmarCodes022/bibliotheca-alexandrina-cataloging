"""Bearer token gate for the MCP HTTP surface.

The gate wraps the whole ASGI app rather than a route, so there is no second
path, no OPTIONS preflight and no websocket upgrade that reaches a tool
without the token from `cfg.mcp_token`.
"""

from __future__ import annotations

import hmac

from starlette.responses import JSONResponse

HEADER = b"authorization"
SCHEME = "bearer"


def extract_token(header_value: str | None) -> str:
    """The token out of an `Authorization: Bearer <token>` header."""
    if not header_value:
        return ""
    scheme, _, token = header_value.partition(" ")
    return token.strip() if scheme.lower() == SCHEME else ""


def token_ok(presented: str, expected: str) -> bool:
    """Constant-time compare. An unset expected token denies everything."""
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented, expected)


class BearerTokenMiddleware:
    """Refuse every request that does not carry the configured bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        kind = scope.get("type")
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        if not token_ok(extract_token(_header(scope, HEADER)), self.token):
            await _unauthorized(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def _unauthorized(scope, receive, send) -> None:
    response = JSONResponse(
        {"error": "unauthorized", "detail": "A valid MCP bearer token is required."},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )
    await response(scope, receive, send)
