"""DynamoDB clients, table names, (de)serialisation, error classification and guard rails."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from ..config import Config
from ..guard import GuardError

TABLES = ("orders", "counters", "events")
CUSTOMER_INDEX = "customer_id-order_date-index"
THROTTLE_CODES = {"ProvisionedThroughputExceededException", "ThrottlingException", "RequestLimitExceeded"}

_ser, _deser = TypeSerializer(), TypeDeserializer()


def opts(cfg: Config, db: str) -> dict:
    d = cfg.db(db)
    if not d.is_dynamodb:
        raise GuardError(f"{db} is not a DynamoDB target")
    return d.options


def table_names(cfg: Config, db: str) -> dict[str, str]:
    prefix = opts(cfg, db).get("table_prefix", "loadsim-")
    if not prefix:
        raise GuardError("table_prefix must not be empty: it keeps the simulator away from other tables")
    return {t: f"{prefix}{t}" for t in TABLES}


def capacity(cfg: Config, db: str, kind: str = "capacity") -> dict[str, int]:
    c = opts(cfg, db).get(kind) or {}
    default = {"capacity": (10, 10), "seed_capacity": (25, 200)}[kind]
    return {"ReadCapacityUnits": int(c.get("read", default[0])),
            "WriteCapacityUnits": int(c.get("write", default[1]))}


def client(cfg: Config, db: str, attempts: int = 3):
    """attempts=1 turns off the SDK's automatic retries, so scenarios see every throttle."""
    import boto3

    return boto3.client(
        "dynamodb", region_name=cfg.region, endpoint_url=opts(cfg, db).get("endpoint_url") or None,
        config=BotoConfig(retries={"max_attempts": attempts, "mode": "standard"}, max_pool_connections=64,
                          connect_timeout=5, read_timeout=20))


def to_item(d: dict) -> dict:
    return {k: _ser.serialize(v) for k, v in d.items()}


def from_item(item: dict) -> dict:
    out = {}
    for k, v in item.items():
        val = _deser.deserialize(v)
        if isinstance(val, Decimal):
            val = int(val) if val == val.to_integral_value() else float(val)
        elif hasattr(val, "value") and isinstance(getattr(val, "value"), (bytes, bytearray)):
            val = f"<{len(val.value):,} bytes>"
        out[k] = val
    return out


def error_code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "ClientError")
    return type(exc).__name__


def is_throttle(exc: BaseException) -> bool:
    return error_code(exc) in THROTTLE_CODES


def is_conflict(exc: BaseException) -> bool:
    if error_code(exc) != "TransactionCanceledException":
        return False
    reasons = getattr(exc, "response", {}).get("CancellationReasons") or []
    return any(r.get("Code") == "TransactionConflict" for r in reasons) or "TransactionConflict" in str(exc)


def describe(c, name: str) -> dict | None:
    try:
        return c.describe_table(TableName=name)["Table"]
    except ClientError as exc:
        if error_code(exc) == "ResourceNotFoundException":
            return None
        raise


def index_status(desc: dict | None, name: str = CUSTOMER_INDEX) -> str | None:
    for g in (desc or {}).get("GlobalSecondaryIndexes") or []:
        if g["IndexName"] == name:
            return g.get("IndexStatus")
    return None


def billing_mode(desc: dict) -> str:
    return (desc.get("BillingModeSummary") or {}).get("BillingMode", "PROVISIONED")


def check_tables(cfg: Config, db: str, c=None, need: tuple[str, ...] = TABLES) -> dict[str, dict]:
    """Guard rail: every table exists, is usable and carries the simulation tag."""
    c = c or client(cfg, db)
    tag = cfg.guard.get("required_tag", {"key": "dbops:simulation", "value": "allowed"})
    out = {}
    for short in need:
        name = table_names(cfg, db)[short]
        desc = describe(c, name)
        if desc is None:
            raise GuardError(f"DynamoDB table {name} does not exist; run `loadsim seed --db {db}`")
        if desc["TableStatus"] not in ("ACTIVE", "UPDATING"):
            raise GuardError(f"{name} is {desc['TableStatus']}, not ACTIVE")
        tags = {t["Key"]: t["Value"] for t in c.list_tags_of_resource(ResourceArn=desc["TableArn"]).get("Tags", [])}
        if tags.get(tag["key"]) != tag["value"]:
            raise GuardError(f"{name} is not tagged {tag['key']}={tag['value']}; refusing")
        out[short] = desc
    return out


def require_provisioned(desc: dict, what: str) -> None:
    if billing_mode(desc) != "PROVISIONED":
        raise GuardError(f"{desc['TableName']} is on-demand: {what} would just cost money without throttling. "
                         "Switch it to provisioned capacity first.")


def num(v: Any) -> Decimal:
    return Decimal(str(v))
