"""HTTP security middleware: request id, body size limits, security headers, safe 500s.

Implemented as a pure ASGI middleware (not BaseHTTPMiddleware) so request bodies are streamed,
never buffered, and the size limit is enforced while the body is being received.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.core.config import Settings
from backend.core.log_config import request_id_var
from backend.core.request_context import client_info, client_var

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("backend.access")

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
# Multipart framing (boundaries, part headers) on top of the file itself.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
_UPLOAD_PATH = re.compile(r"^/api/v1/projects/[^/]+/files/?$")
_FACTOR_IMPORT_PATH = re.compile(r"^/api/v1/emission-factors/datasets/[^/]+/import/?$")

# The API only returns JSON / file downloads: nothing may be rendered, framed or scripted.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
# Swagger UI / ReDoc load their bundle from jsDelivr and bootstrap with an inline script.
DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "worker-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc"})

STATIC_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


class RequestBodyTooLargeError(StarletteHTTPException):
    """Raised from `receive` when the body exceeds its limit.

    An HTTPException so FastAPI's body parsing re-raises it instead of turning it into a 400.
    """

    def __init__(self, limit: int) -> None:
        super().__init__(status_code=413, detail=f"Request body too large (limit {limit} bytes).")


def security_headers(settings: Settings, path: str) -> dict[str, str]:
    """Headers added to every HTTP response for `path`."""
    headers = dict(STATIC_SECURITY_HEADERS)
    headers["Content-Security-Policy"] = DOCS_CSP if path in DOCS_PATHS else API_CSP
    if path.startswith("/api/"):
        # Project data must not be kept by shared or browser caches.
        headers["Cache-Control"] = "no-store"
    if settings.HSTS_ENABLED:
        value = f"max-age={settings.HSTS_MAX_AGE_SECONDS}"
        if settings.HSTS_INCLUDE_SUBDOMAINS:
            value += "; includeSubDomains"
        headers["Strict-Transport-Security"] = value
    return headers


def body_limit_for(settings: Settings, method: str, path: str) -> int:
    """Maximum request body size in bytes for one route."""
    if method == "POST" and _UPLOAD_PATH.match(path):
        return settings.max_upload_size_bytes + MULTIPART_OVERHEAD_BYTES
    if method == "POST" and _FACTOR_IMPORT_PATH.match(path):
        return settings.emission_factor_csv_max_bytes + MULTIPART_OVERHEAD_BYTES
    return settings.MAX_REQUEST_BODY_BYTES


def _incoming_request_id(headers: Headers) -> str | None:
    candidate = headers.get(REQUEST_ID_HEADER)
    if candidate and _REQUEST_ID_PATTERN.match(candidate):
        return candidate
    return None


async def _send_json(send: Send, status: int, payload: dict[str, Any], headers: dict[str, str]) -> None:
    body = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    raw_headers += [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in headers.items()]
    await send({"type": "http.response.start", "status": status, "headers": raw_headers})
    await send({"type": "http.response.body", "body": body})


class SecurityMiddleware:
    """Request id, body size limit, security headers and a generic 500 handler."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        request_id = _incoming_request_id(request_headers) or uuid.uuid4().hex
        token = request_id_var.set(request_id)
        client = scope.get("client")
        client_token = client_var.set(client_info(client[0] if client else None, request_headers.get("user-agent")))
        method = str(scope.get("method", ""))
        path = str(scope.get("path", ""))
        extra_headers = security_headers(self.settings, path)
        extra_headers[REQUEST_ID_HEADER] = request_id
        limit = body_limit_for(self.settings, method, path)
        started = time.perf_counter()
        state = {"response_started": False, "status": 500}

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                state["response_started"] = True
                state["status"] = int(message["status"])
                response_headers = MutableHeaders(scope=message)
                for key, value in extra_headers.items():
                    if key not in response_headers:
                        response_headers[key] = value
            await send(message)

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestBodyTooLargeError(limit)
            return message

        try:
            declared = request_headers.get("content-length")
            if declared is not None and (not declared.isdigit() or int(declared) > limit):
                too_large = RequestBodyTooLargeError(limit)
                await _send_json(send_with_headers, 413, {"detail": too_large.detail}, {})
                return
            await self.app(scope, limited_receive, send_with_headers)
        except RequestBodyTooLargeError as exc:
            if not state["response_started"]:
                await _send_json(send_with_headers, 413, {"detail": exc.detail}, {})
        except Exception:
            # Full stack trace server-side only; the client gets an opaque id to quote.
            logger.exception("Unhandled error on %s %s", method, path)
            if state["response_started"]:
                raise
            await _send_json(
                send_with_headers,
                500,
                {"detail": "Internal server error.", "request_id": request_id},
                {},
            )
        finally:
            access_logger.info(
                "%s %s %s %.0fms",
                method,
                path,
                state["status"],
                (time.perf_counter() - started) * 1000,
            )
            request_id_var.reset(token)
            client_var.reset(client_token)


AUTH_PATH_PREFIX = "/api/v1/auth/"


class ScopedCORSMiddleware:
    """CORS from settings, with credentials allowed on `/api/v1/auth/*` only (local accounts).

    The SPA calls the API with a bearer header, so credentials stay off everywhere
    (CORS_ALLOW_CREDENTIALS, default false) except the local-account endpoints, whose refresh
    token is an HttpOnly cookie scoped to that path: a cross-origin SPA must send
    `credentials: "include"` there and the browser needs `Access-Control-Allow-Credentials`.
    Origins are always the explicit CORS_ORIGINS list (a wildcard is refused at settings load).
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        from starlette.middleware.cors import CORSMiddleware

        common = {
            "allow_origins": settings.CORS_ORIGINS,
            "allow_methods": settings.CORS_ALLOW_METHODS,
            "allow_headers": settings.CORS_ALLOW_HEADERS,
            "expose_headers": settings.CORS_EXPOSE_HEADERS,
            "max_age": settings.CORS_MAX_AGE_SECONDS,
        }
        self.settings = settings
        self.default = CORSMiddleware(app, allow_credentials=settings.CORS_ALLOW_CREDENTIALS, **common)
        self.auth = CORSMiddleware(app, allow_credentials=True, **common)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and self.settings.LOCAL_AUTH_ENABLED
            and str(scope.get("path", "")).startswith(AUTH_PATH_PREFIX)
        ):
            await self.auth(scope, receive, send)
            return
        await self.default(scope, receive, send)
