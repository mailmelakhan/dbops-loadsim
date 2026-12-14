"""Read-only browsing of the DynamoDB tables for the UI (small Scans and GetItems only)."""
from __future__ import annotations

from ..config import Config
from . import common as C


def list_tables(cfg: Config, db: str) -> list[dict]:
    from .observe import observe_ddb

    rows = []
    for t in observe_ddb(cfg, db, with_metrics=False)["tables"]:
        rows.append({"table": t["table"], "name": t["name"], "status": t["status"], "mode": t.get("mode"),
                     "capacity (R/W)": f"{t.get('rcu')}/{t.get('wcu')}" if t["status"] != "MISSING" else "",
                     "items (approx.)": t.get("items_approx"), "indexes": t.get("indexes")})
    return rows


def preview(cfg: Config, db: str, table: str, limit: int = 50) -> list[dict]:
    """A small Scan: limit items cost about limit × item size / 8 KB read units."""
    if table not in C.TABLES:
        raise ValueError(f"unknown table {table!r}")
    c = C.client(cfg, db)
    resp = c.scan(TableName=C.table_names(cfg, db)[table], Limit=int(min(limit, 200)))
    return [C.from_item(i) for i in resp.get("Items", [])]


def get_item(cfg: Config, db: str, table: str, key: str) -> dict | None:
    if table not in C.TABLES:
        raise ValueError(f"unknown table {table!r}")
    from .admin import KEYS

    c = C.client(cfg, db)
    resp = c.get_item(TableName=C.table_names(cfg, db)[table], Key={KEYS[table]: {"S": key}})
    return C.from_item(resp["Item"]) if "Item" in resp else None


def orders_for_customer(cfg: Config, db: str, customer_id: str) -> tuple[list[dict], str]:
    """Uses the customer index if it exists, else says why it won't scan the table from the browser."""
    c = C.client(cfg, db)
    name = C.table_names(cfg, db)["orders"]
    if C.index_status(C.describe(c, name)) == "ACTIVE":
        resp = c.query(TableName=name, IndexName=C.CUSTOMER_INDEX, KeyConditionExpression="customer_id = :c",
                       ExpressionAttributeValues={":c": {"S": customer_id}}, ScanIndexForward=False, Limit=50)
        return [C.from_item(i) for i in resp.get("Items", [])], "Query on the customer index"
    return [], "No customer index yet: this lookup would need a full table Scan (that is what ddb_scan_spike does)."
