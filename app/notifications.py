"""Фоновая доставка сохранённых событий с ограниченными повторами."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from app.notification_store import NotificationStore
from app.tracing import Trace, recording, span

logger = logging.getLogger(__name__)


class NotificationWorker:
    def __init__(
        self,
        store: NotificationStore,
        send: Callable[[int, str], Awaitable[object]],
        briefing: Callable[[int, date, str, dict], Awaitable[str]],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.store = store
        self.send = send
        self.briefing = briefing
        self.clock = clock

    async def permitted(self, event: dict) -> str | None:
        settings = await self.store.get_settings(event["user_id"])
        if settings is None or settings["destination_chat_id"] != event["destination_chat_id"]:
            return "destination_changed"
        payload = event["payload"]
        if event["kind"] == "daily_briefing" and (
            not settings["briefing_enabled"]
            or not settings["city"]
            or settings["city"] != payload["city"]
            or settings["timezone"] != payload["timezone"]
        ):
            return "consent_changed"
        return None

    async def run_once(self) -> None:
        await self.store.enqueue_due(self.clock())
        # Ограничиваем объём за проход, чтобы цикл оставался отзывчивым.
        for _ in range(100):
            event = await self.store.claim(self.clock())
            if event is None:
                return
            trace = Trace(event["user_id"], target=event["kind"])
            try:
                with recording(trace), span("worker", event["kind"]) as stage:
                    stage.status = await self.deliver(event)
            finally:
                await trace.save(self.store.traces)

    async def deliver(self, event: dict) -> str:
        now = self.clock()
        if now > event["deadline"]:
            await self.store.finish(event, "missed", now, "deadline")
            return "missed"
        if event["attempts"] > 3:
            await self.store.finish(event, "failed", now, "attempts_exhausted")
            return "failed"
        denied = await self.permitted(event)
        if denied:
            await self.store.finish(event, "failed", now, denied)
            return "failed"
        payload = event["payload"]
        try:
            async with asyncio.timeout(90):
                if event["kind"] == "reminder_delivery":
                    late = now > event["due_at"]
                    text = (
                        "⏰ Напоминание (с задержкой)\n" if late else "⏰ Напоминание\n"
                    ) + payload["text"]
                else:
                    text = await self.briefing(
                        event["user_id"],
                        date.fromisoformat(payload["date"]),
                        payload["timezone"],
                        payload["city"],
                    )
                # Подготовка сводки может занять время. Согласие и срок проверяются повторно.
                denied = await self.permitted(event)
                if self.clock() > event["deadline"]:
                    await self.store.finish(event, "missed", self.clock(), "deadline")
                    return "missed"
                if denied:
                    await self.store.finish(event, "failed", self.clock(), denied)
                    return "failed"
                with span("telegram", "sendMessage"):
                    await self.send(event["destination_chat_id"], text)
        except (TelegramBadRequest, TelegramForbiddenError):
            await self.store.finish(event, "failed", self.clock(), "telegram_permanent")
            return "failed"
        except Exception as exc:
            now = self.clock()
            if event["attempts"] >= 3:
                await self.store.finish(event, "failed", now, "attempts_exhausted")
                return "failed"
            else:
                delay = (
                    exc.retry_after
                    if isinstance(exc, TelegramRetryAfter)
                    else (15 if event["attempts"] == 1 else 60)
                )
                await self.store.finish(
                    event, "pending", now, "temporary", now + timedelta(seconds=delay)
                )
                return "pending"
        else:
            await self.store.finish(event, "sent", self.clock())
            return "sent"

    async def run(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                logger.error("Не удалось обработать очередь уведомлений")
            await asyncio.sleep(15)
