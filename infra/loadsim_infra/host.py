"""The simulator host: one private EC2 instance running the UI, the 24/7 baseline and the nightly prune.

- No public IP and no inbound port from the internet: only CloudFront (through its VPC origin, admitted by the
  CloudFront managed prefix list) reaches 8501. Outbound goes through DB Ops' NAT.
- Shell access: ``aws ssm start-session --target <HostInstanceId>`` (AmazonSSMManagedInstanceCore), no SSH key.
- Code: the repo is a CDK S3 asset. User data unpacks it into /opt/dbops-loadsim, writes loadsim.env (no
  passwords: LOADSIM_HOSTED, AWS_REGION, LOADSIM_ENV) and runs ``deploy/ec2/setup.sh --non-interactive``.
  A code change changes the user data, which replaces the instance: the host keeps nothing worth keeping (run
  history lives in the opsstore database).
"""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_s3_assets as s3_assets
from constructs import Construct

from .context import LoadsimContext
from .network import Network

APP_DIR = "/opt/dbops-loadsim"
SERVICE_USER = "loadsim"
UI_PORT = 8501
CLOUDFRONT_PREFIX_LIST = "com.amazonaws.global.cloudfront.origin-facing"
METRIC_NAMESPACE = "DBOps/Simulator"
DDB_TABLE_PATTERN = "loadsim-*"
REPO_ROOT = Path(__file__).resolve().parents[2]

# An allow-list, not a deny-list: exclude everything, re-include only what the host runs, then drop dotfiles,
# *.env files and bytecode inside those folders. A new untracked file (a .env, .claude/settings.local.json,
# credentials.json, a key) is never shipped. Order matters: later patterns win.
REPO_ASSET_EXCLUDES = [
    "*", ".*",
    "!loadsim", "!loadsim/**", "!ui", "!ui/**", "!sql", "!sql/**", "!config", "!config/**",
    "!deploy", "!deploy/ec2", "!deploy/ec2/**",
    "!pyproject.toml", "!uv.lock", "!README.md",
    "**/.*", "**/*.env", "**/__pycache__", "**/*.pyc",
    "!.python-version",
]

DDB_ACTIONS = [
    "dynamodb:DescribeTable", "dynamodb:ListTagsOfResource", "dynamodb:TagResource", "dynamodb:CreateTable",
    "dynamodb:UpdateTable", "dynamodb:DeleteTable", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
    "dynamodb:BatchWriteItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:ConditionCheckItem",
]


