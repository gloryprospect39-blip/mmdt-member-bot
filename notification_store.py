"""Persistent private-chat routing and monthly notification idempotency."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Protocol

from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1.async_client import AsyncClient

from sheets import normalize_username

PRIVATE_CHAT_TTL = timedelta(days=90)
NOTIFICATION_MARKER_TTL = timedelta(days=120)


class NotificationStore(Protocol):
    async def remember_private_chat(
        self, username: str, chat_id: int, telegram_user_id: int
    ) -> None: ...

    async def get_private_chat(self, username: str) -> tuple[int, int] | None: ...

    async def claim_monthly_notification(self, telegram_user_id: int, month: str) -> bool: ...

    def close(self) -> None: ...


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class FirestoreNotificationStore:
    def __init__(self, client: AsyncClient | None = None):
        self._client = client or AsyncClient()

    async def remember_private_chat(
        self, username: str, chat_id: int, telegram_user_id: int
    ) -> None:
        name = normalize_username(username)
        if not name:
            return
        now = datetime.now(timezone.utc)
        await self._client.collection("private_chats").document(
            _key(str(telegram_user_id))
        ).set({
            "chat_id": chat_id,
            "telegram_user_id": telegram_user_id,
            "username_hash": _key(name),
            "updated_at": now,
            "expires_at": now + PRIVATE_CHAT_TTL,
        })

    async def get_private_chat(self, username: str) -> tuple[int, int] | None:
        name = normalize_username(username)
        if not name:
            return None
        matches = await self._client.collection("private_chats").where(
            "username_hash", "==", _key(name)
        ).limit(2).get()
        now = datetime.now(timezone.utc)
        active = []
        for snapshot in matches:
            record = snapshot.to_dict()
            expires_at = record.get("expires_at") if record else None
            if record and expires_at is not None and expires_at > now:
                active.append(record)
        if len(active) != 1:
            return None
        record = active[0]
        telegram_user_id = record.get("telegram_user_id")
        if not isinstance(telegram_user_id, int):
            return None
        chat_id = record.get("chat_id")
        if not isinstance(chat_id, int):
            return None
        return chat_id, telegram_user_id

    async def claim_monthly_notification(self, telegram_user_id: int, month: str) -> bool:
        expires_at = datetime.now(timezone.utc) + NOTIFICATION_MARKER_TTL
        ref = self._client.collection("monthly_notifications").document(
            _key(f"{month}:{telegram_user_id}")
        )
        try:
            await ref.create({"month": month, "expires_at": expires_at})
        except AlreadyExists:
            return False
        return True

    def close(self) -> None:
        self._client.close()
