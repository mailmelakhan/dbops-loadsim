-- Ops store tables used by the simulator. Run once against the ops store.
-- If your ops store already defines audit_log, keep yours and map the columns
-- in loadsim/control.py (Control.audit).

CREATE TABLE IF NOT EXISTS sim_runs (
    run_id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    db                text        NOT NULL,
    scenario          text        NOT NULL,
    params            jsonb       NOT NULL DEFAULT '{}',
    status            text        NOT NULL CHECK (status IN
                        ('requested','running','stopping','completed','stopped','failed','aborted')),
    requested_by      text        NOT NULL,
    requested_at      timestamptz NOT NULL DEFAULT now(),
    started_at        timestamptz,
    deadline          timestamptz,
    ended_at          timestamptz,
    stop_requested    boolean     NOT NULL DEFAULT false,
    stop_requested_by text,
    heartbeat_at      timestamptz,
    stats             jsonb       NOT NULL DEFAULT '{}',
    message           text,
    ecs_task_arn      text
);

-- One stress scenario per database at a time (baseline runs alongside).
CREATE UNIQUE INDEX IF NOT EXISTS sim_runs_one_active_per_db
    ON sim_runs (db) WHERE status IN ('requested','running','stopping') AND scenario <> 'baseline';
CREATE INDEX IF NOT EXISTS sim_runs_requested_at_idx ON sim_runs (requested_at DESC);

CREATE TABLE IF NOT EXISTS audit_log (
    id        bigserial   PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    actor     text        NOT NULL,          -- signed-in user, 'alert-worker', 'loadsim'
    db        text,
    action_id text,                          -- sim run_id here
    event     text        NOT NULL,          -- e.g. simulator.start, simulator.stop
    outcome   text        NOT NULL,
    details   jsonb       NOT NULL DEFAULT '{}'
);
