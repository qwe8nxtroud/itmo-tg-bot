"""Сборка четырёх независимых разделов сводки без истории переписки."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.access import Access
from app.contracts import AgentResult, SpecialistRequest
from app.mcp_client import McpGateway, ToolCallError
from app.notification_store import NotificationStore
from app.specialists import KnowledgeAgent, LifestyleAgent, ScheduleAgent
from app.tracing import Trace, current_trace, recording, span

logger = logging.getLogger(__name__)


class BriefingService:
    def __init__(
        self,
        gateway: McpGateway,
        store: NotificationStore,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        timeout: float = 8,
    ):
        self.gateway = gateway
        self.store = store
        self.clock = clock
        self.timeout = timeout

    async def _reminders(self, actor_id: int, day: date, tz: str) -> AgentResult:
        rows = await self.store.day_reminders(actor_id, day, tz)
        lines = [f"{when.astimezone(ZoneInfo(tz)):%H:%M} — {text}" for when, text in rows]
        return AgentResult(status="success", message="\n".join(lines) or "На сегодня нет.")

    async def _section(self, name: str, operation) -> str:
        try:
            with span(name, "briefing") as stage:
                async with asyncio.timeout(self.timeout):
                    result = AgentResult.model_validate(await operation)
                stage.status = result.status
                return result.message
        except TimeoutError:
            return "Время ожидания истекло."
        except ToolCallError as exc:
            if exc.code in ("timeout", "weather_timeout"):
                return "Сервис не ответил вовремя."
            return "Источник данных недоступен."
        except Exception as exc:
            logger.warning("Сводка, раздел %s: %s", name, type(exc).__name__)
            return "Не удалось получить данные."

    async def build(self, actor_id: int, day: date, tz: str, city: dict) -> str:
        trace = current_trace()
        if trace is not None and trace.owner_id == actor_id and trace.target == "daily_briefing":
            return await self.compose(trace, day, tz, city)
        trace = Trace(actor_id, target="daily_briefing")
        try:
            with recording(trace):
                return await self.compose(trace, day, tz, city)
        finally:
            await trace.save(self.store.traces)

    async def compose(self, trace: Trace, day: date, tz: str, city: dict) -> str:
        request = SpecialistRequest(
            request_id=trace.request_id,
            trace_id=trace.id,
            actor_id=trace.owner_id,
            text="Учебный фокус дня",
            intent="daily_briefing",
            occurred_at=self.clock().astimezone(ZoneInfo(tz)),
            timezone=tz,
        )

        def reader(name):
            return Access(self.gateway, name, briefing=True)

        sections = await asyncio.gather(
            self._section("schedule", ScheduleAgent().day(reader("schedule"), day)),
            self._section("reminders", self._reminders(trace.owner_id, day, tz)),
            self._section("lifestyle", LifestyleAgent().home(reader("lifestyle"), city)),
            self._section("knowledge", KnowledgeAgent().answer(request, reader("knowledge"))),
        )
        now = self.clock().astimezone(ZoneInfo(tz))
        blocks = [f"Сводка на {day:%d.%m.%Y} · подготовлена в {now:%H:%M} ({tz})"]
        for title, body in zip(
            ("Занятия", "Напоминания", "Погода", "Учебный фокус"), sections, strict=True
        ):
            if len(body) > 900:
                body = body[:875] + "… (раздел сокращён)"
            blocks.append(f"{title}\n{body}")
        return "\n\n".join(blocks)
