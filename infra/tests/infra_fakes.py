"""Shared fakes for the CDK tests. No test calls AWS.

Lookups (same seam as db-ops infra/tests/infra_fakes.py): the stack calls ``Vpc.from_lookup`` and
``PrefixList.from_lookup``; the tests put fake answers under the exact context keys those lookups ask for, so
the real lookup code runs without the CDK CLI or AWS credentials.
"""

from __future__ import annotations

import json
from pathlib import Path

import aws_cdk as cdk

ACCOUNT = "111111111111"
REGION = "us-east-2"
VPC_ID = "vpc-0abc1234"

PUBLIC = ["subnet-0a010000", "subnet-0a020000"]
APP = ["subnet-0b010000", "subnet-0b020000"]
DB = ["subnet-0c010000", "subnet-0c020000"]
AZS = [f"{REGION}a", f"{REGION}b"]
PREFIX_LIST_ID = "pl-0cf0cf0cf"


def vpc_lookup_key(account: str = ACCOUNT, region: str = REGION) -> str:
    return f"vpc-provider:account={account}:filter.vpc-id={VPC_ID}:region={region}:returnAsymmetricSubnets=true"


def _group(name: str, kind: str, ids: list[str], octet: int, region: str) -> dict:
    return {
        "name": name,
        "type": kind,
        "subnets": [
            {
                "subnetId": sid,
                "cidr": f"10.0.{octet + i}.0/24",
                "availabilityZone": f"{region}{'ab'[i]}",
                "routeTableId": f"rtb-{sid.removeprefix('subnet-')}",
            }
            for i, sid in enumerate(ids)
        ],
    }


def fake_vpc(region: str = REGION) -> dict:
    return {
        "vpcId": VPC_ID,
        "vpcCidrBlock": "10.0.0.0/16",
        "ownerAccountId": ACCOUNT,
        "availabilityZones": [],
        "subnetGroups": [
            _group("Public", "Public", PUBLIC, 0, region),
            _group("Private", "Private", APP, 10, region),
            _group("Isolated", "Isolated", DB, 20, region),
        ],
    }


def prefix_list_lookup_key(region: str = REGION) -> str:
    return (f"cc-api-provider:account={ACCOUNT}:expectedMatchCount=exactly-one:propertiesToReturn.0=PrefixListId:"
            f"propertyMatch.PrefixListName=com.amazonaws.global.cloudfront.origin-facing:region={region}:"
            "typeName=AWS$:$:EC2$:$:PrefixList")


FEATURE_FLAGS = json.loads((Path(__file__).parents[1] / "cdk.json").read_text())["context"]


def base_context(**overrides) -> dict:
    region = overrides.get("region", REGION)
    ctx = {
        **FEATURE_FLAGS,
        "account": ACCOUNT,
        "region": REGION,
        "vpcId": VPC_ID,
        "appSubnetIds": list(APP),
        "dbSubnetIds": list(DB),
        vpc_lookup_key(region=region): fake_vpc(region),
        prefix_list_lookup_key(region): [{"PrefixListId": PREFIX_LIST_ID}],
    }
    for key, value in overrides.items():
        if value is None:
            ctx.pop(key, None)
        else:
            ctx[key] = value
    return ctx


def make_app(**overrides) -> cdk.App:
    return cdk.App(context=base_context(**overrides))
