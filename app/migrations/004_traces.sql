-- Явно отмечаем проверенное намерение. Старые неподтверждённые кнопки требуют нового запроса.
ALTER TABLE pending_actions ADD COLUMN authorized_route TEXT
    CHECK (authorized_route IS NULL OR authorized_route = 'schedule');

CREATE TABLE traces (
    id UUID PRIMARY KEY,
    request_id UUID NOT NULL,
    owner_id BIGINT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    target TEXT,
    confidence DOUBLE PRECISION CHECK (confidence BETWEEN 0 AND 1)
);
CREATE INDEX traces_owner_time ON traces (owner_id, started_at DESC);

CREATE TABLE trace_spans (
    trace_id UUID NOT NULL REFERENCES traces(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    component TEXT NOT NULL,
    operation TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL,
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    status TEXT NOT NULL,
    tool_name TEXT,
    model_name TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_code TEXT,
    PRIMARY KEY (trace_id, position)
);
