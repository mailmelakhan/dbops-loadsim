"""DynamoDB stress scenarios. They fail the DynamoDB way: throttling and transaction conflicts.

All scenario clients have SDK retries turned off, so every throttle is counted
(and shows in the run's stats), and each scenario caps its own request rate.
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time
import uuid

from ..guard import GuardError
from ..scenario_base import Param, Scenario
from . import common as C

log = logging.getLogger(__name__)


class DdbScenario(Scenario):
    engine = "dynamodb"
    profiles = {"ddb_orders"}

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._counts_lock = threading.Lock()
        self.throttled = 0
        self.conflicts = 0
        self.consumed = 0.0
        self._consumed_mark = (time.time(), 0.0)

    def client(self, attempts: int = 1):
        return C.client(self.cfg, self.db, attempts=attempts)

    def names(self) -> dict[str, str]:
        return C.table_names(self.cfg, self.db)

    def add_consumed(self, resp: dict) -> None:
        cc = resp.get("ConsumedCapacity")
        units = sum(x.get("CapacityUnits", 0) for x in cc) if isinstance(cc, list) else (cc or {}).get("CapacityUnits", 0)
        with self._counts_lock:
            self.consumed += units or 0

    def on_error(self, op: str, exc: Exception) -> None:
        with self._counts_lock:
            if C.is_throttle(exc):
                self.throttled += 1
            elif C.is_conflict(exc):
                self.conflicts += 1
        self.stats.error(op, exc)
        if not (C.is_throttle(exc) or C.is_conflict(exc)):
            code = C.error_code(exc)
            if code in ("ResourceNotFoundException", "AccessDeniedException", "UnrecognizedClientException",
                        "ExpiredTokenException"):
                raise GuardError(f"{code}: {exc}")

    def tick(self) -> None:
        now = time.time()
        t0, c0 = self._consumed_mark
        with self._counts_lock:
            consumed, throttled, conflicts = self.consumed, self.throttled, self.conflicts
        self.stats.set(throttled=throttled, conflicts=conflicts,
                       capacity_used_per_sec=round((consumed - c0) / max(now - t0, 1e-6), 1))
        self._consumed_mark = (now, consumed)

    def stop(self, timeout: float = 20.0) -> None:
        self.stop_event.set()
        for t in self._threads:
            t.join(timeout=timeout / max(1, len(self._threads)) + 1)

    @property
    def open_sessions(self) -> int:
        return sum(1 for t in self._threads if t.is_alive())


class DdbScanSpike(DdbScenario):
    name = "ddb_scan_spike"
    description = "'Orders for a customer' done as full-table Scans (no index on customer_id)"
    expected_alarm = "Read capacity maxed out; read throttling"
    PARAMS = {
        "workers": Param(int, 4, 1, 32, "parallel lookups"),
        "max_requests_per_sec": Param(float, 20.0, 0.5, 100, "cap on Scan/Query calls per second (cost guard)"),
        "use_index_when_ready": Param(bool, True, help="switch to Query once the customer index is ACTIVE"),
    }

    def start(self) -> None:
        desc = C.check_tables(self.cfg, self.db, self.client(3), need=("orders",))["orders"]
        C.require_provisioned(desc, "a scan test")
        self.customers = int((C.opts(self.cfg, self.db).get("seed") or {}).get("customers", 2000))
        self.index_ready = False
        self._last_index_check = 0.0
        self._check_index()
        for i in range(self.params["workers"]):
            self.spawn(self._worker, i)

    def _check_index(self) -> None:
        if time.time() - self._last_index_check < 15:
            return
        self._last_index_check = time.time()
        desc = C.describe(self.client(3), self.names()["orders"])
        ready = self.params["use_index_when_ready"] and C.index_status(desc) == "ACTIVE"
        if ready and not self.index_ready:
            log.info("customer index is ACTIVE: lookups switch from Scan to Query")
        self.index_ready = ready
        self.stats.set(access_path="Query on index" if ready else "full Scan")

    def tick(self) -> None:
        self._check_index()
        super().tick()

    def _worker(self, i: int) -> None:
        rng, c, table = random.Random(i), self.client(), self.names()["orders"]
        gap = self.params["workers"] / self.params["max_requests_per_sec"]
        while not self.stop_event.is_set():
            cust = f"C{rng.randint(1, self.customers):06d}"
            t = time.perf_counter()
            try:
                if self.index_ready:
                    resp = c.query(TableName=table, IndexName=C.CUSTOMER_INDEX,
                                   KeyConditionExpression="customer_id = :c",
                                   ExpressionAttributeValues={":c": {"S": cust}},
                                   ScanIndexForward=False, Limit=20, ReturnConsumedCapacity="TOTAL")
                    self.add_consumed(resp)
                    self.stats.ok("query_by_customer", time.perf_counter() - t)
                    self.stop_event.wait(gap)
                    continue
                start_key = None
                while not self.stop_event.is_set():          # page through the whole table
                    kw = {"ExclusiveStartKey": start_key} if start_key else {}
                    try:
                        resp = c.scan(TableName=table, FilterExpression="customer_id = :c",
                                      ExpressionAttributeValues={":c": {"S": cust}},
                                      ReturnConsumedCapacity="TOTAL", **kw)
                    except Exception as exc:
                        self.on_error("scan_page", exc)
                        self.stop_event.wait(rng.uniform(0.1, 0.5))
                        continue
                    self.add_consumed(resp)
                    self.stats.ok("scan_page", 0)
                    start_key = resp.get("LastEvaluatedKey")
                    if not start_key:
                        break
                    self.stop_event.wait(gap)
                self.stats.ok("lookup_by_customer", time.perf_counter() - t)
            except GuardError:
                raise
            except Exception as exc:
                self.on_error("query_by_customer", exc)
                self.stop_event.wait(rng.uniform(0.1, 0.5))


class DdbWriteThrottle(DdbScenario):
    name = "ddb_write_throttle"
    description = "Writes at a multiple of the events table's provisioned write capacity"
    expected_alarm = "Write throttle events"
    PARAMS = {
        "capacity_multiple": Param(float, 5.0, 1, 20, "target writes = this × provisioned WCU"),
        "workers": Param(int, 8, 1, 32, "parallel writers"),
        "item_kb": Param(int, 1, 1, 10, "size of each item (1 KB = 1 write unit)"),
        "max_writes_per_sec": Param(float, 200.0, 1, 500, "hard cap on write calls per second (cost guard)"),
    }

    def start(self) -> None:
        desc = C.check_tables(self.cfg, self.db, self.client(3), need=("events",))["events"]
        C.require_provisioned(desc, "a write-throttle test")
        wcu = desc["ProvisionedThroughput"]["WriteCapacityUnits"]
        p = self.params
        self.target = min(wcu * p["capacity_multiple"] / p["item_kb"], p["max_writes_per_sec"])
        self.stats.set(provisioned_wcu=wcu, target_writes_per_sec=round(self.target, 1))
        log.info("events table has %s WCU; writing %.1f items/s of %s KB", wcu, self.target, p["item_kb"])
        for i in range(p["workers"]):
            self.spawn(self._worker, i)

    def _worker(self, i: int) -> None:
        rng, c, table = random.Random(i), self.client(), self.names()["events"]
        rate = self.target / self.params["workers"]
        payload_len = max(0, self.params["item_kb"] * 1024 - 200)
        next_at = time.time()
        while not self.stop_event.is_set():
            next_at += rng.expovariate(rate)
            delay = next_at - time.time()
            if delay > 0 and self.stop_event.wait(delay):
                return
            t = time.perf_counter()
            try:
                resp = c.put_item(TableName=table, ReturnConsumedCapacity="TOTAL", Item={
                    "event_id": {"S": str(uuid.uuid4())}, "source": {"S": "sim"},
                    "at": {"S": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                    "payload": {"B": os.urandom(payload_len)}})
                self.add_consumed(resp)
                self.stats.ok("put_event", time.perf_counter() - t)
            except Exception as exc:
                self.on_error("put_event", exc)
                if time.time() - next_at > 2:          # don't build an ever-growing backlog
                    next_at = time.time()


class DdbHotKey(DdbScenario):
    name = "ddb_hot_key"
    description = "Many transactions updating the same few counter items"
    expected_alarm = "Transaction conflicts; throttling on one key"
    PARAMS = {
        "workers": Param(int, 10, 2, 40, "parallel writers"),
        "hot_keys": Param(int, 1, 1, 3, "how many items they fight over"),
        "use_transactions": Param(bool, True, help="TransactWriteItems (conflicts) instead of plain updates"),
        "think_ms": Param(int, 20, 0, 2000, "pause between writes per worker (cost guard)"),
    }

    def start(self) -> None:
        desc = C.check_tables(self.cfg, self.db, self.client(3), need=("counters",))["counters"]
        C.require_provisioned(desc, "a hot-key test")
        self.hot = [f"hot-{i}" for i in range(1, self.params["hot_keys"] + 1)]
        self.stats.set(hot_keys=",".join(self.hot))
        for i in range(self.params["workers"]):
            self.spawn(self._worker, i)

    def _worker(self, i: int) -> None:
        rng, c, table = random.Random(i), self.client(), self.names()["counters"]
        think = self.params["think_ms"] / 1000

        def upd(key: str) -> dict:
            return {"TableName": table, "Key": {"counter_id": {"S": key}},
                    "UpdateExpression": "ADD #v :one", "ExpressionAttributeNames": {"#v": "value"},
                    "ExpressionAttributeValues": {":one": {"N": "1"}}}
        while not self.stop_event.is_set():
            key = rng.choice(self.hot)
            t = time.perf_counter()
            try:
                if self.params["use_transactions"]:
                    resp = c.transact_write_items(TransactItems=[{"Update": upd(key)}, {"Update": upd("total")}],
                                                  ReturnConsumedCapacity="TOTAL")
                    op = "txn_update"
                else:
                    resp = c.update_item(**upd(key), ReturnConsumedCapacity="TOTAL")
                    op = "update"
                self.add_consumed(resp)
                self.stats.ok(op, time.perf_counter() - t)
            except Exception as exc:
                self.on_error("txn_update" if self.params["use_transactions"] else "update", exc)
            if think:
                self.stop_event.wait(think)


DDB_SCENARIOS = (DdbScanSpike, DdbWriteThrottle, DdbHotKey)
