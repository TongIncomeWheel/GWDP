"""Logging that cannot leak: no request or reply bodies, no exception text, no tokens or emails."""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback

_SCRUB = (
    (re.compile(r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[email]"),
    (re.compile(r"\beyJ[\w-]*(?:\.[\w-]*)*"), "[token]"),
    (re.compile(r"\b(?:ya29\.|1//|GOCSPX-)[\w.-]+"), "[token]"),
    (re.compile(r"(?i)\b(bearer|apikey)\s+\S+"), r"\1 [hidden]"),
    (re.compile(r"(https?://[^\s?#\"']+)[?#][^\s\"']*"), r"\1?[hidden]"),
)


def scrub(text: str) -> str:
    for pattern, replacement in _SCRUB:
        text = pattern.sub(replacement, text)
    return text


class SafeFormatter(logging.Formatter):
    """One JSON object per line, the form Cloud Logging reads."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": record.levelname,
            "logger": record.name,
            "message": scrub(record.getMessage()),
        }
        if record.exc_info and record.exc_info[0] is not None:
            # The exception's own text may quote data, so only its type and code locations are kept.
            kind, _, tb = record.exc_info
            entry["error"] = kind.__name__
            entry["where"] = [f"{f.name}:{f.lineno}" for f in traceback.extract_tb(tb)[-8:]]
        return json.dumps(entry)


def setup_logging(stream=None) -> None:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(SafeFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    # Libraries that install their own handlers, or that print addresses at INFO.
    for name in list(logging.root.manager.loggerDict):
        logger = logging.getLogger(name)
        if logger.handlers:
            logger.handlers[:] = []
        logger.propagate = True
        if name.partition(".")[0] in ("fastmcp", "mcp", "httpx", "httpx2", "httpcore", "uvicorn", "google"):
            logger.setLevel(logging.NOTSET)
    for name in ("fastmcp", "mcp", "httpx", "httpx2", "httpcore", "httpcore2", "uvicorn", "google"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("garmin_mcp").setLevel(logging.INFO)
