import io
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fake_garmin import TEST_KEY, Clock, FakeGarmin
from fastmcp import Client, FastMCP

from garmin_mcp.config import Settings
from garmin_mcp.garmin_client import GarminClient
from garmin_mcp.logs import setup_logging
from garmin_mcp.tools import GarminService, register_tools

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 1, 15, 4, 0, tzinfo=UTC)  # noon in Singapore


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def make_settings(**changes):
    values = {
        "garmin_api_key": TEST_KEY,
        "google_client_id": "test-client.apps.googleusercontent.com",
        "google_client_secret": "test-client-secret",
        "jwt_signing_key": "j" * 40,
        "storage_encryption_key": "s" * 40,
        "base_url": "https://garmin.example.test",
        "allowed_emails": frozenset({"owner@example.com"}),
        "min_request_interval": 0,
    }
    return Settings(**(values | changes))


@pytest.fixture
def garmin():
    return FakeGarmin()


@pytest.fixture
def call(garmin):
    """Call a tool through a real in-memory MCP client."""

    async def run(name, _settings=None, _now=NOW, _raise=True, **arguments):
        settings = make_settings(**(_settings or {}))
        clock = Clock()
        client = GarminClient(
            TEST_KEY,
            transport=httpx.MockTransport(garmin),
            min_interval=0,
            monotonic=clock,
            sleep=clock.sleep,
        )
        mcp = FastMCP("test", mask_error_details=True)
        register_tools(mcp, GarminService(client, settings, now=lambda: _now))
        async with Client(mcp) as session:
            result = await session.call_tool(name, arguments, raise_on_error=_raise)
        return result.structured_content if _raise else result

    return run


@pytest.fixture
def written():
    before = {
        name: (logging.getLogger(name).level, logging.getLogger(name).disabled)
        for name in (None, "fastmcp", "mcp", "uvicorn", "uvicorn.access", "garmin_mcp")
    }
    handlers = logging.getLogger().handlers[:]
    stream = io.StringIO()
    setup_logging(stream)
    yield stream
    logging.getLogger().handlers[:] = handlers
    for name, (level, disabled) in before.items():
        logging.getLogger(name).setLevel(level)
        logging.getLogger(name).disabled = disabled
