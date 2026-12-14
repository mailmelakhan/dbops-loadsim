"""The test database: one small PostgreSQL 16 instance holding orders, billing, analytics and opsstore.

It is the only resource tagged ``dbops:simulation=allowed`` (the simulator's guard rail) and ``dbops:managed=true``
(DB Ops watches and alarms on it). Storage is a fixed 20 GiB with autoscaling off, so the ``storage_growth``
scenario reaches its threshold; ``loadsim prune`` keeps the baseline from filling it.
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_rds as rds
from constructs import Construct

from .context import LoadsimContext
from .network import Network

DB_PORT = 5432
ADMIN_USER = "postgres"
ALLOCATED_STORAGE_GIB = 20

# Carried over from deploy/terraform/loadsim.tf. A fixed, round max_connections so the connections alarm
# threshold is a known number; PG16 reserved slots so the agent can still connect during connection_storm.
PARAMETERS = {
    "shared_preload_libraries": "pg_stat_statements",
    "track_activity_query_size": "4096",
    "max_connections": "100",
    "reserved_connections": "5",
    "log_lock_waits": "1",
}
SIMULATION_TAGS = {"dbops:simulation": "allowed", "dbops:managed": "true"}


def instance_identifier(ctx: LoadsimContext) -> str:
    return f"dbops-loadsim-{ctx.env_name.lower().replace('_', '-')}"


class TestDatabase(Construct):
    """Exposes ``instance`` and ``security_group``."""

    def __init__(self, scope: Construct, construct_id: str, *, network: Network, ctx: LoadsimContext,
                 host_sg: ec2.ISecurityGroup) -> None:
        super().__init__(scope, construct_id)
        engine = rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_16)

        self.security_group = ec2.SecurityGroup(
            self, "SecurityGroup", vpc=network.vpc, allow_all_outbound=False,
            description="loadsim test database: 5432 from the simulator host and the DB Ops agent only")

        self.instance = rds.DatabaseInstance(
            self,
            "Instance",
            instance_identifier=instance_identifier(ctx),
            engine=engine,
            instance_type=ec2.InstanceType(ctx.db_instance_class),
            vpc=network.vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=network.db_subnets),
            security_groups=[self.security_group],
            port=DB_PORT,
            credentials=rds.Credentials.from_generated_secret(ADMIN_USER),
            parameter_group=rds.ParameterGroup(self, "Parameters", engine=engine, parameters=PARAMETERS,
                                               description="loadsim test fleet (pg_stat_statements, 100 conns)"),
            multi_az=False,
            storage_encrypted=True,
            storage_type=rds.StorageType.GP3,
            allocated_storage=ALLOCATED_STORAGE_GIB,
            backup_retention=cdk.Duration.days(1),
            deletion_protection=False,
            removal_policy=cdk.RemovalPolicy.SNAPSHOT,
            publicly_accessible=False,
            enable_performance_insights=False,
        )
        # The final snapshot is useless without its master credentials: keep the secret on destroy.
        self.instance.node.find_child("Secret").apply_removal_policy(cdk.RemovalPolicy.RETAIN)
        for key, value in SIMULATION_TAGS.items():
            cdk.Tags.of(self.instance).add(key, value, include_resource_types=["AWS::RDS::DBInstance"])

        self.security_group.add_ingress_rule(host_sg, ec2.Port.tcp(DB_PORT), "simulator host")
        for i, sg_id in enumerate(ctx.agent_security_group_ids):
            agent = ec2.SecurityGroup.from_security_group_id(self, f"Agent{i}", sg_id, mutable=False)
            self.security_group.add_ingress_rule(agent, ec2.Port.tcp(DB_PORT), "DB Ops agent")
