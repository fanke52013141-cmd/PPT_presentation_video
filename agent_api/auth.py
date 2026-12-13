"""Agent API authentication middleware.

Provides bearer-token or API-key authentication for ``/api/agent/v1`` endpoints.
The expected token is read from the ``PPT_AGENT_API_KEY`` environment variable.
Only explicitly local deployments can use anonymous requests when no process
key is configured. Presented credentials never fall back to a different account.
"""

from __future__ import annotations

import os
import secrets
from typing import Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from network_guard import is_loopback_host

AGENT_API_KEY_ENV = "PPT_AGENT_API_KEY"
_HEADER_AUTH = "authorization"
_HEADER_API_KEY = "x-api-key"
_HEADER_AGENT_TOKEN = "x-agent-token"

# Only these exact paths may skip Agent identity.
_PUBLIC_PATH_NAMES = frozenset({"ping", "health"})


class AgentAuthMiddleware(BaseHTTPMiddleware):
    """Resolve Agent auth and account separately from the application's key."""

    def __init__(self, app, *, prefix: str = "/api/agent/v1") -> None:
        super().__init__(app)
        self._prefix = prefix.rstrip("/")
        self._expected_token = os.environ.get(AGENT_API_KEY_ENV, "").strip()
        self._app_token = os.environ.get("PPT_STUDIO_ACCESS_TOKEN", "").strip()
        bind = os.environ.get("PPT_STUDIO_HOST", "127.0.0.1").strip() or "127.0.0.1"
        allow_insecure = os.environ.get("PPT_AGENT_ALLOW_INSECURE_AGENT_API", "").strip().lower()
        self._allow_anonymous = is_loopback_host(bind) or allow_insecure in {"1", "true", "yes"}

    @property
    def enabled(self) -> bool:
        return bool(self._expected_token)

    def _extract_token(self, request: Request) -> Optional[str]:
        # The dedicated Agent header can coexist with a different application key.
        for header in (_HEADER_AGENT_TOKEN, _HEADER_API_KEY):
            if header in request.headers:
                return request.headers[header].strip()
        if _HEADER_AUTH in request.headers:
            authorization = request.headers[_HEADER_AUTH]
            if not authorization.startswith("Bearer "):
                return ""
            token = authorization[7:].strip()
            if (
                self._app_token and self._app_token != self._expected_token
                and secrets.compare_digest(token.encode(), self._app_token.encode())
            ):
                # This is an application credential, not an attempted Agent key.
                return None
            return token
        if request.method.upper() == "GET" and "token" in request.query_params:
            return request.query_params["token"].strip()
        return None

    # ------------------------------------------------------------------
    # middleware entry-point
    # ------------------------------------------------------------------

    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        path = request.url.path

        if path != self._prefix and not path.startswith(self._prefix + "/"):
            return await call_next(request)

        if (
            request.method.upper() in {"GET", "HEAD"}
            and path in {f"{self._prefix}/{name}" for name in _PUBLIC_PATH_NAMES}
        ):
            return await call_next(request)

        token = self._extract_token(request)
        account_id = "default"
        authenticated = False
        restricted = False
        scopes: set[str] = set()
        if token and self._expected_token and secrets.compare_digest(token.encode(), self._expected_token.encode()):
            authenticated = True
        elif token:
            try:
                from database import SessionLocal
                from account_service import authenticate_agent_token

                with SessionLocal() as db:
                    account_token = authenticate_agent_token(db, token)
                    if account_token is not None:
                        account_id = account_token.account_id
                        scopes = set(filter(None, account_token.scopes.split(",")))
                        authenticated = True
                        restricted = True
            except Exception:
                return JSONResponse(
                    {"error": {"code": "AGENT_AUTH_UNAVAILABLE", "message": "Agent authentication is unavailable."}},
                    status_code=503,
                )

        if not authenticated:
            if token is not None or self.enabled or not self._allow_anonymous:
                return JSONResponse(
                    {"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key."}},
                    status_code=401, headers={"WWW-Authenticate": "Bearer"},
                )
            account_id = request.headers.get("x-ppt-account-id", "default").strip() or "default"

        # Bootstrap routes authorize the capability inside invoke. All business
        # routes use the same required_scope() lookup on both transports.
        if restricted:
            from agent_contract.discovery import direct_required_scope

            scope = direct_required_scope(request.method, path)
            if scope is not None and scope not in scopes:
                return JSONResponse(
                    {"error": {"code": "FORBIDDEN", "message": f"Missing scope: {scope}"}},
                    status_code=403,
                )
        from account_context import set_current_account_id, reset_current_account_id
        context_token = set_current_account_id(account_id)
        request.state.account_id = account_id
        request.state.agent_scopes = scopes
        request.state.agent_authenticated = authenticated
        request.state.agent_scope_restricted = restricted
        try:
            return await call_next(request)
        finally:
            reset_current_account_id(context_token)
