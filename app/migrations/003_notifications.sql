CREATE TABLE notification_settings (
    user_id BIGINT PRIMARY KEY,
    destination_chat_id BIGINT NOT NULL,
    city JSONB,
    briefing_enabled BOOLEAN NOT NULL DEFAULT false
);
-- В ЛР2 подтверждение принималось только в личном чате. Для старых напоминаний
-- восстанавливаем адрес исключительно из такой кнопки, без согласия на сводку.
INSERT INTO notification_settings (user_id, destination_chat_id)
SELECT DISTINCT p.user_id, p.chat_id
FROM pending_actions p JOIN reminders r ON r.idempotency_key = p.id AND r.owner_id = p.user_id
WHERE p.status = 'done' AND p.confirmed_at IS NOT NULL AND p.user_id = p.chat_id
ON CONFLICT DO NOTHING;

CREATE TABLE city_proposals (
    id UUID PRIMARY KEY,
    user_id BIGINT NOT NULL,
    city JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE notification_outbox (
    event_id TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL,
    destination_chat_id BIGINT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('reminder_delivery', 'daily_briefing')),
    payload JSONB NOT NULL,
    due_at TIMESTAMPTZ NOT NULL,
    deadline TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending', 'sending', 'sent', 'missed', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt TIMESTAMPTZ NOT NULL,
    lease_until TIMESTAMPTZ,
    lease_id UUID,
    sent_at TIMESTAMPTZ,
    error_code TEXT
);
CREATE INDEX notification_outbox_ready_idx ON notification_outbox (status, next_attempt);
