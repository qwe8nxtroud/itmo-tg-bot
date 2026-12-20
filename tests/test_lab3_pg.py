"""Проверка изоляции и факта отправки с настоящими таблицами, HTTP заменён."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from app.briefing import BriefingService
from app.notification_store import NotificationStore
from app.notifications import NotificationWorker
from app.storage import Storage, apply_migrations
from tests.conftest import ALICE, BOB
from tests.fakes import Clock
from tests.test_agent_handlers import Chatter
from tests.test_notifications_integration import CITY

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION") != "1" and not os.environ.get("TEST_POSTGRES_DSN"),
        reason="Нужен PostgreSQL",
    ),
]
NOW = datetime(2026, 10, 12, 5, tzinfo=UTC)


@pytest.fixture
async def configured(pool):
    await apply_migrations(pool)
    store = NotificationStore(pool)
    await store.remember_private(ALICE, 777)
    await Storage(pool).set_timezone(ALICE, "Europe/Moscow")
    token = await store.propose_city(ALICE, CITY, NOW)
    proposal = await store.city_proposal(ALICE, token, NOW)
    assert "latitude" not in proposal and "longitude" not in proposal
    assert not await store.set_briefing(ALICE, True)
    assert await store.confirm_city(ALICE, token, NOW, CITY)
    return store


async def insert(pool, delta):
    await pool.execute(
        "INSERT INTO reminders(owner_id,idempotency_key,text,remind_at,timezone) "
        "VALUES($1,$2,'Приватный текст',$3,'Europe/Moscow')",
        ALICE,
        uuid.uuid4(),
        NOW + delta,
    )


async def test_real_delivery_and_trace_isolation(configured, pool, make_env):
    env = await make_env()
    now = Clock(NOW)
    await insert(pool, timedelta(hours=2))
    assert await configured.set_briefing(ALICE, True)
    send = AsyncMock()
    service = BriefingService(env.gateway, configured, clock=now)
    worker = NotificationWorker(configured, send, service.build, clock=now)
    await asyncio.gather(worker.run_once(), worker.run_once())
    await worker.run_once()
    send.assert_awaited_once()
    chat, body = send.await_args.args
    assert chat == 777 and "10:00 — Приватный текст" in body
    for part in ("08:00 (Europe/Moscow)", "Матанализ", "12,5 °C", "Повторите тему"):
        assert part in body
    storage = Storage(pool)
    trace = await storage.get_trace(ALICE, None)
    assert trace.target == "daily_briefing"
    assert (await storage.get_trace(ALICE, trace.id)).render() == trace.render()
    assert await storage.get_trace(BOB, trace.id) is None
    assert {s.tool_name for s in trace.spans if s.tool_name} == {
        "get_schedule",
        "get_weather",
        "search_materials",
    }
    assert trace.spans[-1].operation == "sendMessage"
    records = await pool.fetch("SELECT row_to_json(t)::text AS doc FROM trace_spans t")
    for secret in ["Приватный текст", "Матанализ", "Санкт-Петербург", "Роль:", "123456789:"]:
        assert all(secret not in row["doc"] for row in records)
    assert await pool.fetchval("SELECT count(*) FROM notification_outbox") == 1


@pytest.mark.parametrize(("minutes", "sent"), [(-1, False), (0, True), (60, True), (61, False)])
async def test_briefing_window_in_user_zone(pool, configured, minutes, sent):
    await configured.set_briefing(ALICE, True)
    await configured.enqueue_due(NOW + timedelta(minutes=minutes))
    assert await pool.fetchval("SELECT count(*) FROM notification_outbox") == int(sent)


@pytest.mark.parametrize(
    ("permanent", "attempts", "error"),
    [(True, 1, "telegram_permanent"), (False, 3, "attempts_exhausted")],
)
async def test_terminal_failure_survives_restarts(pool, configured, permanent, attempts, error):
    await insert(pool, timedelta())
    fail = (
        TelegramForbiddenError(method=SendMessage(chat_id=777, text="x"), message="blocked")
        if permanent
        else TimeoutError()
    )
    send = AsyncMock(side_effect=fail)
    for offset in (0, 14, 15, 74, 75, 180):
        worker = NotificationWorker(
            NotificationStore(pool), send, AsyncMock(), clock=Clock(NOW + timedelta(seconds=offset))
        )
        await worker.run_once()
    row = await pool.fetchrow("SELECT status,attempts,error_code FROM notification_outbox")
    assert tuple(row) == ("failed", attempts, error)
    assert send.await_count == attempts
    assert await pool.fetchval("SELECT sent_at FROM reminders") is None


async def test_stale_worker_cannot_override_new_lease(pool, configured):
    await insert(pool, timedelta(seconds=-1))
    await configured.enqueue_due(NOW)
    stale = await configured.claim(NOW)
    later = NOW + timedelta(minutes=2)
    replacement = await NotificationStore(pool).claim(later)
    assert stale["lease_id"] != replacement["lease_id"]
    await configured.finish(stale, "sent", later)
    assert await pool.fetchval("SELECT status FROM notification_outbox") == "sending"
    send = AsyncMock()
    await NotificationWorker(configured, send, AsyncMock(), clock=Clock(later)).deliver(replacement)
    assert send.await_count == 1
    assert await pool.fetchval("SELECT sent_at FROM reminders") == later


async def test_missed_and_future_events(pool, configured):
    await insert(pool, -timedelta(minutes=15, microseconds=1))
    await insert(pool, timedelta(seconds=1))
    send = AsyncMock()
    await NotificationWorker(configured, send, AsyncMock(), clock=Clock(NOW)).run_once()
    assert [r["status"] for r in await pool.fetch("SELECT status FROM notification_outbox")] == [
        "missed"
    ]
    send.assert_not_awaited()


async def test_city_buttons_consent_and_real_trace_command(pool, make_env, monkeypatch):
    from aiogram.types import Update

    from app import cities
    from tests.bot_harness import dispatcher

    await apply_migrations(pool)
    env = await make_env(target="knowledge")
    env.agent._storage = Storage(pool)
    chat = Chatter(env)
    store = NotificationStore(pool)
    monkeypatch.setattr(cities, "resolve_city", AsyncMock(return_value=CITY))
    previous = dispatcher.workflow_data.get("notifications")
    dispatcher.workflow_data["notifications"] = store
    try:
        assert "Сначала" in (await chat.send("/briefing_on"))[0].text
        await chat.send("/timezone Europe/Moscow")
        card = (await chat.send("/city Москва, Россия"))[0]
        assert "Москва" in card.text and "Россия" in card.text
        callback = card.reply_markup.inline_keyboard[0][0].callback_data
        assert (await store.get_settings(ALICE))["city"] is None
        await chat.press(callback, user=BOB, owner=BOB)
        assert (await store.get_settings(ALICE))["city"] is None
        await chat.press(callback)
        assert (await store.get_settings(ALICE))["city"] == CITY
        assert "включена" in (await chat.send("/briefing_on"))[0].text
        settings = (await chat.send("/notifications"))[0].text
        assert "Москва" in settings and "Europe/Moscow" in settings and str(ALICE) not in settings
        assert "выключена" in (await chat.send("/briefing_off"))[0].text
        await chat.send("В материалах про MCP секрет-теста")
        trace = (await chat.send("/trace last"))[0].text
        assert "search_materials" in trace and "секрет-теста" not in trace
        assert (await chat.send("/trace " + trace.split()[1], user=BOB))[
            0
        ].text == "Трасса не найдена."
        group = chat.message("/briefing_on").model_copy(
            update={"chat": chat.message("x").chat.model_copy(update={"type": "group", "id": -5})}
        )
        await chat.feed(Update(update_id=999999, message=group))
        assert not (await store.get_settings(ALICE))["briefing_enabled"]
    finally:
        if previous is None:
            dispatcher.workflow_data.pop("notifications", None)
        else:
            dispatcher.workflow_data["notifications"] = previous
