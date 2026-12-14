"""Unit tests: no database or AWS needed (providers are faked)."""
from datetime import datetime, timedelta, timezone

import pytest

from loadsim.config import load_config
from loadsim.control import NullControl, RunConflict
from loadsim.guard import GuardError, StorageMonitor, check_target, clamp_duration
from loadsim.scenarios import SCENARIOS
from loadsim.workload import ByteRate, daily_multiplier

CFG_YAML = """
region: us-east-1
ops_store: {enabled: false}
databases:
  orders-db:
    instance_id: orders-db
    profile: orders
    dbname: orders
    credentials:
      sim_rw: {dsn: "postgresql://sim_rw:x@orders-db.abc.rds.amazonaws.com:5432/orders"}
guard:
  required_tag: {key: "dbops:simulation", value: allowed}
  local_hosts: [127.0.0.1]
  default_duration_minutes: 20
  max_duration_minutes: 60
  storage_stop_pct: 92
scenarios:
  cpu_spike: {db: orders-db, sessions_max: 30}
"""


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("LOADSIM_LOCAL", raising=False)
    p = tmp_path / "c.yaml"
    p.write_text(CFG_YAML)
    return load_config(p)


class FakeRds:
    def __init__(self, tags, endpoint="orders-db.abc.rds.amazonaws.com", status="available", gb=20):
        self.inst = {"DBInstanceIdentifier": "orders-db", "Engine": "postgres", "DBInstanceStatus": status,
                     "Endpoint": {"Address": endpoint}, "AllocatedStorage": gb,
                     "TagList": [{"Key": k, "Value": v} for k, v in tags.items()]}

    def describe(self, _):
        return self.inst

    def tags(self, inst):
        return {t["Key"]: t["Value"] for t in inst["TagList"]}

    def allocated_bytes(self, _):
        return self.inst["AllocatedStorage"] * 1024 ** 3


class FakeCw:
    def __init__(self, free_bytes, age_s=60):
        self.point = (datetime.now(timezone.utc) - timedelta(seconds=age_s), float(free_bytes))
        self.calls = 0

    def latest(self, *a, **k):
        self.calls += 1
        return self.point


# --- guard rails --------------------------------------------------------------

def test_tagged_database_is_allowed(cfg):
    assert check_target(cfg, "orders-db", FakeRds({"dbops:simulation": "allowed"}))


def test_untagged_database_is_refused(cfg):
    with pytest.raises(GuardError, match="not tagged"):
        check_target(cfg, "orders-db", FakeRds({"env": "prod"}))


def test_wrong_tag_value_is_refused(cfg):
    with pytest.raises(GuardError):
        check_target(cfg, "orders-db", FakeRds({"dbops:simulation": "denied"}))


def test_secret_pointing_elsewhere_is_refused(cfg):
    rds = FakeRds({"dbops:simulation": "allowed"}, endpoint="prod-db.abc.rds.amazonaws.com")
    with pytest.raises(GuardError, match="does not match"):
        check_target(cfg, "orders-db", rds)


def test_unavailable_instance_is_refused(cfg):
    with pytest.raises(GuardError, match="not available"):
        check_target(cfg, "orders-db", FakeRds({"dbops:simulation": "allowed"}, status="stopped"))


def test_local_mode_only_allows_listed_hosts(cfg, monkeypatch):
    monkeypatch.setenv("LOADSIM_LOCAL", "1")
    with pytest.raises(GuardError, match="local_hosts"):
        check_target(cfg, "orders-db")      # host is an RDS endpoint, not 127.0.0.1


def test_duration_is_capped(cfg):
    assert clamp_duration(cfg, None) == 20
    assert clamp_duration(cfg, 500) == 60
    with pytest.raises(GuardError):
        clamp_duration(cfg, -1)


