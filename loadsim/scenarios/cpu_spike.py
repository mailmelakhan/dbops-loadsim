"""cpu_spike: 8-16 parallel sessions (default; enough to pin a 2-vCPU instance) run the unindexed customer lookup.

Expected: CPUUtilization >= 85% and the CPU anomaly alarm; pg_stat_statements
shows the lookup as the top statement with a Seq Scan on customer_orders.
Once the agent's index is built the same load becomes cheap and CPU falls,
which is how the demo shows the alarm returning to OK.
"""
from __future__ import annotations

import random
import time

import psycopg

from .base import Param, Scenario

LOOKUP = ("SELECT order_id, order_date, status, amount FROM customer_orders "
          "WHERE customer_id = %s ORDER BY order_date DESC LIMIT 20")


class CpuSpike(Scenario):
    name = "cpu_spike"
    description = "Parallel unindexed customer lookups (seq scan on customer_orders)"
    expected_alarm = "CPU >= 85% and CPU anomaly"
    profiles = {"orders"}
    PARAMS = {
        "sessions_min": Param(int, 8, 1, 100, "sessions at start"),
        "sessions_max": Param(int, 16, 1, 100, "sessions after ramp"),
        "ramp_seconds": Param(int, 60, 0, 1800, "time to ramp from min to max"),
        "think_ms": Param(int, 0, 0, 5000, "pause between queries per session"),
        "statement_timeout_s": Param(int, 120, 5, 600, "per-query timeout"),
    }

    def start(self) -> None:
        p = self.params
        if p["sessions_max"] < p["sessions_min"]:
            raise ValueError("sessions_max must be >= sessions_min")
        with self.connect(track=False) as c:
            (self.max_customer,) = c.execute("SELECT coalesce(max(customer_id), 1) FROM customers").fetchone()
        self.t0 = time.time()
        self.target = p["sessions_min"]
        for i in range(self.target):
            self.spawn(self._worker, i)

    def _desired(self) -> int:
        p = self.params
        if p["ramp_seconds"] <= 0:
            return p["sessions_max"]
        frac = min(1.0, (time.time() - self.t0) / p["ramp_seconds"])
        return round(p["sessions_min"] + frac * (p["sessions_max"] - p["sessions_min"]))

    def tick(self) -> None:
        want = self._desired()
        while self.target < want and not self.stop_event.is_set():
            self.spawn(self._worker, self.target)
            self.target += 1
        self.stats.set(target_sessions=self.target)

    def _connect(self):
        """Connect, retrying with backoff: a CPU-saturated server is slow to accept new sessions."""
        delay = 1.0
        while not self.stop_event.is_set():
            try:
                return self.connect(statement_timeout=self.params["statement_timeout_s"] * 1000)
            except psycopg.OperationalError as exc:
                self.stats.error("connect", exc)
                self.stop_event.wait(delay)
                delay = min(delay * 2, 15)
        return None

    def _worker(self, i: int) -> None:
        rng = random.Random(i)
        conn = self._connect()
        think = self.params["think_ms"] / 1000
        try:
            while conn is not None and not self.stop_event.is_set():
                t = time.perf_counter()
                try:
                    conn.execute(LOOKUP, (rng.randint(1, self.max_customer),)).fetchall()
                    self.stats.ok("customer_lookup", time.perf_counter() - t)
                except psycopg.errors.QueryCanceled as exc:
                    if self.stop_event.is_set():
                        return
                    self.stats.error("customer_lookup", exc)
                except psycopg.OperationalError as exc:
                    if self.stop_event.is_set():
                        return
                    self.stats.error("customer_lookup", exc)
                    self.release(conn)
                    self.stop_event.wait(2)
                    conn = self._connect()
                if think:
                    self.stop_event.wait(think)
        finally:
            if conn is not None:
                self.release(conn)
