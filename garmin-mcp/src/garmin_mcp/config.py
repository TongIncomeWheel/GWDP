"""All settings. Everything comes from environment variables; nothing secret has a default."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

GARMIN_BASE_URL = "https://personal.connectapi.garmin.com"

# The most days a single tool call may cover.
MAX_CALL_DAYS = 366

# Longest range per request, in days, inclusive. Garmin documents the ones for sleep, hydration, steps,
# stress, daily summaries, weigh-ins and Body Battery. The others come from another developer's live tests
# (see DECISIONS.md). Override with
# GARMIN_RANGE_LIMITS, for example {"get_daily_steps": 14}.
RANGE_LIMITS: dict[str, int] = {
    "get_wellness_activity_summaries": 366,
    "get_weight_goals": 366,
    "get_hrv_daily_summaries": 366,
    "get_vo2_max": 366,
    "get_sleep_summaries": 31,
    "get_daily_hydration": 31,
    "get_daily_steps": 28,
    "get_daily_stress": 28,
    "get_daily_summaries": 365,
    "get_weigh_ins": 364,
    "get_weight_range": 366,
    "get_body_battery": 31,
}

# Where an MCP client may be sent after sign-in. The six Google entries are the ones in Google's
# "OAuth 2.1 implementation guide" for Connected Apps (developers.google.com/connected-apps/mcp/oauth).
# Gemini registers all six at once and fails if any one is refused.
DEFAULT_REDIRECT_URIS: tuple[str, ...] = (
    "https://oauth-redirect.googleusercontent.com/r/*",
    "https://oauth-redirect.googleusercontent.com/a/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
    "https://oauth-redirect-test.googleusercontent.com/r/*",
    "https://oauth-redirect-test.googleusercontent.com/a/*",
    "https://claude.ai/api/mcp/auth_callback",
)

_EMAIL = re.compile(r"[^@\s,*]+@[^@\s,*]+\.[^@\s,*]+")


class ConfigError(Exception):
    """A setting is missing or unsafe. The message never contains the setting's value."""


