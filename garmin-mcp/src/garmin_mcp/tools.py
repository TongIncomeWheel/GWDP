"""The MCP tools: one for each of the 28 Personal API endpoints, plus a status check."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from .config import MAX_CALL_DAYS, ConfigError, Settings
from .fitfile import MAX_ZIP_BYTES, parse_fit
from .garmin_client import GarminClient, GarminError, GarminKeyError, Params
from .shaping import (
    add_local_times,
    has_data,
    make_series,
    missing_days,
    offset_warning,
    parse_clock,
    parse_day,
    take_pairs,
    take_series,
)

log = logging.getLogger("garmin_mcp.tools")

Result = dict[str, Any]
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
NO_DATA = "Garmin has no data for this. That means not recorded; it does not mean zero."
LARGE_REPLY = 250_000
# Garmin's documentation says kilograms; live replies have been reported in grams. No adult weighs less than
# 1000 g or more than 1000 kg, so the size of the number settles it.
WEIGHT_UNITS = {
    "weight, muscleMass": "grams if 1000 or more (divide by 1000 for kg); kilograms if below 1000",
    "boneMass, weightDelta": "the same unit as weight",
}

Day = Annotated[str, Field(description="YYYY-MM-DD, 'today', 'yesterday' or 'today-N' (N days ago).")]
Start = Annotated[str, Field(description="First day: YYYY-MM-DD, 'today', 'yesterday' or 'today-N'.")]
End = Annotated[str, Field(description="Last day, included. Same forms. At most 366 days in all.")]
ActivityId = Annotated[int, Field(description="activityId from search_activities.", ge=1)]
StartTime = Annotated[
    str, Field(description="Only show readings from this local time of day, HH:MM. Empty for all.")
]
EndTime = Annotated[
    str,
    Field(
        description="Only show readings before this local time of day, HH:MM. Empty for all. "
        "An end earlier than the start means a window past midnight."
    ),
]
Resolution = Annotated[
    int, Field(description="Minutes averaged into each row. 1 returns every reading.", ge=1, le=240)
]


class GarminService:
    """What the tools share: dates in the owner's time zone, and one form of reply."""

    def __init__(
        self,
        client: GarminClient,
        settings: Settings,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.client = client
        self.settings = settings
        self.tz = settings.tz
        self._now = now or (lambda: datetime.now(self.tz))

    def now(self) -> datetime:
        return self._now().astimezone(self.tz)

    def day(self, text: str) -> date:
        return parse_day(text, self.now().date())

    def reply(
        self,
        source: str,
        data: Any,
        *,
        dates: tuple[date, date] | None = None,
        present: bool | None = None,
        warnings: list[str] | None = None,
        **extra: Any,
    ) -> Result:
        present = has_data(data) if present is None else present
        notes = ([] if present else [NO_DATA]) + (warnings or [])
        result = {
            "data": data,
            "source_endpoint": source,
            "date_range": {"from": str(dates[0]), "to": str(dates[1])} if dates else None,
            "time_zone": self.tz.key,
            "fetched_at": self.now().isoformat(timespec="seconds"),
            "has_data": present,
            "warnings": notes,
            **extra,
        }
        size = len(json.dumps(result, default=str))
        if size > LARGE_REPLY:
            notes.append(
                f"This reply is large (about {size // 1000} KB). A shorter range or a coarser resolution "
                "is easier to work with."
            )
        return result

    async def get(self, source: str, path: str, params: Params | None = None, **extra: Any) -> Result:
        data = add_local_times(await self.client.get_json(path, params), self.tz)
        return self.reply(source, data, **extra)

    async def get_day(
        self, source: str, date_text: str, query: str | None = None, params: Params | None = None, **extra
    ) -> Result:
        """One day. The date goes in the path, or in the query field named by `query`."""
        day = self.day(date_text)
        params = dict(params or {})
        if query:
            params[query] = str(day)
        return await self.get(source, source.replace("{date}", str(day)), params, dates=(day, day), **extra)

    async def fetch_range(
        self, tool: str, source: str, start_text: str, end_text: str, params: Params | None = None
    ) -> tuple[Any, tuple[date, date], list[str]]:
        start, end = self.day(start_text), self.day(end_text)

        def build(a: date, b: date) -> tuple[str, Params]:
            query = dict(params or {})
            if "{from}" not in source:
                query |= {"startDate": str(a), "endDate": str(b)}
            return source.replace("{from}", str(a)).replace("{to}", str(b)), query

        result = await self.client.get_range(build, start, end, self.settings.range_limits[tool])
        warnings = result.warnings
        if result.requests > 1:
            warnings.append(f"This range was fetched in {result.requests} requests and joined.")
        return result.data, (start, end), warnings

    async def get_range(
        self,
        tool: str,
        source: str,
        start_text: str,
        end_text: str,
        params: Params | None = None,
        *,
        main_list: str | None = None,
        daily: bool = False,
        **extra: Any,
    ) -> Result:
        """main_list: the field that decides has_data, when others may describe days outside the range."""
        data, dates, warnings = await self.fetch_range(tool, source, start_text, end_text, params)
        entries = data.get(main_list) if main_list and isinstance(data, dict) else data
        if daily and (gaps := missing_days(entries, *dates)):
            shown = ", ".join(gaps[:10]) + (f" and {len(gaps) - 10} more" if len(gaps) > 10 else "")
            warnings.append(
                f"No entry for {len(gaps)} day(s): {shown}. Not recorded is not the same as zero."
            )
        data = add_local_times(data, self.tz)
        return self.reply(source, data, dates=dates, present=has_data(entries), warnings=warnings, **extra)


def _only_set(**params: Any) -> dict[str, Any]:
    """Leave out options the caller did not choose, so Garmin's own defaults apply."""
    return {key: value for key, value in params.items() if value not in ("", 0, False)}


def _yes_no(**params: bool) -> dict[str, str]:
    return {key: "true" if value else "false" for key, value in params.items()}


def _guard(function: Callable[..., Awaitable[Result]]) -> Callable[..., Awaitable[Result]]:
    """Turn problems into clear messages, and log only the tool's name, outcome and duration."""

    @functools.wraps(function)
    async def wrapper(*args: Any, **kwargs: Any) -> Result:
        began, outcome = time.monotonic(), "ok"
        try:
            return await function(*args, **kwargs)
        except GarminError as exc:
            outcome = f"garmin_error status={exc.status}"
            raise ToolError(str(exc)) from None
        except Exception as exc:
            outcome = f"internal_error type={type(exc).__name__}"
            log.error("unexpected error in %s", function.__name__, exc_info=True)
            raise ToolError("Something went wrong inside this server. No data was returned.") from None
        finally:
            log.info("tool=%s outcome=%s ms=%d", function.__name__, outcome, (time.monotonic() - began) * 1e3)

    return wrapper


def build_tools(service: GarminService) -> dict[str, tuple[str, Callable[..., Awaitable[Result]]]]:
    """Every tool as {name: (title, function)}. Each function's docstring is its description."""
    s = service
    fit_slot = asyncio.Semaphore(1)  # reading a FIT file is memory-heavy, so one at a time
    tools: dict[str, tuple[str, Callable[..., Awaitable[Result]]]] = {}

    def tool(title: str) -> Callable:
        def add(function: Callable[..., Awaitable[Result]]) -> Callable[..., Awaitable[Result]]:
            tools[function.__name__] = (title, _guard(function))
            return function

        return add

    # -- Activity ----------------------------------------------------------------------------

    @tool("Activity types")
    async def get_activity_types() -> Result:
        """List Garmin's activity type names, such as running or strength_training, and their parent
        types. Use it to find the right activity_type for search_activities."""
        path = "/activity-service/activity/activityTypes/simple"
        return await s.get(path, path)

    @tool("Activity details")
    async def get_activity(activity_id: ActivityId) -> Result:
        """Full summary of one activity: time, distance (metres), duration (seconds), heart rate (bpm),
        speed (metres per second), calories, splits, device and more. Get the ID from search_activities."""
        return await s.get(
            "/activity-service/activity/{activityId}", f"/activity-service/activity/{activity_id}"
        )

    @tool("Planned workout of an activity")
    async def get_activity_workouts(activity_id: ActivityId) -> Result:
        """The planned workout followed during one activity: its steps, targets, durations and exercise
        names. Most activities have none. For what was actually done, use get_activity."""
        return await s.get(
            "/activity-service/activity/{activityId}/workouts",
            f"/activity-service/activity/{activity_id}/workouts",
        )

    @tool("Search activities")
    async def search_activities(
        start: Annotated[int, Field(description="How many to skip, for paging.", ge=0)] = 0,
        limit: Annotated[int, Field(description="How many to return.", ge=1, le=100)] = 20,
        start_date: Annotated[str, Field(description="Optional first day. Same forms as end_date.")] = "",
        end_date: Annotated[
            str, Field(description="Optional last day: YYYY-MM-DD, 'today', 'yesterday' or 'today-N'.")
        ] = "",
        activity_type: Annotated[str, Field(description="Optional type from get_activity_types.")] = "",
        sort_by: Annotated[str, Field(description="Optional Garmin sort field, such as startLocal.")] = "",
        sort_order: Annotated[
            Literal["desc", "asc"], Field(description="desc is highest or newest first.")
        ] = "desc",
        exclude_children: Annotated[
            bool, Field(description="Leave out the separate legs of multisport activities.")
        ] = False,
        search: Annotated[str, Field(description="Optional words in the activity name.")] = "",
    ) -> Result:
        """Find recorded activities (runs, rides, swims, strength and so on) by date, type or name.
        Start here to get an activityId. Distance is in metres, duration in seconds, speed in metres per
        second and heart rate in bpm."""
        first = s.day(start_date) if start_date.strip() else None
        last = s.day(end_date) if end_date.strip() else None
        if first and last:
            if last < first:
                raise GarminError("The end date is before the start date.")
            if (last - first).days >= MAX_CALL_DAYS:
                raise GarminError(f"Ask for at most {MAX_CALL_DAYS} days at a time.")
        path = "/activitylist-service/activities/search/activities"
        params = {"start": start, "limit": limit, "sortOrder": sort_order} | _only_set(
            startDate=str(first or ""),
            endDate=str(last or ""),
            activityType=activity_type.strip(),
            sortBy=sort_by.strip(),
            excludeChildren="true" if exclude_children else "",
            search=search.strip(),
        )
        data = await s.client.get_json(path, params)
        warnings = []
        if isinstance(data, list) and len(data) >= limit:
            warnings.append(f"There may be more. Call again with start={start + limit}.")
        result = s.reply(path, add_local_times(data, s.tz), warnings=warnings)
        if first or last:
            result["date_range"] = {"from": first and str(first), "to": last and str(last)}
        return result

    @tool("Activity file (FIT)")
    async def get_activity_file(
        activity_id: ActivityId,
        include_records: Annotated[
            bool, Field(description="Also return readings through the activity.")
        ] = False,
        record_interval_seconds: Annotated[
            int, Field(description="Seconds averaged into each record row.", ge=1, le=3600)
        ] = 60,
        max_records: Annotated[int, Field(description="Most record rows to return.", ge=1, le=2000)] = 300,
    ) -> Result:
        """Read the original FIT file recorded by the watch: sessions, laps, sets, devices, and optionally
        heart rate, pace, power, height and position through the activity. Use it for detail that
        get_activity lacks. Units: metres, seconds, metres per second, bpm, watts; position in degrees."""
        source = "/download-service/files/activity/{activityId}"
        blob = await s.client.get_bytes(f"/download-service/files/activity/{activity_id}", MAX_ZIP_BYTES)
        if blob is None:
            return s.reply(source, None)
        async with fit_slot:
            data, warnings = await asyncio.to_thread(
                parse_fit,
                blob,
                s.tz,
                include_records=include_records,
                every_seconds=record_interval_seconds,
                max_records=max_records,
            )
        return s.reply(source, data, warnings=warnings)

    @tool("Wellness activities")
    async def get_wellness_activity_summaries(start_date: Start, end_date: End = "today") -> Result:
        """Wellness sessions recorded on the watch, such as breathing, meditation or a health snapshot,
        with average, lowest and highest readings of each. Ordinary sport is in search_activities."""
        source = "/wellnessactivity-service/activity/summary/range/{from}/{to}"
        return await s.get_range("get_wellness_activity_summaries", source, start_date, end_date)

    # -- Health ------------------------------------------------------------------------------

    @tool("Heart rate zones")
    async def get_heart_rate_zones(
        generate_defaults: Annotated[
            bool, Field(description="Ask Garmin for default zones where none are set.")
        ] = False,
    ) -> Result:
        """The heart rate zones set for each sport: the lowest bpm of zones 1 to 5, plus the maximum,
        resting and lactate threshold heart rates they are based on. All in bpm."""
        path = "/biometric-service/heartRateZones/v2"
        return await s.get(path, path, _only_set(generateDefaults="true" if generate_defaults else ""))

    @tool("Fitness age")
    async def get_fitness_age(
        date: Day = "today",
        full_history_scan: Annotated[
            bool, Field(description="Let Garmin look further back for older inputs.")
        ] = False,
    ) -> Result:
        """Garmin's fitness age in years on one day, with real age, the best achievable fitness age and
        the parts it is made of."""
        source = "/fitnessage-service/fitnessage/v2/{date}"
        return await s.get_day(
            source, date, params=_only_set(fullHistoryScan="true" if full_history_scan else "")
        )

    @tool("Weight goals")
    async def get_weight_goals(start_date: Start, end_date: End = "today") -> Result:
        """The weight goals in effect during a date range. Weights are in grams; divide by 1000 for kg."""
        source = "/goal-service/goal/user/effective/weightgoal/{from}/{to}"
        return await s.get_range(
            "get_weight_goals", source, start_date, end_date, units={"weight goals": "grams"}
        )

    @tool("HRV for one night")
    async def get_hrv(
        date: Day = "today",
        start_time: StartTime = "",
        end_time: EndTime = "",
        resolution_minutes: Resolution = 5,
    ) -> Result:
        """Overnight heart rate variability (HRV) for the night ending on this day: the night's average, the
        weekly average, the personal baseline and status, plus readings through the night. Milliseconds.
        For many nights use get_hrv_daily_summaries. Not every watch records HRV."""
        start, end = parse_clock(start_time, "start_time"), parse_clock(end_time, "end_time")
        day = s.day(date)
        source = "/hrv-service/hrv/{date}"
        data = await s.client.get_json(f"/hrv-service/hrv/{day}")
        if not isinstance(data, dict):
            return s.reply(source, data, dates=(day, day))
        present = has_data(data)
        samples = take_series(
            data,
            "hrvReadings",
            lambda row: (row["readingTimeGMT"], row["hrvValue"]),
            {"readingTimeGMT", "readingTimeLocal", "hrvValue"},
        )
        series = make_series(samples, s.tz, unit="ms", start=start, end=end, resolution=resolution_minutes)
        note = offset_warning(data, s.tz)
        return s.reply(
            source,
            add_local_times(data, s.tz),
            dates=(day, day),
            present=present,
            warnings=[note] if note else [],
            time_series=series,
        )

    @tool("HRV by night")
    async def get_hrv_daily_summaries(start_date: Start, end_date: End = "today") -> Result:
        """One heart rate variability (HRV) summary per night over a date range: last night's average, the
        weekly average, the highest 5-minute average, baseline and status. Milliseconds. Use it for trends."""
        source = "/hrv-service/hrv/daily/{from}/{to}"
        return await s.get_range(
            "get_hrv_daily_summaries", source, start_date, end_date, main_list="hrvSummaries", daily=True
        )

    @tool("VO2 max")
    async def get_vo2_max(
        start_date: Start,
        end_date: End = "today",
        sport: Annotated[
            str, Field(description="Optional sports, separated by commas, such as RUNNING,CYCLING.")
        ] = "",
    ) -> Result:
        """VO2 max estimates (ml per kg per minute) over a date range, general and for cycling or rowing.
        Garmin only lists days with a new estimate, so gaps are normal."""
        sports = [item.strip().upper() for item in sport.split(",") if item.strip()]
        source = "/metrics-service/metrics/maxmet/daily/{from}/{to}"
        params = {"sport": sports} if sports else None
        return await s.get_range("get_vo2_max", source, start_date, end_date, params)

    @tool("Food log")
    async def get_food_log(
        date: Day = "today",
        include_goals: Annotated[bool, Field(description="Include the day's nutrition goals.")] = True,
        include_nutrition: Annotated[bool, Field(description="Include nutrition of each food.")] = True,
        include_media: Annotated[bool, Field(description="Include links to food pictures.")] = False,
        meal_id: Annotated[int, Field(description="Only this meal. 0 for all meals.", ge=0)] = 0,
    ) -> Result:
        """Food logged in Garmin Connect on one day: meals, foods, calories (kcal) and carbohydrate, protein
        and fat (grams), with the day's goals. Empty when food logging is not used."""
        source = "/nutrition-service/food/logs/{date}"
        params = _yes_no(
            includeGoals=include_goals, includeNutrition=include_nutrition, includeMedia=include_media
        )
        return await s.get_day(source, date, params=params | _only_set(mealId=meal_id))

    @tool("Sleep for one night")
    async def get_daily_sleep(date: Day = "today") -> Result:
        """Sleep for the night ending on this day: start and end, total, deep, light, REM and awake time
        (all in seconds), sleep score, naps, sleep need, breathing, blood oxygen (%) and sleep heart rate
        (bpm). Garmin gives stage totals only, not when each stage happened."""
        return await s.get_day("/sleep-service/sleep/dailySleep", date, "date")

    @tool("Sleep by night")
    async def get_sleep_summaries(start_date: Start, end_date: End = "today") -> Result:
        """One sleep summary per night over a date range, with the same fields as get_daily_sleep.
        Times are in seconds. Use it for sleep trends."""
        source = "/sleep-service/sleep/dailySleepSummariesByDate"
        return await s.get_range("get_sleep_summaries", source, start_date, end_date, daily=True)

    @tool("Hydration by day")
    async def get_daily_hydration(start_date: Start, end_date: End = "today") -> Result:
        """Water logged and the goal for each day over a date range, in millilitres. Only shows water the
        owner logged."""
        source = "/usersummary-service/stats/hydration/daily/{from}/{to}"
        return await s.get_range("get_daily_hydration", source, start_date, end_date, daily=True)

    @tool("Steps by day")
    async def get_daily_steps(start_date: Start, end_date: End = "today") -> Result:
        """Total steps, distance (metres) and step goal for each day over a date range."""
        source = "/usersummary-service/stats/steps/daily/{from}/{to}"
        return await s.get_range("get_daily_steps", source, start_date, end_date, daily=True)

    @tool("Stress by day")
    async def get_daily_stress(start_date: Start, end_date: End = "today") -> Result:
        """Garmin's own stress figures for each day over a date range, on its 0 to 100 scale. Garmin does not
        offer stress through the day here, only daily figures."""
        source = "/usersummary-service/stats/stress/daily/{from}/{to}"
        return await s.get_range("get_daily_stress", source, start_date, end_date, daily=True)

    @tool("Day summary")
    async def get_daily_summary(date: Day = "today") -> Result:
        """Everything Garmin totals for one day: steps, distance (metres), floors, calories (kcal), resting
        and highest heart rate (bpm), stress (0 to 100), Body Battery (0 to 100), intensity minutes, blood
        oxygen (%) and breathing. A good first call for 'how was my day'."""
        return await s.get_day("/usersummary-service/usersummary/daily", date, "calendarDate")

    @tool("Day summaries over a range")
    async def get_daily_summaries(start_date: Start, end_date: End = "today") -> Result:
        """One full summary per day over a date range: movement, calories (kcal), heart rate (bpm), stress and
        Body Battery (0 to 100), blood oxygen (%), breathing, hydration (ml) and intensity minutes. The best
        call for trends across several measures. Long ranges give large replies."""
        source = "/usersummary-service/v2/dailysummaries"
        return await s.get_range(
            "get_daily_summaries", source, start_date, end_date, main_list="data", daily=True
        )

    @tool("Weigh-ins")
    async def get_weigh_ins(start_date: Start, end_date: End = "today") -> Result:
        """Every single weigh-in over a date range, with body fat, water (%), muscle and bone mass where a
        smart scale recorded them. Usually grams; read the units field in the reply."""
        source = "/weight-service/weight/all/{from}/{to}"
        return await s.get_range("get_weigh_ins", source, start_date, end_date, units=WEIGHT_UNITS)

    @tool("Weight by day")
    async def get_weight_range(
        start_date: Start,
        end_date: End = "today",
        include_all: Annotated[bool, Field(description="Include every weigh-in of each day.")] = True,
    ) -> Result:
        """Weight per day over a date range: latest, lowest and highest of each day, the average for the whole
        range, and the nearest weigh-ins before and after it. Usually grams; read the units field."""
        source = "/weight-service/weight/range/{from}/{to}"
        return await s.get_range(
            "get_weight_range",
            source,
            start_date,
            end_date,
            _yes_no(includeAll=include_all),
            main_list="dailyWeightSummaries",
            units=WEIGHT_UNITS,
        )

    @tool("Body Battery")
    async def get_body_battery(
        start_date: Start = "today",
        end_date: End = "today",
        start_time: StartTime = "",
        end_time: EndTime = "",
        resolution_minutes: Resolution = 5,
        chunks: Annotated[
            int,
            Field(
                description="Split each day into this many parts and get only the lowest and highest of each. 0: all.",
                ge=0,
            ),
        ] = 0,
    ) -> Result:
        """Body Battery (Garmin's 0 to 100 energy estimate) for one or more days: amount charged and drained,
        the events that changed it, and the level through each day. The time filter applies to every day.
        For long ranges use a larger resolution_minutes."""
        start, end = parse_clock(start_time, "start_time"), parse_clock(end_time, "end_time")
        source = "/wellness-service/wellness/bodyBattery/reports/daily"
        data, dates, warnings = await s.fetch_range(
            "get_body_battery", source, start_date, end_date, _only_set(chunks=chunks)
        )
        present = has_data(data)
        for day in data if isinstance(data, list) else []:
            if not isinstance(day, dict):
                continue
            samples = take_pairs(
                day, "bodyBatteryValuesArray", day.get("bodyBatteryValueDescriptorDTOList"), "level"
            )
            day["time_series"] = make_series(
                samples, s.tz, unit="0-100", start=start, end=end, resolution=resolution_minutes
            )
            if (note := offset_warning(day, s.tz)) and note not in warnings:
                warnings.append(note)
        return s.reply(source, add_local_times(data, s.tz), dates=dates, present=present, warnings=warnings)

    @tool("Blood oxygen for one day")
    async def get_daily_spo2(date: Day = "today") -> Result:
        """Blood oxygen (SpO2, %) for one day: average, lowest, latest, sleep average, hourly averages and
        single readings, with altitude acclimation. Lists are [time in epoch milliseconds, value] and null
        means no reading. Needs Pulse Ox turned on in the watch."""
        return await s.get_day("/wellness-service/wellness/daily/spo2acclimation/{date}", date)

    @tool("Heart rate through one day")
    async def get_daily_heart_rate(
        date: Day = "today",
        start_time: StartTime = "",
        end_time: EndTime = "",
        resolution_minutes: Resolution = 5,
    ) -> Result:
        """Heart rate (bpm) through one day, with the day's resting, lowest and highest. Use start_time and
        end_time to look at part of the day, such as a meeting or a night. Resting heart rate over many days
        is in get_daily_summaries."""
        start, end = parse_clock(start_time, "start_time"), parse_clock(end_time, "end_time")
        day = s.day(date)
        source = "/wellness-service/wellness/dailyHeartRate"
        data = await s.client.get_json(source, {"date": str(day)})
        if not isinstance(data, dict):
            return s.reply(source, data, dates=(day, day))
        present = has_data(data)
        samples = take_pairs(data, "heartRateValues", data.get("heartRateValueDescriptors"), "heartrate")
        series = make_series(samples, s.tz, unit="bpm", start=start, end=end, resolution=resolution_minutes)
        note = offset_warning(data, s.tz)
        return s.reply(
            source,
            add_local_times(data, s.tz),
            dates=(day, day),
            present=present,
            warnings=[note] if note else [],
            time_series=series,
        )

    # -- Women's health ----------------------------------------------------------------------

    @tool("Menstrual cycle summary")
    async def get_menstrual_cycle_summary(date: Day = "today") -> Result:
        """The menstrual cycle or pregnancy summary that covers one day: cycle day, phase, lengths in days and
        Garmin's predictions. Empty when cycle tracking is not used."""
        return await s.get_day("/periodichealth-service/menstrualcycle/summary/{date}", date)

    @tool("Menstrual cycle day")
    async def get_menstrual_cycle_day(
        date: Day = "today",
        today_date: Annotated[str, Field(description="Day to treat as today. Same forms as date.")] = "today",
        reduced_response: Annotated[bool, Field(description="Ask Garmin for a shorter reply.")] = False,
        skip_baby_movement: Annotated[bool, Field(description="Leave out baby movement entries.")] = False,
        include_analysis: Annotated[bool, Field(description="Include Garmin's cycle analysis.")] = True,
    ) -> Result:
        """What was logged for one day of cycle or pregnancy tracking: flow, symptoms, moods and notes, with
        the cycle summary for that day. Empty when cycle tracking is not used."""
        params = _yes_no(
            reducedResponse=reduced_response, skipbm=skip_baby_movement, includeAnalysis=include_analysis
        )
        params["todayDate"] = str(s.day(today_date))
        return await s.get_day("/periodichealth-service/menstrualcycle/dayview/{date}", date, params=params)

    # -- Profile and status ------------------------------------------------------------------

    @tool("Profile settings")
    async def get_profile_settings() -> Result:
        """The owner's Garmin Connect settings: units, time zone, date format, language and training days.
        Use it to choose which units to answer in."""
        path = "/userprofile-service/userprofile/settings"
        return await s.get(path, path)

    @tool("Connection status")
    async def get_connection_status() -> Result:
        """Check the connection to Garmin: whether the key works, the newest day that has data, and which
        tools are on or off. Use it first when something looks wrong or data looks old. Never shows the
        key."""
        source = "/usersummary-service/v2/dailysummaries"
        disabled = s.settings.disabled_tools
        status: dict[str, Any] = {
            "garmin_key_valid": True,
            "message": "Connected to Garmin.",
            "newest_data_date": None,
            "tools_on": sorted(set(tools) - disabled),
            "tools_off": sorted(disabled),
        }
        warnings: list[str] = []
        today = s.now().date()
        dates = (today - timedelta(days=30), today)
        try:
            await s.client.check_key()
            data = await s.client.get_json(source, {"startDate": str(dates[0]), "endDate": str(dates[1])})
            days = data.get("data") if isinstance(data, dict) else data
            found = [
                str(day["calendarDate"])[:10]
                for day in (days if isinstance(days, list) else [])
                if isinstance(day, dict) and day.get("calendarDate") and has_data(day)
            ]
            status["newest_data_date"] = max(found, default=None)
            if not found:
                warnings.append("No daily summaries in the last 30 days. Check that the watch is syncing.")
        except GarminKeyError as exc:
            status |= {"garmin_key_valid": False, "message": str(exc)}
        except GarminError as exc:
            # The key was not refused, but it could not be confirmed either.
            status |= {"garmin_key_valid": None, "message": str(exc)}
        return s.reply(source, status, dates=dates, present=True, warnings=warnings)

    return tools


def register_tools(mcp: FastMCP, service: GarminService) -> list[str]:
    """Add every tool that is not switched off. A misspelt name in DISABLED_TOOLS stops the server,
    because otherwise a tool the owner meant to switch off would stay on."""
    tools = build_tools(service)
    unknown = service.settings.disabled_tools - set(tools)
    if unknown:
        raise ConfigError(f"DISABLED_TOOLS has {len(unknown)} name(s) that are not tools. See README.md.")
    enabled = [name for name in tools if name not in service.settings.disabled_tools]
    for name in enabled:
        title, function = tools[name]
        mcp.tool(function, name=name, title=title, annotations={"title": title, **READ_ONLY})
    return enabled
