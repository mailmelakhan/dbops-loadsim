"""Integration tests against a local PostgreSQL 16 seeded with `loadsim seed`.

Run with:  LOADSIM_TEST_PG=1 LOADSIM_LOCAL=1 LOADSIM_CONFIG=config/loadsim.local.yaml pytest -m integration
"""
import os
import threading
import time

import pytest

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(os.environ.get("LOADSIM_TEST_PG") != "1", reason="needs local PostgreSQL")]


@pytest.fixture(scope="module")
def cfg():
    from loadsim.config import load_config
    return load_config()


def test_guard_refuses_superuser(cfg):
    from loadsim.db import session
    from loadsim.guard import GuardError, check_session_role
    with session(cfg, "orders-db", "admin") as conn, pytest.raises(GuardError):
        check_session_role(conn, cfg)


def test_sim_role_passes_and_cannot_ddl(cfg):
    import psycopg
    from loadsim.db import session
    from loadsim.guard import check_session_role
    with session(cfg, "orders-db", "sim_rw") as conn:
        check_session_role(conn, cfg)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE should_fail (x int)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM customer_orders WHERE false")


def test_agent_ro_cannot_read_pii(cfg):
    import psycopg
    from loadsim.db import session
    with session(cfg, "orders-db", "agent_ro") as conn:
        conn.execute("SELECT customer_id FROM customers LIMIT 1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT customer_email FROM customers LIMIT 1")


@pytest.mark.parametrize("scenario,db,params,check", [
    ("cpu_spike", "orders-db", {"sessions_min": 2, "sessions_max": 3, "ramp_seconds": 0},
     lambda o, s: s["ops_total"] > 0),
    ("lock_contention", "analytics-db", {"sessions": 8, "hot_rows": 1, "hold_ms": 300},
     lambda o, s: o["blocked_sessions"] >= 3),
    ("long_transaction", "analytics-db", {"hold_minutes": 0.5},
     lambda o, s: o["longest_txn_s"] >= 4),
    ("connection_storm", "analytics-db", {"target_pct": 50, "ramp_seconds": 0},
     lambda o, s: o["connections_pct"] >= 40),
])
def test_scenario_produces_its_signal_and_cleans_up(cfg, scenario, db, params, check):
    from loadsim.control import NullControl
    from loadsim.observe import observe
    from loadsim.runner import run_scenario

    result: dict = {}
    ctl = NullControl()
    t = threading.Thread(target=lambda: result.update(run_scenario(
        cfg, scenario, db, params, 0.25, ctl, install_signal_handlers=False)))
    t.start()
    time.sleep(8)
    seen = observe(cfg, db)
    run_id = next(iter(ctl.runs))
    ctl.request_stop(run_id, "test")
    t.join(60)
    assert result["status"] in ("stopped", "completed"), result
    assert check(seen, result["summary"]), (seen, result["summary"])
    time.sleep(1)
    after = observe(cfg, db)
    assert after["blocked_sessions"] == 0
    from loadsim.db import session
    with session(cfg, db, "admin") as conn:
        (left,) = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE %s",
                               (f"loadsim/{scenario}/%",)).fetchone()
    assert left == 0


def test_ui_launch_and_stop_roundtrip(cfg):
    """Launcher (local mode) -> subprocess -> heartbeat -> Stop -> status stopped."""
    from loadsim.control import RunConflict, make_control
    from loadsim.launcher import Launcher

    ctl = make_control(cfg)
    ctl.expire_stale(0)
    for r in ctl.active_runs():
        ctl.request_stop(str(r["run_id"]), "test")
    launcher = Launcher(cfg, ctl)
    run_id = launcher.start("cpu_spike", "orders-db", {"sessions_min": 2, "sessions_max": 2}, 5, "tester")
    with pytest.raises(RunConflict):
        launcher.start("connection_storm", "orders-db", {}, 5, "tester")
    for _ in range(30):
        row = ctl.get(run_id)
        if row["status"] == "running" and (row["stats"] or {}).get("ops_total"):
            break
        time.sleep(1)
    assert row["status"] == "running", row
    assert launcher.stop(run_id, "tester")
    for _ in range(30):
        row = ctl.get(run_id)
        if row["status"] == "stopped":
            break
        time.sleep(1)
    assert row["status"] == "stopped" and row["stop_requested_by"] == "tester"
    launcher._procs[run_id].wait(15)


# --------------------------------------------------------------------------- prune

def _admin(cfg, db):
    from loadsim.db import connect
    return connect(cfg, db, "admin", "loadsim/test")


def _mark(conn, table):
    from loadsim.prune import MARKS_TABLE
    return conn.execute(f"SELECT max_id FROM {MARKS_TABLE} WHERE table_name = %s", (table,)).fetchone()[0]


def test_seed_records_marks(cfg):
    from loadsim.prune import PRUNE_TARGETS, record_seed_marks
    with _admin(cfg, "orders-db") as conn:
        record_seed_marks(conn, "orders")
        for t in PRUNE_TARGETS["orders"]:
            (top,) = conn.execute(f"SELECT coalesce(max({t.id_col}), 0) FROM {t.table}").fetchone()
            assert _mark(conn, t.table) == top


