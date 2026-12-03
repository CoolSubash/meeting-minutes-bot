"""Structured application logs.

Each call writes one log record whose message is the event name and whose fields land in
Application Insights as customDimensions on the `traces` table, linked to the current request.
Never pass emails, passwords or transcript text: users are referred to by a short hash.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("minutes_bot.events")


def user_ref(user_id: str | None) -> str:
    """Short, non-reversible reference to a user (user ids are already SHA-256 hashes)."""
    return user_id[:12] if user_id else "anonymous"


def log_event(name: str, level: int = logging.INFO, **fields) -> None:
    clean = {key: value for key, value in fields.items()
             if isinstance(value, (str, int, float, bool))}
    logger.log(level, name, extra={"event": name, **clean})
