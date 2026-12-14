"""What the DynamoDB tables look like now: settings from DescribeTable, load from CloudWatch.

CloudWatch DynamoDB metrics arrive about a minute late. ItemCount/TableSizeBytes
from DescribeTable are refreshed by AWS only about every six hours.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..config import Config
from . import common as C

METRICS = {  # name -> (statistic, divide by 60 to get per-second)
    "ConsumedReadCapacityUnits": ("Sum", True),
    "ConsumedWriteCapacityUnits": ("Sum", True),
    "ReadThrottleEvents": ("Sum", False),
    "WriteThrottleEvents": ("Sum", False),
    "TransactionConflict": ("Sum", False),
}


def _metrics(cfg: Config, table: str) -> dict:
    import boto3

    cw = boto3.client("cloudwatch", region_name=cfg.region)
    now = datetime.now(timezone.utc)
    queries = [{"Id": f"m{i}", "ReturnData": True, "MetricStat": {
        "Metric": {"Namespace": "AWS/DynamoDB", "MetricName": m,
                   "Dimensions": [{"Name": "TableName", "Value": table}]},
        "Period": 60, "Stat": stat}} for i, (m, (stat, _)) in enumerate(METRICS.items())]
    resp = cw.get_metric_data(MetricDataQueries=queries, StartTime=now - timedelta(minutes=6), EndTime=now,
                              ScanBy="TimestampDescending")
    out = {}
    for i, (m, (_, per_sec)) in enumerate(METRICS.items()):
        r = next((x for x in resp["MetricDataResults"] if x["Id"] == f"m{i}"), {})
        vals = r.get("Values") or []
        v = vals[0] if vals else 0.0          # no datapoint in a minute = nothing happened
        out[m] = round(v / 60, 2) if per_sec else int(v)
    return out


def observe_ddb(cfg: Config, db: str, with_metrics: bool = True) -> dict:
    c = C.client(cfg, db)
    tables = []
    for short, name in C.table_names(cfg, db).items():
        desc = C.describe(c, name)
        if desc is None:
            tables.append({"table": short, "name": name, "status": "MISSING"})
            continue
        tp = desc.get("ProvisionedThroughput") or {}
        entry = {"table": short, "name": name, "status": desc["TableStatus"], "mode": C.billing_mode(desc),
                 "rcu": tp.get("ReadCapacityUnits"), "wcu": tp.get("WriteCapacityUnits"),
                 "items_approx": desc.get("ItemCount"), "size_mb_approx": round(desc.get("TableSizeBytes", 0) / 2**20, 1),
                 "indexes": ", ".join(f"{g['IndexName']} ({g.get('IndexStatus')})"
                                      for g in desc.get("GlobalSecondaryIndexes") or []) or "none"}
        if with_metrics:
            try:
                entry["metrics"] = _metrics(cfg, name)
            except Exception as exc:
                entry["metrics_error"] = (str(exc).splitlines() or ["?"])[0][:200]
        tables.append(entry)
    return {"db": db, "tables": tables}


def format_ddb(o: dict) -> str:
    lines = [f"{o['db']} (DynamoDB)"]
    for t in o["tables"]:
        if t["status"] == "MISSING":
            lines.append(f"    {t['name']:<20} MISSING (run loadsim seed --db {o['db']})")
            continue
        m = t.get("metrics") or {}
        load = (f"reads {m.get('ConsumedReadCapacityUnits', '?')}/s writes {m.get('ConsumedWriteCapacityUnits', '?')}/s "
                f"read-throttles {m.get('ReadThrottleEvents', '?')} write-throttles {m.get('WriteThrottleEvents', '?')} "
                f"conflicts {m.get('TransactionConflict', '?')}") if m else f"(metrics unavailable: {t.get('metrics_error', '')})"
        lines.append(f"    {t['name']:<20} {t['status']:<8} {t['mode']:<11} {t['rcu']}R/{t['wcu']}W  "
                     f"~{t['items_approx']:,} items  index: {t['indexes']}")
        lines.append(f"    {'':<20} last minute: {load}")
    return "\n".join(lines)
