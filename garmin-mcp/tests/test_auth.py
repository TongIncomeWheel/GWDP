import base64
import json
import os
from datetime import datetime

import pytest
from conftest import make_settings
from fake_firestore import FakeFirestore
from fake_garmin import FakeGarmin
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth import AccessToken
from live import CALLBACK, RPC, FakeGoogle, browser, register, rpc, running, sign_in

from garmin_mcp.auth import COLLECTION, encrypted_store, is_allowed
from garmin_mcp.config import DEFAULT_REDIRECT_URIS, ConfigError, Settings, check_redirect_uris, parse_emails

OWNER = frozenset({"owner@example.com"})
GEMINI = [
    f"https://{host}.googleusercontent.com/{kind}/user_bound_custom-mcp-123-garmin"
    for host in ("oauth-redirect", "oauth-redirect-sandbox", "oauth-redirect-test")
    for kind in "ra"
]


def access(**claims):
    return AccessToken(token="t", client_id="c", scopes=[], claims=claims)


@pytest.mark.parametrize(
    ("claims", "allowed"),
    [
        ({"email": "owner@example.com", "email_verified": True}, True),
        ({"email": "Owner@Example.com ", "email_verified": "true"}, True),
        ({"email": "owner@example.com", "email_verified": "false"}, False),
        ({"email": "owner@example.com", "email_verified": False}, False),
        ({"email": "owner@example.com", "email_verified": 1}, False),
        ({"email": "owner@example.com"}, False),
        ({"email": "stranger@example.com", "email_verified": True}, False),
        ({"email": "owner@example.com.evil.com", "email_verified": True}, False),
        ({"email": None, "email_verified": True}, False),
        ({"email_verified": True}, False),
    ],
)
def test_allowlist(claims, allowed):
    assert is_allowed(access(**claims), OWNER) is allowed


def test_empty_allowlist_denies_everyone():
    assert not is_allowed(access(email="owner@example.com", email_verified=True), frozenset())
    assert not is_allowed(access(email="", email_verified=True), parse_emails(" , "))
    assert not is_allowed(None, OWNER)


# -- nothing works without signing in ----------------------------------------------------------


async def test_unauthenticated_requests_are_refused():
    async with running() as (url, _, garmin), browser(url) as web:
        requests = [
            rpc("initialize"),
            rpc(),
            rpc("tools/call", name="get_daily_sleep", arguments={}),
            rpc("ping"),
        ]
        for body in requests:
            for headers in (
                {},
                {"authorization": "Bearer nonsense"},
                {"authorization": "Bearer ya29.fake-google-token"},
                {"authorization": "Basic b3duZXI6eA=="},
            ):
                reply = await web.post("/mcp", json=body, headers=RPC | headers)
                assert reply.status_code == 401
                assert "resource_metadata=" in reply.headers["www-authenticate"]
        forged = (
            ".".join(
                base64.urlsafe_b64encode(json.dumps(p).encode()).decode().rstrip("=")
                for p in ({"alg": "none"}, {"jti": "x", "exp": 9999999999})
            )
            + "."
        )
        assert (
            await web.post("/mcp", json=rpc(), headers=RPC | {"authorization": f"Bearer {forged}"})
        ).status_code == 401
        assert (await web.get("/mcp")).status_code in (401, 405)
        assert (await web.delete("/mcp")).status_code == 401
        assert (await web.post("/mcp/", json=rpc(), headers=RPC)).status_code in (307, 401, 404)
        assert (await web.post("/sync")).status_code == 404  # off by default
        assert not garmin.requests
        assert (await web.get("/health")).json() == {"status": "ok"}


async def test_oauth_metadata():
    async with running() as (url, _, _g), browser(url) as web:
        meta = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert meta["registration_endpoint"] == f"{url}/register"
        assert meta["authorization_endpoint"] == f"{url}/authorize"
        assert meta["token_endpoint"] == f"{url}/token"
        assert meta["code_challenge_methods_supported"] == ["S256"]
        resource = (await web.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{url}/mcp"
        assert set(resource["scopes_supported"]) == {
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        }


# -- the whole path, over HTTP -----------------------------------------------------------------


@pytest.mark.parametrize("redirects", [[CALLBACK], GEMINI], ids=["claude", "gemini"])
async def test_sign_in_then_use_tools(redirects):
    garmin = FakeGarmin()
    garmin.routes["/wellness-service/wellness/dailyHeartRate"] = {
        "restingHeartRate": 51,
        "heartRateValues": [[1768406400000, 60]],
    }
    async with running(garmin=garmin) as (url, google, _), browser(url) as web:
        reply, _ = await sign_in(web, redirects[0], redirects)
        assert reply.status_code == 200, reply.text
        tokens = reply.json()
        assert "ya29" not in reply.text  # Google's own token stays on the server
        assert google.exchanges[0]["code_verifier"]
        transport = StreamableHttpTransport(
            f"{url}/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        async with Client(transport) as client:
            assert len(await client.list_tools()) == 29
            result = await client.call_tool("get_daily_heart_rate", {"date": "2026-01-15"})
        assert result.structured_content["data"]["restingHeartRate"] == 51
        assert result.structured_content["time_series"]["rows"][0][0] == "2026-01-15T00:00:00+08:00"


async def test_sign_in_survives_a_restart_and_can_be_renewed():
    records = {}
    async with running(records=records) as (url, _, _g), browser(url) as web:
        reply, client_id = await sign_in(web)
        old = reply.json()
    # The address changes in this test, so check renewal with the stored app and refresh token.
    async with running(records=records) as (url, _, _g), browser(url) as web:
        again, _ = await sign_in(web, client_id=client_id)  # the app is still registered
        assert again.status_code == 200
        renewed = await web.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": again.json()["refresh_token"],
                "client_id": client_id,
            },
        )
        assert renewed.status_code == 200, renewed.text
        token = renewed.json()["access_token"]
        assert token != old["access_token"]
        reply = await web.post("/mcp", json=rpc(), headers=RPC | {"authorization": f"Bearer {token}"})
        assert reply.status_code == 200


