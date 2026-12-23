"""A pretend Garmin server used by every test. It holds no real data."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

TEST_KEY = "test-garmin-key-not-real"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"


def make_jwt(exp: float | None, serial: int = 0) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    claims: dict[str, Any] = {"n": serial}
    if exp is not None:
        claims["exp"] = int(exp)
    return f"{part({'alg': 'none'})}.{part(claims)}.c2ln"


class FakeGarmin:
    """Callable for httpx.MockTransport. Enforces auth, and counts every request."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self.now = now
        self.routes: dict[str, Any] = {}
        self.prefixes: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []
        self.token_calls = 0
        self.token_reply: Callable[[str], httpx.Response] | None = None
        self.lifetime = 24 * 3600.0
        self.valid: set[str] = set()
        self.limits: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == TOKEN_PATH:
            assert request.method == "POST"
            self.token_calls += 1
            if request.headers.get("authorization") != f"ApiKey {TEST_KEY}":
                return httpx.Response(401)
            token = make_jwt(self.now() + self.lifetime, self.token_calls)
            self.valid = {token}
            return self.token_reply(token) if self.token_reply else httpx.Response(200, text=token)
        assert request.method == "GET", "only GET is allowed for data"
        if request.headers.get("authorization", "").removeprefix("Bearer ") not in self.valid:
            return httpx.Response(401, json={})
        reply = self.routes.get(path)
        if reply is None:
            reply = next((r for p, r in self.prefixes.items() if path.startswith(p)), None)
        if reply is None:
            return httpx.Response(404, json={})
        if callable(reply):
            reply = reply(request)
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    @property
    def data_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path != TOKEN_PATH]


def asked_dates(request: httpx.Request) -> tuple[date, date]:
    """The date range in a request, from the path or the query."""
    query = request.url.params
    if "startDate" in query:
        return date.fromisoformat(query["startDate"]), date.fromisoformat(query["endDate"])
    a, b = request.url.path.split("/")[-2:]
    return date.fromisoformat(a), date.fromisoformat(b)


class Clock:
    """Time that only moves when something sleeps."""

    def __init__(self, start: float = 1_767_853_800.0) -> None:
        self.t = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
