"""Workload building blocks: stats, rate control, daily pattern."""
from __future__ import annotations

import math
import random
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone


class Stats:
    """Thread-safe per-operation counters with p50/p95 over a sliding sample."""

    def __init__(self, sample: int = 2000):
        self._lock = threading.Lock()
        self.ops: dict[str, int] = defaultdict(int)
        self.errors: dict[str, int] = defaultdict(int)
        self.last_error: str | None = None
        self._lat: deque[float] = deque(maxlen=sample)
        self.started = time.time()
        self._window_start, self._window_ops = time.time(), 0
        self.extra: dict[str, float | int | str] = {}

    def ok(self, op: str, seconds: float) -> None:
        with self._lock:
            self.ops[op] += 1
            self._window_ops += 1
            self._lat.append(seconds)

    def error(self, op: str, exc: BaseException) -> None:
        with self._lock:
            self.errors[op] += 1
            self.last_error = f"{type(exc).__name__}: {str(exc).strip()[:200]}"

    def set(self, **kv) -> None:
        with self._lock:
            self.extra.update(kv)

    def snapshot(self, reset_window: bool = True) -> dict:
        with self._lock:
            lat = sorted(self._lat)
            now = time.time()
            window = max(now - self._window_start, 1e-6)
            snap = {
                "elapsed_s": round(now - self.started, 1),
                "ops_total": sum(self.ops.values()),
                "errors_total": sum(self.errors.values()),
                "ops_per_sec": round(self._window_ops / window, 2),
                "p50_ms": round(1000 * lat[len(lat) // 2], 1) if lat else None,
                "p95_ms": round(1000 * lat[int(len(lat) * 0.95) - 1], 1) if lat else None,
                "by_op": dict(self.ops),
                "errors_by_op": dict(self.errors),
                "last_error": self.last_error,
                **self.extra,
            }
            if reset_window:
                self._window_start, self._window_ops = now, 0
            return snap


def daily_multiplier(now: datetime | None = None, amplitude: float = 0.4, peak_hour_utc: float = 14) -> float:
    """1 + A*cos(2*pi*(h - peak)/24): busiest at peak_hour, quietest 12 hours later."""
    now = now or datetime.now(timezone.utc)
    h = now.hour + now.minute / 60
    return max(0.05, 1 + amplitude * math.cos(2 * math.pi * (h - peak_hour_utc) / 24))


def poisson_wait(rate_per_sec: float, rng: random.Random | None = None) -> float:
    rng = rng or random
    if rate_per_sec <= 0:
        return 1.0
    return rng.expovariate(rate_per_sec)


class ByteRate:
    """Paces writes to a fixed bytes-per-second budget."""

    def __init__(self, bytes_per_sec: float):
        self.rate = bytes_per_sec
        self.start = time.time()
        self.sent = 0

    def add(self, nbytes: int) -> None:
        self.sent += nbytes

    def delay(self) -> float:
        """Seconds until the bytes already sent are within budget (0 = may write now)."""
        due = self.start + self.sent / self.rate
        return max(0.0, due - time.time())


def weighted_choice(weights: dict[str, float], rng: random.Random | None = None) -> str:
    rng = rng or random
    names, w = zip(*weights.items())
    return rng.choices(names, weights=w, k=1)[0]
