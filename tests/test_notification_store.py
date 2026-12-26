import asyncio
from datetime import datetime, timedelta, timezone

from notification_store import (
    REPORT_CLAIM_LEASE,
    REPORT_MARKER_TTL,
    FirestoreMonthlyReportStore,
)


class Snapshot:
    def __init__(self, data):
        self._data = data
        self.exists = bool(data)

    def to_dict(self):
        return self._data


class Document:
    def __init__(self, data):
        self.data = data

    async def get(self, transaction=None):
        return Snapshot(self.data)


class Collection:
    def __init__(self):
        self.documents = {}

    def document(self, key):
        return self.documents.setdefault(key, Document({}))


class FakeFirestore:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, Collection())

    def transaction(self):
        return FakeTransaction()

    def close(self):
        pass


class FakeTransaction:
    def __init__(self):
        self._max_attempts = 1
        self._read_only = False
        self._id = None
        self.in_progress = False
        self._writes = []

    def _clean_up(self):
        self._writes = []
        self._id = None

    async def _begin(self, retry_id=None):
        self._id = b"fake-transaction"
        self.in_progress = True

    def set(self, ref, data, merge=False):
        self._writes.append(("set", ref, data, merge))

    def delete(self, ref):
        self._writes.append(("delete", ref, None, False))

    async def _commit(self):
        for operation, ref, data, merge in self._writes:
            if operation == "delete":
                ref.data.clear()
            elif merge:
                ref.data.update(data)
            else:
                ref.data = dict(data)
        self.in_progress = False
        self._clean_up()

    async def _rollback(self):
        self.in_progress = False
        self._clean_up()


def run(coro):
    return asyncio.run(coro)


def test_monthly_report_claim_recovers_expired_lease_and_is_idempotent():
    client = FakeFirestore()
    store = FirestoreMonthlyReportStore(client)
    first = run(store.claim_monthly_report("2026-12"))
    assert first.status == "claimed"
    assert first.token
    assert run(store.claim_monthly_report("2026-12")).status == "in_progress"
    records = client.collection("monthly_reports").documents
    record = records["2026-12"].data
    assert record["status"] == "pending"
    assert "claim_token" in record
    assert (record["expires_at"] - datetime.now(timezone.utc)).total_seconds() <= (
        REPORT_MARKER_TTL.total_seconds()
    )
    assert (record["lease_expires_at"] - datetime.now(timezone.utc)).total_seconds() <= (
        REPORT_CLAIM_LEASE.total_seconds()
    )

    record["lease_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    recovered = run(store.claim_monthly_report("2026-12"))
    assert recovered.status == "claimed"
    assert recovered.token != first.token

    run(store.release_monthly_report("2026-12", first.token))
    assert run(store.claim_monthly_report("2026-12")).status == "in_progress"
    assert run(store.complete_monthly_report("2026-12", recovered.token))
    assert records["2026-12"].data["status"] == "sent"
    assert not run(store.complete_monthly_report("2026-12", first.token))
    assert run(store.claim_monthly_report("2026-12")).status == "sent"
