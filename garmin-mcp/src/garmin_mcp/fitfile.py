"""Safe reading of an activity's FIT file. Nothing is ever written to disk."""

from __future__ import annotations

import io
import math
import zipfile
import zlib
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from garmin_fit_sdk import Decoder, Stream

from .garmin_client import GarminError

MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_FIT_BYTES = 10 * 1024 * 1024
MAX_ZIP_ENTRIES = 20
MAX_PER_TYPE = 300

# Shown in full. Every other message type is still counted in message_counts.
SUMMARY_TYPES = (
    "file_id", "activity", "session", "lap", "split", "split_summary", "set", "workout",
    "workout_step", "sport", "zones_target", "time_in_zone", "device_info", "user_profile",
)  # fmt: skip
_LAST_VALUE = ("distance", "accumulated_power", "position_lat", "position_long", "total_cycles")
_SEMICIRCLES = 180 / 2**31


def extract_fit(blob: bytes) -> bytes:
    """Take the one FIT file out of Garmin's ZIP, with limits on size and number of entries."""
    if blob[8:12] == b".FIT":
        return blob
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise GarminError("The activity file has too many parts to open safely.")
            fits = [entry for entry in entries if entry.filename.lower().endswith(".fit")]
            if not fits:
                raise GarminError("Garmin's download has no FIT file. This activity may not have one.")
            entry = fits[0]
            # The declared size can lie, so the read itself is limited too.
            if entry.file_size > MAX_FIT_BYTES:
                raise GarminError("The FIT file is too large to open safely.")
            with archive.open(entry) as handle:
                data = handle.read(MAX_FIT_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError, OSError):
        raise GarminError("Garmin's activity download is damaged or not a ZIP file.") from None
    if len(data) > MAX_FIT_BYTES:
        raise GarminError("The FIT file is too large to open safely.")
    return data


def _clean(value: Any, tz: ZoneInfo) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(tz).isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _clean(v, tz) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(v, tz) for v in value]
    if isinstance(value, bytes | bytearray):
        return bytes(value).hex()
    return value if isinstance(value, str | int | bool | None) else str(value)


def _message(raw: dict[Any, Any], tz: ZoneInfo) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key)
        # Positions come in the FIT unit "semicircles". Degrees are what people and maps use.
        if name.endswith(("_lat", "_long")) and isinstance(value, int):
            out[f"{name}_degrees"] = round(value * _SEMICIRCLES, 6)
        else:
            out[f"field_{name}" if name.isdigit() else name] = _clean(value, tz)
    return out


def _downsample(records: list[dict[Any, Any]], every: int, tz: ZoneInfo) -> list[dict[str, Any]]:
    groups: dict[int, list[dict[Any, Any]]] = {}
    first = next((r["timestamp"] for r in records if isinstance(r.get("timestamp"), datetime)), None)
    if first is None:
        return []
    for record in records:
        if isinstance(record.get("timestamp"), datetime):
            groups.setdefault(int((record["timestamp"] - first).total_seconds()) // every, []).append(record)
    rows = []
    for _, group in sorted(groups.items()):
        row: dict[Any, Any] = {"timestamp": group[0]["timestamp"]}
        for key in dict.fromkeys(k for record in group for k in record if k != "timestamp"):
            values = [record[key] for record in group if record.get(key) is not None]
            numeric = all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)
            if not values:
                row[key] = None
            elif numeric and key not in _LAST_VALUE and len(values) > 1:
                row[key] = round(sum(values) / len(values), 3)
            else:
                row[key] = values[-1]
        rows.append({**_message(row, tz), "samples": len(group)})
    return rows


def parse_fit(
    blob: bytes, tz: ZoneInfo, *, include_records: bool, every_seconds: int, max_records: int
) -> tuple[dict[str, Any], list[str]]:
    fit = extract_fit(blob)
    warnings: list[str] = []
    try:
        messages, errors = Decoder(Stream.from_byte_array(bytearray(fit))).read()
    except Exception:
        raise GarminError("The FIT file could not be read.") from None
    if errors:
        warnings.append("The FIT file is damaged or incomplete. What could be read is shown.")
    named = {str(key).removesuffix("_mesgs"): value for key, value in messages.items()}
    if not named:
        raise GarminError("The FIT file could not be read.")
    summary: dict[str, Any] = {}
    for kind in SUMMARY_TYPES:
        items = named.get(kind)
        if not items:
            continue
        if len(items) > MAX_PER_TYPE:
            warnings.append(f"Only the first {MAX_PER_TYPE} of {len(items)} '{kind}' entries are shown.")
        summary[kind] = [_message(item, tz) for item in items[:MAX_PER_TYPE]]
    data: dict[str, Any] = {
        "summary": summary,
        "message_counts": {
            (f"message_{kind}" if kind.isdigit() else kind): len(items) for kind, items in named.items()
        },
    }
    if include_records:
        rows = _downsample(named.get("record", []), every_seconds, tz)
        if len(rows) > max_records:
            warnings.append(
                f"Only the first {max_records} of {len(rows)} record rows are shown. "
                "Use a larger record_interval_seconds to see the whole activity."
            )
        data["records"] = rows[:max_records]
        data["records_method"] = (
            f"Each row covers {every_seconds} seconds from its timestamp. Numbers are averages, except "
            "distance, position and running totals, which are the last value in the period."
        )
    return data, warnings
