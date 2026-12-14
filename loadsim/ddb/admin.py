"""Create, seed, reset and delete the DynamoDB tables; add/drop the 'agent's fix' index."""
from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from ..config import Config
from . import common as C

log = logging.getLogger(__name__)

STATUSES = ["DELIVERED", "DELIVERED", "DELIVERED", "SHIPPED", "CANCELLED", "RETURNED"]
CHANNELS = ["web", "mobile", "store", "partner"]
COUNTERS = ["page_view", "signup", "checkout", "search", "add_to_cart", "login", "logout", "error",
            "hot-1", "hot-2", "hot-3", "total"]


def seed_settings(cfg: Config, db: str) -> dict:
    s = C.opts(cfg, db).get("seed") or {}
    return {"customers": int(s.get("customers", 2000)), "orders": int(s.get("orders", 20000))}


def order_item(n: int, customers: int, rng: random.Random) -> dict:
    when = datetime.now(timezone.utc) - timedelta(seconds=rng.randint(0, 730 * 86400))
    return {"order_id": f"O{n:08d}", "customer_id": f"C{rng.randint(1, customers):06d}",
            "order_date": when.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": rng.choice(STATUSES),
            "amount": C.num(round(rng.uniform(5, 500), 2)), "channel": rng.choice(CHANNELS)}


def _create(c, cfg: Config, db: str, short: str, key: str, throughput: dict) -> None:
    name = C.table_names(cfg, db)[short]
    tag = cfg.guard.get("required_tag", {"key": "dbops:simulation", "value": "allowed"})
    c.create_table(TableName=name, KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                   AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                   BillingMode="PROVISIONED", ProvisionedThroughput=throughput,
                   Tags=[{"Key": tag["key"], "Value": tag["value"]}, {"Key": "app", "Value": "dbops-loadsim"},
                         *({"Key": str(k), "Value": str(v)}
                           for k, v in (cfg.db(db).options.get("extra_tags") or {}).items())])
    c.get_waiter("table_exists").wait(TableName=name, WaiterConfig={"Delay": 2, "MaxAttempts": 60})
    log.info("  created table %s (%s RCU / %s WCU)", name, throughput["ReadCapacityUnits"],
             throughput["WriteCapacityUnits"])


KEYS = {"orders": "order_id", "counters": "counter_id", "events": "event_id"}


def _set_capacity(c, name: str, throughput: dict) -> bool:
    desc = C.describe(c, name)
    if desc is None or C.billing_mode(desc) != "PROVISIONED":
        return False
    cur = desc["ProvisionedThroughput"]
    if (cur["ReadCapacityUnits"], cur["WriteCapacityUnits"]) == (throughput["ReadCapacityUnits"],
                                                                  throughput["WriteCapacityUnits"]):
        return False
    c.update_table(TableName=name, ProvisionedThroughput=throughput)
    c.get_waiter("table_exists").wait(TableName=name, WaiterConfig={"Delay": 2, "MaxAttempts": 60})
    for _ in range(60):                                   # waiter returns while still UPDATING
        if (C.describe(c, name) or {}).get("TableStatus") == "ACTIVE":
            break
        time.sleep(2)
    return True


def _batch_write(c, name: str, items: list[dict]) -> None:
    requests = [{"PutRequest": {"Item": C.to_item(i)}} for i in items]
    delay = 0.1
    while requests:
        try:
            resp = c.batch_write_item(RequestItems={name: requests})
            requests = resp.get("UnprocessedItems", {}).get(name, [])
            if requests:
                time.sleep(delay)
                delay = min(delay * 2, 5)
            else:
                delay = 0.1
        except Exception as exc:
            if not C.is_throttle(exc):
                raise
            time.sleep(delay)
            delay = min(delay * 2, 5)


