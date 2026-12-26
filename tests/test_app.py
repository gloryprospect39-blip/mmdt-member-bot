import json
import pathlib
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.testclient import TestClient
from telegram.error import Forbidden, RetryAfter

import app as app_module
from config import DEFAULT_EVENTS_URL, Settings
from notification_store import MonthlyReportClaim

SECRET = "test-secret-0123456789"
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": SECRET, "Content-Type": "application/json"}


class FakeApplication:
    def __init__(self):
        self.bot = None
        self.bot_data = {}
        self.processed = []
        self.initialized = self.shut_down = False

    def add_handler(self, *a, **k): pass
    def add_error_handler(self, *a, **k): pass

    async def initialize(self): self.initialized = True
    async def shutdown(self): self.shut_down = True

    async def process_update(self, update):
        self.processed.append(update.update_id)


class FakeMonthlyReportStore:
    def __init__(self):
        self.pending = {}
        self.sent = set()

    async def claim_monthly_report(self, month):
        if month in self.sent:
            return MonthlyReportClaim("sent")
        if month in self.pending:
            return MonthlyReportClaim("in_progress")
        token = f"token-{month}"
        self.pending[month] = token
        return MonthlyReportClaim("claimed", token)

    async def complete_monthly_report(self, month, token):
        if self.pending.get(month) == token:
            del self.pending[month]
            self.sent.add(month)
            return True
        return False

    async def release_monthly_report(self, month, token):
        if self.pending.get(month) == token:
            del self.pending[month]

    def close(self):
        pass


def update_json(update_id=1):
    return {"update_id": update_id,
            "message": {"message_id": 1, "date": 0, "chat": {"id": 5, "type": "private"},
                        "text": "hello"}}


@pytest.fixture
def parts():
    settings = Settings(bot_token="1:fake", webhook_secret=SECRET, sheet_id="S", sheet_gid=1,
                        max_body_bytes=2048)
    fake = FakeApplication()
    asgi = app_module.create_app(settings, application=fake, directory=object())
    with TestClient(asgi) as client:
        yield client, fake


def post(client, body=None, headers=HEADERS):
    data = json.dumps(body if body is not None else update_json()) if not isinstance(body, bytes) else body
    return client.post("/telegram", content=data, headers=headers)


def test_lifespan_initializes_and_shuts_down():
    fake = FakeApplication()
    settings = Settings("1:fake", SECRET, "S", 1)
    with TestClient(app_module.create_app(settings, application=fake, directory=object())):
        assert fake.initialized
    assert fake.shut_down


@pytest.mark.parametrize("headers", [
    {"Content-Type": "application/json"},
    {**HEADERS, "X-Telegram-Bot-Api-Secret-Token": "wrong"},
    {**HEADERS, "X-Telegram-Bot-Api-Secret-Token": ""},
    {**HEADERS, "X-Telegram-Bot-Api-Secret-Token": SECRET + "x"},
])
def test_403_without_correct_secret_header_and_nothing_processed(parts, headers):
    client, fake = parts
    assert post(client, headers=headers).status_code == 403
    assert fake.processed == []


