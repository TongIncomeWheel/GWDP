"""Client for Garmin's official Personal API: token handling, throttling, retries, range splitting.

Read-only: the only request that is not a GET is the token exchange.
Nothing in this file logs a response body, a token, or the API key, and no error message contains one.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import math
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .config import GARMIN_BASE_URL, MAX_CALL_DAYS

log = logging.getLogger("garmin_mcp.client")

TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"  # noqa: S105 - a URL path
BAD_KEY = "Garmin key is invalid or expired. Create a new one."
# Since December 2026 many developers report that Garmin answers 5xx here to some cloud servers only.
CLOUD_REFUSED = (
    "Garmin did not give this server a sign-in token (status {status}). The key may be fine: Garmin has been "
    "reported to do this to some cloud servers. See 'Garmin refuses the server' in README.md."
)
TOKEN_LIFETIME = 24 * 3600
RENEW_MARGIN = 3600
MAX_RETRIES = 3
MAX_WAIT = 60.0
MAX_JSON_BYTES = 30 * 1024 * 1024

Params = Mapping[str, Any]


class GarminError(Exception):
    """A problem the user can read. Messages are written here, never copied from Garmin."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GarminKeyError(GarminError):
    """The API key itself was refused."""


@dataclass(frozen=True)
class _Token:
    value: str
    expires_at: float


@dataclass
class RangeResult:
    data: Any
    requests: int
    warnings: list[str]


def _jwt_claims(token: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]*", token, re.ASCII):
        return None
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, binascii.Error):
        return None
    return claims if isinstance(claims, dict) else None


def parse_token_body(body: bytes) -> tuple[str, float | None]:
    """Return (jwt, expiry or None). Accepts plain text, a quoted string, or a JSON object."""
    try:
        text = body.decode("utf-8").strip()
    except UnicodeDecodeError:
        text = ""
    if text[:1] in ("{", '"'):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            names = ("access_token", "accessToken", "token", "jwt")
            parsed = next((parsed[n] for n in names if isinstance(parsed.get(n), str)), None)
        text = parsed.strip() if isinstance(parsed, str) else ""
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    claims = _jwt_claims(text)
    if claims is None:
        raise GarminError("Garmin's sign-in reply was not in a form this server understands.")
    exp = claims.get("exp")
    valid = isinstance(exp, int | float) and not isinstance(exp, bool) and math.isfinite(exp)
    return text, float(exp) if valid else None


def _retry_after(response: httpx.Response, now: float) -> float | None:
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - now)


