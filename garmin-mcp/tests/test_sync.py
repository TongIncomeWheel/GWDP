"""The optional Google Sheet sync, against a fake Garmin, a fake Google and a fake Sheet."""

import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import NOW, fixture, make_settings
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fake_garmin import TEST_KEY, asked_dates
from fake_sheets import FakeSheets
from google.auth import crypt, jwt
from live import running

from garmin_mcp.config import ConfigError, Settings, SyncSettings
from garmin_mcp.garmin_client import GarminClient
from garmin_mcp.sync import DAILY, GRAMS, Sheet, SheetError, Syncer, cell, column_letter
from garmin_mcp.tools import GarminService

SCHEDULER = "garmin-mcp-scheduler@my-project.iam.gserviceaccount.com"
SYNC = SyncSettings("sheet-id-for-tests-0000", SCHEDULER, "https://garmin.example.test/sync")
DAYS = ["2026-01-13", "2026-01-14", "2026-01-15"]
W = "/wellness-service/wellness"


def ms(text):
    return int(datetime.fromisoformat(text + "+08:00").timestamp() * 1000)


@pytest.fixture
def sheets():
    return FakeSheets()


@pytest.fixture
def filled(garmin):
    """Three days, where the 14th has nothing."""

    def days(request):
        first, last = asked_dates(request)
        return [d for d in (DAYS[0], DAYS[2]) if str(first) <= d <= str(last)]

    summary = fixture("ApiDocumentListUserDailySummaryV2DTO")["data"][0]
    sleep, hrv = fixture("DailySleepDTO"), fixture("HrvDailySummaryDTO")["hrvSummaries"][0]
    weight = fixture("WeightRangeDTO")["dailyWeightSummaries"][0]
    garmin.routes["/usersummary-service/v2/dailysummaries"] = lambda r: {
        "data": [summary | {"calendarDate": d} for d in days(r)]
    }
    garmin.routes["/sleep-service/sleep/dailySleepSummariesByDate"] = lambda r: [
        sleep | {"calendarDate": d} for d in days(r)
    ]
    garmin.prefixes["/hrv-service/hrv/daily/"] = lambda r: {
        "hrvSummaries": [hrv | {"calendarDate": d} for d in days(r)]
    }
    garmin.prefixes["/weight-service/weight/range/"] = lambda r: {
        "dailyWeightSummaries": [weight | {"summaryDate": d} for d in days(r)]
    }
    garmin.prefixes["/metrics-service/metrics/maxmet/daily/"] = lambda _r: []
    garmin.routes[f"{W}/dailyHeartRate"] = lambda r: (
        {
            "restingHeartRate": 50,
            "heartRateValues": [
                [ms(f"{r.url.params['date']}T00:00"), 60],
                [ms(f"{r.url.params['date']}T00:02"), 70],
                [ms(f"{r.url.params['date']}T00:05"), None],
            ],
        }
        if r.url.params["date"] != DAYS[1]
        else httpx.Response(204)
    )
    garmin.routes[f"{W}/bodyBattery/reports/daily"] = lambda r: [
        {"date": d, "charged": 5, "bodyBatteryValuesArray": [[ms(f"{d}T00:00"), 80]]} for d in days(r)
    ]
    return garmin


def make_syncer(garmin, sheets, sync=SYNC, now=NOW, **changes):
    client = GarminClient(TEST_KEY, transport=httpx.MockTransport(garmin), min_interval=0)
    service = GarminService(client, make_settings(sync=sync, **changes), now=lambda: now)
    sheet = Sheet(sync.sheet_id, token=lambda: "fake-google-token", transport=httpx.MockTransport(sheets))
    return Syncer(service, sync, sheet)


async def test_writes_the_three_tabs(filled, sheets):
    outcome = await make_syncer(filled, sheets).run()
    assert outcome["result"] == "ok"
    assert list(sheets.tabs) == ["Sheet1", "Daily", "Intraday", "Sync Log"]
    daily = sheets.rows("Daily")
    assert [row["Date"] for row in daily] == DAYS
    assert daily[1] == {"Date": DAYS[1]}, "blank means no data, never zero"
    assert daily[2]["Steps"] == 5000 and daily[2]["Weight (kg)"] == 5.5 and daily[2]["Sleep score"] == 26
    assert set(daily[2]) == set(DAILY) - {"VO2 max"}
    intraday = sheets.rows("Intraday")
    assert intraday[0] == {
        "Time": "2026-01-13 00:00",
        "Heart rate (bpm)": 65,
        "Heart rate lowest": 60,
        "Heart rate highest": 70,
        "Body Battery (0-100)": 80,
    }
    assert intraday[1] == {"Time": "2026-01-13 00:05"}, "the watch had no reading"
    assert sheets.rows("Sync Log")[0]["Result"] == "ok"
    assert not any("menstrual" in str(r.url) for r in filled.requests)