def test_403_comes_before_parsing_the_body(parts):
    client, fake = parts
    r = client.post("/telegram", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 403  # not 400: the body was never looked at


def test_valid_update_is_processed_before_200(parts):
    client, fake = parts
    r = post(client, update_json(7))
    assert r.status_code == 200 and fake.processed == [7]


def test_duplicate_update_id_processed_once(parts):
    client, fake = parts
    assert post(client, update_json(9)).status_code == 200
    assert post(client, update_json(9)).status_code == 200
    assert post(client, update_json(10)).status_code == 200
    assert fake.processed == [9, 10]


def test_oversized_body_is_413(parts):
    client, fake = parts
    big = update_json()
    big["message"]["text"] = "x" * 5000
    assert post(client, big).status_code == 413
    assert fake.processed == []


def test_bad_content_type_and_bad_json(parts):
    client, fake = parts
    assert post(client, headers={**HEADERS, "Content-Type": "text/plain"}).status_code == 415
    assert post(client, b"{not json").status_code == 400
    assert post(client, b"[]").status_code == 400
    assert fake.processed == []


def test_handler_failure_still_returns_200(parts):
    client, fake = parts

    async def boom(update):
        raise RuntimeError("boom")

    fake.process_update = boom
    assert post(client, update_json(11)).status_code == 200


def test_monthly_report_is_aggregate_only_and_admin_only():
    secret = "notification-secret-012345"
    settings = Settings(
        bot_token="1:fake",
        webhook_secret=SECRET,
        sheet_id="S",
        sheet_gid=1,
        notification_secret=secret,
        admin_chat_id=-10042,
    )
    fake = FakeApplication()
    fake.bot = Mock()
    fake.bot.send_message = AsyncMock()
    directory = Mock()
    directory.count_low_points = AsyncMock(return_value=2)
    store = FakeMonthlyReportStore()

    with TestClient(app_module.create_app(
        settings, application=fake, directory=directory, monthly_report_store=store
    )) as client:
        forbidden = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": "wrong"
        })
        assert forbidden.status_code == 403

        result = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": secret
        })

    assert result.status_code == 200
    assert result.json()["status"] == "sent"
    assert "low_points" not in result.json()
    fake.bot.send_message.assert_awaited_once()
    args = fake.bot.send_message.await_args.kwargs
    assert args["chat_id"] == -10042
    assert args["text"].endswith("2 members have fewer than 3 points.")
    assert "alice_fake" not in args["text"] and "nobody_here" not in args["text"]
    directory.count_low_points.assert_awaited_once_with(3.0)


def test_monthly_report_retry_does_not_resend():
    secret = "notification-secret-012345"
    settings = Settings("1:fake", SECRET, "S", 1, notification_secret=secret,
                        admin_chat_id=42)
    fake = FakeApplication()
    fake.bot = Mock()
    fake.bot.send_message = AsyncMock()
    directory = Mock()
    directory.count_low_points = AsyncMock(side_effect=[1, 7])
    store = FakeMonthlyReportStore()

    with TestClient(app_module.create_app(
        settings, application=fake, directory=directory, monthly_report_store=store
    )) as client:
        result = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": secret
        })
        retry = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": secret
        })

    assert result.status_code == 200
    assert result.json()["status"] == "sent"
    assert retry.json()["status"] == "already_sent"
    assert result.json()["month"] == retry.json()["month"]
    assert "low_points" not in retry.json()
    assert retry.status_code == 200
    directory.count_low_points.assert_awaited_once_with(3.0)
    fake.bot.send_message.assert_awaited_once()


def test_monthly_report_in_progress_is_retryable_without_recounting():
    secret = "notification-secret-012345"
    settings = Settings("1:fake", SECRET, "S", 1, notification_secret=secret,
                        admin_chat_id=42)
    fake = FakeApplication()
    directory = Mock()
    directory.count_low_points = AsyncMock()

    class BusyStore(FakeMonthlyReportStore):
        async def claim_monthly_report(self, month):
            return MonthlyReportClaim("in_progress")

    with TestClient(app_module.create_app(
        settings, application=fake, directory=directory, monthly_report_store=BusyStore()
    )) as client:
        result = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": secret
        })

    assert result.status_code == 503
    assert result.json()["status"] == "in_progress"
    directory.count_low_points.assert_not_awaited()


def test_monthly_report_not_configured_returns_503():
    settings = Settings("1:fake", SECRET, "S", 1)
    fake = FakeApplication()
    with TestClient(app_module.create_app(settings, application=fake, directory=object())) as client:
        result = client.post("/notifications/monthly")
    assert result.status_code == 503


def test_monthly_report_sheet_failure_returns_503():
    secret = "notification-secret-012345"
    settings = Settings("1:fake", SECRET, "S", 1, notification_secret=secret,
                        admin_chat_id=42)
    directory = Mock()
    directory.count_low_points = AsyncMock(side_effect=RuntimeError("private details"))
    fake = FakeApplication()
    store = FakeMonthlyReportStore()
    with TestClient(app_module.create_app(
        settings, application=fake, directory=directory, monthly_report_store=store
    )) as client:
        result = client.post("/notifications/monthly", headers={
            "x-monthly-notification-secret": secret
        })
    assert result.status_code == 503
    assert result.json() == {"error": "report data unavailable"}
    assert "private details" not in result.text
    assert store.pending == {}


