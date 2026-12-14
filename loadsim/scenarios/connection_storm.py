"""connection_storm: open idle connections up to ~95% of max_connections.

The target counts every client connection already on the instance (baseline,
agent, probe), and never goes past max_connections minus the superuser and
PG16 reserved slots minus guard.connection_headroom, so the agent and the
DB probe can still get in to investigate. Connections mostly sit idle, which
is what the "add a connection pooler" recommendation looks for.
"""
from __future__ import annotations

import logging
import time

import psycopg

from .base import Param, Scenario

log = logging.getLogger(__name__)

COUNT_SQL = "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'"


class ConnectionStorm(Scenario):
    name = "connection_storm"
    description = "Idle connections up to a % of max_connections"
    expected_alarm = "Connections >= 90% of max"
    profiles = {"orders", "billing", "analytics"}
    PARAMS = {
        "target_pct": Param(float, 95.0, 10, 98, "% of max_connections to reach (all clients)"),
        "ramp_seconds": Param(int, 60, 0, 900, "spread the opens over this long"),
        "keepalive_seconds": Param(int, 120, 0, 3600, "SELECT 1 on each idle connection this often (0 = never)"),
    }

    def start(self) -> None:
        self.ctl = self.connect(track=False)
        maxc, su_res, res = self.ctl.execute(
            "SELECT current_setting('max_connections')::int, "
            "current_setting('superuser_reserved_connections')::int, "
            "coalesce(current_setting('reserved_connections', true), '0')::int").fetchone()
        rds_res = self.ctl.execute(
            "SELECT coalesce(current_setting('rds.rds_superuser_reserved_connections', true), '0')::int"
        ).fetchone()[0]
        # Unprivileged roles can only ever use max - superuser - reserved slots. If PG16
        # reserved_connections is set (and agent_ro has pg_use_reserved_connections) that
        # already keeps the agent's way in open; otherwise keep our own headroom.
        headroom = 0 if res > 0 else int(self.cfg.guard.get("connection_headroom", 4))
        cap = maxc - su_res - res - rds_res - headroom
        want = int(maxc * self.params["target_pct"] / 100)
        self.target_total = max(0, min(want, cap))
        self.max_connections = maxc
        reach_pct = 100 * self.target_total / maxc
        alarm_pct = float(self.cfg.guard.get("connections_alarm_pct", 90))
        if self.target_total < want:
            log.info("connection_storm target capped at %d (%.1f%%; wanted %d) to keep %d slots free",
                     self.target_total, reach_pct, want, maxc - cap)
        if reach_pct < alarm_pct:
            log.warning("only %.1f%% of max_connections is reachable without reserved slots; the %.0f%% "
                        "alarm will not fire. Raise max_connections or set reserved_connections "
                        "in the parameter group (see README).", reach_pct, alarm_pct)
        self.stats.set(reachable_pct=round(reach_pct, 1))
        self.held: list[psycopg.Connection] = []
        self.t0 = time.time()
        self._last_keepalive = time.time()
        self.stats.set(max_connections=maxc, target_total=self.target_total)

    def _current_total(self) -> int:
        return self.ctl.execute(COUNT_SQL).fetchone()[0]

    def tick(self) -> None:
        if self.stop_event.is_set():
            return
        total = self._current_total()
        # Linear ramp of how many *total* connections we want right now.
        ramp = self.params["ramp_seconds"]
        frac = 1.0 if ramp <= 0 else min(1.0, (time.time() - self.t0) / ramp)
        now_target = int(total - len(self.held) + frac * (self.target_total - (total - len(self.held))))
        now_target = min(now_target, self.target_total)
        to_open = now_target - total
        opened = 0
        while to_open > 0 and not self.stop_event.is_set():
            t = time.perf_counter()
            try:
                self.held.append(self.connect())
                self.stats.ok("open", time.perf_counter() - t)
                opened += 1
                to_open -= 1
            except psycopg.OperationalError as exc:
                self.stats.error("open", exc)       # "too many connections" etc.; back off
                break
        if total > self.target_total + 2 and self.held:   # other clients grew: give some back
            for _ in range(min(len(self.held), total - self.target_total)):
                self.release(self.held.pop())
        if self.params["keepalive_seconds"] and time.time() - self._last_keepalive > self.params["keepalive_seconds"]:
            self._last_keepalive = time.time()
            for c in list(self.held):
                try:
                    c.execute("SELECT 1")
                except psycopg.Error:
                    self.held.remove(c)
                    self.release(c)
        total = self._current_total()
        self.stats.set(held=len(self.held), current_total=total,
                       current_pct=round(100 * total / self.max_connections, 1))

    def stop(self, timeout: float = 20.0) -> None:
        super().stop(timeout)
        try:
            self.ctl.close()
        except Exception:
            pass
