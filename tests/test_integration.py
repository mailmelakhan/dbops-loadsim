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
