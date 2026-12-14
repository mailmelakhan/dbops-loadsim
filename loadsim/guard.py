"""Guard rails (design section 6).

* Only databases tagged dbops:simulation=allowed, and only as sim_rw (no DDL).
* Every run has a hard maximum duration.
* storage_growth stops at 92% used, failing closed if storage can't be measured.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import psycopg

from .aws import CloudWatchProvider, RdsProvider
from .config import Config, credentials_for

log = logging.getLogger(__name__)


class GuardError(RuntimeError):
    """Raised when a guard rail refuses to let the simulator touch a database."""


def check_target(cfg: Config, db: str, rds: RdsProvider | None = None) -> dict:
    """Verify the target may be loaded. Returns the RDS instance description ({} locally)."""
    d = cfg.db(db)
    creds = credentials_for(cfg, db, cfg.guard.get("required_role", "sim_rw"))

    if cfg.local_mode:
        allowed = set(cfg.guard.get("local_hosts", []))
        if creds.host not in allowed:
            raise GuardError(f"local mode: host {creds.host!r} is not in guard.local_hosts")
        log.warning("LOCAL MODE: RDS tag check skipped for %s (%s)", db, creds.host)
        return {}

    rds = rds or RdsProvider(cfg.region)
    inst = rds.describe(d.instance_id)
    tag = cfg.guard.get("required_tag", {"key": "dbops:simulation", "value": "allowed"})
    tags = rds.tags(inst)
    if tags.get(tag["key"]) != tag["value"]:
        raise GuardError(f"{d.instance_id} is not tagged {tag['key']}={tag['value']}; refusing")
    if not str(inst.get("Engine", "")).startswith("postgres"):
        raise GuardError(f"{d.instance_id} engine is {inst.get('Engine')}, expected postgres")
    if inst.get("DBInstanceStatus") != "available":
        raise GuardError(f"{d.instance_id} status is {inst.get('DBInstanceStatus')}, not available")
    endpoint = (inst.get("Endpoint") or {}).get("Address")
    if endpoint and creds.host != endpoint:
        # The secret must point at the tagged instance, not somewhere else.
        raise GuardError(f"sim_rw secret host {creds.host} does not match {d.instance_id} endpoint {endpoint}")
    return inst


def check_session_role(conn: psycopg.Connection, cfg: Config) -> None:
    """The connected session must be the dedicated role and unable to run DDL."""
    want = cfg.guard.get("required_role", "sim_rw")
    user, is_super, can_create_db, can_create_schema, is_rds_super = conn.execute(
        """
        SELECT current_user,
               (SELECT rolsuper FROM pg_roles WHERE rolname = current_user),
               has_database_privilege(current_database(), 'CREATE'),
               has_schema_privilege('public', 'CREATE'),
               EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = 'rds_superuser'
                       AND pg_has_role(current_user, r.oid, 'MEMBER'))
        """).fetchone()
    if user != want:
        raise GuardError(f"connected as {user!r}, simulator must run as {want!r}")
    if is_super or is_rds_super:
        raise GuardError(f"{user} is a superuser; simulator role must be unprivileged")
    if can_create_db or can_create_schema:
        raise GuardError(f"{user} can create objects (DDL); revoke CREATE before simulating")


def clamp_duration(cfg: Config, minutes: float | None) -> float:
    default = float(cfg.guard.get("default_duration_minutes", 20))
    cap = float(cfg.guard.get("max_duration_minutes", 60))
    m = default if minutes in (None, 0) else float(minutes)
    if m <= 0:
        raise GuardError("duration must be positive")
    return min(m, cap)


class StorageMonitor:
    """Estimates % storage used on the target, as close to live as possible.

    CloudWatch FreeStorageSpace lags by 1-2 minutes, so the estimate adds the
    bytes this run wrote since the last datapoint. Locally (no RDS) it uses
    pg_database_size against an assumed allocation.
    """

    def __init__(self, cfg: Config, db: str, conn: psycopg.Connection,
                 cw: CloudWatchProvider | None = None, rds: RdsProvider | None = None,
                 local_allocated_gb: float | None = None):
        self.cfg, self.db, self.conn = cfg, db, conn
        self.instance_id = cfg.db(db).instance_id
        self.local = cfg.local_mode
        self.cw = cw if (cw or self.local) else CloudWatchProvider(cfg.region)
        self.rds = rds if (rds or self.local) else RdsProvider(cfg.region)
        self.allocated = (int((local_allocated_gb or 1.0) * 1024 ** 3) if self.local
                          else self.rds.allocated_bytes(self.instance_id))
        self.written_bytes = 0
        self._writes: list[tuple[float, int]] = []   # (epoch, cumulative bytes)
        self.last_known_at = time.time()
        self._cw_point: tuple | None = None
        self._cw_read_at = 0.0

    def record_write(self, nbytes: int) -> None:
        self.written_bytes += nbytes
        self._writes.append((time.time(), self.written_bytes))
        if len(self._writes) > 10_000:
            self._writes = self._writes[-5_000:]

    def _written_since(self, epoch: float) -> int:
        before = 0
        for t, cum in self._writes:
            if t <= epoch:
                before = cum
            else:
                break
        return self.written_bytes - before

    def used_pct(self) -> float | None:
        try:
            if self.local:
                (size,) = self.conn.execute("SELECT pg_database_size(current_database())").fetchone()
                pct = 100.0 * size / self.allocated
            else:
                # Re-read CloudWatch at most every 30 s; in between, the bytes we wrote
                # since the datapoint's timestamp carry the estimate forward.
                if self._cw_point is None or time.time() - self._cw_read_at > 30:
                    point = self.cw.latest(self.instance_id, "FreeStorageSpace")
                    if point is None:
                        return self._unknown()
                    self._cw_point, self._cw_read_at = point, time.time()
                ts, free = self._cw_point
                lagged = self._written_since(ts.timestamp() if isinstance(ts, datetime) else ts)
                pct = 100.0 * (self.allocated - free + lagged) / self.allocated
            self.last_known_at = time.time()
            return pct
        except Exception as exc:
            log.warning("storage measurement failed: %s", exc)
            return self._unknown()

    def _unknown(self) -> None:
        limit = float(self.cfg.guard.get("storage_unknown_abort_seconds", 120))
        if time.time() - self.last_known_at > limit:
            raise GuardError(f"storage on {self.db} unknown for > {limit:.0f}s; failing closed")
        return None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
