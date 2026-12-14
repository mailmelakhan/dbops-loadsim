"""DynamoDB support, tested against moto's in-process DynamoDB (no AWS account needed).

moto doesn't enforce capacity, so throttling and conflicts are tested with a fake client.
"""
import threading
import time

import boto3
import pytest
from botocore.exceptions import ClientError

moto = pytest.importorskip("moto")
from moto import mock_aws  # noqa: E402

from loadsim.config import load_config  # noqa: E402
from loadsim.ddb import admin, browse, common as C  # noqa: E402
from loadsim.ddb.scenarios import DdbHotKey, DdbScanSpike, DdbWriteThrottle  # noqa: E402
from loadsim.guard import GuardError  # noqa: E402

CFG = """
region: us-east-2
ops_store: {enabled: false}
databases:
  orders-ddb:
    engine: dynamodb
    profile: ddb_orders
    table_prefix: t-
    capacity: {read: 10, write: 10}
    seed_capacity: {read: 25, write: 200}
    seed: {customers: 50, orders: 300}
guard:
  required_tag: {key: "dbops:simulation", value: allowed}
  max_duration_minutes: 60
"""


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-2"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    p = tmp_path / "c.yaml"
    p.write_text(CFG)
    with mock_aws():
        yield load_config(p)


def ddb():
    return boto3.client("dynamodb", region_name="us-east-2")


def test_engine_lists(cfg):
    assert cfg.dynamo == ["orders-ddb"] and cfg.postgres == []


def test_seed_creates_tagged_tables_and_items(cfg):
    admin.seed(cfg, "orders-ddb")
    tables = C.check_tables(cfg, "orders-ddb")
    assert set(tables) == {"orders", "counters", "events"}
    assert ddb().scan(TableName="t-orders", Select="COUNT")["Count"] == 300
    tp = ddb().describe_table(TableName="t-orders")["Table"]["ProvisionedThroughput"]
    assert (tp["ReadCapacityUnits"], tp["WriteCapacityUnits"]) == (10, 10)      # lowered after seeding
    admin.seed(cfg, "orders-ddb")                                                  # idempotent
    assert ddb().scan(TableName="t-orders", Select="COUNT")["Count"] == 300


def test_missing_tables_refused(cfg):
    with pytest.raises(GuardError, match="does not exist"):
        C.check_tables(cfg, "orders-ddb")


def test_untagged_table_refused(cfg):
    admin.seed(cfg, "orders-ddb")
    arn = ddb().describe_table(TableName="t-orders")["Table"]["TableArn"]
    ddb().untag_resource(ResourceArn=arn, TagKeys=["dbops:simulation"])
    with pytest.raises(GuardError, match="not tagged"):
        C.check_tables(cfg, "orders-ddb")


def test_on_demand_refused_for_throttle_tests(cfg):
    admin.seed(cfg, "orders-ddb")
    ddb().update_table(TableName="t-events", BillingMode="PAY_PER_REQUEST")
    sc = DdbWriteThrottle(cfg, "orders-ddb", DdbWriteThrottle.resolve_params(cfg, {}), None, threading.Event())
    with pytest.raises(GuardError, match="on-demand"):
        sc.start()


def test_empty_prefix_refused(cfg):
    cfg.db("orders-ddb").options["table_prefix"] = ""
    with pytest.raises(GuardError, match="prefix"):
        C.table_names(cfg, "orders-ddb")


def test_index_fix_switches_scan_to_query(cfg):
    admin.seed(cfg, "orders-ddb")
    stop = threading.Event()
    sc = DdbScanSpike(cfg, "orders-ddb", DdbScanSpike.resolve_params(cfg, {"workers": 1}), None, stop)
    sc.start()
    time.sleep(1.5)
    assert sc.stats.ops.get("scan_page", 0) > 0 and not sc.index_ready
    admin.create_customer_index(cfg, "orders-ddb")
    sc._last_index_check = 0
    sc.tick()
    time.sleep(1.0)
    assert sc.index_ready and sc.stats.ops.get("query_by_customer", 0) > 0
    sc.stop()
    items, how = browse.orders_for_customer(cfg, "orders-ddb", "C000001")
    assert "index" in how


