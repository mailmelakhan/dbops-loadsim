"""Context parsing: every key, its default and its error message."""

from __future__ import annotations

import pytest
from infra_fakes import APP, DB, make_app
from loadsim_infra.context import LoadsimContext


def ctx(**overrides) -> LoadsimContext:
    return LoadsimContext.from_app(make_app(**overrides))


def test_defaults():
    c = ctx(region=None)
    assert c.region == "us-east-2"
    assert c.env_name == "aws"
    assert c.db_instance_class == "t4g.micro" and c.host_instance_type == "t4g.small"
    assert c.enable_dynamodb is True and c.waf_rate_limit is False
    assert c.agent_security_group_ids == ()
    assert c.app_subnet_ids == tuple(APP) and c.db_subnet_ids == tuple(DB)


def test_string_forms():
    c = ctx(appSubnetIds="subnet-0000000a, subnet-0000000b", dbSubnetIds='["subnet-0000000c","subnet-0000000d"]',
            enableDynamoDb="false", agentSecurityGroupIds="sg-00000001")
    assert c.app_subnet_ids == ("subnet-0000000a", "subnet-0000000b")
    assert c.db_subnet_ids == ("subnet-0000000c", "subnet-0000000d")
    assert c.enable_dynamodb is False
    assert c.agent_security_group_ids == ("sg-00000001",)


def test_malformed_ids_rejected():
    with pytest.raises(ValueError, match="agentSecurityGroupIds"):
        ctx(agentSecurityGroupIds="sg-1")


def test_missing_vpc_id_names_key():
    with pytest.raises(ValueError, match="vpcId"):
        ctx(vpcId=None)


def test_bad_env_name():
    with pytest.raises(ValueError, match=r"letters, digits, '-' and '_'"):
        ctx(envName="bad name!")


def test_subnets_need_two():
    with pytest.raises(ValueError, match="appSubnetIds"):
        ctx(appSubnetIds=["subnet-0000000a"])


def test_bad_bool_names_key():
    with pytest.raises(ValueError, match="wafRateLimit"):
        ctx(wafRateLimit="maybe")


def test_env_property():
    c = ctx()
    assert c.env.account == "111111111111" and c.env.region == "us-east-2"


def test_main_reports_bad_context(capsys):
    from loadsim_infra.main import main
    with pytest.raises(SystemExit) as exc:
        main(app=make_app(vpcId=None))
    assert exc.value.code == 1
    assert "DbOps loadsim CDK app: vpcId is required" in capsys.readouterr().err
