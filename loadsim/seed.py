"""Create schemas, roles and seed data on the test databases. Runs as the admin role.

Data is generated server-side with generate_series, so seeding 2M orders on a
db.t4g.micro takes about a minute and sends almost nothing over the network.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import psycopg
from psycopg import sql

from .config import Config, credentials_for
from .db import connect

log = logging.getLogger(__name__)
SQL_DIR = Path(__file__).resolve().parent.parent / "sql"

FIRST = ("Ava Liam Olivia Noah Emma Oliver Sophia Elijah Mia James Amelia William Harper Lucas "
         "Evelyn Mason Priya Arjun Wei Mei Fatima Omar Sofia Mateo Yuki Kenji Ingrid Lars").split()
LAST = ("Smith Johnson Williams Brown Jones Garcia Miller Davis Rodriguez Martinez Patel Sharma "
        "Chen Wang Kim Nguyen Okafor Mensah Rossi Muller Silva Novak Kowalski Haddad").split()
STREETS = "Oak Maple Cedar Pine Elm Lake Hill Park Main River Sunset Willow".split()


def _exec(conn: psycopg.Connection, statement, params=None, label: str | None = None) -> None:
    t0 = time.time()
    conn.execute(statement, params)
    if label:
        log.info("  %-40s %6.1fs", label, time.time() - t0)


def _role_password(cfg: Config, db: str, role: str) -> str | None:
    try:
        return credentials_for(cfg, db, role).password
    except KeyError:
        return None


def setup_roles(conn: psycopg.Connection, cfg: Config, db: str) -> None:
    """app_owner owns the tables; sim_rw/agent_ro/agent_rw get least privilege (design 10.3)."""
    admin = conn.execute("SELECT current_user").fetchone()[0]
    dbname = conn.execute("SELECT current_database()").fetchone()[0]
    has_reserved = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='pg_use_reserved_connections')").fetchone()[0]

    def ensure(role: str, login: bool) -> None:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone()
        pw = _role_password(cfg, db, role) if login else None
        if login and pw is None:
            log.warning("  no credentials configured for %s; skipping role", role)
            return
        if not exists:
            q = sql.SQL("CREATE ROLE {} {}").format(sql.Identifier(role),
                                                    sql.SQL("LOGIN PASSWORD {}").format(sql.Literal(pw))
                                                    if login else sql.SQL("NOLOGIN"))
            conn.execute(q)
            log.info("  created role %s", role)
        elif login:
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(pw)))

    ensure("app_owner", login=False)
    for r in ("sim_rw", "agent_ro", "agent_rw"):
        ensure(r, login=True)

    def role_exists(r: str) -> bool:
        return bool(conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (r,)).fetchone())

    stmts = [
        f'GRANT app_owner TO "{admin}"',
        f'REVOKE CREATE ON DATABASE "{dbname}" FROM PUBLIC',
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        "GRANT USAGE, CREATE ON SCHEMA public TO app_owner",
    ]
    for s in stmts:
        conn.execute(s)

    # Hand every table and sequence to app_owner.
    for (tbl,) in conn.execute(
            "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables WHERE schemaname='public'").fetchall():
        conn.execute(f"ALTER TABLE {tbl} OWNER TO app_owner")
    for (seq,) in conn.execute(
            "SELECT format('%I.%I', schemaname, sequencename) FROM pg_sequences WHERE schemaname='public' "
            "AND NOT EXISTS (SELECT 1 FROM pg_depend d JOIN pg_class c ON c.oid=d.objid "
            "WHERE c.relname = sequencename AND d.deptype IN ('a','i'))").fetchall():
        conn.execute(f"ALTER SEQUENCE {seq} OWNER TO app_owner")

    if role_exists("sim_rw"):
        # Read and write the seeded tables; no DELETE, no TRUNCATE, no DDL.
        conn.execute(f'GRANT CONNECT ON DATABASE "{dbname}" TO sim_rw')
        conn.execute("GRANT USAGE ON SCHEMA public TO sim_rw")
        conn.execute("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO sim_rw")
        if _table_exists(conn, "data_catalog"):
            conn.execute("REVOKE ALL ON data_catalog FROM sim_rw")
        conn.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO sim_rw")
        conn.execute("GRANT pg_read_all_stats TO sim_rw")   # to see max_connections usage
        # Database-side cap: sim_rw can never take every slot, even if the code misbehaves.
        (maxc,) = conn.execute("SELECT current_setting('max_connections')::int").fetchone()
        limit = max(5, int(maxc * 0.96))
        conn.execute(f"ALTER ROLE sim_rw CONNECTION LIMIT {limit}")

    if role_exists("agent_ro"):
        conn.execute(f'GRANT CONNECT ON DATABASE "{dbname}" TO agent_ro')
        conn.execute("GRANT USAGE ON SCHEMA public TO agent_ro")
        conn.execute("GRANT pg_monitor, pg_read_all_stats TO agent_ro")
        if has_reserved:
            # PG16: lets the agent and probe connect during connection_storm (needs reserved_connections > 0).
            conn.execute("GRANT pg_use_reserved_connections TO agent_ro")
        for (tbl,) in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' "
                                   "AND tablename NOT IN ('customers')").fetchall():
            conn.execute(sql.SQL("GRANT SELECT ON {} TO agent_ro").format(sql.Identifier(tbl)))
        if _table_exists(conn, "customers"):
            # PII columns are not readable by the agent's role (design 10.4).
            conn.execute("GRANT SELECT (customer_id, created_at) ON customers TO agent_ro")

    if role_exists("agent_rw"):
        # CREATE INDEX needs table ownership, so agent_rw is a member of app_owner.
        conn.execute(f'GRANT CONNECT ON DATABASE "{dbname}" TO agent_rw')
        conn.execute("GRANT app_owner TO agent_rw")

    if role_exists("sim_rw"):
        conn.execute("ALTER DEFAULT PRIVILEGES FOR ROLE app_owner IN SCHEMA public "
                     "GRANT SELECT, INSERT, UPDATE ON TABLES TO sim_rw")


def _table_exists(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{name}",)).fetchone()[0]


def _count(conn, table: str) -> int:
    return conn.execute(sql.SQL("SELECT count(*) FROM (SELECT 1 FROM {} LIMIT 1) s")
                        .format(sql.Identifier(table))).fetchone()[0]


# --- per-profile data ----------------------------------------------------------

def seed_orders(conn, s: dict, force: bool) -> None:
    n_cust, n_orders = int(s.get("customers", 100_000)), int(s.get("orders", 2_000_000))
    if force:
        conn.execute("TRUNCATE customer_orders, customers RESTART IDENTITY")
    if _count(conn, "customers") == 0:
        _exec(conn, """
            INSERT INTO customers (customer_id, full_name, customer_email, phone, address, date_of_birth, created_at)
            SELECT g,
                   f || ' ' || l,
                   lower(f) || '.' || lower(l) || g || '@mail.example.com',
                   '+1-' || (200 + (g %% 700)) || '-' || lpad(((g * 7919) %% 10000000)::text, 7, '0'),
                   (g %% 9000 + 10) || ' ' || st || ' St, Springfield',
                   date '1950-01-01' + ((g * 37) %% 20000),
                   now() - make_interval(days => (g %% 1500))
            FROM generate_series(1, %(n)s::int) g,
                 LATERAL (SELECT (%(first)s::text[])[1 + g %% array_length(%(first)s::text[], 1)] f,
                                 (%(last)s::text[])[1 + (g / 7) %% array_length(%(last)s::text[], 1)] l,
                                 (%(st)s::text[])[1 + (g / 3) %% array_length(%(st)s::text[], 1)] st) x
        """, {"n": n_cust, "first": FIRST, "last": LAST, "st": STREETS}, f"customers ({n_cust:,})")
    if _count(conn, "customer_orders") == 0:
        chunk = 250_000
        for start in range(1, n_orders + 1, chunk):
            end = min(start + chunk - 1, n_orders)
            _exec(conn, """
                INSERT INTO customer_orders (customer_id, order_date, status, amount, channel)
                SELECT 1 + floor(random() * %(nc)s)::int,
                       now() - random() * interval '730 days',
                       (ARRAY['DELIVERED','DELIVERED','DELIVERED','SHIPPED','CANCELLED','RETURNED'])[1 + floor(random()*6)::int],
                       round((5 + random() * 495)::numeric, 2),
                       (ARRAY['web','mobile','store','partner'])[1 + floor(random()*4)::int]
                FROM generate_series(%(a)s::int, %(b)s::int)
            """, {"nc": n_cust, "a": start, "b": end}, f"customer_orders {end:,}/{n_orders:,}")


def seed_billing(conn, s: dict, force: bool) -> None:
    n_inv = int(s.get("invoices", 200_000))
    max_lines = int(s.get("max_lines_per_invoice", 5))
    n_audit = int(s.get("audit_events", 200_000))
    if force:
        conn.execute("TRUNCATE invoice_lines, invoices, audit_events RESTART IDENTITY")
    if _count(conn, "invoices") == 0:
        _exec(conn, """
            INSERT INTO invoices (customer_id, issued_at, due_date, status, total, paid_at)
            SELECT 1 + floor(random()*100000)::int, ts, (ts + interval '30 days')::date, st, 0,
                   CASE WHEN st = 'PAID' THEN ts + random() * interval '25 days' END
            FROM (SELECT now() - random() * interval '1095 days' ts,
                         (ARRAY['PAID','PAID','PAID','OPEN','OVERDUE','VOID'])[1 + floor(random()*6)::int] st
                  FROM generate_series(1, %(n)s::int)) x
        """, {"n": n_inv}, f"invoices ({n_inv:,})")
        _exec(conn, """
            INSERT INTO invoice_lines (invoice_id, sku, qty, unit_price)
            SELECT i.invoice_id, 'SKU-' || lpad((floor(random()*5000))::text, 5, '0'),
                   1 + floor(random()*10)::int, round((1 + random()*199)::numeric, 2)
            FROM invoices i, LATERAL generate_series(1, 1 + (i.invoice_id %% %(m)s)) l
        """, {"m": max_lines}, "invoice_lines")
        _exec(conn, """
            UPDATE invoices i SET total = s.t
            FROM (SELECT invoice_id, sum(qty * unit_price) t FROM invoice_lines GROUP BY 1) s
            WHERE s.invoice_id = i.invoice_id
        """, None, "invoice totals")
    if _count(conn, "audit_events") == 0:
        # Three years of history, so "archive rows older than retention" has something to find.
        _exec(conn, """
            INSERT INTO audit_events (source, occurred_at, actor, action, payload)
            SELECT 'app', now() - random() * interval '1095 days',
                   'user' || (1 + floor(random()*500)::int),
                   (ARRAY['invoice.create','invoice.pay','invoice.void','login','export'])[1 + floor(random()*5)::int],
                   convert_to(md5(random()::text), 'UTF8')
            FROM generate_series(1, %(n)s::int)
        """, {"n": n_audit}, f"audit_events ({n_audit:,})")


def seed_analytics(conn, s: dict, force: bool) -> None:
    n_events = int(s.get("events", 1_000_000))
    days = int(s.get("rollup_days", 90))
    metrics = list(s.get("metrics", ["page_view", "signup", "checkout", "search"]))
    if force:
        conn.execute("TRUNCATE events, daily_rollups RESTART IDENTITY")
    if _count(conn, "events") == 0:
        _exec(conn, """
            INSERT INTO events (occurred_at, user_id, event_type, properties)
            SELECT now() - random() * make_interval(days => %(d)s::int),
                   1 + floor(random()*50000)::int,
                   (%(m)s::text[])[1 + floor(random() * array_length(%(m)s::text[], 1))::int],
                   jsonb_build_object('session', md5(random()::text), 'ms', floor(random()*5000)::int)
            FROM generate_series(1, %(n)s::int)
        """, {"n": n_events, "d": days, "m": metrics}, f"events ({n_events:,})")
    if _count(conn, "daily_rollups") == 0:
        _exec(conn, """
            INSERT INTO daily_rollups (day, metric, value)
            SELECT occurred_at::date, event_type, count(*) FROM events GROUP BY 1, 2
            ON CONFLICT DO NOTHING
        """, None, "daily_rollups")


PROFILES = {"orders": ("orders.sql", seed_orders),
            "billing": ("billing.sql", seed_billing),
            "analytics": ("analytics.sql", seed_analytics)}


def seed_database(cfg: Config, db: str, force: bool = False, roles_only: bool = False) -> None:
    d = cfg.db(db)
    schema_file, seeder = PROFILES[d.profile]
    log.info("seeding %s (profile %s)", db, d.profile)
    with connect(cfg, db, "admin", "loadsim/seed") as conn:
        conn.execute((SQL_DIR / schema_file).read_text())
        if not roles_only:
            seeder(conn, cfg.section("seed").get(d.profile, {}), force)
        setup_roles(conn, cfg, db)
        if not roles_only:
            from .prune import record_seed_marks
            record_seed_marks(conn, d.profile, replace=force)   # what prune must never delete
        _exec(conn, "ANALYZE", None, "analyze")
        try:
            conn.execute("SELECT pg_stat_statements_reset()")
        except psycopg.Error as exc:
            log.warning("  pg_stat_statements_reset failed (%s); is it in shared_preload_libraries?", exc)
    log.info("seeded %s", db)


def init_ops_store(cfg: Config) -> None:
    from .config import ops_store_credentials

    creds = ops_store_credentials(cfg)
    if creds is None:
        raise SystemExit("ops store not configured")
    # Create the ops store database itself if it doesn't exist yet (needs CREATEDB, as the master user has).
    import dataclasses
    server = dataclasses.replace(creds, dbname="postgres")
    try:
        with psycopg.connect(server.dsn("loadsim/init"), autocommit=True) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (creds.dbname,)).fetchone():
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(creds.dbname)))
                log.info("created ops store database %s", creds.dbname)
    except psycopg.Error as exc:
        log.warning("could not check/create database %s (%s); assuming it exists", creds.dbname, str(exc).strip())
    with psycopg.connect(creds.dsn("loadsim/init"), autocommit=True) as conn:
        conn.execute((SQL_DIR / "opsstore_sim.sql").read_text())
    log.info("ops store tables ready in %s", creds.dbname)