def test_storage_estimate_adds_bytes_written_since_datapoint(cfg):
    gb = 1024 ** 3
    cw = FakeCw(free_bytes=6 * gb, age_s=90)          # 14 of 20 GB used = 70%
    mon = StorageMonitor(cfg, "orders-db", conn=None, cw=cw, rds=FakeRds({}, gb=20))
    assert mon.used_pct() == pytest.approx(70.0)
    mon.record_write(2 * gb)                           # written after the datapoint
    assert mon.used_pct() == pytest.approx(80.0)
    assert cw.calls == 1                               # datapoint cached between checks


def test_storage_unknown_fails_closed(cfg):
    class NoData(FakeCw):
        def latest(self, *a, **k):
            return None
    mon = StorageMonitor(cfg, "orders-db", conn=None, cw=NoData(0), rds=FakeRds({}))
    assert mon.used_pct() is None
    mon.last_known_at -= 1000
    with pytest.raises(GuardError, match="failing closed"):
        mon.used_pct()


# --- parameters -----------------------------------------------------------------

def test_params_merge_class_config_and_overrides(cfg):
    p = SCENARIOS["cpu_spike"].resolve_params(cfg, {"sessions_min": "10"})
    assert p["sessions_max"] == 30 and p["sessions_min"] == 10 and p["ramp_seconds"] == 60


@pytest.mark.parametrize("override", [{"sessions_max": 1000}, {"nope": 1}, {"sessions_min": "x"}])
def test_bad_params_rejected(cfg, override):
    with pytest.raises(ValueError):
        SCENARIOS["cpu_spike"].resolve_params(cfg, override)


def test_storage_stop_cannot_exceed_guard(cfg):
    with pytest.raises(ValueError):
        SCENARIOS["storage_growth"].resolve_params(cfg, {"stop_at_pct": 99})


def test_bool_and_choice_params(cfg):
    p = SCENARIOS["long_transaction"].resolve_params(cfg, {"block_baseline": "false", "end_action": "commit"})
    assert p["block_baseline"] is False and p["end_action"] == "commit"
    with pytest.raises(ValueError):
        SCENARIOS["long_transaction"].resolve_params(cfg, {"end_action": "drop table"})


def test_every_scenario_defaults_are_valid(cfg):
    for cls in SCENARIOS.values():
        cls.resolve_params(cfg, {})


# --- workload helpers and control -------------------------------------------------

def test_daily_curve_peaks_at_peak_hour():
    peak = daily_multiplier(datetime(2026, 1, 1, 14, tzinfo=timezone.utc), 0.4, 14)
    trough = daily_multiplier(datetime(2026, 1, 1, 2, tzinfo=timezone.utc), 0.4, 14)
    assert peak == pytest.approx(1.4) and trough == pytest.approx(0.6)


def test_byte_rate_paces():
    r = ByteRate(bytes_per_sec=1000)
    assert r.delay() == 0
    r.add(5000)
    assert 4.5 < r.delay() <= 5.0


def test_one_active_scenario_per_database():
    c = NullControl()
    c.create_run("orders-db", "cpu_spike", {}, "a")
    c.create_run("*", "baseline", {}, "loadsim")           # baseline runs alongside
    with pytest.raises(RunConflict):
        c.create_run("orders-db", "connection_storm", {}, "b")
    c.create_run("billing-db", "storage_growth", {}, "b")


# --------------------------------------------------------------------------- prune

def test_prune_targets_cover_baseline_tables():
    from loadsim.prune import PRUNE_TARGETS
    as_tuples = {p: [(t.table, t.id_col, t.age_col, t.children) for t in ts] for p, ts in PRUNE_TARGETS.items()}
    assert as_tuples == {
        "orders": [("customer_orders", "order_id", "order_date", ())],
        "billing": [("invoices", "invoice_id", "issued_at", (("invoice_lines", "invoice_id"),)),
                    ("audit_events_app", "event_id", "occurred_at", ())],
        "analytics": [("events", "event_id", "occurred_at", ())],
    }
    assert "ddb_orders" not in PRUNE_TARGETS


PRUNE_CFG = CFG_YAML.replace("guard:", """  orders-ddb:
    engine: dynamodb
    profile: ddb_orders
    table_prefix: t-
guard:""")


