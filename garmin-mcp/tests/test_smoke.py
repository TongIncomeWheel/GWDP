"""The checker behind smoke_test.sh: every endpoint once, names only."""

import json

import httpx
from conftest import make_settings
from fake_garmin import TEST_KEY, FakeGarmin
from live import free_port, garmin_app, serve

from garmin_mcp.config import RANGE_LIMITS
from garmin_mcp.smoke import field_names, run, token_only


async def smoke(garmin, key=TEST_KEY):
    async with serve(garmin_app(garmin), free_port()) as url:
        return await run(key, make_settings(garmin_base_url=url))


async def test_every_endpoint_is_called_once_and_no_value_is_shown(capsys):
    garmin = FakeGarmin()
    garmin.routes["/activitylist-service/activities/search/activities"] = [{"activityId": 987654321}]
    garmin.prefixes["/download-service/"] = lambda _r: httpx.Response(204)
    garmin.prefixes["/"] = {"restingHeartRate": 61234, "note": "private words", "2026-01-15": 1}
    assert await smoke(garmin) == 0
    assert len(garmin.data_requests) == 28 and len(RANGE_LIMITS) == 12
    assert len({request.url.path for request in garmin.data_requests}) == 28
    shown = capsys.readouterr().out
    assert "restingHeartRate" in shown and " 204 " in shown and " 200 " in shown
    for value in ("61234", "private words", "987654321", "2026-01-15", TEST_KEY):
        assert value not in shown


async def test_failures_are_reported(capsys):
    garmin = FakeGarmin()  # answers 404 to everything
    assert await smoke(garmin) == 1
    assert "skipped" in capsys.readouterr().out
    assert await smoke(FakeGarmin(), key="wrong-key") == 1
    assert "refused the API key" in capsys.readouterr().out


def test_field_names_leave_out_anything_that_could_be_a_value():
    data = [{"a": {"b": {"c": 1}}, "me@example.com": 1, "12": 1}]
    assert field_names(data) == ["a", "b"]
    assert "me@" not in json.dumps(field_names(data))


async def test_stops_at_once_when_garmin_cannot_be_reached(capsys):
    settings = make_settings(garmin_base_url=f"http://127.0.0.1:{free_port()}")
    assert await run(TEST_KEY, settings) == 1
    assert capsys.readouterr().out.splitlines() == ["Garmin could not be reached at all. Stopping."]


async def test_token_only(capsys):
    garmin = FakeGarmin()
    options = {"transport": httpx.MockTransport(garmin), "min_interval": 0}
    assert await token_only(TEST_KEY, **options) == 0
    assert await token_only("wrong-key", **options) == 1
    assert not garmin.data_requests
    assert TEST_KEY not in capsys.readouterr().out


async def test_a_refused_server_is_not_blamed_on_the_key(call, garmin):
    garmin.token_reply = lambda _t: httpx.Response(500)
    status = await call("get_connection_status")
    assert status["data"]["garmin_key_valid"] is None
    assert "The key may be fine" in status["data"]["message"]
