"""The one stack: DbOpsLoadsim. Filled in by the network, database, secrets, host and edge modules."""

from __future__ import annotations

import aws_cdk as cdk
from constructs import Construct

from .context import LoadsimContext


class LoadsimStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, *, ctx: LoadsimContext) -> None:
        super().__init__(scope, construct_id, env=ctx.env, stack_name=construct_id,
                         description="DB Ops load simulator: test RDS, simulator host, secrets, CloudFront link")
        cdk.Tags.of(self).add("app", "dbops-loadsim")
        self.ctx = ctx