class _FakeControl(NullControl):
    def __init__(self, runs):
        super().__init__()
        self.runs, self.audits = runs, []

    def active_runs(self):
        return self.runs

    def audit(self, actor, event, outcome, db=None, action_id=None, details=None):
        self.audits.append((actor, event, outcome, db, details))


@pytest.fixture
def prune_env(tmp_path, monkeypatch):
    import loadsim.control
    import loadsim.prune
    monkeypatch.delenv("LOADSIM_LOCAL", raising=False)
    monkeypatch.delenv("LOADSIM_ENV", raising=False)
    p = tmp_path / "c.yaml"
    p.write_text(PRUNE_CFG)
    calls, state = [], {"runs": []}

    def fake_prune(cfg, db, keep_days, dry_run=False, **kw):
        calls.append((db, keep_days, dry_run))
        return {"db": db, "status": "pruned", "deleted": {"customer_orders": 0}, "message": ""}

    ctl = _FakeControl(state["runs"])
    monkeypatch.setattr(loadsim.prune, "prune_database", fake_prune)
    monkeypatch.setattr(loadsim.control, "make_control", lambda cfg: ctl)
    return str(p), calls, ctl


def test_prune_refuses_during_stress_run(prune_env, capsys):
    from loadsim.cli import main
    path, calls, ctl = prune_env
    ctl.runs.append({"db": "orders-db", "scenario": "cpu_spike", "run_id": "x"})
    assert main(["--config", path, "prune", "--db", "orders-db"]) == 2
    assert "refused" in capsys.readouterr().out
    assert calls == []


def test_prune_ignores_baseline_run(prune_env):
    from loadsim.cli import main
    path, calls, ctl = prune_env
    ctl.runs.append({"db": "orders-db", "scenario": "baseline", "run_id": "x"})
    assert main(["--config", path, "prune", "--db", "orders-db", "--keep-days", "3"]) == 0
    assert calls == [("orders-db", 3, False)]
    assert ctl.audits and ctl.audits[0][1] == "simulator.prune"


def test_prune_skips_dynamodb_targets(prune_env):
    from loadsim.cli import main
    path, calls, _ = prune_env
    assert main(["--config", path, "prune", "--dry-run"]) == 0
    assert calls == [("orders-db", 7, True)]


def test_prune_skips_database_not_created_yet(cfg, monkeypatch):
    # Between deploy and first seed the nightly prune must end "skipped", not "failed".
    import psycopg
    import loadsim.prune as P

    def missing(*a, **kw):
        raise psycopg.OperationalError('connection failed: connection to server at "10.0.0.5", port 5432 failed: '
                                       'FATAL:  database "orders" does not exist')
    monkeypatch.setattr(P, "connect", missing)
    r = P.prune_database(cfg, "orders-db", keep_days=7)
    assert r["status"] == "skipped" and "not created" in r["message"] and r["deleted"] == {}


def test_prune_other_connection_errors_still_raise(cfg, monkeypatch):
    import psycopg
    import loadsim.prune as P

    def refused(*a, **kw):
        raise psycopg.OperationalError("connection failed: Connection refused")
    monkeypatch.setattr(P, "connect", refused)
    with pytest.raises(psycopg.OperationalError):
        P.prune_database(cfg, "orders-db", keep_days=7)


# --------------------------------------------------------------------------- one baseline at a time

def test_second_baseline_is_refused(cfg):
    from loadsim.baseline import BaselineAlreadyRunning, run_baseline
    ctl = _FakeControl([{"db": "*", "scenario": "baseline", "run_id": "b1", "requested_by": "ui"}])
    with pytest.raises(BaselineAlreadyRunning):
        run_baseline(cfg, None, ctl)


def test_cli_baseline_already_running_exits_3(prune_env, capsys):
    # 3 is listed in loadsim-baseline.service's SuccessExitStatus: systemd neither retries nor reports failure.
    from loadsim.cli import main
    path, _, ctl = prune_env
    ctl.runs.append({"db": "*", "scenario": "baseline", "run_id": "b1", "requested_by": "ui"})
    assert main(["--config", path, "baseline"]) == 3
    assert "already running" in capsys.readouterr().out
