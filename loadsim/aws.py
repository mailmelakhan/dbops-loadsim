"""Thin AWS provider classes (mockable in unit tests, per design section 4)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)


class RdsProvider:
    def __init__(self, region: str, client: Any = None):
        if client is None:
            import boto3
            client = boto3.client("rds", region_name=region)
        self.client = client

    def describe(self, instance_id: str) -> dict:
        resp = self.client.describe_db_instances(DBInstanceIdentifier=instance_id)
        return resp["DBInstances"][0]

    def tags(self, instance: dict) -> dict[str, str]:
        tag_list = instance.get("TagList")
        if tag_list is None:
            tag_list = self.client.list_tags_for_resource(
                ResourceName=instance["DBInstanceArn"])["TagList"]
        return {t["Key"]: t["Value"] for t in tag_list}

    def allocated_bytes(self, instance_id: str) -> int:
        return int(self.describe(instance_id)["AllocatedStorage"]) * 1024 ** 3

    def list_instances(self) -> list[dict]:
        out: list[dict] = []
        for page in self.client.get_paginator("describe_db_instances").paginate():
            out.extend(page["DBInstances"])
        return out

    def delete_instance(self, instance_id: str) -> None:
        self.client.delete_db_instance(DBInstanceIdentifier=instance_id,
                                       SkipFinalSnapshot=True, DeleteAutomatedBackups=True)


class CloudWatchProvider:
    def __init__(self, region: str, client: Any = None):
        if client is None:
            import boto3
            client = boto3.client("cloudwatch", region_name=region)
        self.client = client

    def latest(self, instance_id: str, metric: str, namespace: str = "AWS/RDS",
               minutes: int = 10, stat: str = "Minimum") -> tuple[datetime, float] | None:
        now = datetime.now(timezone.utc)
        resp = self.client.get_metric_statistics(
            Namespace=namespace, MetricName=metric,
            Dimensions=[{"Name": "DBInstanceIdentifier", "Value": instance_id}],
            StartTime=now - timedelta(minutes=minutes), EndTime=now,
            Period=60, Statistics=[stat])
        points = sorted(resp.get("Datapoints", []), key=lambda p: p["Timestamp"])
        if not points:
            return None
        return points[-1]["Timestamp"], float(points[-1][stat])

    def put(self, namespace: str, instance_id: str, scenario: str, values: dict[str, float]) -> None:
        dims = [{"Name": "DBInstanceIdentifier", "Value": instance_id},
                {"Name": "Scenario", "Value": scenario}]
        data = [{"MetricName": k, "Dimensions": dims, "Value": float(v),
                 "Unit": "Count" if k != "OpsPerSecond" else "Count/Second"}
                for k, v in values.items()]
        try:
            self.client.put_metric_data(Namespace=namespace, MetricData=data)
        except Exception as exc:  # metrics are best-effort, never stop a run
            log.warning("put_metric_data failed: %s", exc)
