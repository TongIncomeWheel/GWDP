"""Optional: copy recent days into one Google Sheet. Off unless SYNC_ENABLED is true.

This is the only place where health data is stored, and the only place that writes anything.
Garmin is still only read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import google.auth
import httpx
import requests
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .config import SyncSettings
from .tools import GarminService, build_tools

log = logging.getLogger("garmin_mcp.sync")

SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"

# None leaves a cell as it is (the source could not be read). "" empties it (Garmin has no data).
Cell = str | int | float | None
Row = dict[str, Cell]

# Column name -> (where the number is in Garmin's reply, what to divide by).
Columns = dict[str, tuple[str, float]]
GRAMS = 1000
DAILY_SOURCES: dict[str, tuple[str, str, Columns]] = {
    # tool: (field holding the list, field holding the day, columns)
    "get_daily_summaries": (
        "data",
        "calendarDate",
        {
            "Steps": ("movement.steps.value", 1),
            "Distance (m)": ("movement.steps.distanceInMeters", 1),
            "Floors climbed": ("movement.floorsAscended.value", 1),
            "Calories total (kcal)": ("calories.burnedTotal", 1),
            "Calories active (kcal)": ("calories.burnedActive", 1),
            "Moderate intensity (min)": ("intensityMinutes.moderate", 1),
            "Vigorous intensity (min)": ("intensityMinutes.vigorous", 1),
            "Resting heart rate (bpm)": ("heartRate.restingValue", 1),
            "Lowest heart rate (bpm)": ("heartRate.minValue", 1),
            "Highest heart rate (bpm)": ("heartRate.maxValue", 1),
            "Stress average (0-100)": ("stress.avgLevel", 1),
            "Stress highest (0-100)": ("stress.maxLevel", 1),
            "Body Battery charged": ("bodyBattery.chargedValue", 1),
            "Body Battery drained": ("bodyBattery.drainedValue", 1),
            "Body Battery highest": ("bodyBattery.maxValue", 1),
            "Body Battery lowest": ("bodyBattery.minValue", 1),
            "Blood oxygen average (%)": ("pulseOx.avgValue", 1),
            "Blood oxygen lowest (%)": ("pulseOx.minValue", 1),
            "Breathing average (per min)": ("respiration.avgValue", 1),
            "Water (ml)": ("hydration.consumedInFractionalMl", 1),
        },
    ),
    "get_sleep_summaries": (
        "",
        "calendarDate",
        {
            "Sleep (min)": ("sleepTimeSeconds", 60),
            "Deep sleep (min)": ("deepSleepSeconds", 60),
            "Light sleep (min)": ("lightSleepSeconds", 60),
            "REM sleep (min)": ("remSleepSeconds", 60),
            "Awake (min)": ("awakeSleepSeconds", 60),
            "Naps (min)": ("napTimeSeconds", 60),
            "Sleep score": ("sleepScores.overall.value", 1),
            "Sleep heart rate (bpm)": ("avgHeartRate", 1),
        },
    ),
    "get_hrv_daily_summaries": (
        "hrvSummaries",
        "calendarDate",
        {
            "HRV last night (ms)": ("lastNightAvg", 1),
            "HRV weekly average (ms)": ("weeklyAvg", 1),
            "HRV status": ("status", 1),
        },
    ),
    "get_weight_range": (
        "dailyWeightSummaries",
        "summaryDate",
        {
            "Weight (kg)": ("latestWeight.weight", GRAMS),
            "Body fat (%)": ("latestWeight.bodyFat", 1),
        },
    ),
    "get_vo2_max": (
        "",
        "generic.calendarDate",
        {"VO2 max": ("generic.vo2MaxPreciseValue", 1)},
    ),
}
DAILY = ["Date", *(name for _, _, columns in DAILY_SOURCES.values() for name in columns)]
INTRADAY = ["Time", "Heart rate (bpm)", "Heart rate lowest", "Heart rate highest", "Body Battery (0-100)"]
SYNC_LOG = ["Started", "Result", "First day", "Last day", "Rows added", "Rows updated", "Could not read"]
WOMENS_HEALTH: Columns = {
    "Day in cycle": ("daySummary.dayInCycle", 1),
    "Phase number": ("daySummary.currentPhase", 1),
    "Period length (days)": ("daySummary.periodLength", 1),
    "Predicted cycle length (days)": ("daySummary.predictedCycleLength", 1),
    "Flow": ("dayLog.flow", 1),
}


def dig(value: Any, path: str) -> Any:
    for part in path.split(".") if path else []:
        value = value.get(part) if isinstance(value, dict) else None
    return value


def cell(value: Any, divide_by: float) -> Cell:
    if value is None or isinstance(value, bool | dict | list):
        return ""
    if isinstance(value, int | float):
        # None of these figures can be below zero. Garmin uses negative codes for "not measured".
        if value < 0:
            return ""
        if divide_by == GRAMS and value < 1000:
            divide_by = 1  # already kilograms: see WEIGHT_UNITS in tools.py
        return round(value / divide_by, 2) if isinstance(value, float) or divide_by != 1 else value
    return str(value)[:200]


# -- Google Sheets -------------------------------------------------------------------------------


class SheetError(Exception):
    """The message never holds the reply, the sheet's ID or a value."""


