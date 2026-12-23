"""Runs the real app, a fake Garmin and a fake Google on local ports, for tests over real HTTP."""

import asyncio
import base64
import contextlib
import hashlib
import html
import re
import socket
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import uvicorn
from conftest import make_settings
from fake_firestore import FakeFirestore
from fake_garmin import TEST_KEY, FakeGarmin
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from garmin_mcp.app import build_app
from garmin_mcp.auth import build_auth, encrypted_store
from garmin_mcp.garmin_client import GarminClient

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def serve(app, port):
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


class FakeGoogle:
    def __init__(self, email="owner@example.com", verified="true"):
        self.email, self.verified = email, verified
        self.audience = "test-client.apps.googleusercontent.com"
        self.scope = "openid https://www.googleapis.com/auth/userinfo.email"
        self.exchanges = []

    def verify(self, request):
        if request.headers.get("authorization") != "Bearer ya29.fake-google-token":
            return httpx2.Response(400, json={})
        if request.url.path == "/tokeninfo":
            return httpx2.Response(
                200,
                json={
                    "aud": self.audience,
                    "sub": "123",
                    "scope": self.scope,
                    "expires_in": "3599",
                    "email": self.email,
                    "email_verified": self.verified,
                },
            )
        return httpx2.Response(200, json={})  # userinfo knows nothing extra

    async def token(self, request):
        self.exchanges.append(dict(await request.form()))
        return JSONResponse(
            {
                "access_token": "ya29.fake-google-token",
                "refresh_token": "1//fake-google-refresh",
                "expires_in": 3599,
                "token_type": "Bearer",
                "scope": self.scope,
            }
        )


def garmin_app(fake: FakeGarmin):
    async def handle(request):
        reply = fake(httpx.Request(request.method, str(request.url), headers=dict(request.headers)))
        return Response(reply.content, reply.status_code, media_type=reply.headers.get("content-type"))

    return Starlette(routes=[Route("/{path:path}", handle, methods=["GET", "POST"])])


@contextlib.asynccontextmanager
async def running(*, google=None, garmin=None, records=None, configure=None, **settings_changes):
    """The whole system. `records` is the Firestore content, so a second run can act as a restart."""
    google, garmin = google or FakeGoogle(), garmin or FakeGarmin()
    ports = [free_port() for _ in range(3)]
    google_app = Starlette(routes=[Route("/token", google.token, methods=["POST"])])
    async with serve(google_app, ports[0]) as google_url, serve(garmin_app(garmin), ports[1]) as garmin_url:
        settings = make_settings(
            base_url=f"http://127.0.0.1:{ports[2]}", garmin_base_url=garmin_url, **settings_changes
        )
        auth = build_auth(
            settings,
            encrypted_store(settings, FakeFirestore(records)),
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(google.verify)),
        )
        auth._upstream_token_endpoint = f"{google_url}/token"
        client = GarminClient(TEST_KEY, base_url=garmin_url, min_interval=0)
        app = build_app(settings, auth=auth, garmin=client, **(configure or {}))
        async with serve(app, ports[2]) as url:
            yield url, google, garmin


async def register(web, redirects=(CALLBACK,), **more):
    return await web.post(
        "/register",
        json={
            "client_name": "Test app",
            "redirect_uris": list(redirects),
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            **more,
        },
    )


async def sign_in(web, redirect=CALLBACK, redirects=None, client_id=None):
    """Do what a browser and an MCP app do together. Returns the /token reply."""
    if client_id is None:
        reply = await register(web, redirects or (redirect,))
        assert reply.status_code == 201, reply.text
        client_id = reply.json()["client_id"]
    reply = await web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "state": "client-state",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "scope": "openid https://www.googleapis.com/auth/userinfo.email",
        },
    )
    assert reply.status_code == 302, reply.text
    consent = reply.headers["location"]
    page = await web.get(consent)
    fields = {
        k: html.unescape(v) for k, v in re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', page.text)
    }
    reply = await web.post(
        consent, data=fields | {"action": "approve"}, headers={"origin": str(web.base_url).rstrip("/")}
    )
    assert reply.status_code == 302, reply.text
    google_url = urlparse(reply.headers["location"])
    assert google_url.netloc == "accounts.google.com"
    query = {k: v[0] for k, v in parse_qs(google_url.query).items()}
    assert query["scope"] == "openid https://www.googleapis.com/auth/userinfo.email"
    assert query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == f"{str(web.base_url).rstrip('/')}/auth/callback"
    reply = await web.get("/auth/callback", params={"code": "google-code", "state": query["state"]})
    assert reply.status_code == 302, reply.text
    assert reply.headers["location"].startswith(redirect)
    back = {k: v[0] for k, v in parse_qs(urlparse(reply.headers["location"]).query).items()}
    assert back["state"] == "client-state"
    return await web.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": back["code"],
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_verifier": VERIFIER,
        },
    ), client_id


def browser(url):
    # Cookies marked Secure are not sent over plain http, but the consent cookie here is not marked so.
    return httpx.AsyncClient(base_url=url, timeout=20)


RPC = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def rpc(method="tools/list", **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
