"""Persistent month-level idempotency for aggregate reports."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from google.cloud.firestore_v1.async_transaction import AsyncTransaction, async_transactional
from google.cloud.firestore_v1.async_client import AsyncClient

REPORT_MARKER_TTL = timedelta(days=120)
REPORT_CLAIM_LEASE = timedelta(minutes=5)


@dataclass(frozen=True)
class MonthlyReportClaim:
    status: Literal["claimed", "in_progress", "sent"]
    token: str | None = None


class MonthlyReportStore(Protocol):
    async def claim_monthly_report(self, month: str) -> MonthlyReportClaim: ...

    async def complete_monthly_report(self, month: str, token: str) -> bool: ...

    async def release_monthly_report(self, month: str, token: str) -> None: ...

    def close(self) -> None: ...


class FirestoreMonthlyReportStore:
    def __init__(self, client: AsyncClient | None = None):
        self._client = client or AsyncClient()

    async def claim_monthly_report(self, month: str) -> MonthlyReportClaim:
        now = datetime.now(timezone.utc)
        token = uuid.uuid4().hex
        ref = self._client.collection("monthly_reports").document(month)

        @async_transactional
        async def claim(transaction: AsyncTransaction) -> MonthlyReportClaim:
            snapshot = await ref.get(transaction=transaction)
            if snapshot.exists:
                record = snapshot.to_dict() or {}
                if record.get("status") != "pending":
                    return MonthlyReportClaim("sent")
                lease_expires_at = record.get("lease_expires_at")
                if lease_expires_at is None or lease_expires_at > now:
                    return MonthlyReportClaim("in_progress")
            transaction.set(ref, {
                "status": "pending",
                "claim_token": token,
                "lease_expires_at": now + REPORT_CLAIM_LEASE,
                "expires_at": now + REPORT_MARKER_TTL,
            })
            return MonthlyReportClaim("claimed", token)

        return await claim(self._client.transaction())

    async def complete_monthly_report(self, month: str, token: str) -> bool:
        ref = self._client.collection("monthly_reports").document(month)

        @async_transactional
        async def complete(transaction: AsyncTransaction) -> bool:
            snapshot = await ref.get(transaction=transaction)
            record = snapshot.to_dict() or {}
            if snapshot.exists and record.get("status") == "pending" and (
                record.get("claim_token") == token
            ):
                transaction.set(ref, {
                    "status": "sent",
                    "sent_at": datetime.now(timezone.utc),
                    "claim_token": None,
                    "lease_expires_at": None,
                }, merge=True)
                return True
            return False

        return await complete(self._client.transaction())

    async def release_monthly_report(self, month: str, token: str) -> None:
        ref = self._client.collection("monthly_reports").document(month)

        @async_transactional
        async def release(transaction: AsyncTransaction) -> None:
            snapshot = await ref.get(transaction=transaction)
            record = snapshot.to_dict() or {}
            if snapshot.exists and record.get("status") == "pending" and (
                record.get("claim_token") == token
            ):
                transaction.delete(ref)

        await release(self._client.transaction())

    def close(self) -> None:
        self._client.close()