@pytest.mark.parametrize("error", [Forbidden("bot blocked"), RetryAfter(1)])
def test_monthly_report_delivery_failure_can_be_retried(error):
    secret = "notification-secret-012345"
    settings = Settings("1:fake", SECRET, "S", 1, notification_secret=secret,
                        admin_chat_id=42)
    fake = FakeApplication()
    fake.bot = Mock()
    fake.bot.send_message = AsyncMock(side_effect=[error, None])
    directory = Mock()
    directory.count_low_points = AsyncMock(return_value=1)
    store = FakeMonthlyReportStore()

    with TestClient(app_module.create_app(
        settings, application=fake, directory=directory, monthly_report_store=store
    )) as client:
        headers = {"x-monthly-notification-secret": secret}
        result = client.post("/notifications/monthly", headers=headers)
        retry = client.post("/notifications/monthly", headers=headers)

    assert result.status_code == 503
    assert result.json() == {"error": "report delivery failed"}
    assert retry.status_code == 200
    assert retry.json()["status"] == "sent"
    assert fake.bot.send_message.await_count == 2


def test_only_post_telegram_exists(parts):
    client, _ = parts
    assert client.get("/telegram").status_code == 405
    assert client.post("/other", headers=HEADERS).status_code == 404


def test_app_never_registers_the_webhook():
    src = pathlib.Path(app_module.__file__).read_text(encoding="utf-8").lower()
    assert "setwebhook" not in src and "set_webhook" not in src


@pytest.mark.parametrize("env,problem", [
    ({}, "TELEGRAM_BOT_TOKEN"),
    ({"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_WEBHOOK_SECRET": "short", "SHEET_ID": "s",
      "SHEET_GID": "1"}, "TELEGRAM_WEBHOOK_SECRET"),
    ({"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_WEBHOOK_SECRET": SECRET, "SHEET_ID": "s",
      "SHEET_GID": "abc"}, "SHEET_GID"),
])
def test_settings_validation_names_the_variable_but_not_values(monkeypatch, env, problem):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "SHEET_ID", "SHEET_GID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ALLOWED_GROUP_IDS", "-1001")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(RuntimeError) as err:
        Settings.from_env()
    assert problem in str(err.value) and SECRET not in str(err.value) and "1:x" not in str(err.value)


def _required_env(monkeypatch):
    monkeypatch.delenv("MONTHLY_NOTIFICATION_SECRET", raising=False)
    monkeypatch.delenv("ADMIN_CHAT_ID", raising=False)
    for k, v in {"TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_WEBHOOK_SECRET": SECRET,
                 "SHEET_ID": "s", "SHEET_GID": "1", "ALLOWED_GROUP_IDS": "-1001"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("EVENTS_URL", raising=False)


def test_events_url_defaults_and_can_be_overridden(monkeypatch):
    _required_env(monkeypatch)
    assert Settings.from_env().events_url == DEFAULT_EVENTS_URL
    monkeypatch.setenv("EVENTS_URL", "")
    assert Settings.from_env().events_url == DEFAULT_EVENTS_URL
    monkeypatch.setenv("EVENTS_URL", " https://events.example.test/ ")
    assert Settings.from_env().events_url == "https://events.example.test/"


def test_events_url_must_be_https(monkeypatch):
    _required_env(monkeypatch)
    monkeypatch.setenv("EVENTS_URL", "http://events.example.test/")
    with pytest.raises(RuntimeError, match="EVENTS_URL"):
        Settings.from_env()


def test_monthly_reports_require_nonzero_integer_admin_chat_id(monkeypatch):
    _required_env(monkeypatch)
    monkeypatch.setenv("MONTHLY_NOTIFICATION_SECRET", "notification-secret-012345")
    with pytest.raises(RuntimeError, match="ADMIN_CHAT_ID is required"):
        Settings.from_env()

    monkeypatch.setenv("ADMIN_CHAT_ID", "not-a-chat-id")
    with pytest.raises(RuntimeError, match="ADMIN_CHAT_ID must be an integer"):
        Settings.from_env()

    monkeypatch.setenv("ADMIN_CHAT_ID", "0")
    with pytest.raises(RuntimeError, match="ADMIN_CHAT_ID must be a non-zero integer"):
        Settings.from_env()

    monkeypatch.setenv("ADMIN_CHAT_ID", "-10042")
    assert Settings.from_env().admin_chat_id == -10042
