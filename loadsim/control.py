"""Run registry and stop requests in the ops store.

The Simulator page inserts a sim_runs row and starts an ECS task with --run-id.
The task heartbeats every few seconds and polls stop_requested, so the Stop
button works even when ECS StopTask is not used. Without an ops store (local
development) NullControl keeps state in memory and Ctrl-C/SIGTERM stops a run.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .config import Config, ops_store_credentials

log = logging.getLogger(__name__)
ACTIVE = ("requested", "running", "stopping")


class RunConflict(RuntimeError):
    pass


class Control:
    def create_run(self, db: str, scenario: str, params: dict, requested_by: str) -> str: ...
    def get(self, run_id: str) -> dict | None: ...
    def mark_running(self, run_id: str, deadline: datetime) -> None: ...
    def heartbeat(self, run_id: str, stats: dict) -> bool: ...
    def finish(self, run_id: str, status: str, message: str = "", stats: dict | None = None) -> None: ...
    def request_stop(self, run_id: str, user: str) -> bool: ...
    def set_task_arn(self, run_id: str, arn: str) -> None: ...
    def active_runs(self) -> list[dict]: ...
    def recent_runs(self, limit: int = 20) -> list[dict]: ...
    def expire_stale(self, stale_seconds: int) -> int: ...
    def audit(self, actor: str, event: str, outcome: str, db: str | None = None,
              action_id: str | None = None, details: dict | None = None) -> None: ...


class OpsStoreControl(Control):
    def __init__(self, dsn: str):
        self.dsn = dsn
        self._lock = threading.Lock()
        self._conn: psycopg.Connection | None = None

    def _c(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)
        return self._conn

    def _q(self, query: str, params: Any = None, fetch: str | None = None):
        with self._lock:
            for attempt in (1, 2):
                try:
                    cur = self._c().execute(query, params)
                    if fetch == "one":
                        return cur.fetchone()
                    if fetch == "all":
                        return cur.fetchall()
                    return cur.rowcount
                except psycopg.OperationalError:
                    self._conn = None          # reconnect once
                    if attempt == 2:
                        raise

    def create_run(self, db, scenario, params, requested_by):
        try:
            row = self._q("INSERT INTO sim_runs (db, scenario, params, status, requested_by) "
                          "VALUES (%s, %s, %s, 'requested', %s) RETURNING run_id",
                          (db, scenario, Jsonb(params), requested_by), fetch="one")
        except psycopg.errors.UniqueViolation:
            raise RunConflict(f"a scenario is already active on {db}") from None
        return str(row["run_id"])

    def get(self, run_id):
        return self._q("SELECT * FROM sim_runs WHERE run_id = %s", (run_id,), fetch="one")

    def mark_running(self, run_id, deadline):
        self._q("UPDATE sim_runs SET status='running', started_at=now(), deadline=%s, heartbeat_at=now() "
                "WHERE run_id=%s", (deadline, run_id))

    def heartbeat(self, run_id, stats):
        row = self._q("UPDATE sim_runs SET heartbeat_at=now(), stats=%s WHERE run_id=%s "
                      "RETURNING stop_requested", (Jsonb(stats), run_id), fetch="one")
        return bool(row and row["stop_requested"])

    def finish(self, run_id, status, message="", stats=None):
        self._q("UPDATE sim_runs SET status=%s, ended_at=now(), message=%s, "
                "stats=COALESCE(%s, stats), heartbeat_at=now() WHERE run_id=%s",
                (status, message[:2000], Jsonb(stats) if stats is not None else None, run_id))

    def request_stop(self, run_id, user):
        n = self._q("UPDATE sim_runs SET stop_requested=true, stop_requested_by=%s, "
                    "status = CASE WHEN status='requested' THEN 'stopped' ELSE 'stopping' END, "
                    "ended_at = CASE WHEN status='requested' THEN now() ELSE ended_at END "
                    "WHERE run_id=%s AND status = ANY(%s)", (user, run_id, list(ACTIVE)))
        return n > 0

    def set_task_arn(self, run_id, arn):
        self._q("UPDATE sim_runs SET ecs_task_arn=%s WHERE run_id=%s", (arn, run_id))

    def active_runs(self):
        return self._q("SELECT * FROM sim_runs WHERE status = ANY(%s) ORDER BY requested_at",
                       (list(ACTIVE),), fetch="all")

    def recent_runs(self, limit=20):
        return self._q("SELECT * FROM sim_runs ORDER BY requested_at DESC LIMIT %s", (limit,), fetch="all")

    def expire_stale(self, stale_seconds):
        """Runs whose task died without finishing would block the one-per-db index; fail them."""
        return self._q(
            "UPDATE sim_runs SET status='failed', ended_at=now(), message='no heartbeat; task presumed dead' "
            "WHERE status = ANY(%s) AND COALESCE(heartbeat_at, requested_at) < now() - make_interval(secs => %s)",
            (list(ACTIVE), stale_seconds))

    def audit(self, actor, event, outcome, db=None, action_id=None, details=None):
        try:
            self._q("INSERT INTO audit_log (actor, db, action_id, event, outcome, details) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (actor, db, action_id, event, outcome, Jsonb(details or {})))
        except Exception as exc:
            log.warning("audit write failed: %s", exc)


class NullControl(Control):
    """In-memory control for local runs without an ops store."""

    def __init__(self):
        self.runs: dict[str, dict] = {}

    def create_run(self, db, scenario, params, requested_by):
        if any(r["db"] == db and r["status"] in ACTIVE and r["scenario"] != "baseline"
               for r in self.runs.values()):
            raise RunConflict(f"a scenario is already active on {db}")
        run_id = str(uuid.uuid4())
        self.runs[run_id] = dict(run_id=run_id, db=db, scenario=scenario, params=params,
                                 status="requested", requested_by=requested_by,
                                 requested_at=datetime.now(timezone.utc), stop_requested=False, stats={})
        return run_id

    def get(self, run_id):
        return self.runs.get(run_id)

    def mark_running(self, run_id, deadline):
        self.runs[run_id].update(status="running", deadline=deadline)

    def heartbeat(self, run_id, stats):
        self.runs[run_id]["stats"] = stats
        return self.runs[run_id]["stop_requested"]

    def finish(self, run_id, status, message="", stats=None):
        self.runs[run_id].update(status=status, message=message, ended_at=datetime.now(timezone.utc))
        if stats is not None:
            self.runs[run_id]["stats"] = stats

    def request_stop(self, run_id, user):
        r = self.runs.get(run_id)
        if r and r["status"] in ACTIVE:
            r["stop_requested"] = True
            return True
        return False

    def set_task_arn(self, run_id, arn):
        self.runs[run_id]["ecs_task_arn"] = arn

    def active_runs(self):
        return [r for r in self.runs.values() if r["status"] in ACTIVE]

    def recent_runs(self, limit=20):
        return sorted(self.runs.values(), key=lambda r: r["requested_at"], reverse=True)[:limit]

    def expire_stale(self, stale_seconds):
        return 0

    def audit(self, actor, event, outcome, db=None, action_id=None, details=None):
        log.info("AUDIT actor=%s event=%s outcome=%s db=%s run=%s %s",
                 actor, event, outcome, db, action_id, json.dumps(details or {}, default=str))


def make_control(cfg: Config) -> Control:
    creds = ops_store_credentials(cfg)
    if creds is None:
        log.info("ops store disabled; using in-memory run control")
        return NullControl()
    ctl = OpsStoreControl(creds.dsn("loadsim/control"))
    try:
        ctl._q("SELECT 1 FROM sim_runs LIMIT 1")
    except Exception as exc:
        log.warning("ops store not ready (%s); run `loadsim init-ops-store`. Using in-memory run control.",
                    (str(exc).strip().splitlines() or ["?"])[0])
        return NullControl()
    return ctl
