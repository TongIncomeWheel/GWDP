"""Builds the web app and starts it. Run with: python -m garmin_mcp.app"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Any, ClassVar
from urllib.parse import urlparse

import fastmcp
import uvicorn
from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .auth import build_auth, encrypted_store
from .config import ConfigError, Settings
from .garmin_client import GarminClient
from .logs import setup_logging
from .sync import Sheet, Syncer, sync_route
from .tools import GarminService, register_tools

log = logging.getLogger("garmin_mcp.app")

MCP_PATH = "/mcp"
MAX_MCP_BODY = 1024 * 1024
MAX_FORM_BODY = 64 * 1024

INSTRUCTIONS = """Read-only access to the owner's Garmin data through Garmin's official Personal API.
Dates are in the time zone given in each reply. has_data=false or null means not recorded, never zero.
Read the warnings in each reply. Report what the data says; these tools give no medical advice.
Not available here: stress through the day, a sleep-stage timeline, breathing-rate series, ECG and
training readiness. Do not estimate them."""


class PublicEdge:
    """Protects the parts anyone on the internet can reach before they have signed in."""

    # Requests allowed per minute, for everybody together. One person needs only a few.
    LIMITS: ClassVar[dict[str, int]] = {
        "/register": 20,
        "/authorize": 40,
        "/consent": 40,
        "/auth/callback": 40,
        "/token": 60,
        "/revoke": 20,
        "/sync": 10,
    }

    def __init__(self, app: ASGIApp, clock: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self.clock = clock
        self.recent: dict[str, deque[float]] = {path: deque() for path in self.LIMITS}

    def _too_many(self, path: str) -> bool:
        recent = self.recent.get(path)
        if recent is None:
            return False
        now = self.clock()
        while recent and now - recent[0] > 60:
            recent.popleft()
        if len(recent) >= self.LIMITS[path]:
            return True
        recent.append(now)
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/")
        if self._too_many(path):
            await Response("Too many requests", 429, {"Retry-After": "60"})(scope, receive, send)
            return

        body = b""
        if path != MCP_PATH and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            # /mcp has its own limit. These forms are tiny, so read them here with a small one.
            more = True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    return
                body += message.get("body", b"")
                more = message.get("more_body", False)
                if len(body) > MAX_FORM_BODY:
                    await Response("Request too large", 413)(scope, receive, send)
                    return
            waiting = True

            async def replay() -> Message:
                nonlocal waiting
                if waiting:
                    waiting = False
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()
        else:
            replay = receive

        async def add_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                present = {name.lower() for name, _ in headers}
                for name, value in (
                    (b"strict-transport-security", b"max-age=31536000"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"cache-control", b"no-store"),
                ):
                    if name not in present:
                        headers.append((name, value))
            await send(message)

        await self.app(scope, replay, add_headers)


def build_app(
    settings: Settings,
    *,
    auth: AuthProvider | None = None,
    garmin: GarminClient | None = None,
    sheet: Sheet | None = None,
    google_request: Any = None,
) -> Starlette:
    """There is no way to build this app without sign-in: auth is created here unless a test supplies it."""
    # Stateless, with nothing to subscribe to, so no request holds a connection open.
    fastmcp.settings.enable_subscriptions_listen = False
    auth = auth or build_auth(settings, encrypted_store(settings))
    client = garmin or GarminClient(
        settings.garmin_api_key, base_url=settings.garmin_base_url, min_interval=settings.min_request_interval
    )
    service = GarminService(client, settings)
    if settings.sync:
        sheet = sheet or Sheet(settings.sync.sheet_id)

    @contextlib.asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await client.aclose()
            if sheet:
                await sheet.aclose()

    mcp = FastMCP(
        "Garmin",
        instructions=INSTRUCTIONS,
        version=__version__,
        auth=auth,
        mask_error_details=True,
        lifespan=lifespan,
    )
    enabled = register_tools(mcp, service)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    if settings.sync and sheet:
        syncer = Syncer(service, settings.sync, sheet)
        mcp.custom_route("/sync", methods=["POST"])(sync_route(syncer, settings.sync, google_request))

    app = mcp.http_app(
        path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        middleware=[Middleware(PublicEdge)],
        host_origin_protection=True,
        allowed_hosts=[urlparse(settings.base_url).netloc],
        allowed_origins=[settings.base_url, "https://claude.ai", "https://gemini.google.com"],
        max_request_body_size=MAX_MCP_BODY,
    )
    log.info("ready: %d tools on, %d off", len(enabled), len(settings.disabled_tools))
    return app


def main() -> None:
    setup_logging()
    try:
        settings = Settings.from_env()
        app = build_app(settings)
    except ConfigError as exc:
        log.critical("cannot start: %s", exc)
        sys.exit(1)
    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104 - Cloud Run needs this
        port=int(os.environ.get("PORT", "8080")),
        log_config=None,
        access_log=False,  # addresses can hold sign-in codes
        proxy_headers=True,
        forwarded_allow_ips="*",  # only Google's front end can reach the container
        server_header=False,
        timeout_graceful_shutdown=8,
    )


if __name__ == "__main__":
    main()
