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
from notification_store import FirestoreMonthlyReportStore, MonthlyReportStore
from sheets import MemberDirectory, adc_client

log = logging.getLogger("mmdt_bot.app")
SECRET_HEADER = "x-telegram-bot-api-secret-token"
NOTIFICATION_SECRET_HEADER = "x-monthly-notification-secret"
LOW_POINTS_THRESHOLD = 3.0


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
    monthly_report_store: MonthlyReportStore | None = None,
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
    if monthly_report_store is None and settings.notification_secret:
        monthly_report_store = FirestoreMonthlyReportStore()
    handlers.register(application)
    recent = RecentIds()
    expected = settings.webhook_secret.encode()

    async def monthly_notifications(request: Request) -> Response:
        if not settings.notification_secret:
            return PlainTextResponse("notifications not configured", status_code=503)
        provided = request.headers.get(NOTIFICATION_SECRET_HEADER, "")
        if not hmac.compare_digest(provided.encode(), settings.notification_secret.encode()):
            return PlainTextResponse("forbidden", status_code=403)

        if monthly_report_store is None or settings.admin_chat_id is None:
            return PlainTextResponse("notifications not configured", status_code=503)

        month = datetime.now(timezone.utc).strftime("%Y-%m")
        try:
            claim = await monthly_report_store.claim_monthly_report(month)
        except Exception as exc:
            log.error("monthly report claim failed: %s", type(exc).__name__)
            return JSONResponse({"error": "report delivery unavailable"}, status_code=503)
        if claim.status == "sent":
            return JSONResponse({"month": month, "status": "already_sent"})
        if claim.status == "in_progress":
            return JSONResponse(
                {"month": month, "status": "in_progress"}, status_code=503
            )
        if claim.token is None:
            log.error("monthly report claim did not include an ownership token")
            return JSONResponse({"error": "report delivery unavailable"}, status_code=503)

        async def release_claim() -> None:
            try:
                await monthly_report_store.release_monthly_report(month, claim.token)
            except Exception as exc:
                log.error("monthly report claim release failed: %s", type(exc).__name__)

        try:
            count = await directory.count_low_points(LOW_POINTS_THRESHOLD)
        except Exception:
            log.error("monthly report sheet lookup failed")
            await release_claim()
            return JSONResponse({"error": "report data unavailable"}, status_code=503)

        text = (
            f"Monthly low-points report for {month}: "
            f"{count} members have fewer than {LOW_POINTS_THRESHOLD:g} points."
        )
        try:
            await application.bot.send_message(chat_id=settings.admin_chat_id, text=text)
        except Exception as exc:
            log.error("monthly report delivery failed: %s", type(exc).__name__)
            await release_claim()
            return JSONResponse({"error": "report delivery failed"}, status_code=503)

        try:
            completed = await monthly_report_store.complete_monthly_report(
                month, claim.token
            )
        except Exception as exc:
            log.error("monthly report completion failed: %s", type(exc).__name__)
            return JSONResponse({"error": "report status unavailable"}, status_code=503)
        if not completed:
            log.error("monthly report claim was lost before completion")
            return JSONResponse({"error": "report status unavailable"}, status_code=503)
        return JSONResponse({"month": month, "status": "sent"})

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
                if monthly_report_store is not None:
                    monthly_report_store.close()

    return Starlette(
        routes=[
            Route("/telegram", telegram, methods=["POST"]),
            Route("/notifications/monthly", monthly_notifications, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