def _google_token() -> Callable[[], str]:
    credentials, _ = google.auth.default(scopes=[SCOPE])

    def token() -> str:
        if not credentials.valid:
            credentials.refresh(GoogleRequest())
        return credentials.token

    return token


def column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


class Sheet:
    def __init__(
        self,
        sheet_id: str,
        *,
        token: Callable[[], str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = f"{SHEETS}/{sheet_id}"
        self._token = token
        self._http = httpx.AsyncClient(timeout=30, transport=transport, follow_redirects=False)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            if self._token is None:
                self._token = await asyncio.to_thread(_google_token)
            token = await asyncio.to_thread(self._token)
        except Exception as exc:
            raise SheetError(f"no Google token for the Sheet ({type(exc).__name__})") from None
        headers = {"authorization": f"Bearer {token}"}
        for wait in (2, 8, None):
            try:
                reply = await self._http.request(method, self.url + path, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                raise SheetError(f"Google Sheets could not be reached ({type(exc).__name__})") from None
            # Only "too many" and "unavailable": Google did not carry these out, so repeating is safe.
            if reply.status_code not in (429, 503) or wait is None:
                break
            await asyncio.sleep(wait)
        if reply.status_code != 200:
            raise SheetError(f"Google Sheets answered {reply.status_code}")
        return reply.json()

    async def _values(self, a1: str, dimension: str) -> list[str]:
        reply = await self._call("GET", f"/values/{a1}", params={"majorDimension": dimension})
        return [str(value).strip() for value in (reply.get("values") or [[]])[0]]

    async def upsert(self, tab: str, columns: list[str], rows: list[Row]) -> tuple[int, int]:
        """Write rows, matched on the first column. Returns (added, updated).

        Columns are found by their heading, so the owner may move them or add their own.
        """
        meta = await self._call(
            "GET", "", params={"fields": "sheets.properties(sheetId,title,gridProperties)"}
        )
        found = {s["properties"]["title"]: s["properties"] for s in meta.get("sheets", [])}
        if tab not in found:
            grid = {"rowCount": 1000, "columnCount": len(columns), "frozenRowCount": 1}
            made = await self._call(
                "POST",
                ":batchUpdate",
                json={"requests": [{"addSheet": {"properties": {"title": tab, "gridProperties": grid}}}]},
            )
            found[tab] = made["replies"][0]["addSheet"]["properties"]
        properties = found[tab]

        header = await self._values(f"'{tab}'!1:1", "ROWS")
        new_columns = [name for name in columns if name not in header]
        header += new_columns
        key = columns[0]
        letter = column_letter(header.index(key))
        keys = [] if key in new_columns else await self._values(f"'{tab}'!{letter}2:{letter}", "COLUMNS")
        where: dict[str, int] = {}
        for number, value in enumerate(keys, start=2):
            where.setdefault(value, number)

        added = updated = 0
        next_row = len(keys) + 2
        data = [{"range": f"'{tab}'!A1", "values": [header]}] if new_columns else []
        for row in rows:
            name = str(row[key])
            if name in where:
                updated += 1
            else:
                where[name] = next_row
                next_row += 1
                added += 1
            # null tells Sheets to leave that cell alone.
            data.append(
                {"range": f"'{tab}'!A{where[name]}", "values": [[row.get(title) for title in header]]}
            )

        grow = []
        grid = properties["gridProperties"]
        for dimension, have, need in (
            ("ROWS", grid["rowCount"], next_row - 1),
            ("COLUMNS", grid["columnCount"], len(header)),
        ):
            if need > have:
                extra = need - have + (1000 if dimension == "ROWS" else 0)
                grow.append(
                    {
                        "appendDimension": {
                            "sheetId": properties["sheetId"],
                            "dimension": dimension,
                            "length": extra,
                        }
                    }
                )
        if grow:
            await self._call("POST", ":batchUpdate", json={"requests": grow})
        if data:
            # RAW: text is stored as text and can never run as a formula.
            await self._call("POST", "/values:batchUpdate", json={"valueInputOption": "RAW", "data": data})
        return added, updated


# -- the sync itself -----------------------------------------------------------------------------


class Syncer:
    def __init__(self, service: GarminService, settings: SyncSettings, sheet: Sheet) -> None:
        self.service, self.settings, self.sheet = service, settings, sheet
        self.tools = build_tools(service)
        self.failed: list[str] = []

    async def _read(self, tool: str, **arguments: Any) -> Any:
        """The tool's data, or None when it is switched off or could not be read."""
        if tool in self.service.settings.disabled_tools:
            return None
        try:
            result = await self.tools[tool][1](**arguments)
        except Exception:  # already logged, without details, by the tool itself
            self.failed.append(tool)
            return None
        return {"data": result["data"], "time_series": result.get("time_series")}

    async def daily(self, days: list[str]) -> list[Row]:
        rows: dict[str, Row] = {day: {"Date": day} for day in days}
        for tool, (list_field, day_field, columns) in DAILY_SOURCES.items():
            reply = await self._read(tool, start_date=days[0], end_date=days[-1])
            if reply is None:
                continue
            for row in rows.values():
                row.update(dict.fromkeys(columns, ""))
            entries = dig(reply["data"], list_field)
            for entry in entries if isinstance(entries, list) else []:
                day = str(dig(entry, day_field) or "")[:10]
                if day in rows:
                    rows[day].update({name: cell(dig(entry, p), by) for name, (p, by) in columns.items()})
        return list(rows.values())

    async def intraday(self, days: list[str]) -> list[Row]:
        rows: dict[str, Row] = {}
        every = self.settings.resolution_minutes

        def add(series: Any, names: list[str]) -> None:
            for at, *values in (series or {}).get("rows", []):
                moment = at[:16].replace("T", " ")
                row = rows.setdefault(moment, {"Time": moment})
                row.update({name: cell(value, 1) for name, value in zip(names, values, strict=False)})

        for day in days:
            reply = await self._read("get_daily_heart_rate", date=day, resolution_minutes=every)
            series = reply and reply["time_series"]
            if every == 1:  # single readings, so lowest and highest would only repeat them
                add(series, INTRADAY[1:2])
            else:
                add(series, INTRADAY[1:4])
        reply = await self._read(
            "get_body_battery", start_date=days[0], end_date=days[-1], resolution_minutes=every
        )
        entries = reply and reply["data"]
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                add(entry.get("time_series"), INTRADAY[4:5])
        return [rows[moment] for moment in sorted(rows)]

    async def womens_health(self, days: list[str]) -> list[Row]:
        rows: list[Row] = []
        for day in days:
            reply = await self._read("get_menstrual_cycle_day", date=day)
            if reply is not None:
                found = {n: cell(dig(reply["data"], p), by) for n, (p, by) in WOMENS_HEALTH.items()}
                rows.append({"Date": day, **found})
        return rows

    async def run(self) -> dict[str, Any]:
        self.failed = []
        started = self.service.now()
        first = started.date() - timedelta(days=self.settings.days - 1)
        days = [str(first + timedelta(days=n)) for n in range(self.settings.days)]
        added = updated = 0
        tabs = [("Daily", DAILY, await self.daily(days)), ("Intraday", INTRADAY, await self.intraday(days))]
        if self.settings.include_womens_health:
            tabs.append(("Womens Health", ["Date", *WOMENS_HEALTH], await self.womens_health(days)))
        failed = sorted(set(self.failed))
        result = "partly done" if failed else "ok"
        for tab, columns, rows in tabs:
            more, changed = await self.sheet.upsert(tab, columns, rows)
            added, updated = added + more, updated + changed
        entry = [started.strftime("%Y-%m-%d %H:%M:%S"), result, days[0], days[-1], added, updated]
        await self.sheet.upsert(
            "Sync Log", SYNC_LOG, [dict(zip(SYNC_LOG, [*entry, ", ".join(failed)], strict=True))]
        )
        return {"result": result, "rows_added": added, "rows_updated": updated, "could_not_read": failed}


# -- the /sync route -----------------------------------------------------------------------------


def is_scheduler(token: str, settings: SyncSettings, google_request: Any = None) -> bool:
    """True only for a token signed by Google, made for this address, for our own scheduler account."""
    try:
        if google_request is None:
            with requests.Session() as session:
                claims = id_token.verify_oauth2_token(token, GoogleRequest(session), settings.audience)
        else:
            claims = id_token.verify_oauth2_token(token, google_request, settings.audience)
    except Exception:
        return False
    return claims.get("email_verified") is True and claims.get("email") == settings.scheduler_email


def sync_route(
    syncer: Syncer, settings: SyncSettings, google_request: Any = None
) -> Callable[[Request], Awaitable[Response]]:
    lock = asyncio.Lock()

    async def sync(request: Request) -> Response:
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        if kind.lower() != "bearer" or not await asyncio.to_thread(
            is_scheduler, token.strip(), settings, google_request
        ):
            log.warning("sync refused: not our scheduler")
            return JSONResponse({"error": "not allowed"}, 401)
        if lock.locked():
            return JSONResponse({"result": "already running"})
        async with lock:
            try:
                outcome = await syncer.run()
            except SheetError as exc:
                log.error("sync failed: %s", exc)
                return JSONResponse({"error": "the Sheet could not be updated"}, 502)
        log.info(
            "sync %s: %d added, %d updated, %d sources unread",
            outcome["result"],
            outcome["rows_added"],
            outcome["rows_updated"],
            len(outcome["could_not_read"]),
        )
        return JSONResponse(outcome)

    return sync
