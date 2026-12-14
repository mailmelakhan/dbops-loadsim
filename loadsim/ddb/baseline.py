"""Normal app traffic on the DynamoDB tables: new orders, lookups, status updates, counters."""
from __future__ import annotations

import logging
import random
import threading
import time
import uuid

from ..config import Config
from ..workload import Stats, daily_multiplier, poisson_wait, weighted_choice
from . import common as C
from .admin import CHANNELS, COUNTERS

log = logging.getLogger(__name__)
NORMAL_COUNTERS = [k for k in COUNTERS if not k.startswith("hot-") and k != "total"]


class DdbBaseline:
    """Same shape as baseline.BaselineDb, so run_baseline can drive either."""

    def __init__(self, cfg: Config, db: str, stop: threading.Event):
        self.cfg, self.db, self.stop = cfg, db, stop
        b = cfg.section("baseline")
        self.rate = float((b.get("ops_per_sec") or {}).get(db, 2.0))
        self.workers = int(b.get("workers_per_db", 2))
        self.amplitude = float(b.get("daily_amplitude", 0.4))
        self.peak = float(b.get("peak_hour_utc", 14))
        self.jitter = float(b.get("jitter", 0.15))
        self.orders = int((C.opts(cfg, db).get("seed") or {}).get("orders", 20000))
        self.customers = int((C.opts(cfg, db).get("seed") or {}).get("customers", 2000))
        self.names = C.table_names(cfg, db)
        self.weights = {"new_order": 2, "get_order": 5, "update_status": 2, "bump_counter": 1}
        self.stats = Stats()
        self.threads: list[threading.Thread] = []

    def current_rate(self) -> float:
        return self.rate * daily_multiplier(amplitude=self.amplitude, peak_hour_utc=self.peak)

    def start(self) -> None:
        for i in range(self.workers):
            t = threading.Thread(target=self._worker, args=(i,), name=f"baseline-{self.db}-{i}", daemon=True)
            self.threads.append(t)
            t.start()

    def _op(self, c, name: str, rng: random.Random) -> None:
        orders = self.names["orders"]
        if name == "new_order":
            c.put_item(TableName=orders, Item=C.to_item({
                "order_id": f"O-{uuid.uuid4().hex[:12]}", "customer_id": f"C{rng.randint(1, self.customers):06d}",
                "order_date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "status": "NEW",
                "amount": C.num(round(rng.uniform(5, 500), 2)), "channel": rng.choice(CHANNELS)}))
        elif name == "get_order":
            c.get_item(TableName=orders, Key={"order_id": {"S": f"O{rng.randint(1, self.orders):08d}"}})
        elif name == "update_status":
            c.update_item(TableName=orders, Key={"order_id": {"S": f"O{rng.randint(1, self.orders):08d}"}},
                          UpdateExpression="SET #s = :s", ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":s": {"S": rng.choice(["PAID", "SHIPPED", "DELIVERED"])}})
        else:
            c.update_item(TableName=self.names["counters"], Key={"counter_id": {"S": rng.choice(NORMAL_COUNTERS)}},
                          UpdateExpression="ADD #v :n", ExpressionAttributeNames={"#v": "value"},
                          ExpressionAttributeValues={":n": {"N": str(rng.randint(1, 5))}})

    def _worker(self, i: int) -> None:
        rng = random.Random(hash((self.db, i, time.time())))
        c = C.client(self.cfg, self.db, attempts=3)
        backoff = 1.0
        while not self.stop.is_set():
            rate = self.current_rate() / self.workers * (1 + rng.uniform(-self.jitter, self.jitter))
            if self.stop.wait(poisson_wait(rate, rng)):
                break
            name = weighted_choice(self.weights, rng)
            t = time.perf_counter()
            try:
                self._op(c, name, rng)
                self.stats.ok(name, time.perf_counter() - t)
                backoff = 1.0
            except Exception as exc:
                self.stats.error(name, exc)
                if not C.is_throttle(exc):
                    log.warning("baseline %s: %s; retrying in %.0fs", self.db, str(exc)[:200], backoff)
                    self.stop.wait(backoff)
                    backoff = min(backoff * 2, 60)
