"""Webhook ASGI app for Cloud Run.

The update is processed *before* the 200 is returned: with request-based billing the CPU
is throttled once the response is sent. This module never registers the webhook;
that is a separate, manual script.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from telegram import Update
from telegram.ext import Application

import handlers
import logging_utils
from config import Settings
from notification_store import FirestoreNotificationStore, NotificationStore
from sheets import MemberDirectory, adc_client

log = logging.getLogger("mmdt_bot.app")
SECRET_HEADER = "x-telegram-bot-api-secret-token"
NOTIFICATION_SECRET_HEADER = "x-monthly-notification-secret"
LOW_POINTS_THRESHOLD = 3.0
LOW_POINTS_TEXT = (
    "သင့်ရဲ့ MMDT Points ၃ မှတ်အောက် ရှိနေပါတယ်။\n"
    "MMDT Events တွေမှာ ပါဝင်ပြီး ပွိုင့်များများ စုဆောင်းလိုက်ပါ။"
)


class RecentIds:
    """Bounded memory of update_ids already accepted (Telegram may redeliver)."""

    def __init__(self, size: int = 2048):
        self._size = size
        self._ids: OrderedDict[int, None] = OrderedDict()

    def seen_before(self, update_id: int) -> bool:
        if update_id in self._ids:
            return True
        self._ids[update_id] = None
        while len(self._ids) > self._size:
            self._ids.popitem(last=False)
        return False


def create_app(
    settings: Optional[Settings] = None,
    application: Optional[Application] = None,
    directory: Optional[MemberDirectory] = None,
    notification_store: NotificationStore | None = None,
) -> Starlette:
    logging_utils.setup_logging()
    settings = settings or Settings.from_env()
    if application is None:
        application = Application.builder().token(settings.bot_token).updater(None).build()
    if directory is None:
        directory = MemberDirectory(
            adc_client(settings.sheet_id, settings.sheet_gid),
            ttl=settings.cache_ttl,
            stale_max=settings.stale_max,
        )
    application.bot_data["directory"] = directory
    application.bot_data["allowed_groups"] = frozenset(settings.allowed_group_ids)
    application.bot_data["events_url"] = settings.events_url
    if notification_store is None and settings.notification_secret:
        notification_store = FirestoreNotificationStore()
    if notification_store is not None:
        application.bot_data["notification_store"] = notification_store
    handlers.register(application)
    recent = RecentIds()
    expected = settings.webhook_secret.encode()

    async def monthly_notifications(request: Request) -> Response:
        if not settings.notification_secret:
            return PlainTextResponse("notifications not configured", status_code=503)
        provided = request.headers.get(NOTIFICATION_SECRET_HEADER, "")
        if not hmac.compare_digest(provided.encode(), settings.notification_secret.encode()):
            return PlainTextResponse("forbidden", status_code=403)

        try:
            low = await directory.low_points(LOW_POINTS_THRESHOLD)
        except Exception:
            log.error("monthly notification sheet lookup failed")
            return JSONResponse({"sent": 0, "skipped": 0, "failed": 0}, status_code=503)

        store = application.bot_data.get("notification_store")
        if store is None:
            return PlainTextResponse("notifications not configured", status_code=503)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        sent = 0
        skipped = 0
        failed = 0
        for username, _points in low:
            try:
                recipient = await store.get_private_chat(username)
                if recipient is None:
                    skipped += 1
                    continue
                chat_id, telegram_user_id = recipient
                if not await store.claim_monthly_notification(telegram_user_id, month):
                    skipped += 1
                    continue
                await application.bot.send_message(chat_id=chat_id, text=LOW_POINTS_TEXT)
                sent += 1
            except Exception as exc:
                failed += 1
                log.error("monthly notification failed: %s", type(exc).__name__)
        status = 503 if failed else 200
        return JSONResponse({"sent": sent, "skipped": skipped, "failed": failed},
                            status_code=status)

    async def telegram(request: Request) -> Response:
        # 1. Authenticate before touching the body.
        provided = request.headers.get(SECRET_HEADER, "")
        if not hmac.compare_digest(provided.encode(), expected):
            return PlainTextResponse("forbidden", status_code=403)
        # 2. Size cap, declared and actual.
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > settings.max_body_bytes:
            return PlainTextResponse("too large", status_code=413)
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return PlainTextResponse("unsupported media type", status_code=415)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > settings.max_body_bytes:
                return PlainTextResponse("too large", status_code=413)
        # 3. Parse.
        try:
            update = Update.de_json(json.loads(bytes(body)), application.bot)
        except Exception:
            return PlainTextResponse("bad request", status_code=400)
        if update is None:
            return PlainTextResponse("bad request", status_code=400)
        # 4. Dedup, then handle to completion before answering.
        if recent.seen_before(update.update_id):
            return PlainTextResponse("ok")
        try:
            await application.process_update(update)
        except Exception as exc:  # handlers have their own error handler; never 5xx-loop Telegram
            log.error("process_update failed: %s", type(exc).__name__)
        return PlainTextResponse("ok")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        initialized = False
        try:
            await application.initialize()
            initialized = True
            yield
        finally:
            try:
                if initialized:
                    await application.shutdown()
            finally:
                if notification_store is not None:
                    notification_store.close()

    return Starlette(
        routes=[
            Route("/telegram", telegram, methods=["POST"]),
            Route("/notifications/monthly", monthly_notifications, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
