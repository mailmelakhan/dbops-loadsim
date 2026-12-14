"""Steady baseline workload, 24 hours a day (design section 6).

Low-rate inserts, status updates and indexed point reads on every database,
with a daily curve so the 7-day CloudWatch baseline and the CPU anomaly band
have a realistic shape. Runs as a long-lived ECS service; reconnects on its
own after failovers, restarts or connection storms.
"""
from __future__ import annotations

import logging
import random
import signal
import threading
import time
from typing import Callable

import psycopg

from .config import Config
from .control import RunConflict
from .db import app_name, connect
from .guard import GuardError, check_session_role, check_target
from .workload import Stats, daily_multiplier, poisson_wait, weighted_choice

log = logging.getLogger(__name__)

Op = Callable[[psycopg.Connection, random.Random, dict], None]


# --- orders ---------------------------------------------------------------------

def o_new_order(c, r, st):
    c.execute("INSERT INTO customer_orders (customer_id, order_date, status, amount, channel) "
              "VALUES (%s, now(), 'NEW', %s, %s)",
              (r.randint(1, st["max_customer"]), round(r.uniform(5, 500), 2),
               r.choice(["web", "mobile", "store", "partner"])))


def o_update_status(c, r, st):
    c.execute("UPDATE customer_orders SET status = %s WHERE order_id = %s",
              (r.choice(["PAID", "SHIPPED", "DELIVERED"]), r.randint(max(1, st["max_order"] - 20000), st["max_order"])))


def o_read_order(c, r, st):
    c.execute("SELECT order_id, customer_id, status, amount FROM customer_orders WHERE order_id = %s",
              (r.randint(1, st["max_order"]),)).fetchall()


def o_read_customer(c, r, st):
    c.execute("SELECT customer_id, created_at FROM customers WHERE customer_id = %s",
              (r.randint(1, st["max_customer"]),)).fetchall()


def o_refresh(c):
    a, b = c.execute("SELECT (SELECT coalesce(max(customer_id),1) FROM customers), "
                     "(SELECT coalesce(max(order_id),1) FROM customer_orders)").fetchone()
    return {"max_customer": a, "max_order": b}


# --- billing --------------------------------------------------------------------

def b_new_invoice(c, r, st):
    with c.transaction():
        (inv,) = c.execute("INSERT INTO invoices (customer_id, issued_at, due_date, status) "
                           "VALUES (%s, now(), current_date + 30, 'OPEN') RETURNING invoice_id",
                           (r.randint(1, 100000),)).fetchone()
        lines = [(inv, f"SKU-{r.randint(0, 4999):05d}", r.randint(1, 10), round(r.uniform(1, 200), 2))
                 for _ in range(r.randint(1, 5))]
        with c.cursor() as cur:
            cur.executemany("INSERT INTO invoice_lines (invoice_id, sku, qty, unit_price) VALUES (%s,%s,%s,%s)", lines)
        c.execute("UPDATE invoices SET total = (SELECT sum(qty*unit_price) FROM invoice_lines "
                  "WHERE invoice_id = %s) WHERE invoice_id = %s", (inv, inv))
    st["max_invoice"] = max(st["max_invoice"], inv)


def b_pay_invoice(c, r, st):
    c.execute("UPDATE invoices SET status='PAID', paid_at=now() WHERE invoice_id = %s AND status='OPEN'",
              (r.randint(max(1, st["max_invoice"] - 5000), st["max_invoice"]),))


def b_read_invoice(c, r, st):
    c.execute("SELECT i.invoice_id, i.total, l.sku, l.qty FROM invoices i "
              "JOIN invoice_lines l USING (invoice_id) WHERE i.invoice_id = %s",
              (r.randint(1, st["max_invoice"]),)).fetchall()


def b_audit(c, r, st):
    c.execute("INSERT INTO audit_events (source, actor, action, payload) VALUES ('app', %s, %s, %s)",
              (f"user{r.randint(1, 500)}", r.choice(["invoice.create", "invoice.pay", "login", "export"]),
               r.randbytes(64)))


def b_refresh(c):
    (m,) = c.execute("SELECT coalesce(max(invoice_id),1) FROM invoices").fetchone()
    return {"max_invoice": m}


# --- analytics ------------------------------------------------------------------

