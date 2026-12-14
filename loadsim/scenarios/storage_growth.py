"""storage_growth: bulk inserts of wide, incompressible rows into audit_events.

Rows go to the audit_events_sim partition (source='sim') so the reset script
can TRUNCATE them and return the space. Stops itself at guard.storage_stop_pct
(92% by default) before the instance runs out of space and goes read-only.

prefill_to_pct writes at full speed until that level, then switches to the
fixed MB-per-minute rate: on a 20 GB volume, reaching the 80% alarm at
200 MB/min from empty takes ~80 minutes, so prefill to ~70% before a demo.
"""
from __future__ import annotations

import logging
import os
import time

import psycopg

from ..guard import GuardError, StorageMonitor
from ..workload import ByteRate
from .base import Param, Scenario

log = logging.getLogger(__name__)
CHECK_EVERY_S = 5


class StorageGrowth(Scenario):
    name = "storage_growth"
    description = "Wide-row bulk inserts into audit_events at a fixed MB/min"
    expected_alarm = "Storage used >= 80%"
    profiles = {"billing"}
    PARAMS = {
        "mb_per_minute": Param(float, 200.0, 1, 3000, "steady write rate after prefill"),
        "row_kb": Param(int, 64, 1, 1024, "payload size per row"),
        "prefill_to_pct": Param(float, 0.0, 0, 85, "write at full speed up to this % first (0 = off)"),
        "stop_at_pct": Param(float, 92.0, 10, 92, "stop when storage reaches this % (never above the guard)"),
        "local_allocated_gb": Param(float, 1.0, 0.01, 1000, "LOCAL MODE ONLY: assumed volume size"),
    }

    def start(self) -> None:
        guard_pct = float(self.cfg.guard.get("storage_stop_pct", 92))
        self.stop_pct = min(self.params["stop_at_pct"], guard_pct)
        if self.params["prefill_to_pct"] >= self.stop_pct:
            raise ValueError("prefill_to_pct must be below the stop level")
        self.monitor_conn = self.connect()
        self.monitor = StorageMonitor(self.cfg, self.db, self.monitor_conn,
                                      local_allocated_gb=self.params["local_allocated_gb"])
        pct = self.monitor.used_pct()
        if pct is not None and pct >= self.stop_pct:
            raise GuardError(f"{self.db} already at {pct:.1f}% used (stop level {self.stop_pct}%)")
        self.used = pct
        self.phase = "prefill" if self.params["prefill_to_pct"] > 0 else "steady"
        self.spawn(self._writer, name="storage-writer")

    def _rows_per_batch(self) -> int:
        return max(1, (2 * 1024 * 1024) // (self.params["row_kb"] * 1024))   # ~2 MB per COPY

    def _check(self) -> bool:
        """Returns False when the writer must stop."""
        pct = self.monitor.used_pct()     # raises GuardError if unknown for too long
        if pct is None:
            return True
        self.used = pct
        self.stats.set(storage_used_pct=round(pct, 2), phase=self.phase,
                       written_mb=round(self.monitor.written_bytes / 2**20, 1))
        # Stop if the next write window could cross the limit, not after it has.
        if pct + self.step_pct >= self.stop_pct:
            log.warning("%s reached %.1f%% used; storage_growth stopping (guard %.0f%%)",
                        self.db, pct, self.stop_pct)
            self.stats.set(stopped_by_guard=True)
            self.finished = True
            return False
        if self.phase == "prefill" and pct >= self.params["prefill_to_pct"]:
            log.info("prefill reached %.1f%%; switching to %.0f MB/min", pct, self.params["mb_per_minute"])
            self.phase = "steady"
            self.pacer = ByteRate(self.params["mb_per_minute"] * 2**20 / 60)
        return True

    def _writer(self) -> None:
        conn = self.connect()
        row_bytes = self.params["row_kb"] * 1024
        n = self._rows_per_batch()
        self.pacer = ByteRate(self.params["mb_per_minute"] * 2**20 / 60)
        # Check by time and by volume written, so a fast prefill can't overshoot the guard:
        # at most 0.25% of the volume (min one batch) is written between checks.
        check_bytes = max(n * row_bytes, int(self.monitor.allocated * 0.0025))
        self.step_pct = 100.0 * check_bytes / self.monitor.allocated
        last_check, bytes_at_check = 0.0, 0
        try:
            while not self.stop_event.is_set():
                if (time.time() - last_check >= CHECK_EVERY_S
                        or self.monitor.written_bytes - bytes_at_check >= check_bytes):
                    last_check, bytes_at_check = time.time(), self.monitor.written_bytes
                    if not self._check():
                        return
                if self.phase == "steady":
                    delay = self.pacer.delay()
                    if delay > 0:
                        self.stop_event.wait(min(delay, CHECK_EVERY_S))
                        continue
                t = time.perf_counter()
                try:
                    with conn.cursor().copy(
                            "COPY audit_events (source, actor, action, payload) FROM STDIN") as cp:
                        for _ in range(n):
                            cp.write_row(("sim", "loadsim", "bulk.archive", os.urandom(row_bytes)))
                    self.stats.ok("bulk_insert", time.perf_counter() - t)
                    self.monitor.record_write(n * row_bytes)
                except psycopg.Error as exc:
                    if self.stop_event.is_set():
                        return
                    self.stats.error("bulk_insert", exc)
                    if "No space left" in str(exc) or "could not extend" in str(exc):
                        raise GuardError(f"{self.db} out of space: {exc}") from exc
                    self.stop_event.wait(2)
                    continue
                if self.phase == "steady":
                    self.pacer.add(n * row_bytes)
        finally:
            self.release(conn)
