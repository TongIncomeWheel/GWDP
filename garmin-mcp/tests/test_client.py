import asyncio
import json
from datetime import date, timedelta
from itertools import pairwise

import httpx
import pytest
from fake_garmin import TEST_KEY, Clock, FakeGarmin, asked_dates, make_jwt

from garmin_mcp.config import RANGE_LIMITS
from garmin_mcp.garmin_client import (
    BAD_KEY,
    GarminClient,
    GarminError,
    GarminKeyError,
    merge_pieces,
    parse_token_body,
    split_range,
)

PATH = "/userprofile-service/userprofile/settings"


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def fake(clock):
    server = FakeGarmin(clock)
    server.routes[PATH] = {"ok": 1}
    return server


def client_for(fake, clock, key=TEST_KEY, handler=None):
    return GarminClient(
        key, transport=httpx.MockTransport(handler or fake), now=clock, monotonic=clock, sleep=clock.sleep
    )


@pytest.mark.parametrize(
    "wrap",
    [
        lambda t: t,
        lambda t: f"  {t}\n",
        lambda t: f'"{t}"',
        lambda t: json.dumps({"access_token": t}),
        lambda t: json.dumps({"token": t}),
        lambda t: json.dumps({"jwt": t}),
        lambda t: f"Bearer {t}",
    ],
)
def test_token_body_forms(wrap):
    token = make_jwt(1234)
    assert parse_token_body(wrap(token).encode()) == (token, 1234.0)


@pytest.mark.parametrize(
    "body", [b"", b"<html>login</html>", b"{}", b'"abc"', b"\xff\xfe", b"{bad", b"a.b.c"]
)
def test_token_body_rejects_junk_without_echoing_it(body):
    with pytest.raises(GarminError) as err:
        parse_token_body(body)
    assert "login" not in str(err.value)


async def test_token_is_reused(fake, clock):
    client = client_for(fake, clock)
    for _ in range(5):
        assert await client.get_json(PATH) == {"ok": 1}
    assert fake.token_calls == 1
    assert fake.requests[0].headers["authorization"] == f"ApiKey {TEST_KEY}"


@pytest.mark.parametrize(("left", "calls"), [(3601, 1), (3599, 2)])
async def test_renews_when_under_one_hour_left(fake, clock, left, calls):
    client = client_for(fake, clock)
    await client.get_json(PATH)
    clock.t = client._token.expires_at - left
    await client.get_json(PATH)
    assert fake.token_calls == calls


async def test_token_without_expiry_lasts_a_day(fake, clock):
    fake.token_reply = lambda _t: httpx.Response(200, text=make_jwt(None))
    fake.valid = set()
    client = client_for(fake, clock)
    token = await client._get_token()
    assert token.expires_at == pytest.approx(clock.t + 86400)


async def test_401_renews_once_and_retries_once(fake, clock):
    client = client_for(fake, clock)
    await client.get_json(PATH)
    fake.valid.clear()
    assert await client.get_json(PATH) == {"ok": 1}
    assert fake.token_calls == 2
    assert len(fake.data_requests) == 3


async def test_second_401_gives_up(fake, clock):
    fake.routes[PATH] = httpx.Response(401)
    client = client_for(fake, clock)
    with pytest.raises(GarminError, match="twice"):
        await client.get_json(PATH)
    assert (fake.token_calls, len(fake.data_requests)) == (2, 2)


async def test_only_one_renewal_at_a_time(fake, clock):
    client = client_for(fake, clock)
    await asyncio.gather(*(client.get_json(PATH) for _ in range(10)))
    assert fake.token_calls == 1
    fake.valid.clear()
    await asyncio.gather(*(client.get_json(PATH) for _ in range(10)))
    assert fake.token_calls == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_bad_key_message(fake, clock, status):
    fake.token_reply = lambda _t: httpx.Response(status, text="secret detail")
    client = client_for(fake, clock)
    with pytest.raises(GarminKeyError) as err:
        await client.get_json(PATH)
    assert str(err.value) == BAD_KEY == "Garmin key is invalid or expired. Create a new one."
    assert not fake.data_requests


async def test_at_most_one_request_per_second(fake, clock):
    times = []

    def handler(request):
        times.append(clock.t)
        return fake(request)

    client = client_for(fake, clock, handler=handler)
    await asyncio.gather(*(client.get_json(PATH) for _ in range(6)))
    assert len(times) == 7
    assert all(b - a >= 1 for a, b in pairwise(times))


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_retry_then_success(fake, clock, status):
    replies = [httpx.Response(status), httpx.Response(status), httpx.Response(200, json={"ok": 2})]
    fake.routes[PATH] = lambda _r: replies.pop(0)
    assert await client_for(fake, clock).get_json(PATH) == {"ok": 2}


@pytest.mark.parametrize("status", [429, 503])
async def test_retry_gives_up(fake, clock, status):
    fake.routes[PATH] = lambda _r: httpx.Response(status, text="heart rate 61")
    with pytest.raises(GarminError) as err:
        await client_for(fake, clock).get_json(PATH)
    assert err.value.status == status
    assert "61" not in str(err.value)
    assert len(fake.data_requests) == 4