METRICS = ["page_view", "signup", "checkout", "search", "add_to_cart", "login", "logout", "error"]


def a_ingest(c, r, st):
    rows = [(r.randint(1, 50000), r.choice(METRICS), f'{{"ms": {r.randint(1, 5000)}}}')
            for _ in range(r.randint(1, 10))]
    with c.cursor() as cur:
        cur.executemany("INSERT INTO events (occurred_at, user_id, event_type, properties) "
                        "VALUES (now(), %s, %s, %s::jsonb)", rows)
    st["max_event"] += len(rows)


def a_rollup(c, r, st):
    c.execute("INSERT INTO daily_rollups (day, metric, value) VALUES (current_date, %s, %s) "
              "ON CONFLICT (day, metric) DO UPDATE SET value = daily_rollups.value + excluded.value, "
              "updated_at = now()", (r.choice(METRICS), r.randint(1, 20)))


def a_read_rollup(c, r, st):
    c.execute("SELECT value FROM daily_rollups WHERE day = current_date - %s::int AND metric = %s",
              (r.randint(0, 60), r.choice(METRICS))).fetchall()


def a_read_event(c, r, st):
    c.execute("SELECT event_type, occurred_at FROM events WHERE event_id = %s",
              (r.randint(1, st["max_event"]),)).fetchall()


def a_refresh(c):
    (m,) = c.execute("SELECT coalesce(max(event_id),1) FROM events").fetchone()
    return {"max_event": m}


PROFILES: dict[str, tuple[dict[str, tuple[Op, float]], Callable]] = {
    "orders": ({"new_order": (o_new_order, 3), "update_status": (o_update_status, 2),
                "read_order": (o_read_order, 5), "read_customer": (o_read_customer, 2)}, o_refresh),
    "billing": ({"new_invoice": (b_new_invoice, 2), "pay_invoice": (b_pay_invoice, 2),
                 "read_invoice": (b_read_invoice, 4), "audit": (b_audit, 2)}, b_refresh),
    "analytics": ({"ingest_events": (a_ingest, 5), "rollup_upsert": (a_rollup, 2),
                   "read_rollup": (a_read_rollup, 3), "read_event": (a_read_event, 1)}, a_refresh),
}


class BaselineDb:
    def __init__(self, cfg: Config, db: str, stop: threading.Event):
        self.cfg, self.db, self.stop = cfg, db, stop
        b = cfg.section("baseline")
        self.rate = float((b.get("ops_per_sec") or {}).get(db, 2.0))
        self.workers = int(b.get("workers_per_db", 2))
        self.amplitude = float(b.get("daily_amplitude", 0.4))
        self.peak = float(b.get("peak_hour_utc", 14))
        self.jitter = float(b.get("jitter", 0.15))
        self.ops, self.refresh = PROFILES[cfg.db(db).profile]
        self.weights = {k: w for k, (_, w) in self.ops.items()}
        self.stats = Stats()
        self.state: dict = {}
        self.threads: list[threading.Thread] = []

    def current_rate(self) -> float:
        return self.rate * daily_multiplier(amplitude=self.amplitude, peak_hour_utc=self.peak)

    def _connect(self) -> psycopg.Connection:
        conn = connect(self.cfg, self.db, self.cfg.guard.get("required_role", "sim_rw"), app_name("baseline"),
                       statement_timeout=30_000, lock_timeout=10_000)
        check_session_role(conn, self.cfg)
        return conn

    def start(self) -> None:
        for i in range(self.workers):
            t = threading.Thread(target=self._worker, args=(i,), name=f"baseline-{self.db}-{i}", daemon=True)
            self.threads.append(t)
            t.start()

    def _worker(self, i: int) -> None:
        rng = random.Random(hash((self.db, i, time.time())))
        conn, backoff, last_refresh = None, 1.0, 0.0
        while not self.stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = self._connect()
                    backoff = 1.0
                if time.time() - last_refresh > 300 or not self.state:
                    self.state.update(self.refresh(conn))
                    last_refresh = time.time()
                rate = self.current_rate() / self.workers
                rate *= 1 + rng.uniform(-self.jitter, self.jitter)
                if self.stop.wait(poisson_wait(rate, rng)):
                    break
                name = weighted_choice(self.weights, rng)
                t = time.perf_counter()
                try:
                    self.ops[name][0](conn, rng, self.state)
                    self.stats.ok(name, time.perf_counter() - t)
                except psycopg.Error as exc:
                    # Lock timeouts and cancels are expected under lock_contention / long_transaction;
                    # only a dead connection sends us to the reconnect path below.
                    self.stats.error(name, exc)
                    if conn.closed or conn.broken:
                        raise
            except GuardError:
                raise
            except psycopg.Error as exc:
                self.stats.error("connection", exc)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
                log.warning("baseline %s: %s; retrying in %.0fs", self.db, str(exc).strip()[:200], backoff)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60)
        if conn is not None:
            conn.close()