class SimulatorHost(Construct):
    """Exposes ``instance`` and ``role``."""

    def __init__(self, scope: Construct, construct_id: str, *, ctx: LoadsimContext, network: Network,
                 security_group: ec2.SecurityGroup, repo_root: Path | None = None) -> None:
        super().__init__(scope, construct_id)
        region, account = ctx.region, ctx.account

        cloudfront = ec2.PrefixList.from_lookup(self, "CloudFrontOriginFacing",
                                                prefix_list_name=CLOUDFRONT_PREFIX_LIST)
        security_group.add_ingress_rule(ec2.Peer.prefix_list(cloudfront.prefix_list_id), ec2.Port.tcp(UI_PORT),
                                        "CloudFront (VPC origin) to the Streamlit UI")

        self.role = iam.Role(
            self, "Role", assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="loadsim simulator host",
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore")])
        secret_arn = f"arn:aws:secretsmanager:{region}:{account}:secret:dbops/loadsim"
        for statement in (
            iam.PolicyStatement(sid="ReadRdsAndTags", actions=["rds:DescribeDBInstances", "rds:ListTagsForResource"],
                                resources=["*"]),
            iam.PolicyStatement(sid="DeleteScrubInstancesOnly", actions=["rds:DeleteDBInstance"],
                                resources=[f"arn:aws:rds:{region}:{account}:db:*-scrub-*"]),
            iam.PolicyStatement(sid="ReadMetrics", actions=["cloudwatch:GetMetricStatistics",
                                                            "cloudwatch:GetMetricData"], resources=["*"]),
            iam.PolicyStatement(sid="PublishSimulatorMetrics", actions=["cloudwatch:PutMetricData"], resources=["*"],
                                conditions={"StringEquals": {"cloudwatch:namespace": METRIC_NAMESPACE}}),
            iam.PolicyStatement(sid="SimulatorDynamoDbTablesOnly", actions=DDB_ACTIONS, resources=[
                f"arn:aws:dynamodb:{region}:{account}:table/{DDB_TABLE_PATTERN}",
                f"arn:aws:dynamodb:{region}:{account}:table/{DDB_TABLE_PATTERN}/index/*"]),
            iam.PolicyStatement(sid="ListEnvironments", actions=["secretsmanager:ListSecrets"], resources=["*"]),
            iam.PolicyStatement(sid="ReadLoadsimSecrets",
                                actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
                                resources=[f"{secret_arn}/env/*", f"{secret_arn}/ui-*"]),
            iam.PolicyStatement(sid="ManageEnvironments", actions=[
                "secretsmanager:CreateSecret", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret",
                "secretsmanager:TagResource", "secretsmanager:DeleteSecret"], resources=[f"{secret_arn}/env/*"]),
        ):
            self.role.add_to_policy(statement)

        code = s3_assets.Asset(self, "Code", path=str(repo_root or REPO_ROOT), exclude=REPO_ASSET_EXCLUDES)
        code.grant_read(self.role)

        user_data = ec2.UserData.for_linux()
        user_data.add_commands("set -euo pipefail")
        archive = user_data.add_s3_download_command(bucket=code.bucket, bucket_key=code.s3_object_key,
                                                    local_file="/tmp/dbops-loadsim.zip")
        user_data.add_commands(
            "dnf install -y -q unzip",
            f"id {SERVICE_USER} >/dev/null 2>&1 || useradd --system --create-home --shell /bin/bash {SERVICE_USER}",
            f"rm -rf {APP_DIR} && mkdir -p {APP_DIR}",
            f"unzip -q {archive} -d {APP_DIR}",
            # No passwords here: the UI and jobs read them from Secrets Manager with the instance role.
            f"printf 'LOADSIM_HOSTED=1\\nAWS_REGION={region}\\nLOADSIM_ENV={ctx.env_name}\\n' > {APP_DIR}/loadsim.env",
            f"chmod 600 {APP_DIR}/loadsim.env",
            f"chown -R {SERVICE_USER}:{SERVICE_USER} {APP_DIR}",
            # setup.sh installs units with sudo tee and starts them with sudo systemctl. The rule is temporary:
            # the UI runs as this user, so it must not keep root. It is removed even if setup.sh fails.
            f"echo '{SERVICE_USER} ALL=(root) NOPASSWD: /usr/bin/systemctl, /usr/bin/tee /etc/systemd/system/*' "
            f"> /etc/sudoers.d/{SERVICE_USER}",
            f"chmod 440 /etc/sudoers.d/{SERVICE_USER}",
            "set +e",
            f"sudo -u {SERVICE_USER} -H bash -c 'cd {APP_DIR} && bash deploy/ec2/setup.sh --non-interactive'",
            "rc=$?",
            f"rm -f /etc/sudoers.d/{SERVICE_USER}",
            'exit "$rc"',
        )

        self.instance = ec2.Instance(
            self, "Instance",
            vpc=network.vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=network.app_subnets),
            instance_type=ec2.InstanceType(ctx.host_instance_type),
            machine_image=ec2.MachineImage.latest_amazon_linux2023(cpu_type=ec2.AmazonLinuxCpuType.ARM_64),
            security_group=security_group,
            role=self.role,
            user_data=user_data,
            user_data_causes_replacement=True,
            require_imdsv2=True,
            associate_public_ip_address=False,
            block_devices=[ec2.BlockDevice(device_name="/dev/xvda", volume=ec2.BlockDeviceVolume.ebs(
                8, volume_type=ec2.EbsDeviceVolumeType.GP3, encrypted=True))],
        )
        cdk.Tags.of(self.instance).add("Name", "dbops-loadsim")
