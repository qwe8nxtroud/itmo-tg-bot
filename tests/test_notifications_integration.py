import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.notification_store import NotificationStore
from app.notifications import NotificationWorker
from app.storage import apply_migrations

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION") != "1" and not os.environ.get("TEST_POSTGRES_DSN"),
        reason="Нужен PostgreSQL",
    ),
]

NOW = datetime(2026, 12, 20, 5, tzinfo=UTC)
CITY = {
    "name": "Москва",
    "country": "Россия",
    "region": "Москва",
    "latitude": 55.75,
    "longitude": 37.61,
}


async def test_city_consent_and_unique_events(pool):
    await apply_migrations(pool)
    store = NotificationStore(pool)
    await store.remember_private(7, 77)
    assert not await store.set_briefing(7, True)
    await pool.execute("INSERT INTO user_profiles(user_id,timezone) VALUES(7,'Europe/Moscow')")
    token = await store.propose_city(7, CITY, NOW)
    assert not await store.confirm_city(8, token, NOW, CITY)
    assert (await store.get_settings(7))["city"] is None
    assert await store.confirm_city(7, token, NOW, CITY)
    assert not await store.confirm_city(7, token, NOW, CITY)
    assert await store.set_briefing(7, True)
    await pool.execute(
        "INSERT INTO reminders(owner_id,idempotency_key,text,remind_at,timezone) "
        "VALUES(7,$1,'Проверить', $2,'Europe/Moscow')",
        uuid.uuid4(),
        NOW,
    )
    await store.enqueue_due(NOW)
    await store.enqueue_due(NOW)
    await asyncio.gather(store.enqueue_due(NOW), store.enqueue_due(NOW))
    assert await pool.fetchval("SELECT count(*) FROM notification_outbox") == 2
    a, b = await asyncio.gather(store.claim(NOW), store.claim(NOW))
    assert a["event_id"] != b["event_id"]
    assert await store.claim(NOW) is None
    recovered = await NotificationStore(pool).claim(NOW + timedelta(minutes=2))
    assert recovered["attempts"] == 2
    assert await store.set_briefing(7, False)


async def test_delivery_retry_and_recovery(pool):
    await apply_migrations(pool)
    store = NotificationStore(pool)
    await store.remember_private(9, 99)
    await pool.execute(
        "INSERT INTO reminders(owner_id,idempotency_key,text,remind_at,timezone) "
        "VALUES(9,$1,'Сдать', $2,'UTC')",
        uuid.uuid4(),
        NOW,
    )
    current = [NOW]
    send = AsyncMock(side_effect=[TimeoutError(), None])
    worker = NotificationWorker(store, send, AsyncMock(), clock=lambda: current[0])
    await worker.run_once()
    assert await pool.fetchval("SELECT status FROM notification_outbox") == "pending"
    current[0] += timedelta(seconds=15)
    await NotificationWorker(store, send, AsyncMock(), clock=lambda: current[0]).run_once()
    assert await pool.fetchval("SELECT status FROM notification_outbox") == "sent"
    assert await pool.fetchval("SELECT attempts FROM notification_outbox") == 2
    assert await pool.fetchval("SELECT sent_at FROM reminders") == current[0]
    assert send.await_count == 2
