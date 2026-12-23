"""Call each Garmin endpoint once and print statuses and field names. Never prints a value.

The Garmin key is read from standard input: python -m garmin_mcp.smoke < key
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from typing import Any

import httpx

from .config import RANGE_LIMITS, Settings
from .garmin_client import GarminClient, GarminError, GarminKeyError
from .tools import GarminService, build_tools

WEEK = {"start_date": "today-6", "end_date": "today"}
ACTIVITY_TOOLS = ("get_activity", "get_activity_workouts", "get_activity_file")
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}")


class _Recorder(httpx.AsyncHTTPTransport):
    """Remembers the HTTP status of the last reply, and nothing else."""

    status: int | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.status = None
        response = await super().handle_async_request(request)
        self.status = response.status_code
        return response


def field_names(data: Any, depth: int = 2) -> list[str]:
    """Names only. A key that does not look like a field name could be a value, so it is left out."""
    names: set[str] = set()
    if isinstance(data, list):
        for item in data[:50]:
            names.update(field_names(item, depth))
    elif isinstance(data, dict) and depth:
        for key, value in data.items():
            if _FIELD_NAME.fullmatch(str(key)):
                names.add(key)
            names.update(field_names(value, depth - 1))
    return sorted(names)


async def run(key: str, settings: Settings | None = None) -> int:
    settings = settings or Settings(
        garmin_api_key=key,
        google_client_id="",
        google_client_secret="",
        jwt_signing_key="",
        storage_encryption_key="",
        base_url="",
        allowed_emails=frozenset(),
    )
    recorder = _Recorder()
    client = GarminClient(
        key,
        base_url=settings.garmin_base_url,
        transport=recorder,
        min_interval=settings.min_request_interval,
    )
    tools = build_tools(GarminService(client, settings))
    problems = 0
    activity_id: int | None = None
    # Activities first, because three endpoints need an activity ID.
    names = sorted((name for name in tools if name != "get_connection_status"), key=_order)
    try:
        for name in names:
            arguments: dict[str, Any] = dict(WEEK) if name in RANGE_LIMITS else {}
            if name == "search_activities":
                arguments = {"limit": 1}
            if name in ACTIVITY_TOOLS:
                if activity_id is None:
                    print(f"{name:34} ---  skipped: no activity was found to test with")
                    continue
                arguments = {"activity_id": activity_id}
            recorder.status = None
            try:
                # The function under the tool's error wrapper, so the reason stays visible here.
                result = await tools[name][1].__wrapped__(**arguments)  # type: ignore[attr-defined]
            except GarminKeyError:
                print(f"{name:34} {recorder.status or '---'}  FAILED: Garmin refused the API key. Stopping.")
                return 1
            except GarminError as exc:
                problems += 1
                if recorder.status is None and problems == 1 and name == names[0]:
                    print("Garmin could not be reached at all. Stopping.")
                    return 1
                print(f"{name:34} {exc.status or recorder.status or '---'}  FAILED")
                continue
            except Exception as exc:
                problems += 1
                print(f"{name:34} {recorder.status or '---'}  FAILED: {type(exc).__name__}")
                continue
            data = result["data"]
            if name == "search_activities" and isinstance(data, list) and data:
                found = data[0].get("activityId") if isinstance(data[0], dict) else None
                activity_id = found if isinstance(found, int) else None
            print(f"{name:34} {recorder.status}  {'data' if result['has_data'] else 'no data recorded'}")
            if fields := field_names(data):
                shown = ", ".join(fields[:40]) + (f" and {len(fields) - 40} more" if len(fields) > 40 else "")
                print(f"    fields: {shown}")
    finally:
        await client.aclose()
    print(f"\n{problems} endpoint(s) failed." if problems else "\nNo endpoint failed.")
    return 1 if problems else 0


def _order(name: str) -> tuple[int, str]:
    return (0 if name == "search_activities" else 1 if name in ACTIVITY_TOOLS else 2, name)


async def token_only(key: str, **client_options: Any) -> int:
    """Only ask for a token. smoke_test.sh runs this on Cloud Run, which Garmin may treat differently."""
    client = GarminClient(key, **client_options)
    try:
        await client.check_key()
    except GarminError as exc:
        print(f"garmin token: FAILED ({exc.status or 'not reached'})")
        return 1
    finally:
        await client.aclose()
    print("garmin token: ok")
    return 0


def main() -> None:
    logging.disable(logging.CRITICAL)  # the lines printed here say enough
    if sys.argv[1:] == ["--token-only"]:
        sys.exit(asyncio.run(token_only(os.environ["GARMIN_API_KEY"].strip())))
    key = sys.stdin.read().strip()
    if not key:
        sys.exit("No Garmin key was given on standard input.")
    sys.exit(asyncio.run(run(key)))


if __name__ == "__main__":
    main()
