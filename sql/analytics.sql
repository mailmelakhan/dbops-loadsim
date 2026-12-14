-- analytics-db: connections, long transactions, locks.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE IF NOT EXISTS events (
    event_id    bigserial   PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    user_id     integer     NOT NULL,
    event_type  text        NOT NULL,
    properties  jsonb
);
CREATE INDEX IF NOT EXISTS events_occurred_at_idx ON events (occurred_at);

CREATE TABLE IF NOT EXISTS daily_rollups (
    day        date        NOT NULL,
    metric     text        NOT NULL,
    value      bigint      NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (day, metric)
);
