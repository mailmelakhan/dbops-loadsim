"""The DB Ops VPC, imported by ID. Nothing in it is created or changed except the resources this stack adds.

Subnets are taken from the ``Vpc.from_lookup`` result by ID (as in db-ops infra/dbops_infra/network.py): the
looked-up subnets carry their availability zone and route table, which the RDS subnet group and the EC2 instance
need; a bare ``Subnet.from_subnet_id`` throws when its AZ is read.
"""

from __future__ import annotations

from dataclasses import dataclass

from aws_cdk import aws_ec2 as ec2
from constructs import Construct

from .context import LoadsimContext

# CDK's placeholder VPC ID on the first synth pass, before the CLI has resolved the lookup into cdk.context.json.
_DUMMY_LOOKUP_VPC_ID = "vpc-12345"
MIN_AZS = 2


@dataclass(frozen=True)
class Network:
    vpc: ec2.IVpc
    app_subnets: list[ec2.ISubnet]
    db_subnets: list[ec2.ISubnet]


def import_network(scope: Construct, ctx: LoadsimContext) -> Network:
    """Raises ``ValueError`` if a subnet isn't in the VPC or a list spans fewer than 2 AZs."""
    vpc = ec2.Vpc.from_lookup(scope, "Vpc", vpc_id=ctx.vpc_id)

    if vpc.vpc_id != ctx.vpc_id:
        # Dummy pass: the CLI resolves the lookup and synthesizes again. Never validate placeholder data.
        if vpc.vpc_id != _DUMMY_LOOKUP_VPC_ID:
            raise ValueError(f"vpcId: lookup returned {vpc.vpc_id}, expected {ctx.vpc_id}")
        return Network(vpc, list(vpc.private_subnets), list(vpc.private_subnets))

    by_id = {s.subnet_id: s for s in [*vpc.public_subnets, *vpc.private_subnets, *vpc.isolated_subnets]}

    def pick(key: str, ids: tuple[str, ...]) -> list[ec2.ISubnet]:
        missing = [sid for sid in ids if sid not in by_id]
        if missing:
            raise ValueError(f"{key}: subnet(s) {', '.join(missing)} are not in VPC {ctx.vpc_id}")
        subnets = [by_id[sid] for sid in ids]
        azs = sorted({s.availability_zone for s in subnets})
        if len(azs) < MIN_AZS:
            raise ValueError(f"{key}: subnets span {len(azs)} availability zone(s) ({', '.join(azs)}); "
                             f"at least {MIN_AZS} are required")
        return subnets

    return Network(vpc=vpc, app_subnets=pick("appSubnetIds", ctx.app_subnet_ids),
                   db_subnets=pick("dbSubnetIds", ctx.db_subnet_ids))
