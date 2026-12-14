"""PostgreSQL connection helpers (psycopg 3)."""
from __future__ import annotations

import contextlib
import logging
from typing import Iterator

import psycopg
from psycopg.types.numeric import Int8Dumper

from .config import Config, credentials_for

log = logging.getLogger(__name__)


def app_name(scenario: str, run_id: str | None = None) -> str:
    """Every simulator session is tagged so stop/reset can find it in pg_stat_activity."""
    return f"loadsim/{scenario}/{(run_id or 'adhoc')[:8]}"


def connect(cfg: Config, db: str, role: str, application_name: str,
            autocommit: bool = True, **settings: str | int) -> psycopg.Connection:
    creds = credentials_for(cfg, db, role)
    conn = psycopg.connect(creds.dsn(application_name), autocommit=autocommit)
    if role == cfg.guard.get("required_role", "sim_rw"):
        # psycopg sends small ints as int2 and larger ones as int4, which gives the same
        # workload statement two pg_stat_statements entries. Workload sessions always
        # send int8 so each statement has one entry, like a typical application driver.
        conn.adapters.register_dumper(int, Int8Dumper)
    for key, value in settings.items():
        conn.execute("SELECT set_config(%s, %s, false)", (key, str(value)))
    return conn


@contextlib.contextmanager
def session(cfg: Config, db: str, role: str, application_name: str = "loadsim",
            **settings) -> Iterator[psycopg.Connection]:
    conn = connect(cfg, db, role, application_name, **settings)
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def cancel_quietly(conn: psycopg.Connection | None) -> None:
    """Cancel an in-flight statement from another thread, then close."""
    if conn is None:
        return
    with contextlib.suppress(Exception):
        if hasattr(conn, "cancel_safe"):
            conn.cancel_safe(timeout=5)
        else:
            conn.cancel()
    with contextlib.suppress(Exception):
        conn.close()


def cancel_sessions_server_side(conn: psycopg.Connection, app_prefix: str,
                                terminate: bool = False) -> int:
    """Belt and braces: cancel any remaining sessions of this run by application_name.

    A role may signal backends of the same role, so sim_rw can clean up after itself.
    """
    fn = "pg_terminate_backend" if terminate else "pg_cancel_backend"
    rows = conn.execute(
        f"SELECT {fn}(pid) FROM pg_stat_activity "
        "WHERE application_name LIKE %s AND pid <> pg_backend_pid()",
        (app_prefix + "%",)).fetchall()
    return sum(1 for (ok,) in rows if ok)