def test_prune_deletes_only_old_rows_above_mark(cfg):
    from loadsim.prune import prune_database, record_seed_marks
    with _admin(cfg, "orders-db") as conn:
        record_seed_marks(conn, "orders")
        mark = _mark(conn, "customer_orders")
        conn.execute("UPDATE customer_orders SET order_date = now() - interval '10 days' "
                     "WHERE order_id = (SELECT min(order_id) FROM customer_orders)")
        ins = ("INSERT INTO customer_orders (customer_id, order_date, status, amount, channel) "
               "VALUES (1, now() - make_interval(days => %s), 'NEW', 1, 'web') RETURNING order_id")
        old = [conn.execute(ins, (10,)).fetchone()[0] for _ in range(3)]
        new = [conn.execute(ins, (0,)).fetchone()[0] for _ in range(2)]
    r = prune_database(cfg, "orders-db", keep_days=7)
    assert r["status"] == "pruned" and r["deleted"] == {"customer_orders": 3}
    with _admin(cfg, "orders-db") as conn:
        left = {row[0] for row in conn.execute("SELECT order_id FROM customer_orders WHERE order_id > %s", (mark,))}
        assert left.isdisjoint(old) and set(new) <= left
        assert conn.execute("SELECT count(*) FROM customer_orders WHERE order_id <= %s "
                            "AND order_date < now() - interval '7 days'", (mark,)).fetchone()[0] >= 1


def test_prune_dry_run_deletes_nothing(cfg):
    from loadsim.prune import prune_database, record_seed_marks
    with _admin(cfg, "orders-db") as conn:
        record_seed_marks(conn, "orders")
        conn.execute("INSERT INTO customer_orders (customer_id, order_date, status, amount, channel) "
                     "VALUES (1, now() - interval '30 days', 'NEW', 1, 'web')")
        (before,) = conn.execute("SELECT count(*) FROM customer_orders").fetchone()
    r = prune_database(cfg, "orders-db", keep_days=7, dry_run=True)
    assert r["status"] == "dry-run" and r["deleted"]["customer_orders"] >= 1
    with _admin(cfg, "orders-db") as conn:
        assert conn.execute("SELECT count(*) FROM customer_orders").fetchone()[0] == before


def test_prune_cascades_invoice_lines(cfg):
    from loadsim.prune import prune_database, record_seed_marks
    with _admin(cfg, "billing-db") as conn:
        record_seed_marks(conn, "billing")
        def invoice(days):
            (inv,) = conn.execute("INSERT INTO invoices (customer_id, issued_at, due_date, status) VALUES "
                                  "(1, now() - make_interval(days => %s), current_date, 'OPEN') "
                                  "RETURNING invoice_id", (days,)).fetchone()
            conn.execute("INSERT INTO invoice_lines (invoice_id, sku, qty, unit_price) VALUES (%s,'X',1,1)", (inv,))
            return inv
        old, new = invoice(10), invoice(0)
    r = prune_database(cfg, "billing-db", keep_days=7)
    assert r["deleted"]["invoices"] == 1 and r["deleted"]["invoice_lines"] == 1
    with _admin(cfg, "billing-db") as conn:
        assert conn.execute("SELECT count(*) FROM invoice_lines WHERE invoice_id = %s", (old,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM invoice_lines WHERE invoice_id = %s", (new,)).fetchone()[0] == 1


def test_prune_without_marks_skips(cfg):
    from loadsim.prune import prune_database
    with _admin(cfg, "analytics-db") as conn:
        from loadsim.prune import MARKS_TABLE
        conn.execute(f"DROP TABLE IF EXISTS {MARKS_TABLE}")
        (before,) = conn.execute("SELECT count(*) FROM events").fetchone()
    r = prune_database(cfg, "analytics-db", keep_days=0)
    assert r["status"] == "skipped"
    with _admin(cfg, "analytics-db") as conn:
        assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == before


def test_seed_marks_stay_admin_only_after_reseed(cfg):
    # setup_roles hands public tables to app_owner (agent_rw is a member) and grants sim_rw UPDATE on them;
    # the marks must survive a re-seed untouchable by every app role, or prune could delete seed rows.
    from loadsim.prune import MARKS_TABLE, record_seed_marks
    from loadsim.seed import setup_roles
    with _admin(cfg, "orders-db") as conn:
        record_seed_marks(conn, "orders")
        setup_roles(conn, cfg, "orders-db")          # what any later `loadsim seed` does
        (admin,) = conn.execute("SELECT current_user").fetchone()
        (owner,) = conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass(%s)",
                                (MARKS_TABLE,)).fetchone()
        assert owner == admin
        for role in ("sim_rw", "agent_ro", "agent_rw", "app_owner"):
            if "." in MARKS_TABLE:
                schema = MARKS_TABLE.split(".")[0]
                assert not conn.execute("SELECT has_schema_privilege(%s, %s, 'USAGE')",
                                        (role, schema)).fetchone()[0], role
            for priv in ("SELECT", "UPDATE", "DELETE"):
                assert not conn.execute("SELECT has_table_privilege(%s, %s, %s)",
                                        (role, MARKS_TABLE, priv)).fetchone()[0], (role, priv)