@pytest.mark.parametrize("http_date", [False, True])
async def test_retry_after_is_respected(fake, clock, http_date):
    from email.utils import formatdate

    seen = []

    def reply(_r):
        seen.append(clock.t)
        if len(seen) > 1:
            return httpx.Response(200, json={})
        value = formatdate(clock.t + 20, usegmt=True) if http_date else "20"
        return httpx.Response(429, headers={"retry-after": value})

    fake.routes[PATH] = reply
    await client_for(fake, clock).get_json(PATH)
    assert seen[1] - seen[0] >= 19


async def test_long_retry_after_is_reported_not_waited(fake, clock):
    fake.routes[PATH] = httpx.Response(429, headers={"retry-after": "900"})
    with pytest.raises(GarminError, match="900 seconds"):
        await client_for(fake, clock).get_json(PATH)
    assert len(fake.data_requests) == 1


async def test_network_errors_are_retried_then_reported(fake, clock):
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("private detail", request=request)

    with pytest.raises(GarminError, match="Could not reach Garmin") as err:
        await client_for(fake, clock, handler=handler).get_json(PATH)
    assert len(calls) == 4
    assert "private" not in str(err.value)


@pytest.mark.parametrize("status", [400, 403, 404, 302])
async def test_other_errors_are_not_retried(fake, clock, status):
    fake.routes[PATH] = httpx.Response(status, json={}, headers={"location": "https://evil.example/"})
    with pytest.raises(GarminError) as err:
        await client_for(fake, clock).get_json(PATH)
    assert err.value.status == status
    assert len(fake.data_requests) == 1


@pytest.mark.parametrize("reply", [httpx.Response(204), httpx.Response(200, text="")])
async def test_empty_is_none(fake, clock, reply):
    fake.routes[PATH] = reply
    assert await client_for(fake, clock).get_json(PATH) is None


async def test_size_limit(fake, clock):
    fake.routes[PATH] = httpx.Response(200, content=b"x" * 2000)
    with pytest.raises(GarminError, match="safety limit"):
        await client_for(fake, clock).get_bytes(PATH, 1000)


async def test_check_key_always_asks_garmin(fake, clock):
    client = client_for(fake, clock)
    await client.check_key()
    await client.check_key()
    assert fake.token_calls == 2


@pytest.mark.parametrize("limit", sorted(set(RANGE_LIMITS.values())))
@pytest.mark.parametrize("extra", [0, 1])
async def test_split_at_each_limit(fake, clock, limit, extra):
    """Exactly the limit is one request; one day more is two. Garmin's 400 rule is enforced here."""
    days = limit + extra
    if days > 366:
        pytest.skip("over the cap for one call")
    end = date(2026, 12, 20)
    start = end - timedelta(days=days - 1)

    def reply(request):
        a, b = asked_dates(request)
        if (b - a).days + 1 > limit:
            return httpx.Response(400, json={})
        return [{"calendarDate": str(a + timedelta(days=i))} for i in range((b - a).days + 1)]

    fake.prefixes["/x/"] = reply
    result = await client_for(fake, clock).get_range(lambda a, b: (f"/x/{a}/{b}", None), start, end, limit)
    assert result.requests == 1 + extra
    assert [d["calendarDate"] for d in result.data] == [str(start + timedelta(days=i)) for i in range(days)]


async def test_range_rules(fake, clock):
    client = client_for(fake, clock)
    with pytest.raises(GarminError, match="366"):
        await client.get_range(lambda a, b: ("/x", None), date(2025, 1, 1), date(2026, 1, 2), 28)
    with pytest.raises(GarminError, match="before"):
        await client.get_range(lambda a, b: ("/x", None), date(2026, 1, 2), date(2026, 1, 1), 28)
    assert not fake.requests


def test_split_has_no_gap_or_overlap():
    pieces = split_range(date(2024, 1, 1), date(2024, 12, 31), 28)  # leap year, 366 days
    assert len(pieces) == 14
    for (_, b), (c, _) in pairwise(pieces):
        assert c == b + timedelta(days=1)


def test_merge_keeps_every_field():
    d = date(2026, 1, 1)
    data, warnings = merge_pieces(
        [
            (d, d, {"rows": [1, 2], "id": 7, "avg": 10, "onlyA": "a", "none": None}),
            (d, d, None),
            (d, d, {"rows": [2, 3], "id": 7, "avg": 20, "onlyB": "b", "none": None}),
        ]
    )
    assert data["rows"] == [1, 2, 3]
    assert (data["id"], data["onlyA"], data["onlyB"], data["none"]) == (7, "a", "b", None)
    assert "avg" not in data
    assert [p["avg"] for p in data["per_period"]] == [10, 20]
    assert "avg" in warnings[0]


def test_merge_keeps_real_repeats_inside_one_reply():
    d = date(2026, 1, 1)
    assert merge_pieces([(d, d, [1, 1]), (d, d, [2])])[0] == [1, 1, 2]


def test_merge_all_empty():
    d = date(2026, 1, 1)
    assert merge_pieces([(d, d, None), (d, d, None)]) == (None, [])
