"""The one stack: DbOpsLoadsim."""

from __future__ import annotations

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from constructs import Construct

from .context import LoadsimContext
from .database import TestDatabase
from .edge import UiDistribution
from .host import SimulatorHost
from .network import import_network
from .secrets import LoadsimSecrets


class LoadsimStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, *, ctx: LoadsimContext,
                 repo_root: Path | None = None) -> None:
        super().__init__(scope, construct_id, env=ctx.env, stack_name=construct_id,
                         description="DB Ops load simulator: test RDS, simulator host, secrets, CloudFront link")
        cdk.Tags.of(self).add("app", "dbops-loadsim")
        self.ctx = ctx
        self.network = import_network(self, ctx)
        self.host_sg = ec2.SecurityGroup(self, "HostSecurityGroup", vpc=self.network.vpc, allow_all_outbound=True,
                                         description="loadsim simulator host: 8501 from CloudFront only")
        self.db = TestDatabase(self, "Database", network=self.network, ctx=ctx, host_sg=self.host_sg)
        self.secrets = LoadsimSecrets(self, "Secrets", ctx=ctx, db=self.db)
        self.host = SimulatorHost(self, "Host", ctx=ctx, network=self.network, security_group=self.host_sg,
                                  repo_root=repo_root)
        self.edge = UiDistribution(self, "Ui", ctx=ctx, host=self.host.instance)
        self._outputs()

    def _outputs(self) -> None:
        out = {
            "UiUrl": (f"https://{self.edge.distribution.distribution_domain_name}",
                      "Share this link; sign in with signin_password from the UiSecretName secret"),
            "RdsEndpoint": (self.db.instance.db_instance_endpoint_address, "Test database endpoint (private)"),
            "RdsInstanceId": (self.db.instance.instance_identifier, "Test database instance id"),
            "EnvironmentSecretName": (self.secrets.env_secret.secret_name, "The environment the UI lists"),
            "UiSecretName": (self.secrets.ui_secret.secret_name, "UI sign-in and admin passwords"),
            "HostInstanceId": (self.host.instance.instance_id, "aws ssm start-session --target <this>"),
        }
        for name, (value, description) in out.items():
            cdk.CfnOutput(self, name, value=value, description=description)
