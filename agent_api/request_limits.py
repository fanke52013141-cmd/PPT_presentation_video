"""Bound Agent configuration and invoke bodies before framework parsing."""

from __future__ import annotations

from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from settings_routes import _config_import_limit

_JSON_ROUTES = frozenset({"/api/agent/v1/config/import", "/api/agent/v1/invoke"})
_ZIP_ROUTE = "/api/agent/v1/config/import-zip"
_MULTIPART_OVERHEAD = 64 * 1024


class AgentInputLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "").rstrip("/")
        if (
            scope["type"] != "http" or scope.get("method") != "POST"
            or (path not in _JSON_ROUTES and path != _ZIP_ROUTE)
        ):
            await self.app(scope, receive, send)
            return

        limit = _config_import_limit()
        # The file itself is checked again against the exact byte limit.
        maximum = limit + _MULTIPART_OVERHEAD if path == _ZIP_ROUTE else limit
        try:
            declared = Headers(scope=scope).get("content-length")
            if declared is not None:
                length = int(declared)
                if length < 0:
                    raise ValueError
                if length > maximum:
                    raise HTTPException(413, "配置请求超过允许的大小")
            received = 0
            messages = []
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                received += len(message.get("body", b""))
                if received > maximum:
                    raise HTTPException(413, "配置请求超过允许的大小")
                messages.append(message)
                if not message.get("more_body", False):
                    break
        except (ValueError, HTTPException) as exc:
            status = exc.status_code if isinstance(exc, HTTPException) else 400
            reply = JSONResponse(
                {"error": {"code": "VALIDATION_ERROR", "message": (
                    str(exc.detail) if isinstance(exc, HTTPException) else "Content-Length 格式不正确"
                )}}, status_code=status,
            )
            await reply(scope, receive, send)
            return

        pending = iter(messages)

        async def replay():
            try:
                return next(pending)
            except StopIteration:
                return await receive()

        await self.app(scope, replay, send)
