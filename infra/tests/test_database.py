"""The test RDS instance, its parameter group and its security group."""

from __future__ import annotations

from infra_fakes import DB
from stack_helpers import build, resources, tags


def _db(t):
    (res,) = resources(t, "AWS::RDS::DBInstance").values()
    return res


def test_rds_spec():
    _, t = build()
    res = _db(t)
    p = res["Properties"]
    assert p["Engine"] == "postgres" and str(p["EngineVersion"]).startswith("16")
    assert p["DBInstanceClass"] == "db.t4g.micro"
    assert p["AllocatedStorage"] == "20" and p["StorageType"] == "gp3"
    assert "MaxAllocatedStorage" not in p
    assert p["MultiAZ"] is False and p["PubliclyAccessible"] is False and p["StorageEncrypted"] is True
    assert p["BackupRetentionPeriod"] == 1 and p["DeletionProtection"] is False
    assert res["DeletionPolicy"] == "Snapshot"
    assert not p.get("EnablePerformanceInsights") and not p.get("MonitoringInterval")
    assert p["DBInstanceIdentifier"] == "dbops-loadsim-aws"


def test_rds_tags():
    _, t = build()
    tg = tags(_db(t))
    assert tg["dbops:simulation"] == "allowed" and tg["dbops:managed"] == "true"


def test_only_the_database_carries_dbops_tags():
    _, t = build()
    for logical_id, res in t.to_json()["Resources"].items():
        if res["Type"] == "AWS::RDS::DBInstance":
            continue
        keys = set(tags(res)) if isinstance(res.get("Properties", {}).get("Tags"), list) else set()
        assert not keys & {"dbops:simulation", "dbops:managed"}, logical_id


def test_parameter_group_values():
    _, t = build()
    (pg,) = resources(t, "AWS::RDS::DBParameterGroup").values()
    assert pg["Properties"]["Family"] == "postgres16"
    assert pg["Properties"]["Parameters"] == {
        "shared_preload_libraries": "pg_stat_statements",
        "track_activity_query_size": "4096",
        "max_connections": "100",
        "reserved_connections": "5",
        "log_lock_waits": "1",
    }


def test_rds_subnet_group_uses_db_subnets():
    _, t = build()
    (sg,) = resources(t, "AWS::RDS::DBSubnetGroup").values()
    assert sg["Properties"]["SubnetIds"] == DB


def _ingress_to(t, sg_logical_id):
    rules = []
    for res in resources(t, "AWS::EC2::SecurityGroupIngress").values():
        if res["Properties"]["GroupId"] == {"Fn::GetAtt": [sg_logical_id, "GroupId"]}:
            rules.append(res["Properties"])
    rules += resources(t, "AWS::EC2::SecurityGroup")[sg_logical_id]["Properties"].get("SecurityGroupIngress", [])
    return rules


def test_rds_sg_5432_from_host_and_agents_only():
    stack, t = build(agentSecurityGroupIds=["sg-0a9e4700"])
    db_sg = stack.resolve(stack.db.security_group.security_group_id)["Fn::GetAtt"][0]
    host_sg = stack.resolve(stack.host_sg.security_group_id)
    rules = _ingress_to(t, db_sg)
    assert all(r["FromPort"] == 5432 and r["ToPort"] == 5432 for r in rules)
    assert not any("CidrIp" in r or "CidrIpv6" in r for r in rules)
    assert sorted(str(r["SourceSecurityGroupId"]) for r in rules) == sorted([str(host_sg), "sg-0a9e4700"])
    egress = resources(t, "AWS::EC2::SecurityGroup")[db_sg]["Properties"]["SecurityGroupEgress"]
    assert [e["CidrIp"] for e in egress] == ["255.255.255.255/32"]   # CDK's disallow-all placeholder