@pytest.mark.parametrize(
    ("email", "verified"),
    [
        ("stranger@example.com", "true"),
        ("owner@example.com", "false"),
        ("owner@example.com", None),
        (None, "true"),
    ],
)
async def test_strangers_and_unverified_emails_get_no_token(email, verified):
    records = {}
    async with (
        running(google=FakeGoogle(email, verified), records=records) as (url, _, garmin),
        browser(url) as web,
    ):
        reply, _ = await sign_in(web)
        assert reply.status_code in (400, 401)
        assert reply.json()["error"] == "invalid_grant"
        assert "access_token" not in reply.text
        kinds = {key.split("::")[0] for _, key in records}
        assert not any("upstream" in kind or "refresh" in kind or "jti" in kind for kind in kinds), kinds
        assert not garmin.requests


async def test_empty_allowlist_denies_the_owner_too():
    async with running(allowed_emails=frozenset()) as (url, _, _g), browser(url) as web:
        assert (await sign_in(web))[0].json()["error"] == "invalid_grant"


async def test_token_for_another_google_app_is_refused():
    google = FakeGoogle()
    google.audience = "someone-else.apps.googleusercontent.com"
    async with running(google=google) as (url, _, _g), browser(url) as web:
        assert (await sign_in(web))[0].json()["error"] == "invalid_grant"


async def test_removing_an_email_works_on_the_next_request(monkeypatch):
    """The allowlist is read on every request, not only at sign-in."""
    from garmin_mcp import auth

    async with running() as (url, _, _g), browser(url) as web:
        token = (await sign_in(web))[0].json()["access_token"]
        headers = RPC | {"authorization": f"Bearer {token}"}
        assert (await web.post("/mcp", json=rpc(), headers=headers)).status_code == 200
        real = auth.is_allowed
        monkeypatch.setattr(auth, "is_allowed", lambda access, _allowed: real(access, frozenset()))
        assert (await web.post("/mcp", json=rpc(), headers=headers)).status_code == 401


# -- where codes may be sent -------------------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/cb",
        "http://localhost:1234/cb",
        "https://claude.ai/api/mcp/auth_callback/x",
        "https://claude.ai/",
        "http://claude.ai/api/mcp/auth_callback",
        "https://oauth-redirect.googleusercontent.com.evil.example/r/x",
        "https://oauth-redirect.googleusercontent.com@evil.example/r/x",
        "https://evil.googleusercontent.com/r/x",
        "https://oauth-redirect.googleusercontent.com/x/y",
        "https://oauth-redirect.googleusercontent.com/r/../x/y",
        "https://oauth-redirect.googleusercontent.com/r/%2e%2e/x",
        "javascript:alert(1)",
    ],
)
async def test_other_redirects_are_refused(uri):
    async with running() as (url, _, _g), browser(url) as web:
        assert (await register(web, [uri])).status_code == 400
        assert (await register(web, [CALLBACK, uri])).status_code == 400
        client_id = (await register(web)).json()["client_id"]
        reply = await web.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": uri,
                "state": "s",
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
            },
        )
        assert reply.status_code == 400
        assert "location" not in reply.headers


async def test_pkce_is_required():
    async with running() as (url, _, _g), browser(url) as web:
        client_id = (await register(web)).json()["client_id"]
        base = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "s"}
        for extra in ({}, {"code_challenge": "x" * 43, "code_challenge_method": "plain"}):
            reply = await web.get("/authorize", params=base | extra)
            assert reply.status_code == 400 or "error=" in reply.headers["location"]


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        "https://*",
        "https://*.googleusercontent.com/r/*",
        "http://claude.ai/x",
        "https://claude.ai/*/x",
        "https://a@claude.ai/x",
        "https://claude.ai/x?y=1",
        "claude.ai/x",
    ],
)
def test_unsafe_redirect_settings_stop_the_server(bad):
    with pytest.raises(ConfigError):
        check_redirect_uris([bad])


