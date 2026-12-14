"""lock_contention: many sessions update the same few hot rows.

Each transaction upserts one of today's daily_rollups rows and holds the row
lock for hold_ms before committing, so at any moment roughly
(sessions - hot_rows) sessions are waiting on a lock. The DB probe counts them
as DBOps/BlockedSessions (pg_blocking_pids). Baseline upserts of the same
metrics queue too, which is what a real hot-row problem looks like.
"""
from __future__ import annotations

import random
import time

import psycopg

from .base import Param, Scenario

UPSERT = ("INSERT INTO daily_rollups (day, metric, value) VALUES (current_date, %s, 1) "
          "ON CONFLICT (day, metric) DO UPDATE SET value = daily_rollups.value + 1, updated_at = now()")


class LockContention(Scenario):
    name = "lock_contention"
    description = "Many sessions updating the same hot rows"
    expected_alarm = "Blocked sessions > 5 (probe)"
    profiles = {"analytics"}
    PARAMS = {
        "sessions": Param(int, 15, 2, 80, "concurrent writers"),
        "hot_rows": Param(int, 2, 1, 50, "number of contended rows"),
        "hold_ms": Param(int, 500, 10, 10000, "how long each writer holds its row lock"),
        "lock_timeout_s": Param(int, 30, 1, 600, "give up waiting after this long"),
    }

    def start(self) -> None:
        metrics = list(self.cfg.section("seed").get("analytics", {}).get("metrics") or ["page_view"])
        while len(metrics) < self.params["hot_rows"]:
            metrics.append(f"hot_counter_{len(metrics)}")
        self.hot = metrics[: self.params["hot_rows"]]
        self.stats.set(hot_metrics=",".join(self.hot))
        for i in range(self.params["sessions"]):
            self.spawn(self._writer, i)

    def _writer(self, i: int) -> None:
        rng = random.Random(i)
        hold = self.params["hold_ms"] / 1000
        conn = self.connect(autocommit=False, lock_timeout=self.params["lock_timeout_s"] * 1000)
        conn.commit()
        try:
            while not self.stop_event.is_set():
                metric = rng.choice(self.hot)
                t = time.perf_counter()
                try:
                    conn.execute(UPSERT, (metric,))
                    conn.execute("SELECT pg_sleep(%s)", (hold,))
                    conn.commit()
                    self.stats.ok("hot_row_update", time.perf_counter() - t)
                except psycopg.Error as exc:
                    if self.stop_event.is_set():
                        return
                    self.stats.error("hot_row_update", exc)
                    try:
                        conn.rollback()
                    except psycopg.Error:
                        self.release(conn)
                        self.stop_event.wait(1)
                        conn = self.connect(autocommit=False, lock_timeout=self.params["lock_timeout_s"] * 1000)
                        conn.commit()
        finally:
            self.release(conn)