def _csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value in ("", "0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise ConfigError(f"{name} must be true or false")


def parse_emails(value: str | None) -> frozenset[str]:
    emails = [item.lower() for item in _csv(value)]
    if any(not _EMAIL.fullmatch(item) for item in emails):
        raise ConfigError("ALLOWED_EMAILS has an entry that is not a plain email address")
    return frozenset(emails)


def check_redirect_uris(uris: list[str]) -> tuple[str, ...]:
    """Refuse patterns that would let sign-in codes go to a host we did not name exactly."""
    if not uris:
        raise ConfigError("ALLOWED_REDIRECT_URIS is empty")
    for uri in uris:
        parsed = urlparse(uri)
        host = parsed.netloc
        if parsed.scheme != "https" or not host or re.search(r"[*?\[\]@]", host):
            raise ConfigError("Every redirect address must be https with an exact host name")
        wildcards = re.findall(r"[*?\[]", parsed.path)
        if wildcards and (wildcards != ["*"] or not re.fullmatch(r"/[^*]+\*", parsed.path)):
            raise ConfigError("A redirect address may only use one * and only at the end of a path")
        if parsed.query or parsed.fragment:
            raise ConfigError("A redirect address may not have a query or fragment")
    return tuple(uris)


@dataclass(frozen=True)
class SyncSettings:
    sheet_id: str
    scheduler_email: str
    audience: str
    days: int = 3
    resolution_minutes: int = 5
    include_womens_health: bool = False


@dataclass(frozen=True)
class Settings:
    # repr=False keeps secrets and email addresses out of any accidental print or traceback.
    garmin_api_key: str = field(repr=False)
    google_client_id: str = field(repr=False)
    google_client_secret: str = field(repr=False)
    jwt_signing_key: str = field(repr=False)
    storage_encryption_key: str = field(repr=False)
    base_url: str
    allowed_emails: frozenset[str] = field(repr=False)
    allowed_redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS
    timezone: str = "Asia/Singapore"
    disabled_tools: frozenset[str] = frozenset()
    range_limits: Mapping[str, int] = field(default_factory=lambda: dict(RANGE_LIMITS))
    firestore_project: str | None = None
    firestore_database: str = "garmin-mcp"
    sync: SyncSettings | None = None
    # Not read from the environment, so a bad setting can never send the Garmin key elsewhere.
    garmin_base_url: str = GARMIN_BASE_URL
    min_request_interval: float = 1.0

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def need(name: str, minimum: int = 1) -> str:
            value = env.get(name, "").strip()
            if len(value) < minimum:
                raise ConfigError(f"{name} is missing or too short")
            return value

        base_url = need("BASE_URL").rstrip("/")
        parsed = urlparse(base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.path or parsed.query:
            raise ConfigError("BASE_URL must look like https://host with nothing after it")

        timezone = env.get("TIMEZONE", "").strip() or "Asia/Singapore"
        try:
            ZoneInfo(timezone)
        except Exception as exc:
            raise ConfigError("TIMEZONE is not a known time zone name") from exc

        limits = dict(RANGE_LIMITS)
        if raw := env.get("GARMIN_RANGE_LIMITS", "").strip():
            try:
                override = json.loads(raw)
            except ValueError as exc:
                raise ConfigError("GARMIN_RANGE_LIMITS is not valid JSON") from exc
            if not isinstance(override, dict) or any(
                key not in limits or type(value) is not int or not 1 <= value <= MAX_CALL_DAYS
                for key, value in override.items()
            ):
                raise ConfigError("GARMIN_RANGE_LIMITS has an unknown tool or a value outside 1-366")
            limits.update(override)

        sync = None
        if _flag(env, "SYNC_ENABLED"):
            try:
                days = int(env.get("SYNC_DAYS", "3"))
                resolution = int(env.get("SYNC_RESOLUTION_MINUTES", "5"))
            except ValueError as exc:
                raise ConfigError("SYNC_DAYS and SYNC_RESOLUTION_MINUTES must be whole numbers") from exc
            if not 1 <= days <= 28 or not 1 <= resolution <= 240:
                raise ConfigError("SYNC_DAYS must be 1-28 and SYNC_RESOLUTION_MINUTES 1-240")
            sheet_id = need("SYNC_SHEET_ID")
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", sheet_id):
                raise ConfigError("SYNC_SHEET_ID must be only the ID part of the Sheet's address")
            sync = SyncSettings(
                sheet_id=sheet_id,
                scheduler_email=need("SYNC_SCHEDULER_EMAIL").lower(),
                audience=f"{base_url}/sync",
                days=days,
                resolution_minutes=resolution,
                include_womens_health=_flag(env, "SYNC_INCLUDE_WOMENS_HEALTH"),
            )

        redirects = _csv(env.get("ALLOWED_REDIRECT_URIS")) or list(DEFAULT_REDIRECT_URIS)
        return cls(
            garmin_api_key=need("GARMIN_API_KEY"),
            google_client_id=need("GOOGLE_CLIENT_ID"),
            google_client_secret=need("GOOGLE_CLIENT_SECRET"),
            jwt_signing_key=need("JWT_SIGNING_KEY", 32),
            storage_encryption_key=need("STORAGE_ENCRYPTION_KEY", 32),
            base_url=base_url,
            allowed_emails=parse_emails(env.get("ALLOWED_EMAILS")),
            allowed_redirect_uris=check_redirect_uris(redirects),
            timezone=timezone,
            disabled_tools=frozenset(_csv(env.get("DISABLED_TOOLS"))),
            range_limits=limits,
            firestore_project=env.get("FIRESTORE_PROJECT", "").strip() or None,
            firestore_database=env.get("FIRESTORE_DATABASE", "").strip() or "garmin-mcp",
            sync=sync,
        )
