-- billing-db: storage growth story and plain snapshot.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id  bigserial     PRIMARY KEY,
    customer_id integer       NOT NULL,
    issued_at   timestamptz   NOT NULL,
    due_date    date          NOT NULL,
    status      text          NOT NULL,
    total       numeric(12,2) NOT NULL DEFAULT 0,
    paid_at     timestamptz
);
CREATE INDEX IF NOT EXISTS invoices_customer_id_idx ON invoices (customer_id);

CREATE TABLE IF NOT EXISTS invoice_lines (
    line_id    bigserial     PRIMARY KEY,
    invoice_id bigint        NOT NULL REFERENCES invoices (invoice_id),
    sku        text          NOT NULL,
    qty        integer       NOT NULL,
    unit_price numeric(10,2) NOT NULL
);
CREATE INDEX IF NOT EXISTS invoice_lines_invoice_id_idx ON invoice_lines (invoice_id);

-- Partitioned by source so the reset script can TRUNCATE the simulator's rows
-- and actually give the disk space back (DELETE would not shrink the files).
CREATE TABLE IF NOT EXISTS audit_events (
    event_id    bigserial   NOT NULL,
    source      text        NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    actor       text        NOT NULL,
    action      text        NOT NULL,
    payload     bytea,
    PRIMARY KEY (event_id, source)
) PARTITION BY LIST (source);

CREATE TABLE IF NOT EXISTS audit_events_app PARTITION OF audit_events FOR VALUES IN ('app');
CREATE TABLE IF NOT EXISTS audit_events_sim PARTITION OF audit_events FOR VALUES IN ('sim');
-- Random payloads don't compress; skip the attempt so writes are cheap and predictable.
ALTER TABLE audit_events_sim ALTER COLUMN payload SET STORAGE EXTERNAL;
