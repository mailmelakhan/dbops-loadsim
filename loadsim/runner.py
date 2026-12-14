"""Runs one stress scenario from start to clean stop.

Stops on whichever comes first: the deadline (max duration), a Stop click in
the UI (stop_requested in the ops store), SIGTERM/SIGINT (ECS StopTask or
Ctrl-C), the scenario finishing on its own, or a guard rail tripping.
"""
from __future__ import annotations

import logging
import signal
import threading
import time
from datetime import timedelta

from .baseline import _metrics_publisher
from .config import Config
from .control import Control, NullControl
from .guard import GuardError, check_target, clamp_duration, utcnow
from .scenarios import SCENARIOS

log = logging.getLogger(__name__)
TICK_S = 2.0
HEARTBEAT_S = 5.0


def run_scenario(cfg: Config, scenario: str, db: str | None, params: dict | None = None,
                 duration_minutes: float | None = None, control: Control | None = None,
                 run_id: str | None = None, requested_by: str = "cli",
                 install_signal_handlers: bool = True) -> dict:
    control = control or NullControl()

    if run_id:                                      # launched by the UI: parameters come from the row
        row = control.get(run_id)
        if row is None:
            raise SystemExit(f"run {run_id} not found in ops store")
        if row["status"] != "requested":
            raise SystemExit(f"run {run_id} is {row['status']}, not requested")
        scenario, db = row["scenario"], row["db"]
        params = dict(row["params"] or {})
        duration_minutes = params.pop("duration_minutes", duration_minutes)
        requested_by = row["requested_by"]

    if scenario not in SCENARIOS:
        raise SystemExit(f"unknown scenario {scenario!r}; choose from {', '.join(SCENARIOS)}")
    cls = SCENARIOS[scenario]
    db = db or cls.default_db(cfg)
    if not db:
        raise SystemExit(f"{scenario}: no target database given and no default in config")

    stop = threading.Event()
    if install_signal_handlers:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())

    try:
        resolved = cls.resolve_params(cfg, params)
        minutes = clamp_duration(cfg, duration_minutes)
        if run_id is None:
            control.expire_stale(int(cfg.guard.get("heartbeat_stale_seconds", 120)))
            run_id = control.create_run(db, scenario, {**resolved, "duration_minutes": minutes}, requested_by)
        if cfg.db(db).is_dynamodb:
            from .ddb.common import check_tables
            check_tables(cfg, db)
        else:
            check_target(cfg, db)
        sc = cls(cfg, db, resolved, run_id, stop)
        sc.check_profile()
    except Exception as exc:
        log.error("refused: %s", exc)
        if run_id:
            control.finish(run_id, "aborted", f"refused: {exc}")
        control.audit(requested_by, "simulator.start", "refused", db=db, action_id=run_id,
                      details={"scenario": scenario, "error": str(exc)})
        raise

    deadline = utcnow() + timedelta(minutes=minutes)
    control.mark_running(run_id, deadline)
    control.audit(requested_by, "simulator.start", "ok", db=db, action_id=run_id,
                  details={"scenario": scenario, "params": resolved, "duration_minutes": minutes})
    log.info("%s on %s for %.1f min (run %s) params=%s", scenario, db, minutes, run_id, resolved)
    publish = _metrics_publisher(cfg)
    instance = cfg.db(db).instance_id

    status, reason = "completed", "duration reached"
    try:
        sc.start()
        last_hb = 0.0
        while True:
            stopped = stop.wait(TICK_S)
            if sc.abort_reason:                       # a worker tripped a guard rail
                raise GuardError(sc.abort_reason)
            if stopped:
                status, reason = "stopped", "stop requested"
                break
            if sc.finished:
                status, reason = "completed", "scenario finished"
                if sc.stats.extra.get("stopped_by_guard"):
                    reason = f"storage guard: reached {sc.stats.extra.get('storage_used_pct')}%"
                break
            if utcnow() >= deadline:
                break
            sc.tick()
            if time.time() - last_hb >= HEARTBEAT_S:
                last_hb = time.time()
                snap = sc.stats.snapshot()
                snap["open_sessions"] = sc.open_sessions
                if control.heartbeat(run_id, snap):
                    status, reason = "stopped", "stop requested in UI"
                    break
                publish(instance, scenario, {"ScenarioActive": 1, "OpsPerSecond": snap["ops_per_sec"],
                                             "Errors": snap["errors_total"],
                                             "Sessions": snap["open_sessions"]})
                log.info("%s %s: %s", scenario, db, _brief(snap))
    except GuardError as exc:
        status, reason = "aborted", f"guard: {exc}"
        log.error(reason)
    except Exception as exc:
        status, reason = "failed", f"{type(exc).__name__}: {exc}"
        log.exception("scenario failed")
    finally:
        log.info("stopping %s (%s)", scenario, reason)
        sc.stop()
        summary = sc.summary()
        publish(instance, scenario, {"ScenarioActive": 0})
        control.finish(run_id, status, reason, summary)
        control.audit(requested_by, "simulator.stop", status, db=db, action_id=run_id,
                      details={"scenario": scenario, "reason": reason,
                               "ops_total": summary.get("ops_total"), "errors_total": summary.get("errors_total")})
        log.info("%s on %s %s: %s", scenario, db, status, _brief(summary))
    return {"run_id": run_id, "status": status, "reason": reason, "summary": summary}


def _brief(s: dict) -> str:
    keep = ("ops_per_sec", "ops_total", "errors_total", "p95_ms", "open_sessions", "target_sessions",
            "storage_used_pct", "phase", "written_mb", "held", "current_total", "current_pct",
            "txn_age_s", "rows_locked", "access_path", "throttled", "conflicts", "capacity_used_per_sec",
            "target_writes_per_sec", "last_error")
    return " ".join(f"{k}={s[k]}" for k in keep if s.get(k) not in (None, "", {}))
