"""Runtime settings, read from environment variables only. Never logged."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional

# Telegram allows A-Z a-z 0-9 _ - and 1-256 chars for the webhook secret token.
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")


DEFAULT_EVENTS_URL = "https://mmdt-events.istarvz.com/"


@dataclass(frozen=True)
class Settings:
    bot_token: str
    webhook_secret: str
    sheet_id: str
    sheet_gid: int
    allowed_group_ids: tuple = ()  # registered private groups; from_env guarantees non-empty
    cache_ttl: float = 60.0  # seconds a snapshot is served without refetching
    stale_max: float = 900.0  # seconds a stale snapshot may be served if refresh fails
    max_body_bytes: int = 64 * 1024
    events_url: str = DEFAULT_EVENTS_URL  # link shown under the points reply
    notification_secret: str = ""  # separate secret for the monthly notification endpoint
    admin_chat_id: Optional[int] = None  # only destination for the aggregate monthly report

    @classmethod
    def from_env(cls) -> "Settings":
        required = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "SHEET_ID", "SHEET_GID",
                    "ALLOWED_GROUP_IDS")
        missing = [name for name in required if not os.environ.get(name, "").strip()]
        if missing:
            # Names only, never values.
            raise RuntimeError("Missing environment variables: " + ", ".join(missing))
        secret = os.environ["TELEGRAM_WEBHOOK_SECRET"].strip()
        if not _SECRET_RE.match(secret):
            raise RuntimeError(
                "TELEGRAM_WEBHOOK_SECRET must be 16-256 characters from A-Z a-z 0-9 _ -"
            )
        try:
            gid = int(os.environ["SHEET_GID"].strip())
        except ValueError as exc:
            raise RuntimeError("SHEET_GID must be an integer") from exc
        events_url = os.environ.get("EVENTS_URL", "").strip() or DEFAULT_EVENTS_URL
        if not events_url.startswith("https://"):
            raise RuntimeError("EVENTS_URL must be an https:// link")
        notification_secret = os.environ.get("MONTHLY_NOTIFICATION_SECRET", "").strip()
        if notification_secret and not _SECRET_RE.match(notification_secret):
            raise RuntimeError(
                "MONTHLY_NOTIFICATION_SECRET must be 16-256 characters from A-Z a-z 0-9 _ -"
            )
        admin_chat_id = os.environ.get("ADMIN_CHAT_ID", "").strip()
        if notification_secret and not admin_chat_id:
            raise RuntimeError("ADMIN_CHAT_ID is required when monthly reports are enabled")
        try:
            parsed_admin_chat_id = int(admin_chat_id) if admin_chat_id else None
        except ValueError as exc:
            raise RuntimeError("ADMIN_CHAT_ID must be an integer") from exc
        if parsed_admin_chat_id == 0:
            raise RuntimeError("ADMIN_CHAT_ID must be a non-zero integer")
        return cls(
            bot_token=os.environ["TELEGRAM_BOT_TOKEN"].strip(),
            webhook_secret=secret,
            sheet_id=os.environ["SHEET_ID"].strip(),
            sheet_gid=gid,
            allowed_group_ids=parse_group_ids(os.environ["ALLOWED_GROUP_IDS"]),
            events_url=events_url,
            notification_secret=notification_secret,
            admin_chat_id=parsed_admin_chat_id,
        )


def parse_group_ids(raw: str) -> tuple:
    """Comma-separated integer chat ids. Any empty or non-integer item fails startup.

    The message never echoes the value.
    """
    parts = [p.strip() for p in raw.split(",")]
    try:
        ids = tuple(int(p) for p in parts)  # int("") raises, so empty items are rejected
    except ValueError as exc:
        raise RuntimeError(
            "ALLOWED_GROUP_IDS must be comma-separated integer chat ids, with no empty items"
        ) from exc
    if not ids or len(set(ids)) != len(ids):
        raise RuntimeError("ALLOWED_GROUP_IDS must be non-empty and contain no duplicates")
    return ids