def split_range(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    """Cut an inclusive date range into inclusive pieces of at most max_days."""
    pieces = []
    while start <= end:
        stop = min(end, start + timedelta(days=max_days - 1))
        pieces.append((start, stop))
        start = stop + timedelta(days=1)
    return pieces


def _merge_lists(parts: list[list[Any]]) -> list[Any]:
    """Join lists. An item Garmin repeated in a later piece is kept once."""
    merged: list[Any] = []
    seen: set[str] = set()
    for part in parts:
        keys = [json.dumps(item, sort_keys=True) for item in part]
        merged.extend(item for item, key in zip(part, keys, strict=True) if key not in seen)
        seen.update(keys)
    return merged


def merge_pieces(pieces: list[tuple[date, date, Any]]) -> tuple[Any, list[str]]:
    """Merge the replies for consecutive pieces of one range without losing any field."""
    filled = [piece for piece in pieces if piece[2] is not None]
    if not filled:
        return None, []
    if len(filled) == 1:
        return filled[0][2], []
    values = [value for _, _, value in filled]
    if all(isinstance(value, list) for value in values):
        return _merge_lists(values), []
    if not all(isinstance(value, dict) for value in values):
        return [{"from": str(a), "to": str(b), "value": value} for a, b, value in filled], [
            "Garmin's replies had different shapes, so they are listed per period."
        ]

    merged: dict[str, Any] = {}
    differing: list[str] = []
    for key in dict.fromkeys(key for value in values for key in value):
        present = [value[key] for value in values if value.get(key) is not None]
        if not present:
            merged[key] = None
        elif all(isinstance(item, list) for item in present):
            merged[key] = _merge_lists(present)
        elif all(item == present[0] for item in present):
            merged[key] = present[0]
        else:
            differing.append(key)
    if not differing:
        return merged, []
    merged["per_period"] = [
        {"from": str(a), "to": str(b), **{key: value.get(key) for key in differing}} for a, b, value in filled
    ]
    return merged, [
        "Garmin works these out per request, so they cannot be combined and are listed "
        f"under per_period: {', '.join(differing)}."
    ]


class GarminClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = GARMIN_BASE_URL,
        min_interval: float = 1.0,
        transport: httpx.AsyncBaseTransport | None = None,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._api_key = api_key
        self._min_interval = min_interval
        self._now, self._monotonic, self._sleep = now, monotonic, sleep
        # Redirects are not followed, so a token can never be sent to another host.
        self._http = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            headers={"User-Agent": "garmin-mcp/1.0"},
        )
        self._token: _Token | None = None
        self._token_lock = asyncio.Lock()
        self._gate = asyncio.Lock()
        self._next_slot = float("-inf")

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- sending ---------------------------------------------------------------------------

    async def _wait_for_slot(self) -> None:
        async with self._gate:
            while (delay := self._next_slot - self._monotonic()) > 0:
                await self._sleep(delay)
            self._next_slot = self._monotonic() + self._min_interval

    def _hold_off(self, seconds: float) -> None:
        """Make every caller wait, not only the one that was told to slow down."""
        self._next_slot = max(self._next_slot, self._monotonic() + seconds)

    async def _once(
        self, method: str, path: str, headers: dict[str, str], params: Params | None, max_bytes: int
    ) -> httpx.Response:
        """Send one request and read at most max_bytes of the (decompressed) reply."""
        await self._wait_for_slot()
        request = self._http.build_request(method, path, headers=headers, params=params)
        response = await self._http.send(request, stream=True)
        try:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    raise GarminError("Garmin's reply was larger than this server's safety limit.")
        finally:
            await response.aclose()
        plain = {k: v for k, v in response.headers.items() if k != "content-encoding"}
        return httpx.Response(response.status_code, headers=plain, content=bytes(body))

    async def _send(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        params: Params | None = None,
        max_bytes: int = MAX_JSON_BYTES,
    ) -> httpx.Response:
        """Send with retries for 429, 5xx and network errors."""
        for attempt in range(MAX_RETRIES + 1):
            last = attempt == MAX_RETRIES
            wait = 2.0**attempt + random.random()  # noqa: S311 - jitter, not security
            try:
                response = await self._once(method, path, headers, params, max_bytes)
            except httpx.HTTPError as exc:
                log.warning("garmin request failed: %s", type(exc).__name__)
                if last:
                    raise GarminError("Could not reach Garmin. Try again in a few minutes.") from None
                await self._sleep(wait)
                continue
            status = response.status_code
            if status != 429 and status < 500:
                return response
            log.warning("garmin replied with status %d (try %d)", status, attempt + 1)
            asked = _retry_after(response, self._now())
            wait = max(wait, asked or 0.0)
            if status == 429 or asked is not None:
                self._hold_off(min(wait, MAX_WAIT))
            if last or wait > MAX_WAIT:
                hint = f" Try again in about {math.ceil(asked)} seconds." if asked else " Try again later."
                reason = (
                    "Garmin is limiting how often this server may ask."
                    if status == 429
                    else f"Garmin has a problem on its side (status {status})."
                )
                raise GarminError(reason + hint, status=status)
            await self._sleep(wait)
        raise AssertionError("unreachable")

    # -- token -----------------------------------------------------------------------------

    def _fresh(self, token: _Token | None) -> bool:
        return token is not None and token.expires_at - self._now() >= RENEW_MARGIN

    async def _get_token(self, refused: _Token | None = None) -> _Token:
        """Return a usable token. Only one renewal runs at a time; other callers wait for it."""
        token = self._token
        if token is not None and token is not refused and self._fresh(token):
            return token
        async with self._token_lock:
            token = self._token
            if token is not None and token is not refused and self._fresh(token):
                return token  # another caller renewed it while we waited
            self._token = None
            self._token = await self._exchange()
            return self._token

    async def _exchange(self) -> _Token:
        try:
            response = await self._send(
                "POST", TOKEN_PATH, {"Authorization": f"ApiKey {self._api_key}", "Accept": "*/*"}
            )
        except GarminError as exc:
            if exc.status and exc.status >= 500:
                raise GarminError(CLOUD_REFUSED.format(status=exc.status), status=exc.status) from None
            raise
        if response.status_code in (401, 403):
            raise GarminKeyError(BAD_KEY, status=response.status_code)
        if response.status_code != 200:
            raise GarminError(
                f"Garmin sign-in failed (status {response.status_code}).", status=response.status_code
            )
        value, expiry = parse_token_body(response.content)
        now = self._now()
        limit = now + TOKEN_LIFETIME
        return _Token(value, min(expiry, limit) if expiry is not None else limit)

    async def check_key(self) -> None:
        """Exchange the key for a new token now. Raises GarminKeyError if Garmin refuses it."""
        async with self._token_lock:
            self._token = await self._exchange()

    # -- data ------------------------------------------------------------------------------

    async def _get(
        self, path: str, params: Params | None, accept: str, max_bytes: int = MAX_JSON_BYTES
    ) -> httpx.Response:
        token = await self._get_token()
        for attempt in range(2):
            headers = {"Authorization": f"Bearer {token.value}", "Accept": accept}
            response = await self._send("GET", path, headers, params, max_bytes)
            if response.status_code != 401:
                break
            if attempt == 0:
                token = await self._get_token(refused=token)
        status = response.status_code
        if status in (200, 204):
            return response
        messages = {
            400: "Garmin refused the request (400). The dates or options may be outside what it accepts.",
            401: "Garmin refused the sign-in token twice (401).",
            403: "Garmin does not allow this key to read this data (403).",
            404: "Garmin has nothing at this address (404). Check the activity ID or date.",
        }
        raise GarminError(
            messages.get(status, f"Garmin gave an unexpected reply (status {status})."), status=status
        )

    async def get_json(self, path: str, params: Params | None = None) -> Any:
        """GET one endpoint. None means Garmin had no data (204 or an empty body)."""
        response = await self._get(path, params, "application/json")
        if response.status_code == 204 or not response.content.strip():
            return None
        try:
            return json.loads(response.content, parse_constant=lambda _: None)
        except ValueError:
            raise GarminError("Garmin's reply was not valid JSON.") from None

    async def get_bytes(self, path: str, max_bytes: int) -> bytes | None:
        response = await self._get(path, None, "application/zip, application/octet-stream, */*", max_bytes)
        return None if response.status_code == 204 or not response.content else response.content

    async def get_range(
        self,
        build: Callable[[date, date], tuple[str, Params | None]],
        start: date,
        end: date,
        max_days: int,
    ) -> RangeResult:
        """GET a date range, splitting it when it is longer than Garmin accepts."""
        if end < start:
            raise GarminError("The end date is before the start date.")
        if (end - start).days + 1 > MAX_CALL_DAYS:
            raise GarminError(f"Ask for at most {MAX_CALL_DAYS} days at a time.")
        pieces = []
        for a, b in split_range(start, end, max_days):
            path, params = build(a, b)
            pieces.append((a, b, await self.get_json(path, params)))
        data, warnings = merge_pieces(pieces)
        return RangeResult(data, len(pieces), warnings)


def to_datetime(value: Any) -> datetime | None:
    """Read any of Garmin's time forms as UTC: epoch ms, ISO text, or {"date": ISO text}."""
    if isinstance(value, dict):
        value = value.get("date")
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, int | float):
            return datetime.fromtimestamp(value / 1000, UTC)
        parsed = datetime.fromisoformat(str(value))
    except (ValueError, OverflowError, OSError):
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
