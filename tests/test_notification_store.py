import asyncio
from datetime import datetime, timedelta, timezone

from google.api_core.exceptions import AlreadyExists

from notification_store import (
    NOTIFICATION_MARKER_TTL,
    PRIVATE_CHAT_TTL,
    FirestoreNotificationStore,
)


class Snapshot:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


class Document:
    def __init__(self, data):
        self.data = data

    async def set(self, value):
        self.data.update(value)

    async def get(self):
        return Snapshot(self.data)

    async def create(self, value):
        if self.data:
            raise AlreadyExists("already claimed")
        self.data.update(value)

    def to_dict(self):
        return self.data


class Query:
    def __init__(self, collection, field, expected, limit):
        self.collection = collection
        self.field = field
        self.expected = expected
        self.max_results = limit

    def limit(self, count):
        self.max_results = count
        return self

    async def get(self):
        matches = [
            document for document in self.collection.documents.values()
            if document.data.get(self.field) == self.expected
        ]
        return matches[:self.max_results]


class Collection:
    def __init__(self):
        self.documents = {}

    def document(self, key):
        return self.documents.setdefault(key, Document({}))

    def where(self, field, operator, expected):
        assert operator == "=="
        return Query(self, field, expected, 100)


class FakeFirestore:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, Collection())

    def close(self):
        pass


def run(coro):
    return asyncio.run(coro)


def test_private_chat_mapping_is_normalized_bound_to_user_and_expires():
    client = FakeFirestore()
    store = FirestoreNotificationStore(client)
    run(store.remember_private_chat("@Member_Fake", 44, 987))

    assert run(store.get_private_chat("member_fake")) == (44, 987)
    record = next(iter(client.collection("private_chats").documents.values())).data
    assert record["telegram_user_id"] == 987
    assert record["username_hash"] != "member_fake"
    assert record["expires_at"] - record["updated_at"] == PRIVATE_CHAT_TTL

    record["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert run(store.get_private_chat("member_fake")) is None


def test_username_change_replaces_old_mapping_and_ambiguous_mapping_is_skipped():
    client = FakeFirestore()
    store = FirestoreNotificationStore(client)
    run(store.remember_private_chat("old_name", 44, 987))
    run(store.remember_private_chat("new_name", 44, 987))

    assert run(store.get_private_chat("old_name")) is None
    assert run(store.get_private_chat("new_name")) == (44, 987)

    run(store.remember_private_chat("new_name", 55, 654))
    assert run(store.get_private_chat("new_name")) is None
    records = list(client.collection("private_chats").documents.values())
    records[0].data["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert run(store.get_private_chat("new_name")) == (55, 654)


def test_monthly_claim_is_atomic_and_scoped_to_month():
    store = FirestoreNotificationStore(FakeFirestore())
    assert run(store.claim_monthly_notification(987, "2026-12"))
    assert not run(store.claim_monthly_notification(987, "2026-12"))
    assert run(store.claim_monthly_notification(987, "2027-01"))

    records = store._client.collection("monthly_notifications").documents.values()
    record = next(iter(records)).data
    assert record["expires_at"] - datetime.now(timezone.utc) <= NOTIFICATION_MARKER_TTL