def seed(cfg: Config, db: str, force: bool = False) -> None:
    c = C.client(cfg, db, attempts=5)
    names = C.table_names(cfg, db)
    log.info("seeding DynamoDB target %s (tables %s)", db, ", ".join(names.values()))
    if force:
        for short in C.TABLES:
            if C.describe(c, names[short]):
                c.delete_table(TableName=names[short])
                c.get_waiter("table_not_exists").wait(TableName=names[short],
                                                      WaiterConfig={"Delay": 2, "MaxAttempts": 90})
                log.info("  deleted %s", names[short])
    seed_tp, run_tp = C.capacity(cfg, db, "seed_capacity"), C.capacity(cfg, db)
    for short, key in KEYS.items():
        if C.describe(c, names[short]) is None:
            _create(c, cfg, db, short, key, seed_tp if short != "events" else run_tp)

    s = seed_settings(cfg, db)
    if not c.scan(TableName=names["orders"], Limit=1, Select="COUNT").get("Count"):
        _set_capacity(c, names["orders"], seed_tp)
        total, done, t0 = s["orders"], [0], time.time()
        lock = threading.Lock()

        def writer(start: int, end: int) -> None:
            rng = random.Random(start)
            for a in range(start, end, 25):
                _batch_write(c, names["orders"], [order_item(n, s["customers"], rng)
                                                  for n in range(a, min(a + 25, end))])
                with lock:
                    done[0] += min(25, end - a)
                    if done[0] % 5000 < 25:
                        log.info("  orders %s/%s (%.0f items/s)", f"{done[0]:,}", f"{total:,}",
                                 done[0] / max(time.time() - t0, 0.1))
        step = (total + 3) // 4
        threads = [threading.Thread(target=writer, args=(1 + i * step, min(1 + (i + 1) * step, total + 1)))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        log.info("  orders: %s items in %.0fs", f"{total:,}", time.time() - t0)
    _batch_write(c, names["counters"], [{"counter_id": k, "value": 0} for k in COUNTERS])
    for short in ("orders", "counters"):
        if _set_capacity(c, names[short], run_tp):
            log.info("  %s back to %s RCU / %s WCU", names[short], run_tp["ReadCapacityUnits"],
                     run_tp["WriteCapacityUnits"])
    log.info("seeded %s", db)


def create_customer_index(cfg: Config, db: str) -> str:
    """The agent's fix for ddb_scan_spike: a GSI so 'orders for a customer' becomes a Query."""
    c = C.client(cfg, db)
    name = C.table_names(cfg, db)["orders"]
    desc = C.check_tables(cfg, db, c, need=("orders",))["orders"]
    if C.index_status(desc):
        return f"index {C.CUSTOMER_INDEX} already exists ({C.index_status(desc)})"
    update = {"IndexName": C.CUSTOMER_INDEX,
              "KeySchema": [{"AttributeName": "customer_id", "KeyType": "HASH"},
                            {"AttributeName": "order_date", "KeyType": "RANGE"}],
              "Projection": {"ProjectionType": "ALL"}}
    if C.billing_mode(desc) == "PROVISIONED":
        # Building the index copies every order into it, limited by the index's write capacity:
        # at 10 WCU 20,000 orders take ~30 min, so it is built at the seeding capacity (ready in
        # a few minutes). `loadsim reset` drops the index again, which ends that cost.
        run, build = C.capacity(cfg, db), C.capacity(cfg, db, "seed_capacity")
        update["ProvisionedThroughput"] = {"ReadCapacityUnits": run["ReadCapacityUnits"],
                                           "WriteCapacityUnits": build["WriteCapacityUnits"]}
    c.update_table(TableName=name,
                   AttributeDefinitions=[{"AttributeName": "customer_id", "AttributeType": "S"},
                                         {"AttributeName": "order_date", "AttributeType": "S"}],
                   GlobalSecondaryIndexUpdates=[{"Create": update}])
    return f"creating index {C.CUSTOMER_INDEX} on {name}; it is usable once its status is ACTIVE (a few minutes)"


def drop_customer_index(cfg: Config, db: str) -> str:
    c = C.client(cfg, db)
    name = C.table_names(cfg, db)["orders"]
    desc = C.check_tables(cfg, db, c, need=("orders",))["orders"]
    if not C.index_status(desc):
        return "no customer index to drop"
    c.update_table(TableName=name, GlobalSecondaryIndexUpdates=[{"Delete": {"IndexName": C.CUSTOMER_INDEX}}])
    return f"dropping index {C.CUSTOMER_INDEX}"


def reset(cfg: Config, db: str, dry_run: bool = False) -> list[str]:
    """Undo demo changes: the fix index, the events written by ddb_write_throttle, capacity tweaks."""
    c = C.client(cfg, db, attempts=5)
    names, run_tp, actions = C.table_names(cfg, db), C.capacity(cfg, db), []
    C.check_tables(cfg, db, c)
    if C.index_status(C.describe(c, names["orders"])):
        actions.append(f"drop index {C.CUSTOMER_INDEX}")
        if not dry_run:
            drop_customer_index(cfg, db)
    actions.append(f"empty {names['events']} (delete and recreate)")
    if not dry_run:
        c.delete_table(TableName=names["events"])
        c.get_waiter("table_not_exists").wait(TableName=names["events"], WaiterConfig={"Delay": 2, "MaxAttempts": 90})
        _create(c, cfg, db, "events", "event_id", run_tp)
    actions.append("reset hot counters to 0")
    if not dry_run:
        _batch_write(c, names["counters"], [{"counter_id": k, "value": 0} for k in COUNTERS])
    for short in ("orders", "counters"):
        desc = C.describe(c, names[short]) or {}
        cur = desc.get("ProvisionedThroughput") or {}
        if C.billing_mode(desc) == "PROVISIONED" and (cur.get("ReadCapacityUnits"), cur.get("WriteCapacityUnits")) != (
                run_tp["ReadCapacityUnits"], run_tp["WriteCapacityUnits"]):
            actions.append(f"set {names[short]} back to {run_tp['ReadCapacityUnits']}/{run_tp['WriteCapacityUnits']}")
            if not dry_run and C.index_status(desc) is None:
                _set_capacity(c, names[short], run_tp)
    for a in actions:
        log.info("%s%s: %s", "[dry-run] " if dry_run else "", db, a)
    return actions


def teardown(cfg: Config, db: str) -> list[str]:
    """Delete every simulator table of this target (stops all DynamoDB cost)."""
    c = C.client(cfg, db)
    gone = []
    for name in C.table_names(cfg, db).values():
        if C.describe(c, name):
            c.delete_table(TableName=name)
            gone.append(name)
            log.info("deleting %s", name)
    return gone
