"""Keep the Postgres test databases at their seeded size while the baseline runs 24/7.

The baseline only ever inserts. ``loadsim seed`` records each table's highest id in ``loadsim_admin.seed_marks``
(the seed's high-water mark). ``prune_database`` deletes rows above that mark that are older than
``keep_days``, so seed data (which carries historical timestamps on purpose) is never touched. Runs as the
admin role, because ``sim_rw`` has no DELETE.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass

import psycopg

from .config import Config
from .db import app_name, connect

log = logging.getLogger(__name__)

# Its own schema, owned by the admin user, with no USAGE for anyone else: setup_roles hands every table in
# `public` to app_owner (agent_rw is a member) and grants sim_rw UPDATE there, and a lowered mark would let
# prune delete seed rows.
MARKS_SCHEMA = "loadsim_admin"
MARKS_TABLE = f"{MARKS_SCHEMA}.seed_marks"
APP_ROLES = ("sim_rw", "agent_ro", "agent_rw")
# psycopg gives connection errors no SQLSTATE, so "database does not exist" (3D000) is matched by its message.
_NO_DATABASE = re.compile(r'database "[^"]*" does not exist')


@dataclass(frozen=True)
class PruneTarget:
    table: str
    id_col: str
    age_col: str
    children: tuple[tuple[str, str], ...] = ()   # (child table, foreign-key column), deleted first


PRUNE_TARGETS: dict[str, list[PruneTarget]] = {
    "orders": [PruneTarget("customer_orders", "order_id", "order_date")],
    "billing": [PruneTarget("invoices", "invoice_id", "issued_at", (("invoice_lines", "invoice_id"),)),
                PruneTarget("audit_events_app", "event_id", "occurred_at")],
    "analytics": [PruneTarget("events", "event_id", "occurred_at")],
}


def _has_marks(conn) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (MARKS_TABLE,)).fetchone()[0]


def record_seed_marks(conn, profile: str, replace: bool = True) -> dict[str, int]:
    """Store each prune target's current max id. ``replace=False`` keeps marks that already exist, so a
    re-seed without --force doesn't turn baseline rows added since into "seed" rows."""
    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {MARKS_SCHEMA} AUTHORIZATION CURRENT_USER")
    conn.execute(f"REVOKE ALL ON SCHEMA {MARKS_SCHEMA} FROM PUBLIC")
    conn.execute(f"CREATE TABLE IF NOT EXISTS {MARKS_TABLE} (table_name text PRIMARY KEY, "
                 "max_id bigint NOT NULL, recorded_at timestamptz NOT NULL DEFAULT now())")
    conn.execute(f"REVOKE ALL ON {MARKS_TABLE} FROM PUBLIC")
    for role in (*APP_ROLES, "app_owner"):
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            conn.execute(f'REVOKE ALL ON SCHEMA {MARKS_SCHEMA} FROM "{role}"')
            conn.execute(f'REVOKE ALL ON {MARKS_TABLE} FROM "{role}"')
    on_conflict = ("DO UPDATE SET max_id = EXCLUDED.max_id, recorded_at = now()" if replace else "DO NOTHING")
    marks = {}
    for t in PRUNE_TARGETS.get(profile, []):
        (top,) = conn.execute(f"SELECT coalesce(max({t.id_col}), 0) FROM {t.table}").fetchone()
        conn.execute(f"INSERT INTO {MARKS_TABLE} (table_name, max_id) VALUES (%s, %s) ON CONFLICT (table_name) "
                     + on_conflict, (t.table, top))
        marks[t.table] = top
    return marks


def prune_database(cfg: Config, db: str, keep_days: int, dry_run: bool = False,
                   batch: int = 5000, pause_s: float = 0.2) -> dict:
    """Delete rows the baseline added above the seed mark and older than ``keep_days``; returns
    ``{"db", "status": "pruned"|"skipped"|"dry-run", "deleted": {table: rows}, "message"}``."""
    targets = PRUNE_TARGETS.get(cfg.db(db).profile, [])
    result = {"db": db, "status": "skipped", "deleted": {}, "message": ""}
    if not targets:
        result["message"] = "nothing to prune for this profile"
        return result
    try:
        conn = connect(cfg, db, "admin", app_name("prune", uuid.uuid4().hex))
    except psycopg.OperationalError as exc:
        if not _NO_DATABASE.search(str(exc)):
            raise
        result["message"] = "database not created yet (Setup → Create Postgres databases, then Seed)"
        return result
    with conn:
        if not _has_marks(conn):
            result["message"] = "no seed marks yet (run loadsim seed first)"
            return result
        marks = dict(conn.execute(f"SELECT table_name, max_id FROM {MARKS_TABLE}").fetchall())
        missing = [t.table for t in targets if t.table not in marks]
        if missing:
            result["message"] = f"no seed mark for {', '.join(missing)}"
            return result
        deleted: dict[str, int] = {}
        for t in targets:
            where = f"{t.id_col} > %s AND {t.age_col} < now() - make_interval(days => %s)"
            args = (marks[t.table], int(keep_days))
            counts = {t.table: 0, **{child: 0 for child, _ in t.children}}
            if dry_run:
                counts[t.table] = conn.execute(f"SELECT count(*) FROM {t.table} WHERE {where}", args).fetchone()[0]
                for child, fk in t.children:
                    counts[child] = conn.execute(
                        f"SELECT count(*) FROM {child} WHERE {fk} IN (SELECT {t.id_col} FROM {t.table} "
                        f"WHERE {where})", args).fetchone()[0]
            else:
                while True:
                    with conn.transaction():
                        ids = [r[0] for r in conn.execute(
                            f"SELECT {t.id_col} FROM {t.table} WHERE {where} ORDER BY {t.id_col} LIMIT %s",
                            (*args, batch))]
                        if not ids:
                            break
                        for child, fk in t.children:
                            counts[child] += conn.execute(f"DELETE FROM {child} WHERE {fk} = ANY(%s)", (ids,)).rowcount
                        counts[t.table] += conn.execute(
                            f"DELETE FROM {t.table} WHERE {t.id_col} = ANY(%s)", (ids,)).rowcount
                    time.sleep(pause_s)
                for table, n in counts.items():
                    if n:
                        conn.execute(f"VACUUM {table}")   # plain VACUUM: space is reused, the disk stays flat
            deleted.update(counts)
            log.info("%s: %s %s", db, "would delete" if dry_run else "deleted", counts)
    result.update(status="dry-run" if dry_run else "pruned", deleted=deleted)
    return result


__all__ = ["PRUNE_TARGETS", "PruneTarget", "prune_database", "record_seed_marks"]
