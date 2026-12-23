"""Runs the whole system with logging on, then checks that nothing private was written."""

import io
import json
import logging

import httpx
import pytest
from fake_garmin import TEST_KEY, FakeGarmin
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from live import RPC, FakeGoogle, browser, rpc, running, sign_in

from garmin_mcp.logs import scrub, setup_logging

HEALTH = 987654321  # a value that would stand out


@pytest.fixture
def written():
    before = {
        name: (logging.getLogger(name).level, logging.getLogger(name).disabled)
        for name in (None, "fastmcp", "mcp", "uvicorn", "uvicorn.access", "garmin_mcp")
    }
    handlers = logging.getLogger().handlers[:]
    stream = io.StringIO()
    setup_logging(stream)
    yield stream
    logging.getLogger().handlers[:] = handlers
    for name, (level, disabled) in before.items():
        logging.getLogger(name).setLevel(level)
        logging.getLogger(name).disabled = disabled


async def test_no_secret_email_or_health_value_is_logged(written):
    garmin = FakeGarmin()
    heart, sleep = "/wellness-service/wellness/dailyHeartRate", "/sleep-service/sleep/dailySleep"
    garmin.routes[heart] = {"restingHeartRate": HEALTH, "heartRateValues": [[1768406400000, HEALTH]]}
    garmin.routes[sleep] = httpx.Response(200, text=f"broken json {HEALTH}")
    garmin.routes["/usersummary-service/usersummary/daily"] = httpx.Response(400, json={"v": HEALTH})
    garmin.prefixes["/hrv-service/hrv/"] = lambda _r: {"hrvReadings": {"odd": HEALTH}}
    secrets = [
        TEST_KEY,
        str(HEALTH),
        "owner@example.com",
        "stranger@example.com",
        "ya29",
        "1//fake",
        "eyJ",
        "test-client-secret",
        "j" * 40,
        "s" * 40,
        "google-code",
    ]
    async with running(garmin=garmin) as (url, _, _g), browser(url) as web:
        tokens = (await sign_in(web))[0].json()
        secrets += [tokens["access_token"], tokens["refresh_token"], tokens["access_token"].split(".")[2]]
        transport = StreamableHttpTransport(
            f"{url}/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        async with Client(transport) as client:
            await client.call_tool("get_daily_heart_rate", {})
            await client.call_tool("get_hrv", {})
            for tool, arguments in (
                ("get_daily_sleep", {}),
                ("get_daily_summary", {}),
                ("get_hrv", {"date": "owner@example.com"}),
                ("get_activity", {"activity_id": "owner@example.com"}),
                ("nope", {}),
            ):
                with pytest.raises(ToolError):
                    await client.call_tool(tool, arguments)
        await web.post(
            "/mcp", json=rpc(), headers=RPC | {"authorization": f"Bearer {tokens['access_token']}x"}
        )
        await web.get("/auth/callback", params={"code": "google-code", "state": "owner@example.com"})
        await web.get("/auth/callback", params={"error": "denied", "error_description": "owner@example.com"})
    async with running(google=FakeGoogle("stranger@example.com")) as (url, _, _g), browser(url) as web:
        await sign_in(web)

    text = written.getvalue()
    lines = [json.loads(line) for line in text.splitlines()]
    assert any("tool=get_daily_heart_rate outcome=ok" in line["message"] for line in lines)
    assert any("not on the allowlist" in line["message"] for line in lines)
    for secret in secrets:
        assert secret not in text, f"leaked something starting with {secret[:4]}"


def test_exception_text_is_not_logged(written):
    try:
        raise ValueError("resting heart rate 51")
    except ValueError:
        logging.getLogger("some.library").exception("failed for %s", "owner@example.com")
    [line] = [json.loads(line) for line in written.getvalue().splitlines()]
    assert line["error"] == "ValueError"
    assert line["message"] == "failed for [email]"
    assert "51" not in json.dumps(line["error"])
    assert "resting" not in written.getvalue()


@pytest.mark.parametrize(
    "text",
    [
        "a owner@example.com b",
        "owner%40example.com",
        "Bearer abc.def",
        "ApiKey 123",
        "eyJhbGciOi.eyJzdWIi.sig",
        "https://x.run.app/auth/callback?code=4/0abc&state=1",
        "GOCSPX-abcdef",
        "ya29.a0Af",
    ],
)
def test_scrub(text):
    cleaned = scrub(text)
    for private in ("owner", "abc", "123", "sig", "code=", "a0Af"):
        assert private not in cleaned
