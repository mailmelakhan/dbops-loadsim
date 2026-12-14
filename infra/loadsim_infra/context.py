"""Every CDK context value the loadsim stack reads, parsed and validated in one place.

Values come from cdk.json / cdk.context.json (real JSON types) or from ``cdk deploy -c key=value`` (always
strings), so lists accept a JSON list or a comma-separated string, and booleans accept true/false strings.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import aws_cdk as cdk
from constructs import Construct

DEFAULT_REGION = "us-east-2"
MIN_SUBNETS = 2

# Same rule as loadsim/environments.py _NAME: the UI must be able to open the environment this stack creates.
_ENV_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ACCOUNT = re.compile(r"^\d{12}$")
_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
_VPC = re.compile(r"^vpc-([0-9a-f]{8}|[0-9a-f]{17})$")
_SUBNET = re.compile(r"^subnet-([0-9a-f]{8}|[0-9a-f]{17})$")
_SG = re.compile(r"^sg-([0-9a-f]{8}|[0-9a-f]{17})$")
_CLASS = re.compile(r"^[a-z][a-z0-9]*\.[a-z0-9]+$")   # t4g.micro, m7g.large


def _str(key: str, value: Any, default: str | None = None) -> str:
    if value is None or str(value).strip() == "":
        if default is None:
            raise ValueError(f"{key} is required (cdk.context.json or -c {key}=...)")
        return default
    return str(value).strip()


def _list(key: str, value: Any) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                raise ValueError(f"{key}: not a valid JSON list: {text}") from None
        else:
            value = [part for part in text.split(",")]
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{key}: expected a list, got {value!r}")
    return tuple(str(v).strip() for v in value if str(v).strip())


def _bool(key: str, value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{key}: expected true or false, got {value!r}")


def _check_all(key: str, values: tuple[str, ...], pattern: re.Pattern, what: str) -> None:
    bad = [v for v in values if not pattern.match(v)]
    if bad:
        raise ValueError(f"{key}: {', '.join(bad)} {'is' if len(bad) == 1 else 'are'} not {what}")


@dataclass(frozen=True)
class LoadsimContext:
    account: str
    region: str
    vpc_id: str
    app_subnet_ids: tuple[str, ...]
    db_subnet_ids: tuple[str, ...]
    agent_security_group_ids: tuple[str, ...]
    env_name: str
    db_instance_class: str
    host_instance_type: str
    enable_dynamodb: bool
    waf_rate_limit: bool

    @property
    def env(self) -> cdk.Environment:
        return cdk.Environment(account=self.account, region=self.region)

    @classmethod
    def from_app(cls, app: Construct) -> LoadsimContext:
        get = app.node.try_get_context
        account = _str("account", get("account"), os.environ.get("CDK_DEFAULT_ACCOUNT") or None)
        if not _ACCOUNT.match(account):
            raise ValueError(f"account: {account!r} is not a 12-digit AWS account id")
        region = _str("region", get("region"), DEFAULT_REGION)
        if not _REGION.match(region):
            raise ValueError(f"region: {region!r} is not an AWS region name")
        vpc_id = _str("vpcId", get("vpcId"))
        if not _VPC.match(vpc_id):
            raise ValueError(f"vpcId: {vpc_id!r} is not a VPC id (vpc-...)")

        subnets = {}
        for key in ("appSubnetIds", "dbSubnetIds"):
            ids = _list(key, get(key))
            if len(ids) < MIN_SUBNETS:
                raise ValueError(f"{key}: give at least {MIN_SUBNETS} subnets in different availability zones")
            _check_all(key, ids, _SUBNET, "subnet ids (subnet-...)")
            subnets[key] = ids
        agent_sgs = _list("agentSecurityGroupIds", get("agentSecurityGroupIds"))
        _check_all("agentSecurityGroupIds", agent_sgs, _SG, "security group ids (sg-...)")

        env_name = _str("envName", get("envName"), "aws")
        if not _ENV_NAME.match(env_name):
            raise ValueError(f"envName: {env_name!r}: use letters, digits, '-' and '_' (max 64)")
        db_class = _str("dbInstanceClass", get("dbInstanceClass"), "t4g.micro").removeprefix("db.")
        host_type = _str("hostInstanceType", get("hostInstanceType"), "t4g.small")
        for key, value in (("dbInstanceClass", db_class), ("hostInstanceType", host_type)):
            if not _CLASS.match(value):
                raise ValueError(f"{key}: {value!r} is not an instance type like t4g.small")

        waf = _bool("wafRateLimit", get("wafRateLimit"), False)
        if waf and region != "us-east-1":
            raise ValueError(f"wafRateLimit: CloudFront web ACLs can only be created in us-east-1, and this stack "
                             f"deploys to {region}; leave wafRateLimit off (or deploy in us-east-1)")
        return cls(
            account=account,
            region=region,
            vpc_id=vpc_id,
            app_subnet_ids=subnets["appSubnetIds"],
            db_subnet_ids=subnets["dbSubnetIds"],
            agent_security_group_ids=agent_sgs,
            env_name=env_name,
            db_instance_class=db_class,
            host_instance_type=host_type,
            enable_dynamodb=_bool("enableDynamoDb", get("enableDynamoDb"), True),
            waf_rate_limit=waf,
        )