class BaselineAlreadyRunning(RunConflict):
    """Another baseline run has a fresh heartbeat (e.g. the host's service and one started from the UI)."""


def run_baseline(cfg: Config, dbs: list[str] | None = None, control=None) -> None:
    from .control import NullControl

    control = control or NullControl()
    # One baseline at a time: a second one would double the load the anomaly alarms learn as normal.
    control.expire_stale(int(cfg.guard.get("heartbeat_stale_seconds", 120)))
    running = [r for r in control.active_runs() if r["scenario"] == "baseline"]
    if running:
        r = running[0]
        raise BaselineAlreadyRunning(f"a baseline is already running (run {str(r['run_id'])[:8]}, "
                                     f"started by {r.get('requested_by', '?')}); stop it first")
    explicit = bool(dbs)
    dbs = dbs or list(cfg.databases)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    runners = []
    for db in dbs:
        if cfg.db(db).is_dynamodb:
            from .ddb.baseline import DdbBaseline
            from .ddb.common import check_tables
            try:
                check_tables(cfg, db)   # tables exist and carry the simulation tag
            except GuardError as exc:
                if explicit:
                    raise
                log.warning("baseline skips %s: %s", db, exc)
                continue
            runners.append(DdbBaseline(cfg, db, stop))
        else:
            check_target(cfg, db)   # tag check once at start; refuses untagged databases
            runners.append(BaselineDb(cfg, db, stop))
    dbs = [r.db for r in runners]
    if not runners:
        raise GuardError("no database is ready for the baseline")
    run_id = control.create_run("*", "baseline", {"dbs": dbs}, "loadsim")
    control.mark_running(run_id, deadline=None)
    control.audit("loadsim", "simulator.baseline.start", "ok", db=",".join(dbs), action_id=run_id)
    for r in runners:
        r.start()
        log.info("baseline running on %s at %.1f ops/s now (mean %.1f)", r.db, r.current_rate(), r.rate)

    interval = float(cfg.section("baseline").get("stats_interval_seconds", 60))
    publish = _metrics_publisher(cfg)
    last = time.time()
    while not stop.wait(5):
        if control.heartbeat(run_id, {r.db: r.stats.snapshot(reset_window=False) for r in runners}):
            stop.set()
        if time.time() - last >= interval:
            last = time.time()
            for r in runners:
                s = r.stats.snapshot()
                log.info("baseline %-13s %5.2f ops/s (target %.2f) p95=%sms errors=%d%s", r.db,
                         s["ops_per_sec"], r.current_rate(), s["p95_ms"], s["errors_total"],
                         f" last_error={s['last_error']}" if s["last_error"] else "")
                publish(cfg.db(r.db).instance_id, "baseline",
                        {"ScenarioActive": 1, "OpsPerSecond": s["ops_per_sec"], "Errors": s["errors_total"]})
    log.info("baseline stopping")
    for r in runners:
        for t in r.threads:
            t.join(timeout=10)
    control.finish(run_id, "stopped", "baseline stopped",
                   {r.db: r.stats.snapshot(reset_window=False) for r in runners})
    control.audit("loadsim", "simulator.baseline.stop", "ok", action_id=run_id)


def _metrics_publisher(cfg: Config):
    m = cfg.section("metrics")
    if not m.get("publish") or cfg.local_mode:
        return lambda *a, **k: None
    from .aws import CloudWatchProvider

    cw = CloudWatchProvider(cfg.region)
    ns = m.get("namespace", "DBOps/Simulator")
    return lambda instance, scenario, values: cw.put(ns, instance, scenario, values)
