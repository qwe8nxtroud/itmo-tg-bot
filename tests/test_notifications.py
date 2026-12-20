from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from app.notifications import NotificationWorker

NOW = datetime(2026, 12, 20, 5, tzinfo=UTC)


def event(**changes):
    return {
        "event_id": "reminder:1",
        "user_id": 7,
        "destination_chat_id": 7,
        "kind": "reminder_delivery",
        "payload": {"reminder_id": 1, "text": "Сдать работу"},
        "due_at": NOW,
        "deadline": NOW + timedelta(minutes=15),
        "attempts": 1,
        **changes,
    }


def setup_worker(now=NOW, send=None):
    store = AsyncMock()
    store.get_settings.return_value = {"destination_chat_id": 7, "briefing_enabled": False}
    sender = send or AsyncMock()
    worker = NotificationWorker(store, sender, AsyncMock(), clock=lambda: now)
    return worker, store, sender


async def test_reminder_deadline_and_late_delivery():
    worker, store, send = setup_worker(NOW + timedelta(minutes=15))
    await worker.deliver(event())
    send.assert_awaited_once()
    assert "с задержкой" in send.await_args.args[1]
    assert store.finish.await_args.args[1] == "sent"

    worker, store, send = setup_worker(NOW + timedelta(minutes=15, microseconds=1))
    await worker.deliver(event())
    send.assert_not_awaited()
    assert store.finish.await_args.args[1] == "missed"


async def test_retries_and_permanent_failure():
    send = AsyncMock(side_effect=TimeoutError())
    worker, store, _ = setup_worker(send=send)
    await worker.deliver(event())
    assert store.finish.await_args.args[1:] == (
        "pending",
        NOW,
        "temporary",
        NOW + timedelta(seconds=15),
    )
    await worker.deliver(event(attempts=3))
    assert store.finish.await_args.args[1] == "failed"
    send.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=7, text="x"), message="blocked"
    )
    await worker.deliver(event())
    assert store.finish.await_args.args[3] == "telegram_permanent"


async def test_briefing_requires_current_consent_and_destination():
    worker, store, send = setup_worker()
    await worker.deliver(event(kind="daily_briefing", payload={"city": {}, "timezone": "UTC"}))
    send.assert_not_awaited()
    assert store.finish.await_args.args[3] == "consent_changed"
    store.get_settings.return_value = {"destination_chat_id": 8}
    await worker.deliver(event())
    assert store.finish.await_args.args[3] == "destination_changed"


async def test_consent_revoked_during_briefing():
    worker, store, send = setup_worker()
    city = {"name": "Москва"}
    allowed = {"destination_chat_id": 7, "briefing_enabled": True, "city": city, "timezone": "UTC"}
    store.get_settings.side_effect = [allowed, {**allowed, "briefing_enabled": False}]
    await worker.deliver(
        event(
            kind="daily_briefing", payload={"city": city, "timezone": "UTC", "date": "2026-12-20"}
        )
    )
    send.assert_not_awaited()
    assert store.finish.await_args.args[3] == "consent_changed"
