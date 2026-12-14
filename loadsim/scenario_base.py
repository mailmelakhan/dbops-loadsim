"""Scenario framework: parameters with limits, session management, clean stop."""
from __future__ import annotations

import contextlib
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, ClassVar

import psycopg

from .config import Config
from .db import app_name, cancel_quietly, cancel_sessions_server_side, connect
from .guard import GuardError, check_session_role
from .workload import Stats

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Param:
    type: type
    default: Any
    min: float | None = None
    max: float | None = None
    help: str = ""

    choices: tuple = ()

    def coerce(self, name: str, value: Any) -> Any:
        if self.type is bool:
            if isinstance(value, str):
                if value.lower() not in ("true", "false", "1", "0", "yes", "no"):
                    raise ValueError(f"{name}: expected true/false, got {value!r}")
                return value.lower() in ("true", "1", "yes")
            return bool(value)
        if self.choices and value not in self.choices:
            raise ValueError(f"{name} must be one of {', '.join(self.choices)}")
        try:
            v = self.type(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name}: expected {self.type.__name__}, got {value!r}") from None
        if self.min is not None and v < self.min:
            raise ValueError(f"{name}={v} is below the minimum {self.min}")
        if self.max is not None and v > self.max:
            raise ValueError(f"{name}={v} is above the maximum {self.max}")
        return v


class Scenario:
    name: ClassVar[str]
    description: ClassVar[str]
    expected_alarm: ClassVar[str]
    profiles: ClassVar[set[str]]            # which database profiles it can run on
    engine: ClassVar[str] = "postgres"
    PARAMS: ClassVar[dict[str, Param]] = {}

    def __init__(self, cfg: Config, db: str, params: dict, run_id: str | None, stop: threading.Event):
        self.cfg, self.db, self.params, self.run_id = cfg, db, params, run_id
        self.stop_event = stop
        self.stats = Stats()
        self.app = app_name(self.name, run_id)
        self._threads: list[threading.Thread] = []
        self._conns: list[psycopg.Connection] = []
        self._conns_lock = threading.Lock()
        self._role_checked = False
        self.finished = False                  # scenario may end itself before its deadline
        self.abort_reason: str | None = None   # set by a guard inside a worker thread

    # --- parameters -----------------------------------------------------------
    @classmethod
    def resolve_params(cls, cfg: Config, overrides: dict | None = None) -> dict:
        merged = {k: p.default for k, p in cls.PARAMS.items()}
        merged.update({k: v for k, v in (cfg.section("scenarios").get(cls.name) or {}).items()
                       if k in cls.PARAMS})
        for k, v in (overrides or {}).items():
            if k not in cls.PARAMS:
                raise ValueError(f"{cls.name} has no parameter {k!r}; valid: {', '.join(cls.PARAMS)}")
            merged[k] = v
        return {k: cls.PARAMS[k].coerce(k, v) for k, v in merged.items()}

    @classmethod
    def default_db(cls, cfg: Config) -> str | None:
        return (cfg.section("scenarios").get(cls.name) or {}).get("db")

    def check_profile(self) -> None:
        profile = self.cfg.db(self.db).profile
        if profile not in self.profiles:
            raise GuardError(f"{self.name} needs a {'/'.join(sorted(self.profiles))} database; "
                             f"{self.db} is {profile}")

    # --- sessions -------------------------------------------------------------
    def connect(self, autocommit: bool = True, track: bool = True, **settings) -> psycopg.Connection:
        conn = connect(self.cfg, self.db, self.cfg.guard.get("required_role", "sim_rw"),
                       self.app, autocommit=autocommit, **settings)
        if not self._role_checked:
            try:
                check_session_role(conn, self.cfg)
            except Exception:
                conn.close()
                raise
            self._role_checked = True
        if track:
            with self._conns_lock:
                self._conns.append(conn)
        return conn

    def release(self, conn: psycopg.Connection) -> None:
        with self._conns_lock:
            if conn in self._conns:
                self._conns.remove(conn)
        with contextlib.suppress(Exception):
            conn.close()

    @property
    def open_sessions(self) -> int:
        with self._conns_lock:
            return sum(1 for c in self._conns if not c.closed)

    def spawn(self, target: Callable[..., None], *args, name: str | None = None) -> threading.Thread:
        def guarded():
            try:
                target(*args)
            except GuardError as exc:
                self.abort_reason = str(exc)
                self.stop_event.set()
            except Exception as exc:
                if not self.stop_event.is_set():
                    log.exception("%s worker crashed", self.name)
                    self.stats.error("worker", exc)
        t = threading.Thread(target=guarded, name=name or f"{self.name}-{len(self._threads)}", daemon=True)
        self._threads.append(t)
        t.start()
        return t

    # --- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        raise NotImplementedError

    def tick(self) -> None:
        """Called by the runner every couple of seconds. Raise GuardError to abort."""

    def stop(self, timeout: float = 20.0) -> None:
        self.stop_event.set()
        with self._conns_lock:
            conns = list(self._conns)
        for c in conns:                          # cancel in-flight statements
            cancel_quietly(c)
        for t in self._threads:
            t.join(timeout=timeout / max(1, len(self._threads)) + 1)
        # Anything still alive on the server (e.g. a client thread hung) is cancelled by name.
        with contextlib.suppress(Exception):
            with self.connect(track=False) as admin_conn:
                n = cancel_sessions_server_side(admin_conn, self.app, terminate=True)
                if n:
                    log.info("terminated %d leftover sessions for %s", n, self.app)

    def summary(self) -> dict:
        snap = self.stats.snapshot(reset_window=False)
        snap["open_sessions"] = self.open_sessions
        return snap
