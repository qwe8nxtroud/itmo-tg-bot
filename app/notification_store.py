"""PostgreSQL-хранилище согласий и исходящих уведомлений."""

import json
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from app.storage import Storage


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


class NotificationStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self.traces = Storage(pool)

    async def remember_private(self, user_id: int, chat_id: int) -> None:
        await self.pool.execute(
            "INSERT INTO notification_settings(user_id,destination_chat_id) VALUES($1,$2) "
            "ON CONFLICT(user_id) DO UPDATE SET destination_chat_id=EXCLUDED.destination_chat_id",
            user_id,
            chat_id,
        )

    async def get_settings(self, user_id: int) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT n.*,p.timezone FROM notification_settings n LEFT JOIN user_profiles p "
            "ON p.user_id=n.user_id WHERE n.user_id=$1",
            user_id,
        )
        if row is None:
            return None
        return {**dict(row), "city": _json(row["city"])}

    async def propose_city(self, user_id: int, city: dict, now: datetime) -> uuid.UUID:
        token = uuid.uuid4()
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM city_proposals WHERE user_id=$1 OR expires_at<=$2", user_id, now
            )
            await conn.execute(
                "INSERT INTO city_proposals VALUES($1,$2,$3::jsonb,$4)",
                token,
                user_id,
                json.dumps({k: city[k] for k in ("name", "country", "region")}, ensure_ascii=False),
                now + timedelta(minutes=10),
            )
        return token

    async def city_proposal(self, user_id: int, token: uuid.UUID, now: datetime) -> dict | None:
        value = await self.pool.fetchval(
            "SELECT city FROM city_proposals WHERE id=$1 AND user_id=$2 AND expires_at>$3",
            token,
            user_id,
            now,
        )
        return _json(value)

    async def confirm_city(
        self, user_id: int, token: uuid.UUID, now: datetime, resolved: dict
    ) -> bool:
        async with self.pool.acquire() as conn, conn.transaction():
            city = await conn.fetchval(
                "DELETE FROM city_proposals WHERE id=$1 AND user_id=$2 "
                "AND expires_at>$3 RETURNING city",
                token,
                user_id,
                now,
            )
            if city is None:
                return False
            if _json(city) != {k: resolved[k] for k in ("name", "country", "region")}:
                return False
            await conn.execute(
                "UPDATE notification_settings SET city=$2::jsonb WHERE user_id=$1",
                user_id,
                json.dumps(resolved, ensure_ascii=False),
            )
            return True

    async def cancel_city(self, user_id: int, token: uuid.UUID) -> None:
        await self.pool.execute(
            "DELETE FROM city_proposals WHERE id=$1 AND user_id=$2", token, user_id
        )

    async def set_briefing(self, user_id: int, enabled: bool) -> bool:
        # Согласие нельзя включить без подтверждённого города и сохранённой зоны.
        return bool(
            await self.pool.fetchval(
                "UPDATE notification_settings n SET briefing_enabled=$2 WHERE n.user_id=$1 "
                "AND (NOT $2 OR (n.city IS NOT NULL AND EXISTS "
                "(SELECT 1 FROM user_profiles p WHERE p.user_id=n.user_id))) RETURNING true",
                user_id,
                enabled,
            )
        )

    async def day_reminders(
        self, user_id: int, local_date: date, timezone: str
    ) -> list[tuple[datetime, str]]:
        zone = ZoneInfo(timezone)
        start = datetime.combine(local_date, time.min, zone)
        end = datetime.combine(local_date + timedelta(days=1), time.min, zone)
        rows = await self.pool.fetch(
            "SELECT remind_at,text FROM reminders WHERE owner_id=$1 AND remind_at >= $2 "
            "AND remind_at < $3 ORDER BY remind_at,id",
            user_id,
            start,
            end,
        )
        return [(row["remind_at"], row["text"]) for row in rows]

    async def enqueue_due(self, now: datetime) -> None:
        # Уникальный event_id защищает от повторной подготовки, включая конкурирующие процессы.
        await self.pool.execute(
            "INSERT INTO notification_outbox(event_id,user_id,destination_chat_id,kind,payload,"
            "due_at,deadline,next_attempt) "
            "SELECT 'reminder:'||r.id,r.owner_id,n.destination_chat_id,'reminder_delivery',"
            "jsonb_build_object('reminder_id',r.id,'text',r.text),r.remind_at,"
            "r.remind_at+interval '15 minutes',r.remind_at FROM reminders r "
            "JOIN notification_settings n ON n.user_id=r.owner_id "
            "WHERE r.remind_at<=$1 AND r.sent_at IS NULL AND NOT EXISTS ("
            "SELECT 1 FROM notification_outbox o WHERE o.event_id='reminder:'||r.id) "
            "ON CONFLICT DO NOTHING",
            now,
        )
        rows = await self.pool.fetch(
            "SELECT n.user_id,n.destination_chat_id,n.city,p.timezone FROM notification_settings n "
            "JOIN user_profiles p ON p.user_id=n.user_id "
            "WHERE n.briefing_enabled AND n.city IS NOT NULL"
        )
        for row in rows:
            local = now.astimezone(ZoneInfo(row["timezone"]))
            due = local.replace(hour=8, minute=0, second=0, microsecond=0)
            if not due <= local <= due + timedelta(minutes=60):
                continue
            event = f"briefing:{row['user_id']}:{local.date().isoformat()}"
            payload = json.dumps(
                {
                    "date": local.date().isoformat(),
                    "timezone": row["timezone"],
                    "city": _json(row["city"]),
                },
                ensure_ascii=False,
            )
            await self.pool.execute(
                "INSERT INTO notification_outbox(event_id,user_id,destination_chat_id,kind,payload,"
                "due_at,deadline,next_attempt) "
                "VALUES($1,$2,$3,'daily_briefing',$4::jsonb,$5,$6,$5) "
                "ON CONFLICT DO NOTHING",
                event,
                row["user_id"],
                row["destination_chat_id"],
                payload,
                due,
                due + timedelta(minutes=60),
            )

    async def claim(self, now: datetime) -> dict | None:
        lease = uuid.uuid4()
        row = await self.pool.fetchrow(
            "WITH candidate AS (SELECT event_id FROM notification_outbox WHERE "
            "(status='pending' AND next_attempt<=$1 OR status='sending' AND lease_until<=$1) "
            "AND due_at<=$1 ORDER BY due_at FOR UPDATE SKIP LOCKED LIMIT 1) "
            "UPDATE notification_outbox o SET status='sending',lease_id=$2,lease_until=$3,"
            "attempts=attempts+1 "
            "FROM candidate c WHERE o.event_id=c.event_id RETURNING o.*",
            now,
            lease,
            now + timedelta(minutes=2),
        )
        return None if row is None else {**dict(row), "payload": _json(row["payload"])}

    async def finish(
        self,
        event: dict,
        status: str,
        now: datetime,
        error: str | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            changed = await conn.fetchval(
                "UPDATE notification_outbox SET status=$3,error_code=$4,"
                "sent_at=CASE WHEN $3='sent' THEN $5 ELSE sent_at END,"
                "next_attempt=COALESCE($6,next_attempt),"
                "lease_until=NULL,lease_id=NULL WHERE event_id=$1 AND lease_id=$2 RETURNING true",
                event["event_id"],
                event["lease_id"],
                status,
                error,
                now,
                retry_at,
            )
            if changed and status == "sent" and event["kind"] == "reminder_delivery":
                await conn.execute(
                    "UPDATE reminders SET sent_at=$2 WHERE id=$1",
                    event["payload"]["reminder_id"],
                    now,
                )