def test_reset_and_teardown(cfg):
    admin.seed(cfg, "orders-ddb")
    admin.create_customer_index(cfg, "orders-ddb")
    ddb().put_item(TableName="t-events", Item={"event_id": {"S": "x"}})
    actions = admin.reset(cfg, "orders-ddb")
    assert any("drop index" in a for a in actions)
    assert ddb().scan(TableName="t-events", Select="COUNT")["Count"] == 0
    assert C.index_status(C.describe(ddb(), "t-orders")) is None
    assert set(admin.teardown(cfg, "orders-ddb")) == {"t-orders", "t-counters", "t-events"}


def test_browse(cfg):
    admin.seed(cfg, "orders-ddb")
    assert {t["table"] for t in browse.list_tables(cfg, "orders-ddb")} == {"orders", "counters", "events"}
    assert len(browse.preview(cfg, "orders-ddb", "orders", 10)) == 10
    assert browse.get_item(cfg, "orders-ddb", "orders", "O00000001")["order_id"] == "O00000001"
    with pytest.raises(ValueError):
        browse.preview(cfg, "orders-ddb", "not-a-table")


def _err(code, reasons=None):
    resp = {"Error": {"Code": code, "Message": code}}
    if reasons:
        resp["CancellationReasons"] = reasons
    return ClientError(resp, "Op")


def test_error_classification():
    assert C.is_throttle(_err("ProvisionedThroughputExceededException"))
    assert C.is_throttle(_err("ThrottlingException"))
    assert C.is_conflict(_err("TransactionCanceledException", [{"Code": "TransactionConflict"}]))
    assert not C.is_conflict(_err("TransactionCanceledException", [{"Code": "ConditionalCheckFailed"}]))


class FlakyClient:
    """Throttles every other write, then conflicts: what real AWS does at low capacity."""

    def __init__(self):
        self.n = 0

    def put_item(self, **kw):
        self.n += 1
        if self.n % 2:
            raise _err("ProvisionedThroughputExceededException")
        return {"ConsumedCapacity": {"CapacityUnits": 1.0}}

    def transact_write_items(self, **kw):
        self.n += 1
        if self.n % 2:
            raise _err("TransactionCanceledException", [{"Code": "TransactionConflict"}, {"Code": "None"}])
        return {"ConsumedCapacity": [{"CapacityUnits": 2.0}, {"CapacityUnits": 2.0}]}


def test_throttles_and_conflicts_are_counted(cfg):
    admin.seed(cfg, "orders-ddb")
    fake = FlakyClient()
    for cls, params in ((DdbWriteThrottle, {"workers": 1, "capacity_multiple": 20}), (DdbHotKey, {"workers": 2, "think_ms": 0})):
        stop = threading.Event()
        sc = cls(cfg, "orders-ddb", cls.resolve_params(cfg, params), None, stop)
        sc.client = lambda attempts=1: fake if attempts == 1 else C.client(cfg, "orders-ddb", attempts)
        sc.start()
        time.sleep(0.8)
        sc.tick()
        sc.stop()
        assert sc.throttled + sc.conflicts > 3 and sc.stats.snapshot()["ops_total"] > 3
        assert sc.stats.extra["capacity_used_per_sec"] >= 0


def test_seed_adds_extra_tags(tmp_path, monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-2"}.items():
        monkeypatch.setenv(k, v)
    p = tmp_path / "c.yaml"
    p.write_text(CFG.replace("    table_prefix: t-\n", "    table_prefix: t-\n    extra_tags: {\"dbops:managed\": \"true\"}\n"))
    with mock_aws():
        cfg = load_config(p)
        admin.seed(cfg, "orders-ddb")
        for short, name in C.table_names(cfg, "orders-ddb").items():
            arn = ddb().describe_table(TableName=name)["Table"]["TableArn"]
            tags = {t["Key"]: t["Value"] for t in ddb().list_tags_of_resource(ResourceArn=arn)["Tags"]}
            assert tags["dbops:managed"] == "true"
            assert tags["dbops:simulation"] == "allowed"
            assert tags["app"] == "dbops-loadsim"