def test_default_redirects_are_valid():
    assert check_redirect_uris(list(DEFAULT_REDIRECT_URIS)) == DEFAULT_REDIRECT_URIS


# -- the public edge ---------------------------------------------------------------------------


async def test_public_edge_limits():
    async with running() as (url, _, _g), browser(url) as web:
        assert (await web.post("/register", content=b"x" * 70_000)).status_code == 413
        codes = [(await register(web)).status_code for _ in range(25)]
        assert codes[0] == 201
        assert codes[-1] == 429
        assert (await web.post("/mcp", json=rpc(), headers=RPC | {"host": "evil.example"})).status_code == 421
        assert (
            await web.post("/mcp", json=rpc(), headers=RPC | {"origin": "https://evil.example"})
        ).status_code == 403
        reply = await web.get("/health")
        assert reply.headers["x-content-type-options"] == "nosniff"
        assert reply.headers["cache-control"] == "no-store"


# -- storage and settings ----------------------------------------------------------------------


async def check_store(client):
    settings = make_settings()
    store = encrypted_store(settings, client)
    key = "https://client.example/with/slashes"
    await store.put(key, {"access_token": "ya29.secret"}, collection="mcp-upstream-tokens", ttl=3600)
    await store.put("b", {"n": 1}, collection="other")
    assert await store.get(key, collection="mcp-upstream-tokens") == {"access_token": "ya29.secret"}
    assert await store.get(key, collection="other") is None
    other = encrypted_store(make_settings(storage_encryption_key="z" * 40), client)
    assert await other.get(key, collection="mcp-upstream-tokens") is None  # unreadable with another key
    return store, key


async def test_stored_sign_in_records_are_encrypted_and_expire():
    client = FakeFirestore()
    store, key = await check_store(client)
    assert "ya29" not in repr(client.data)
    assert {collection for collection, _ in client.data} == {COLLECTION}
    assert any(isinstance(v.get("expires_at"), datetime) for v in client.data.values())
    assert await store.delete(key, collection="mcp-upstream-tokens")
    assert await store.get(key, collection="mcp-upstream-tokens") is None


@pytest.mark.skipif("FIRESTORE_EMULATOR_HOST" not in os.environ, reason="needs Google's Firestore emulator")
async def test_with_the_firestore_emulator():
    from google.cloud import firestore

    client = firestore.AsyncClient(project="test-project", database="garmin-mcp")
    store, key = await check_store(client)
    docs = [doc.to_dict() async for doc in client.collection(COLLECTION).stream()]
    assert docs
    assert "ya29" not in repr(docs)
    assert any(isinstance(doc.get("expires_at"), datetime) for doc in docs)
    assert await store.delete(key, collection="mcp-upstream-tokens")
    assert await store.get(key, collection="mcp-upstream-tokens") is None


GOOD_ENV = {
    "GARMIN_API_KEY": "k",
    "GOOGLE_CLIENT_ID": "id",
    "GOOGLE_CLIENT_SECRET": "s",
    "JWT_SIGNING_KEY": "j" * 40,
    "STORAGE_ENCRYPTION_KEY": "e" * 40,
    "BASE_URL": "https://x.run.app",
    "ALLOWED_EMAILS": "Owner@Example.com",
}


def test_settings_from_environment():
    settings = Settings.from_env(GOOD_ENV)
    assert settings.allowed_emails == OWNER
    assert settings.timezone == "Asia/Singapore"
    assert settings.sync is None
    assert settings.garmin_base_url == "https://personal.connectapi.garmin.com"
    for secret in ("j" * 40, "e" * 40, "owner@example.com"):
        assert secret not in repr(settings)
    assert (
        Settings.from_env(GOOD_ENV | {"GARMIN_BASE_URL": "https://evil.example"}).garmin_base_url
        == settings.garmin_base_url
    )


@pytest.mark.parametrize(
    "change",
    [
        {"GARMIN_API_KEY": ""},
        {"GOOGLE_CLIENT_SECRET": " "},
        {"JWT_SIGNING_KEY": "abcdef"},
        {"STORAGE_ENCRYPTION_KEY": ""},
        {"BASE_URL": "http://x.run.app"},
        {"BASE_URL": "https://x.run.app/mcp"},
        {"ALLOWED_EMAILS": "*@example.com"},
        {"ALLOWED_REDIRECT_URIS": "https://*/x"},
        {"TIMEZONE": "Mars/Base"},
        {"GARMIN_RANGE_LIMITS": '{"get_daily_steps": 0}'},
        {"GARMIN_RANGE_LIMITS": "x"},
        {"SYNC_ENABLED": "maybe"},
        {"SYNC_ENABLED": "true"},
    ],
)
def test_unsafe_settings_stop_the_server(change):
    with pytest.raises(ConfigError) as err:
        Settings.from_env(GOOD_ENV | change)
    assert not any(
        value and len(value) > 3 and value in str(err.value) for value in change.values() if value != "true"
    )
