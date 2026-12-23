import json
import re
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from conftest import fixture, make_settings
from fake_garmin import asked_dates
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fit_sample import START, make_fit, make_zip

from garmin_mcp.config import RANGE_LIMITS, ConfigError
from garmin_mcp.garmin_client import GarminClient
from garmin_mcp.tools import GarminService, build_tools, register_tools

D = "2026-01-15"
R = {"start_date": "2026-01-09", "end_date": D}
S = "startDate=2026-01-09&endDate=2026-01-15"
U, W, P = "/usersummary-service", "/wellness-service/wellness", "/periodichealth-service/menstrualcycle"

# tool, arguments, exact path and query expected, fixture, True when Garmin replies with a list
CASES = [
    (
        "get_activity_types",
        {},
        "/activity-service/activity/activityTypes/simple",
        "SimpleActivityTypeDTO",
        True,
    ),
    ("get_activity", {"activity_id": 42}, "/activity-service/activity/42", "ActivitySummaryDTO", False),
    (
        "get_activity_workouts",
        {"activity_id": 42},
        "/activity-service/activity/42/workouts",
        "ActivityWorkoutDTO",
        True,
    ),
    (
        "search_activities",
        {},
        "/activitylist-service/activities/search/activities?start=0&limit=20&sortOrder=desc",
        "SummarizedActivityDTO",
        True,
    ),
    (
        "get_wellness_activity_summaries",
        R,
        f"/wellnessactivity-service/activity/summary/range/2026-01-09/{D}",
        "WellnessActivitySummaryDTO",
        True,
    ),
    ("get_heart_rate_zones", {}, "/biometric-service/heartRateZones/v2", "HeartRateZonesDTO", True),
    (
        "get_fitness_age",
        {"date": D, "full_history_scan": True},
        f"/fitnessage-service/fitnessage/v2/{D}?fullHistoryScan=true",
        "FitnessAgeDTO",
        False,
    ),
    (
        "get_weight_goals",
        R,
        f"/goal-service/goal/user/effective/weightgoal/2026-01-09/{D}",
        "UserGoalsRangeDTO",
        False,
    ),
    ("get_hrv", {"date": D}, f"/hrv-service/hrv/{D}", "HrvChartDTO", False),
    ("get_hrv_daily_summaries", R, f"/hrv-service/hrv/daily/2026-01-09/{D}", "HrvDailySummaryDTO", False),
    (
        "get_vo2_max",
        R | {"sport": "running, cycling"},
        f"/metrics-service/metrics/maxmet/daily/2026-01-09/{D}?sport=RUNNING&sport=CYCLING",
        "MaxMetDTO",
        True,
    ),
    (
        "get_food_log",
        {"date": D, "meal_id": 3},
        f"/nutrition-service/food/logs/{D}?includeGoals=true&includeNutrition=true&includeMedia=false&mealId=3",
        "DailyNutritionSummaryDTO",
        False,
    ),
    ("get_daily_sleep", {"date": D}, f"/sleep-service/sleep/dailySleep?date={D}", "DailySleepDTO", False),
    ("get_sleep_summaries", R, f"/sleep-service/sleep/dailySleepSummariesByDate?{S}", "DailySleepDTO", True),
    ("get_daily_hydration", R, f"{U}/stats/hydration/daily/2026-01-09/{D}", "UserDailyHydrationDTO", True),
    ("get_daily_steps", R, f"{U}/stats/steps/daily/2026-01-09/{D}", "StepsDailyStatDTO", True),
    ("get_daily_stress", R, f"{U}/stats/stress/daily/2026-01-09/{D}", "MultiValueWellnessChartItemDTO", True),
    (
        "get_daily_summary",
        {"date": D},
        f"{U}/usersummary/daily?calendarDate={D}",
        "UserDailySummaryDto",
        False,
    ),
    ("get_daily_summaries", R, f"{U}/v2/dailysummaries?{S}", "ApiDocumentListUserDailySummaryV2DTO", False),
    ("get_weigh_ins", R, f"/weight-service/weight/all/2026-01-09/{D}", "DateWeightDTO", True),
    (
        "get_weight_range",
        R,
        f"/weight-service/weight/range/2026-01-09/{D}?includeAll=true",
        "WeightRangeDTO",
        False,
    ),
    (
        "get_body_battery",
        R | {"chunks": 2},
        f"{W}/bodyBattery/reports/daily?chunks=2&{S}",
        "BodyBatteryDailyReportDTO",
        True,
    ),
    ("get_daily_spo2", {"date": D}, f"{W}/daily/spo2acclimation/{D}", "DailySpO2AndAcclimationDTO", False),
    ("get_daily_heart_rate", {"date": D}, f"{W}/dailyHeartRate?date={D}", "DailyHeartRateDTO", False),
    ("get_menstrual_cycle_summary", {"date": D}, f"{P}/summary/{D}", "MenstrualCycleSummaryDTO", False),
    (
        "get_menstrual_cycle_day",
        {"date": D},
        f"{P}/dayview/{D}?reducedResponse=false&skipbm=false&includeAnalysis=true&todayDate={D}",
        "DetailedMenstrualCycleDayDTO",
        False,
    ),
    ("get_profile_settings", {}, "/userprofile-service/userprofile/settings", "UserSettingsDTO", False),
]
BY_NAME = {case[0]: case for case in CASES}
SERIES = {
    "get_daily_heart_rate": "heartRateValues",
    "get_body_battery": "bodyBatteryValuesArray",
    "get_hrv": None,
}
ENVELOPE = {"data", "source_endpoint", "date_range", "time_zone", "fetched_at", "has_data", "warnings"}


