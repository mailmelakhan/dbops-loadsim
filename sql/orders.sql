-- orders-db: slow-query / CPU story, and the PII source for snapshot-and-scrub.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

CREATE TABLE IF NOT EXISTS customers (
    customer_id    integer PRIMARY KEY,
    full_name      text        NOT NULL,
    customer_email text        NOT NULL,
    phone          text,
    address        text,
    date_of_birth  date,
    created_at     timestamptz NOT NULL DEFAULT now()
);

-- Deliberately NO index on customer_id: the cpu_spike lookup
--   WHERE customer_id = $1 ORDER BY order_date DESC
-- does a sequential scan until the agent's create_index fix is applied.
CREATE TABLE IF NOT EXISTS customer_orders (
    order_id     bigserial    PRIMARY KEY,
    customer_id  integer      NOT NULL,
    order_date   timestamptz  NOT NULL,
    status       text         NOT NULL,
    amount       numeric(10,2) NOT NULL,
    channel      text         NOT NULL
);

-- PII catalogue read by scrub_snapshot (design 5.6 / 10.4). Mask rules are data, not prompts.
--   template:<text with {column}>  -> formatted from other columns of the same row
--   fixed:<value>                  -> constant
--   null                           -> set NULL
CREATE TABLE IF NOT EXISTS data_catalog (
    table_name  text NOT NULL,
    column_name text NOT NULL,
    pii_type    text NOT NULL,
    mask_rule   text NOT NULL,
    PRIMARY KEY (table_name, column_name)
);

INSERT INTO data_catalog VALUES
    ('customers', 'full_name',      'name',    'template:Customer {customer_id}'),
    ('customers', 'customer_email', 'email',   'template:customer_{customer_id}@example.test'),
    ('customers', 'phone',          'phone',   'fixed:+1-555-0100'),
    ('customers', 'address',        'address', 'fixed:1 Example Street, Testville'),
    ('customers', 'date_of_birth',  'dob',     'null')
ON CONFLICT DO NOTHING;