async def test_second_run_updates_and_never_duplicates(filled, sheets):
    await make_syncer(filled, sheets).run()
    before = {tab: sheets.rows(tab) for tab in ("Daily", "Intraday")}
    outcome = await make_syncer(filled, sheets, now=NOW + timedelta(hours=1)).run()
    assert outcome["rows_added"] == 0 and outcome["rows_updated"] == 3 + 4
    assert {tab: sheets.rows(tab) for tab in before} == before
    assert len(sheets.rows("Sync Log")) == 2
    await make_syncer(filled, sheets, now=NOW + timedelta(days=1)).run()
    assert [row["Date"] for row in sheets.rows("Daily")] == [*DAYS, "2026-01-16"]


async def test_a_failed_source_keeps_the_old_values(filled, sheets):
    await make_syncer(filled, sheets).run()
    filled.routes["/sleep-service/sleep/dailySleepSummariesByDate"] = httpx.Response(400)
    filled.routes["/usersummary-service/v2/dailysummaries"] = {"data": []}
    outcome = await make_syncer(filled, sheets, now=NOW + timedelta(hours=1)).run()
    assert outcome["result"] == "partly done" and outcome["could_not_read"] == ["get_sleep_summaries"]
    row = sheets.rows("Daily")[2]
    assert row["Sleep score"] == 26, "could not be read, so left alone"
    assert "Steps" not in row, "Garmin now says there is no data, so blank"
    assert sheets.rows("Sync Log")[1]["Could not read"] == "get_sleep_summaries"


async def test_owner_may_move_and_add_columns(filled, sheets):
    sheets.tabs["Daily"] = {
        (1, 0): "My notes",
        (1, 1): "Steps",
        (1, 2): "Date",
        (2, 0): "ran",
        (2, 2): DAYS[0],
    }
    sheets.size["Daily"] = [2, 3]
    await make_syncer(filled, sheets).run()
    rows = sheets.rows("Daily")
    assert len(rows) == 3
    assert rows[0]["My notes"] == "ran" and rows[0]["Steps"] == 5000 and rows[0]["Date"] == DAYS[0]


async def test_grows_a_full_tab(filled, sheets):
    await make_syncer(filled, sheets).run()
    sheets.size["Intraday"][0] = 5  # exactly full
    outcome = await make_syncer(filled, sheets, now=NOW + timedelta(days=1)).run()
    assert outcome["rows_added"] >= 1
    assert sheets.size["Intraday"][0] >= 5


async def test_switched_off_tools_stay_out(filled, sheets):
    off = frozenset({"get_daily_heart_rate", "get_weight_range"})
    outcome = await make_syncer(filled, sheets, disabled_tools=off).run()
    assert outcome["result"] == "ok"
    assert "Weight (kg)" not in sheets.rows("Daily")[2]
    assert "Heart rate (bpm)" not in sheets.rows("Intraday")[0]
    assert not any("dailyHeartRate" in str(r.url) for r in filled.requests)


async def test_womens_health_only_when_switched_on(filled, sheets):
    filled.prefixes["/periodichealth-service/"] = fixture("DetailedMenstrualCycleDayDTO")
    on = SyncSettings(SYNC.sheet_id, SCHEDULER, SYNC.audience, include_womens_health=True)
    await make_syncer(filled, sheets, sync=on).run()
    rows = sheets.rows("Womens Health")
    assert [row["Date"] for row in rows] == DAYS and rows[0]["Day in cycle"] == 12
    assert "notes-value" not in json.dumps(rows), "free text is never copied"


async def test_sheet_errors_say_nothing_private(filled, sheets):
    sheets.fail = 403
    with pytest.raises(SheetError) as error:
        await make_syncer(filled, sheets).run()
    assert str(error.value) == "Google Sheets answered 403"


def test_weight_is_kilograms_whichever_unit_garmin_sends():
    assert cell(70500, GRAMS) == 70.5 == cell(70.5, GRAMS)
    assert cell(-1, 1) == "" == cell(None, 1) and cell(0, 1) == 0