def contains(actual, expected):
    """Every field in expected is in actual, unchanged. Extra fields are fine."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and contains(actual[k], v) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list) and len(actual) == len(expected) and all(map(contains, actual, expected))
        )
    return actual == expected


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
async def test_every_json_endpoint(garmin, call, case):
    name, arguments, expected, sample, is_list = case
    body = fixture(sample)
    body["aFieldGarminAddedLater"] = {"kept": True}
    garmin.routes[expected.partition("?")[0]] = [body] if is_list else body
    result = await call(name, **arguments)

    [request] = garmin.data_requests
    asked = httpx.URL(expected)
    assert request.url.path == asked.path
    assert sorted(request.url.params.multi_items()) == sorted(asked.params.multi_items())
    assert result.keys() >= ENVELOPE
    assert result["has_data"] is True
    assert result["time_zone"] == "Asia/Singapore"
    assert result["fetched_at"] == "2026-01-15T12:00:00+08:00"
    pattern = re.sub(r"\{\w+\}", "[^/]+", result["source_endpoint"])
    assert re.fullmatch(pattern, asked.path)

    data = result["data"][0] if is_list else result["data"]
    if raw := SERIES.get(name):
        body.pop(raw)  # replaced by the time series, tested below
    assert contains(data, body)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
async def test_no_content_is_no_data(garmin, call, case):
    name, arguments, expected, *_ = case
    garmin.routes[expected.partition("?")[0]] = httpx.Response(204)
    result = await call(name, **arguments)
    assert result["has_data"] is False
    assert result["data"] is None
    assert "not mean zero" in result["warnings"][0]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
async def test_bad_request_is_a_clear_error(garmin, call, case):
    name, arguments, expected, *_ = case
    garmin.routes[expected.partition("?")[0]] = httpx.Response(400, json={"secret": "61 bpm"})
    with pytest.raises(ToolError, match=r"refused the request \(400\)") as err:
        await call(name, **arguments)
    assert "61" not in str(err.value)


async def test_there_are_28_endpoints_and_a_status_tool():
    settings = make_settings()
    tools = build_tools(GarminService(GarminClient("x"), settings))
    assert set(tools) == set(BY_NAME) | {"get_activity_file", "get_connection_status"}
    assert len(tools) == 29
    assert set(RANGE_LIMITS) <= set(tools)

    mcp = FastMCP("t")
    register_tools(mcp, GarminService(GarminClient("x"), settings))
    for tool in await mcp.list_tools():
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert len(tool.description) > 60
        text = json.dumps([tool.parameters, tool.output_schema])
        # Gemini refuses schemas with references.
        assert "$ref" not in text
        assert "$defs" not in text


# -- ranges, dates and time zone ---------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(RANGE_LIMITS))
async def test_each_range_tool_splits_at_its_limit(garmin, call, name):
    limit = RANGE_LIMITS[name]
    days = min(limit + 1, 366)
    path = BY_NAME[name][2].partition("?")[0].split("/2026-")[0]
    wrap = {
        "get_weight_goals": "userGoals",
        "get_hrv_daily_summaries": "hrvSummaries",
        "get_daily_summaries": "data",
        "get_weight_range": "dailyWeightSummaries",
    }.get(name)

    def reply(request):
        a, b = asked_dates(request)
        if (b - a).days + 1 > limit:
            return httpx.Response(400, json={})
        rows = [{"calendarDate": str(a + timedelta(i)), "value": 1} for i in range((b - a).days + 1)]
        return {wrap: rows} if wrap else rows

    garmin.prefixes[path] = reply
    end = date(2026, 1, 15)
    result = await call(name, start_date=str(end - timedelta(days=days - 1)), end_date="today")
    rows = result["data"][wrap] if wrap else result["data"]
    assert len({row["calendarDate"] for row in rows}) == len(rows) == days
    assert len(garmin.data_requests) == (1 if days <= limit else 2)


async def test_range_is_capped_at_366_days(call, garmin):
    with pytest.raises(ToolError, match="at most 366 days"):
        await call("get_daily_steps", start_date="today-366", end_date="today")
    with pytest.raises(ToolError, match="at most 366 days"):
        await call("search_activities", start_date="today-366", end_date="today")
    assert not garmin.requests


@pytest.mark.parametrize(
    ("utc", "today"),
    [
        (datetime(2026, 1, 14, 15, 59, 59, tzinfo=UTC), "2026-01-14"),
        (datetime(2026, 1, 14, 16, 0, 0, tzinfo=UTC), "2026-01-15"),
    ],
)
async def test_today_changes_at_singapore_midnight(garmin, call, utc, today):
    garmin.prefixes[f"{W}/dailyHeartRate"] = httpx.Response(204)
    for word, shift in (("today", 0), ("yesterday", 1), ("today-3", 3)):
        result = await call("get_daily_heart_rate", _now=utc, date=word)
        expected = str(date.fromisoformat(today) - timedelta(shift))
        assert garmin.requests[-1].url.params["date"] == expected
        assert result["date_range"] == {"from": expected, "to": expected}


async def test_time_zone_is_configurable(garmin, call):
    garmin.prefixes[f"{W}/dailyHeartRate"] = httpx.Response(204)
    result = await call("get_daily_heart_rate", _settings={"timezone": "America/New_York"})
    assert result["date_range"]["from"] == "2026-01-14"


@pytest.mark.parametrize("bad", ["15/01/2026", "2026-02-30", "tomorrow", "2026-1-5", "../../x", ""])
async def test_bad_dates_never_reach_garmin(garmin, call, bad):
    with pytest.raises(ToolError, match="Dates must be"):
        await call("get_hrv", date=bad)
    assert not garmin.requests


async def test_missing_days_are_listed(garmin, call):
    garmin.prefixes[f"{U}/stats/steps"] = [{"calendarDate": "2026-01-13", "totalSteps": 0}]
    result = await call("get_daily_steps", start_date="2026-01-12", end_date="2026-01-14")
    assert result["has_data"] is True  # zero steps is a real value
    assert "2 day(s): 2026-01-12, 2026-01-14" in result["warnings"][0]


async def test_empty_day_has_labels_but_no_data(garmin, call):
    garmin.routes[f"{W}/dailyHeartRate"] = {
        "userProfilePK": 1,
        "calendarDate": D,
        "startTimestampGMT": "2026-01-14T16:00:00.0",
        "maxHeartRate": None,
        "heartRateValues": None,
        "lastSevenDaysAvgRestingHeartRate": 50,
    }
    result = await call("get_daily_heart_rate", date=D)
    assert result["has_data"] is False
    assert result["data"]["lastSevenDaysAvgRestingHeartRate"] == 50


async def test_neighbouring_weigh_ins_are_not_data_for_the_range(garmin, call):
    garmin.prefixes["/weight-service/weight/range"] = {
        "dailyWeightSummaries": [],
        "previousDateWeight": {"weight": 70000.0},
        "totalAverage": {"weight": None},
    }
    assert (await call("get_weight_range", **R))["has_data"] is False


# -- time series -------------------------------------------------------------------------------

MIDNIGHT = 1768406400000  # 2026-01-15 00:00 in Singapore
MIN = 60_000


def heart_day(values, **more):
    return {
        "calendarDate": D,
        "startTimestampGMT": "2026-01-14T16:00:00.0",
        "startTimestampLocal": "2026-01-15T00:00:00.0",
        "heartRateValueDescriptors": [{"key": "timestamp", "index": 0}, {"key": "heartrate", "index": 1}],
        "heartRateValues": values,
        **more,
    }


async def test_heart_rate_buckets_and_missing_readings(garmin, call):
    garmin.routes[f"{W}/dailyHeartRate"] = heart_day(
        [
            [MIDNIGHT, 60],
            [MIDNIGHT + 2 * MIN, None],
            [MIDNIGHT + 4 * MIN, 63],
            [MIDNIGHT + 5 * MIN, None],
            [MIDNIGHT + 7 * MIN, None],
            [MIDNIGHT + 20 * MIN, 70],
        ]
    )
    series = (await call("get_daily_heart_rate", date=D))["time_series"]
    assert series["columns"] == ["time", "average", "min", "max", "readings", "no_reading"]
    assert series["rows"] == [
        ["2026-01-15T00:00:00+08:00", 61.5, 60, 63, 2, 1],
        ["2026-01-15T00:05:00+08:00", None, None, None, 0, 2],
        ["2026-01-15T00:20:00+08:00", 70.0, 70, 70, 1, 0],
    ]
    assert (series["readings"], series["no_reading"]) == (3, 3)
    assert "real readings" in series["method"]


async def test_every_reading(garmin, call):
    garmin.routes[f"{W}/dailyHeartRate"] = heart_day([[MIDNIGHT, 60], [MIDNIGHT + 2 * MIN, None]])
    result = await call("get_daily_heart_rate", date=D, resolution_minutes=1)
    assert result["time_series"]["rows"] == [
        ["2026-01-15T00:00:00+08:00", 60],
        ["2026-01-15T00:02:00+08:00", None],
    ]
    assert "heartRateValues" not in result["data"]


@pytest.mark.parametrize(
    ("start", "end", "hours"),
    [
        ("", "", [0, 6, 12, 18, 23]),
        ("06:00", "12:00", [6]),
        ("12:00", "", [12, 18, 23]),
        ("", "06:00", [0]),
        ("22:00", "07:00", [0, 6, 23]),
        ("18:00", "24:00", [18, 23]),
    ],
)
async def test_time_window(garmin, call, start, end, hours):
    garmin.routes[f"{W}/dailyHeartRate"] = heart_day(
        [[MIDNIGHT + h * 60 * MIN, 60] for h in (0, 6, 12, 18, 23)]
    )
    result = await call("get_daily_heart_rate", date=D, start_time=start, end_time=end)
    assert [int(row[0][11:13]) for row in result["time_series"]["rows"]] == hours


async def test_bad_time_is_refused(call):
    with pytest.raises(ToolError, match="start_time must be"):
        await call("get_daily_heart_rate", start_time="7am")


async def test_columns_follow_garmins_descriptors_and_extras_are_kept(garmin, call):
    rows = [[MIDNIGHT, "MEASURED", 55, 2.0], [MIDNIGHT + 3 * MIN, "MEASURED", None, 2.0]]
    garmin.routes[f"{W}/bodyBattery/reports/daily"] = [
        {
            "date": D,
            "charged": 40,
            "bodyBatteryValuesArray": rows,
            "bodyBatteryValueDescriptorDTOList": [
                {"bodyBatteryValueDescriptorIndex": 0, "bodyBatteryValueDescriptorKey": "timestamp"},
                {"bodyBatteryValueDescriptorIndex": 1, "bodyBatteryValueDescriptorKey": "bodyBatteryStatus"},
                {"bodyBatteryValueDescriptorIndex": 2, "bodyBatteryValueDescriptorKey": "bodyBatteryLevel"},
            ],
        }
    ]
    [day] = (await call("get_body_battery", start_date=D, end_date=D))["data"]
    assert day["time_series"]["rows"] == [["2026-01-15T00:00:00+08:00", 55.0, 55, 55, 1, 1]]
    assert day["bodyBatteryValuesArray"] == rows  # has columns the series does not show


async def test_hrv_night_crosses_midnight(garmin, call):
    garmin.routes[f"/hrv-service/hrv/{D}"] = {
        "hrvSummary": {"lastNightAvg": 45},
        "hrvReadings": [
            {
                "hrvValue": 40,
                "readingTimeGMT": "2026-01-14T15:30:00.0",
                "readingTimeLocal": "2026-01-14T23:30:00.0",
            },
            {
                "hrvValue": 50,
                "readingTimeGMT": "2026-01-14T17:00:00.0",
                "readingTimeLocal": "2026-01-15T01:00:00.0",
            },
        ],
    }
    result = await call("get_hrv", date=D, resolution_minutes=1)
    assert result["time_series"]["rows"] == [
        ["2026-01-14T23:30:00+08:00", 40],
        ["2026-01-15T01:00:00+08:00", 50],
    ]
    assert "hrvReadings" not in result["data"]


async def test_travel_is_pointed_out(garmin, call):
    garmin.routes[f"{W}/dailyHeartRate"] = heart_day(
        [[MIDNIGHT, 60]], startTimestampLocal="2026-01-14T11:00:00.0"
    )
    assert "UTC-5" in (await call("get_daily_heart_rate", date=D))["warnings"][0]


async def test_buckets_when_clocks_change(garmin, call):
    # New York, 8 Mar 2026: 02:00 does not exist. 06:30 UTC is 01:30 EST and 07:30 UTC is 03:30 EDT.
    rows = [[int(datetime(2026, 3, 8, h, 30, tzinfo=UTC).timestamp() * 1000), 60 + h] for h in (6, 7)]
    garmin.routes[f"{W}/dailyHeartRate"] = heart_day(rows)
    result = await call(
        "get_daily_heart_rate",
        _settings={"timezone": "America/New_York"},
        date="2026-03-08",
        resolution_minutes=60,
    )
    assert [r[0] for r in result["time_series"]["rows"]] == [
        "2026-03-08T01:00:00-05:00",
        "2026-03-08T03:00:00-04:00",
    ]


async def test_sleep_times_are_made_readable(garmin, call):
    garmin.routes["/sleep-service/sleep/dailySleep"] = {
        "sleepStartTimestampGMT": MIDNIGHT,
        "sleepStartTimestampLocal": MIDNIGHT + 8 * 60 * MIN,
        "sleepTimeSeconds": 1,
    }
    data = (await call("get_daily_sleep", date=D))["data"]
    assert data["sleepStartTimestampGMT"] == MIDNIGHT
    assert data["sleepStartTimestampGMT_in_time_zone"] == "2026-01-15T00:00:00+08:00"
    assert data["sleepStartTimestampLocal_iso"] == "2026-01-15T00:00:00"


# -- FIT file ----------------------------------------------------------------------------------

FILE = "/download-service/files/activity/42"


async def test_fit_summary_and_records(garmin, call):
    garmin.routes[FILE] = httpx.Response(200, content=make_zip(make_fit(seconds=180)))
    result = await call("get_activity_file", activity_id=42)
    assert garmin.data_requests[0].url.path == FILE
    data = result["data"]
    assert data["summary"]["session"][0]["sport"] == "running"
    assert data["summary"]["session"][0]["start_time"] == START.astimezone(make_settings().tz).isoformat()
    assert data["message_counts"]["record"] == 180
    assert "records" not in data

    data = (await call("get_activity_file", activity_id=42, include_records=True))["data"]
    assert [row["samples"] for row in data["records"]] == [60, 60, 60]
    first = data["records"][0]
    assert first["heart_rate"] == pytest.approx(129.5)  # average of 100..159
    assert first["distance"] == pytest.approx(59 * 3)  # last value
    assert first["position_lat_degrees"] == pytest.approx(1.35, abs=0.001)


async def test_fit_record_limit_is_announced(garmin, call):
    garmin.routes[FILE] = httpx.Response(200, content=make_fit(seconds=100))  # a bare FIT file also works
    result = await call(
        "get_activity_file", activity_id=42, include_records=True, record_interval_seconds=1, max_records=10
    )
    assert len(result["data"]["records"]) == 10
    assert "first 10 of 100" in result["warnings"][0]


@pytest.mark.parametrize(
    ("blob", "message"),
    [
        (b"not a zip", "damaged"),
        (make_zip(b"junk"), "could not be read"),
        (make_zip(b"x", name="a.txt"), "no FIT file"),
        (make_zip(b"\0" * (16 * 1024 * 1024)), "too large"),
        (make_zip(b"x", copies=30), "too many parts"),
        (make_zip(make_fit(5))[:80], "damaged"),
    ],
)
async def test_unsafe_or_broken_files(garmin, call, blob, message):
    garmin.routes[FILE] = httpx.Response(200, content=blob)
    with pytest.raises(ToolError, match=message):
        await call("get_activity_file", activity_id=42)


async def test_zip_that_lies_about_its_size(garmin, call):
    blob = bytearray(make_zip(b"\0" * (16 * 1024 * 1024)))
    central = blob.rindex(b"PK\x01\x02")
    blob[central + 24 : central + 28] = (1000).to_bytes(4, "little")
    garmin.routes[FILE] = httpx.Response(200, content=bytes(blob))
    with pytest.raises(ToolError):
        await call("get_activity_file", activity_id=42)


async def test_missing_file(garmin, call):
    garmin.routes[FILE] = httpx.Response(204)
    assert (await call("get_activity_file", activity_id=42))["has_data"] is False


# -- status, switches and search ---------------------------------------------------------------

SUMMARIES = f"{U}/v2/dailysummaries"


async def test_status(garmin, call):
    garmin.routes[SUMMARIES] = {
        "data": [
            {"calendarDate": "2026-01-13", "movement": {"steps": {"value": 10}}},
            {"calendarDate": "2026-01-14", "movement": {"steps": {"value": 5}}},
            {
                "calendarDate": "2026-01-15",
                "includesWellnessData": False,
                "movement": {"steps": {"value": None}},
            },
        ]
    }
    result = await call("get_connection_status", _settings={"disabled_tools": frozenset({"get_food_log"})})
    data = result["data"]
    assert data["garmin_key_valid"] is True
    assert data["newest_data_date"] == "2026-01-14"
    assert data["tools_off"] == ["get_food_log"]
    assert len(data["tools_on"]) == 28
    assert "test-garmin-key" not in json.dumps(result)


async def test_status_with_a_refused_key(garmin, call):
    garmin.token_reply = lambda _t: httpx.Response(403)
    data = (await call("get_connection_status"))["data"]
    assert data["garmin_key_valid"] is False
    assert data["message"] == "Garmin key is invalid or expired. Create a new one."


async def test_status_when_garmin_is_down_does_not_blame_the_key(garmin, call):
    garmin.token_reply = lambda _t: httpx.Response(503)
    assert (await call("get_connection_status"))["data"]["garmin_key_valid"] is None


async def test_disabled_tools_are_gone(call):
    with pytest.raises(ToolError, match="Unknown tool"):
        await call("get_food_log", _settings={"disabled_tools": frozenset({"get_food_log"})})


async def test_misspelt_disabled_tool_stops_the_server():
    service = GarminService(GarminClient("x"), make_settings(disabled_tools=frozenset({"get_foodlog"})))
    with pytest.raises(ConfigError, match="DISABLED_TOOLS"):
        register_tools(FastMCP("t"), service)


async def test_search_options_and_paging(garmin, call):
    path = "/activitylist-service/activities/search/activities"
    garmin.routes[path] = [{"activityId": 1}, {"activityId": 2}]
    result = await call(
        "search_activities",
        start=4,
        limit=2,
        start_date="2026-01-01",
        end_date="today",
        activity_type="running",
        sort_by="startLocal",
        sort_order="asc",
        exclude_children=True,
        search="park & run",
    )
    assert dict(garmin.data_requests[0].url.params) == {
        "start": "4",
        "limit": "2",
        "startDate": "2026-01-01",
        "endDate": D,
        "activityType": "running",
        "sortBy": "startLocal",
        "sortOrder": "asc",
        "excludeChildren": "true",
        "search": "park & run",
    }
    assert "start=6" in result["warnings"][0]
    assert result["date_range"] == {"from": "2026-01-01", "to": D}


async def test_unexpected_errors_are_masked(garmin, call):
    garmin.routes["/userprofile-service/userprofile/settings"] = lambda _r: 1 / 0
    with pytest.raises(ToolError) as err:
        await call("get_profile_settings")
    assert "division" not in str(err.value)
