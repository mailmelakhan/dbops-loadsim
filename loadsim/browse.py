"""Read-only data browsing for the UI.

Runs as sim_rw inside READ ONLY transactions with a statement timeout, so the
browser can look at everything the simulator wrote but cannot change anything.
"""
from __future__ import annotations

import re

from psycopg import sql

from .config import Config
from .db import connect

ROLE = "sim_rw"
TIMEOUT_MS = 30_000

TABLES_SQL = """
SELECT c.relname,
       CASE WHEN c.relkind = 'p'
            THEN (SELECT coalesce(sum(greatest(ch.reltuples, 0)), 0) FROM pg_inherits i
                  JOIN pg_class ch ON ch.oid = i.inhrelid WHERE i.inhparent = c.oid)
            ELSE greatest(c.reltuples, 0) END::bigint AS approx_rows,
       CASE WHEN c.relkind = 'p'
            THEN (SELECT coalesce(sum(pg_total_relation_size(i.inhrelid)), 0) FROM pg_inherits i
                  WHERE i.inhparent = c.oid)
            ELSE pg_total_relation_size(c.oid) END AS bytes
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition
ORDER BY c.relname
"""

_ALLOWED_START = re.compile(r"^\s*(select|with|explain|table|values|show)\b", re.IGNORECASE)
_BLOCKED_FUNCS = re.compile(r"\b(pg_terminate_backend|pg_cancel_backend|set_config|pg_reload_conf|"
                            r"pg_stat_reset\w*|pg_stat_statements_reset|dblink\w*|lo_\w+)\s*\(", re.IGNORECASE)


def _conn(cfg: Config, db: str):
    conn = connect(cfg, db, ROLE, "loadsim-ui/browse", autocommit=False)
    conn.execute("SET TRANSACTION READ ONLY")
    conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(TIMEOUT_MS),))
    return conn


def _cell(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(v)):,} bytes>"
    return v


def list_tables(cfg: Config, db: str) -> list[dict]:
    with _conn(cfg, db) as conn:
        rows = conn.execute(TABLES_SQL).fetchall()
        conn.rollback()
    return [{"table": r[0], "approx_rows": r[1], "size_mb": round(r[2] / 2**20, 1)} for r in rows]


def preview(cfg: Config, db: str, table: str, limit: int = 50) -> tuple[list[str], list[tuple]]:
    """Newest rows first (ordered by the first column)."""
    if table not in {t["table"] for t in list_tables(cfg, db)}:
        raise ValueError(f"unknown table {table!r}")
    with _conn(cfg, db) as conn:
        cur = conn.execute(sql.SQL("SELECT * FROM {} ORDER BY 1 DESC LIMIT %s").format(sql.Identifier(table)),
                           (int(limit),))
        cols = [d.name for d in cur.description]
        rows = [tuple(_cell(v) for v in r) for r in cur.fetchall()]
        conn.rollback()
    return cols, rows


def exact_count(cfg: Config, db: str, table: str) -> int:
    if table not in {t["table"] for t in list_tables(cfg, db)}:
        raise ValueError(f"unknown table {table!r}")
    with _conn(cfg, db) as conn:
        (n,) = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()
        conn.rollback()
    return n


def run_query(cfg: Config, db: str, query: str, max_rows: int = 500) -> tuple[list[str], list[tuple], bool]:
    """Runs one read-only query. Returns columns, rows and whether the result was cut at max_rows."""
    q = query.strip().rstrip(";").strip()
    if not q:
        raise ValueError("enter a query")
    if ";" in q:
        raise ValueError("run one statement at a time")
    if not _ALLOWED_START.match(q):
        raise ValueError("only read queries (SELECT, WITH, EXPLAIN, SHOW) can run here")
    if _BLOCKED_FUNCS.search(q):
        raise ValueError("session and server functions can't be called from the browser")
    with _conn(cfg, db) as conn:
        cur = conn.execute(q)
        if cur.description is None:
            conn.rollback()
            return [], [], False
        cols = [d.name for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
        conn.rollback()
    cut = len(rows) > max_rows
    return cols, [tuple(_cell(v) for v in r) for r in rows[:max_rows]], cut
