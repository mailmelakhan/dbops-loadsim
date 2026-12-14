"""Reset the test fleet after a demo (design section 6, guard rails).

Removes stress data, drops demo indexes, resets pg_stat_statements, cancels
leftover simulator sessions and (only with an explicit flag) deletes
*-scrub-* temporary instances. Runs as the admin role because sim_rw has no DDL.
"""
from __future__ import annotations

import logging

from .config import Config
from .db import session

log = logging.getLogger(__name__)

# Indexes the seed creates; anything else on these tables is a demo/agent index.
SEEDED_INDEXES = {
    "customer_orders": {"customer_orders_pkey"},
}


def reset_database(cfg: Config, db: str, keep_baseline: bool = True, dry_run: bool = False) -> list[str]:
    profile = cfg.db(db).profile
    done: list[str] = []

    def act(conn, sql: str, label: str, params=None, optional: bool = False):
        done.append(label)
        if dry_run:
            log.info("[dry-run] %s: %s", db, label)
            return
        try:
            conn.execute(sql, params)
            log.info("%s: %s", db, label)
        except Exception as exc:
            if not optional:
                raise
            log.warning("%s: %s skipped (%s)", db, label, str(exc).strip())

    with session(cfg, db, "admin", "loadsim/reset") as conn:
        # Workload sessions are named loadsim/<scenario>/<run>; leave control/observe/reset alone.
        rows = conn.execute(
            "SELECT pid, application_name FROM pg_stat_activity "
            "WHERE datname = current_database() AND application_name LIKE 'loadsim/%%/%%' "
            "AND (%s = false OR application_name NOT LIKE 'loadsim/baseline/%%') "
            "AND pid <> pg_backend_pid()",
            (keep_baseline,)).fetchall()
        for pid, app in rows:
            act(conn, "SELECT pg_terminate_backend(%s)", f"terminate pid {pid} ({app})", (pid,))

        if profile == "orders":
            for table, keep in SEEDED_INDEXES.items():
                idx = conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname='public' AND tablename=%s",
                    (table,)).fetchall()
                for (name,) in idx:
                    if name not in keep:
                        act(conn, f'DROP INDEX CONCURRENTLY IF EXISTS public."{name}"', f"drop index {name}")
            # Invalid leftovers from an interrupted CREATE INDEX CONCURRENTLY
            for (name,) in conn.execute(
                    "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid "
                    "WHERE NOT i.indisvalid").fetchall():
                act(conn, f'DROP INDEX CONCURRENTLY IF EXISTS public."{name}"', f"drop invalid index {name}")

        if profile == "billing":
            (size,) = conn.execute("SELECT pg_total_relation_size('audit_events_sim')").fetchone()
            act(conn, "TRUNCATE audit_events_sim", f"truncate audit_events_sim ({size / 2**20:.0f} MB)")

        if profile == "analytics":
            # Return hot rows to plausible values (lock_contention keeps incrementing them).
            act(conn, "UPDATE daily_rollups SET value = least(value, 100000) WHERE day = current_date",
                "cap today's rollup counters")

        act(conn, "SELECT pg_stat_statements_reset()", "reset pg_stat_statements", optional=True)
        act(conn, "SELECT pg_stat_reset()", "reset table statistics counters", optional=True)
    return done


def reset_scrub_instances(cfg: Config, delete: bool = False, rds=None) -> list[str]:
    """Lists (or with delete=True, deletes) temporary *-scrub-* instances of the fleet."""
    from .aws import RdsProvider

    if cfg.local_mode:
        return []
    rds = rds or RdsProvider(cfg.region)
    fleet = {cfg.db(n).instance_id for n in cfg.postgres}
    found = [i["DBInstanceIdentifier"] for i in rds.list_instances()
             if any(i["DBInstanceIdentifier"].startswith(f"{f}-scrub-") for f in fleet)]
    for iid in found:
        if delete:
            rds.delete_instance(iid)
            log.info("deleting scrub instance %s", iid)
        else:
            log.info("scrub instance %s present (pass --delete-scrub-instances to delete)", iid)
    return found
