"""Turns Garmin's replies into something easy to read, without dropping or inventing anything."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .garmin_client import GarminError, to_datetime

# Fields that are present even on a day with no readings, so they do not count as data.
_LABELS = re.compile(
    r"^(userProfile(PK|Pk|Id)|userId|uuid|calendarDate|date|summaryDate|start(Date|Timestamp\w*)|"
    r"end(Date|Timestamp\w*)|from|until|to|\w*Descriptor(s|\w*List)|source|deviceId|"
    r"day(Start|End)Time|mealDate|createTimeStamp|lastSevenDays\w*|\w*ThresholdValue)$"
)


def has_data(value: Any) -> bool:
    """True when there is at least one real value. Zero counts as real; null and false do not."""
    if isinstance(value, dict):
        return any(has_data(item) for key, item in value.items() if not _LABELS.match(key))
    if isinstance(value, list):
        # A time series is a list of [time, value] pairs. The time alone is not a reading.
        if value and all(isinstance(item, list) for item in value):
            return any(has_data(item[1:]) for item in value)
        return any(has_data(item) for item in value)
    return value is not None and value is not False and value != ""


# -- dates and times ---------------------------------------------------------------------------


def parse_day(text: str, today: date) -> date:
    text = text.strip().lower()
    if text == "today":
        return today
    if text == "yesterday":
        return today - timedelta(days=1)
    if match := re.fullmatch(r"today-(\d{1,5})", text):
        return today - timedelta(days=int(match[1]))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text, re.ASCII):
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    raise GarminError("Dates must be YYYY-MM-DD, 'today', 'yesterday' or 'today-N' (N days ago).")


def parse_clock(text: str, name: str) -> int | None:
    """HH:MM as minutes after midnight. Empty means no limit; 24:00 means the end of the day."""
    text = text.strip()
    if not text:
        return None
    if text == "24:00":
        return 24 * 60
    if match := re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text, re.ASCII):
        return int(match[1]) * 60 + int(match[2])
    raise GarminError(f"{name} must be a 24-hour time such as 07:30.")


def _in_window(moment: datetime, start: int | None, end: int | None) -> bool:
    minute = moment.hour * 60 + moment.minute
    low, high = start or 0, 24 * 60 if end is None else end
    if low <= high:
        return low <= minute < high
    return minute >= low or minute < high  # a window that runs past midnight


def add_local_times(value: Any, tz: ZoneInfo) -> Any:
    """Next to every epoch-millisecond time, add the same time as readable text.

    GMT fields are real instants, shown in tz. Garmin's 'Local' fields are the watch's wall clock
    written as if it were UTC, so they are shown with no offset.
    """
    if isinstance(value, list):
        return [add_local_times(item, tz) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        out[key] = add_local_times(item, tz)
        if type(item) is int and item > 10**11 and (match := re.search(r"Timestamp(GMT|Gmt|Local)$", key)):
            moment = to_datetime(item)
            if moment is None:
                continue
            if match[1] == "Local":
                out[f"{key}_iso"] = moment.replace(tzinfo=None).isoformat()
            else:
                out[f"{key}_in_time_zone"] = moment.astimezone(tz).isoformat()
    return out


# -- time series -------------------------------------------------------------------------------

Sample = tuple[datetime, float | None]


def _column(descriptors: Any, word: str, fallback: int) -> int:
    """Garmin sends a list saying which column is which. Use it when it makes sense."""
    for item in descriptors if isinstance(descriptors, list) else []:
        if not isinstance(item, dict):
            continue
        index = next((v for k, v in item.items() if k.lower().endswith("index")), None)
        key = next((v for k, v in item.items() if k.lower().endswith("key")), None)
        if type(index) is int and 0 <= index < 20 and isinstance(key, str) and word in key.lower():
            return index
    return fallback


def take_series(
    holder: dict[str, Any], key: str, read: Callable[[Any], tuple[Any, Any]], known: set[str] | int
) -> list[Sample]:
    """Read the raw list at holder[key] as samples.

    The raw list is removed, because the time series replaces it, but only when every row was
    understood in full. Otherwise it stays, so nothing Garmin sent is lost.
    """
    rows = holder.get(key)
    if not isinstance(rows, list):
        return []
    samples: list[Sample] = []
    complete = True
    for row in rows:
        try:
            at, value = read(row)
        except (KeyError, IndexError, TypeError):
            complete = False
            continue
        moment = to_datetime(at)
        extra = len(row) > known if isinstance(known, int) else not set(row) <= known
        if moment is None or extra or not (value is None or _is_number(value)):
            complete = False
        if moment is not None:
            samples.append((moment, value if _is_number(value) else None))
    if complete:
        del holder[key]
    return samples


def take_pairs(holder: dict[str, Any], key: str, descriptors: Any, word: str) -> list[Sample]:
    at, column = _column(descriptors, "timestamp", 0), _column(descriptors, word, 1)
    return take_series(holder, key, lambda row: (row[at], row[column]), 2)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def make_series(
    samples: Iterable[Sample],
    tz: ZoneInfo,
    *,
    unit: str,
    start: int | None,
    end: int | None,
    resolution: int,
) -> dict[str, Any]:
    """Filter by local time of day, then list every reading or average into buckets."""
    local = sorted(
        ((moment.astimezone(tz), value) for moment, value in samples), key=lambda sample: sample[0]
    )
    local = [sample for sample in local if _in_window(sample[0], start, end)]
    readings = sum(value is not None for _, value in local)
    result: dict[str, Any] = {"unit": unit, "resolution_minutes": resolution}
    if resolution == 1:
        result["method"] = "Every entry Garmin sent, not averaged. null means the watch had no reading."
        result["columns"] = ["time", "value"]
        result["rows"] = [[moment.isoformat(), value] for moment, value in local]
    else:
        buckets: dict[datetime, list[float | None]] = {}
        for moment, value in local:
            # Counted in real minutes from local midnight, so it also works where clocks change.
            midnight = datetime.combine(moment.date(), time(), tz).astimezone(UTC)
            step = int((moment.astimezone(UTC) - midnight).total_seconds() // 60) // resolution
            key = (midnight + timedelta(minutes=step * resolution)).astimezone(tz)
            buckets.setdefault(key, []).append(value)
        result["method"] = (
            f"Each row covers {resolution} minutes from its time. average, min and max use real readings "
            "only. Entries where the watch had no reading are left out of them and counted in no_reading. "
            "null means there was no reading in that period. Periods Garmin sent nothing for are not listed."
        )
        result["columns"] = ["time", "average", "min", "max", "readings", "no_reading"]
        rows = result["rows"] = []
        for key, values in buckets.items():
            real = [value for value in values if value is not None]
            stats = [round(sum(real) / len(real), 1), min(real), max(real)] if real else [None] * 3
            rows.append([key.isoformat(), *stats, len(real), len(values) - len(real)])
    result["readings"], result["no_reading"] = readings, len(local) - readings
    return result


def offset_warning(day: dict[str, Any], tz: ZoneInfo) -> str | None:
    """Say so when the watch was in another time zone that day, for example while travelling."""
    gmt, wall = to_datetime(day.get("startTimestampGMT")), to_datetime(day.get("startTimestampLocal"))
    if gmt is None or wall is None:
        return None
    watch = wall - gmt
    ours = gmt.astimezone(tz).utcoffset()
    if watch == ours or abs(watch) > timedelta(hours=15):
        return None
    hours = watch.total_seconds() / 3600
    return (
        f"The watch was at UTC{hours:+g} when this day began. Times are shown in {tz.key}, so they do not "
        "match the watch's clock."
    )


def missing_days(data: Any, start: date, end: date) -> list[str]:
    """Days in the range that have no entry, for replies that list one entry per day."""
    found = set()
    for item in data if isinstance(data, list) else []:
        text = next((item[k] for k in ("calendarDate", "date") if isinstance(item.get(k), str)), None)
        if text:
            found.add(text[:10])
    if not found:
        return []
    days = ((start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1))
    return [day for day in days if day not in found]
