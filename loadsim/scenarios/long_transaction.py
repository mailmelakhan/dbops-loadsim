"""long_transaction: open a transaction, update rows, hold it open.

The session sits "idle in transaction" with an old xact_start, which is what
the DB probe's DBOps/LongestTransactionSeconds metric measures. By default it
locks old daily_rollups rows that the baseline never touches; set
block_baseline=true to lock today's rows so baseline upserts queue behind it.
The transaction is rolled back at the end, so no data changes persist.
"""
from __future__ import annotations

import logging
import time

from .base import Param, Scenario

log = logging.getLogger(__name__)


class LongTransaction(Scenario):
    name = "long_transaction"
    description = "One transaction holding row locks for many minutes"
    expected_alarm = "Longest transaction > 5 min (probe)"
    profiles = {"analytics"}
    PARAMS = {
        "hold_minutes": Param(float, 15.0, 0.1, 55, "how long to keep the transaction open"),
        "rows_to_lock": Param(int, 100, 1, 10000, "rows updated inside the transaction"),
        "block_baseline": Param(bool, False, help="lock today's rows so baseline writes wait"),
        "end_action": Param(str, "rollback", choices=("rollback", "commit"), help="how to end it"),
    }

    def start(self) -> None:
        self.spawn(self._hold, name="long-txn")

    def _hold(self) -> None:
        hold_s = self.params["hold_minutes"] * 60
        # Server-side safety net: if this process dies, PostgreSQL ends the transaction itself.
        conn = self.connect(autocommit=False,
                            idle_in_transaction_session_timeout=int((hold_s + 300) * 1000),
                            lock_timeout=10_000)
        conn.commit()     # the set_config calls above ran in an implicit transaction
        where = ("day = current_date" if self.params["block_baseline"]
                 else "day < current_date - 7")
        t = time.perf_counter()
        cur = conn.execute(
            f"UPDATE daily_rollups SET updated_at = now() WHERE (day, metric) IN "
            f"(SELECT day, metric FROM daily_rollups WHERE {where} ORDER BY day, metric LIMIT %s)",
            (self.params["rows_to_lock"],))
        locked = cur.rowcount
        self.stats.ok("update_and_hold", time.perf_counter() - t)
        (pid,) = conn.execute("SELECT pg_backend_pid()").fetchone()
        log.info("long transaction open on pid %s with %d rows locked; holding %.1f min",
                 pid, locked, hold_s / 60)
        self.stats.set(backend_pid=pid, rows_locked=locked)
        t0 = time.time()
        try:
            while not self.stop_event.is_set():
                age = time.time() - t0
                self.stats.set(txn_age_s=round(age))
                if age >= hold_s:
                    break
                self.stop_event.wait(min(5, hold_s - age))
            if self.stop_event.is_set():
                conn.rollback()
            elif self.params["end_action"] == "commit":
                conn.commit()
            else:
                conn.rollback()
            self.stats.set(ended=self.params["end_action"] if not self.stop_event.is_set() else "rollback")
            self.finished = True
        finally:
            self.release(conn)
