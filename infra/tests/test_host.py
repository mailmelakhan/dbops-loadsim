"""The private simulator host: placement, network, role, user data and code delivery."""

from __future__ import annotations

import json

import pytest
from infra_fakes import ACCOUNT, APP, PREFIX_LIST_ID, REGION
from stack_helpers import build, resources


@pytest.fixture(scope="module")
def synth():
    return build()


def _instance(t):
    (res,) = resources(t, "AWS::EC2::Instance").values()
    return res["Properties"]


def _user_data(t) -> str:
    def flat(v):
        if isinstance(v, str):
            return v
        if isinstance(v, dict) and "Fn::Base64" in v:
            return flat(v["Fn::Base64"])
        if isinstance(v, dict) and "Fn::Join" in v:
            return v["Fn::Join"][0].join(flat(p) for p in v["Fn::Join"][1])
        return "<token>"
    return flat(_instance(t)["UserData"])


def _statements(t) -> list[dict]:
    out = []
    for res in resources(t, "AWS::IAM::Policy").values():
        out += res["Properties"]["PolicyDocument"]["Statement"]
    return out


def _actions(st) -> list[str]:
    a = st["Action"]
    return [a] if isinstance(a, str) else a


def _res(st) -> list:
    r = st["Resource"]
    return r if isinstance(r, list) else [r]


def test_host_private_no_public_ip(synth):
    _, t = synth
    p = _instance(t)
    (nic,) = p["NetworkInterfaces"]
    assert nic["SubnetId"] in APP and nic["AssociatePublicIpAddress"] is False and "SubnetId" not in p
    assert p["InstanceType"] == "t4g.small"
    image = json.dumps(p["ImageId"])
    params = json.dumps(t.to_json().get("Parameters", {}))
    assert "al2023" in params and "arm64" in params and "Ref" in image
    (lt,) = resources(t, "AWS::EC2::LaunchTemplate").values()
    assert lt["Properties"]["LaunchTemplateData"]["MetadataOptions"]["HttpTokens"] == "required"


def test_host_root_volume(synth):
    _, t = synth
    (bd,) = _instance(t)["BlockDeviceMappings"]
    assert bd["Ebs"] == {"VolumeSize": 8, "VolumeType": "gp3", "Encrypted": True}


def test_host_sg_no_internet_ingress(synth):
    stack, t = synth
    host_sg = stack.resolve(stack.host_sg.security_group_id)["Fn::GetAtt"][0]
    sg = resources(t, "AWS::EC2::SecurityGroup")[host_sg]["Properties"]
    rules = sg.get("SecurityGroupIngress", []) + [
        {k: v for k, v in r["Properties"].items() if k != "GroupId"}
        for r in resources(t, "AWS::EC2::SecurityGroupIngress").values()
        if r["Properties"]["GroupId"] == {"Fn::GetAtt": [host_sg, "GroupId"]}]
    assert rules == [{"IpProtocol": "tcp", "FromPort": 8501, "ToPort": 8501, "SourcePrefixListId": PREFIX_LIST_ID,
                      "Description": "CloudFront (VPC origin) to the Streamlit UI"}]


def test_role_policies(synth):
    _, t = synth
    (role,) = resources(t, "AWS::IAM::Role").values() if len(resources(t, "AWS::IAM::Role")) == 1 else [
        r for r in resources(t, "AWS::IAM::Role").values()
        if "ec2.amazonaws.com" in json.dumps(r["Properties"]["AssumeRolePolicyDocument"])]
    assert "AmazonSSMManagedInstanceCore" in json.dumps(role["Properties"]["ManagedPolicyArns"])
    sts = _statements(t)

    def find(action):
        return [s for s in sts if action in _actions(s)]

    (ddb,) = find("dynamodb:CreateTable")
    assert _res(ddb) == [f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/loadsim-*",
                         f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/loadsim-*/index/*"]
    (read,) = find("secretsmanager:GetSecretValue")
    assert _res(read) == [f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:dbops/loadsim/env/*",
                          f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:dbops/loadsim/ui-*"]
    (manage,) = find("secretsmanager:CreateSecret")
    assert _res(manage) == [f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:dbops/loadsim/env/*"]
    (delete,) = find("rds:DeleteDBInstance")
    assert _res(delete) == [f"arn:aws:rds:{REGION}:{ACCOUNT}:db:*-scrub-*"]
    (put,) = find("cloudwatch:PutMetricData")
    assert put["Condition"] == {"StringEquals": {"cloudwatch:namespace": "DBOps/Simulator"}}
    (lst,) = find("secretsmanager:ListSecrets")
    assert _res(lst) == ["*"]


def test_user_data_installs_and_holds_no_secret(synth):
    _, t = synth
    ud = _user_data(t)
    assert "bash deploy/ec2/setup.sh --non-interactive" in ud
    for line in ("LOADSIM_HOSTED=1", "LOADSIM_ENV=aws", f"AWS_REGION={REGION}"):
        assert line in ud
    assert "password" not in ud.lower() and "{{resolve:" not in ud


def test_sudo_rule_removed_after_setup_even_on_failure(synth):
    _, t = synth
    ud = _user_data(t)
    setup = ud.index("setup.sh --non-interactive")
    removal = ud.index("rm -f /etc/sudoers.d/loadsim")
    assert removal > setup
    between = ud[setup:removal]
    assert "rc=$?" in between and "set +e" in ud[:setup]   # setup failing must not skip the removal
    assert ud.rstrip().endswith('exit "$rc"')


def test_code_change_replaces_instance(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f.txt").write_text("one")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "f.txt").write_text("two")
    _, t1 = build(repo_root=tmp_path / "a")
    _, t2 = build(repo_root=tmp_path / "b")
    assert set(resources(t1, "AWS::EC2::Instance")) != set(resources(t2, "AWS::EC2::Instance"))


def test_asset_excludes_secrets_and_local_state():
    from loadsim_infra.host import REPO_ASSET_EXCLUDES
    for pattern in ("setenv.*", "*.env", "loadsim.env", ".venv", ".git", "infra", "logs", "cdk.out"):
        assert pattern in REPO_ASSET_EXCLUDES