def test_column_letters():
    assert [column_letter(i) for i in (0, 25, 26, 51, 52, 701, 702)] == [
        "A",
        "Z",
        "AA",
        "AZ",
        "BA",
        "ZZ",
        "AAA",
    ]


# -- who may call /sync --------------------------------------------------------------------------


class GoogleKeys:
    """A signing key, and Google's public certificate address, both made up."""

    def __init__(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        self.cert = cert.public_bytes(serialization.Encoding.PEM).decode()
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        self.signer = crypt.RSASigner.from_string(pem, key_id="k1")

    def token(self, **changes):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": SYNC.audience,
            "email": SCHEDULER,
            "email_verified": True,
            "iat": now,
            "exp": now + 3600,
        }
        return jwt.encode(self.signer, claims | changes).decode()

    def request(self, url, method="GET", **_):
        assert url.startswith("https://www.googleapis.com/")
        reply = type("Reply", (), {})()
        reply.status, reply.data = 200, json.dumps({"k1": self.cert}).encode()
        reply.headers = {}
        return reply


@pytest.fixture(scope="module")
def keys():
    return GoogleKeys()


def live(keys, filled, sheets):
    sheet = Sheet(SYNC.sheet_id, token=lambda: "fake-google-token", transport=httpx.MockTransport(sheets))
    return running(garmin=filled, sync=SYNC, configure={"sheet": sheet, "google_request": keys.request})


async def test_only_our_scheduler_may_sync(keys, filled, sheets):
    strangers = {
        "no token": None,
        "not a token": "abc",
        "another address": keys.token(aud="https://garmin.example.test"),
        "another account": keys.token(email="someone@other.iam.gserviceaccount.com"),
        "email not verified": keys.token(email_verified=False),
        "email verified as text": keys.token(email_verified="false"),
        "expired": keys.token(iat=1, exp=2),
        "wrong issuer": keys.token(iss="https://evil.example"),
        "signed by someone else": GoogleKeys().token(),
    }
    async with live(keys, filled, sheets) as (url, _, _), httpx.AsyncClient(base_url=url) as web:
        for why, token in strangers.items():
            headers = {"authorization": f"Bearer {token}"} if token else {}
            assert (await web.post("/sync", headers=headers)).status_code == 401, why
        assert not sheets.calls and not filled.requests
        assert (await web.get("/sync")).status_code == 405


async def test_sync_over_http_logs_nothing_private(written, keys, filled, sheets):
    async with live(keys, filled, sheets) as (url, _, _), httpx.AsyncClient(base_url=url) as web:
        token = keys.token()
        reply = await web.post("/sync", headers={"authorization": f"Bearer {token}"}, timeout=30)
        assert reply.status_code == 200 and set(reply.json()) == {
            "result",
            "rows_added",
            "rows_updated",
            "could_not_read",
        }
        sheets.fail = 403
        reply = await web.post("/sync", headers={"authorization": f"Bearer {token}"}, timeout=30)
        assert reply.status_code == 502
    text = written.getvalue()
    assert "sync ok" in text and "sync failed" in text
    for private in (token, SCHEDULER, SYNC.sheet_id, "fake-google-token", "private detail", TEST_KEY):
        assert private not in text


async def test_no_sync_route_unless_switched_on():
    async with running() as (url, _, _), httpx.AsyncClient(base_url=url) as web:
        assert (await web.post("/sync")).status_code == 404


def test_sync_settings():
    base = {
        "GARMIN_API_KEY": "k",
        "GOOGLE_CLIENT_ID": "c",
        "GOOGLE_CLIENT_SECRET": "s",
        "JWT_SIGNING_KEY": "j" * 32,
        "STORAGE_ENCRYPTION_KEY": "e" * 32,
        "BASE_URL": "https://garmin.example.test",
    }
    assert Settings.from_env(base).sync is None
    on = base | {"SYNC_ENABLED": "true", "SYNC_SHEET_ID": SYNC.sheet_id, "SYNC_SCHEDULER_EMAIL": SCHEDULER}
    assert Settings.from_env(on).sync == SYNC
    for bad in (
        {"SYNC_SHEET_ID": "../x" * 9},
        {"SYNC_SHEET_ID": ""},
        {"SYNC_SCHEDULER_EMAIL": ""},
        {"SYNC_DAYS": "99"},
    ):
        with pytest.raises(ConfigError):
            Settings.from_env(on | bad)
