"""Show what the DB probe and alarms would see right now, per database.

Uses agent_ro. Handy for checking that a scenario is actually producing the
pressure it should before waiting on CloudWatch.
"""
from __future__ import annotations

from .config import Config
from .db import session

PROBE_SQL = """
SELECT
  (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend')            AS connections,
  current_setting('max_connections')::int                                                  AS max_connections,
  (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND state = 'idle') AS idle,
  (SELECT coalesce(max(extract(epoch FROM now() - xact_start)), 0)::int FROM pg_stat_activity
     WHERE xact_start IS NOT NULL AND backend_type = 'client backend' AND pid <> pg_backend_pid()) AS longest_txn_s,
  (SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0)    AS blocked_sessions,
  pg_database_size(current_database())                                                     AS db_bytes
"""

TOP_SQL = """
SELECT round(100 * total_exec_time / nullif(sum(total_exec_time) OVER (), 0))::int AS pct,
       calls, round(mean_exec_time::numeric, 1) AS mean_ms, left(regexp_replace(query, '\\s+', ' ', 'g'), 90) AS query
FROM pg_stat_statements WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY total_exec_time DESC LIMIT %s
"""


def observe(cfg: Config, db: str, role: str = "agent_ro", top: int = 3) -> dict:
    with session(cfg, db, role, "loadsim/observe") as conn:
        cols = ["connections", "max_connections", "idle", "longest_txn_s", "blocked_sessions", "db_bytes"]
        out = dict(zip(cols, conn.execute(PROBE_SQL).fetchone()))
        out["connections_pct"] = round(100 * out["connections"] / out["max_connections"], 1)
        try:
            out["top_statements"] = [dict(zip(["pct", "calls", "mean_ms", "query"], r))
                                     for r in conn.execute(TOP_SQL, (top,)).fetchall()]
        except Exception as exc:
            out["top_statements"] = f"unavailable: {exc}"
    return out


def format_observation(db: str, o: dict) -> str:
    lines = [f"{db}: connections {o['connections']}/{o['max_connections']} ({o['connections_pct']}%, "
             f"{o['idle']} idle)  longest txn {o['longest_txn_s']}s  blocked {o['blocked_sessions']}  "
             f"size {o['db_bytes'] / 2**20:.0f} MB"]
    if isinstance(o["top_statements"], list):
        for s in o["top_statements"]:
            lines.append(f"    {s['pct']:>3}% calls={s['calls']:<8} mean={s['mean_ms']}ms  {s['query']}")
    return "\n".join(lines)
