"""Generated secrets: nobody types or sees a password.

- ``dbops/loadsim/app-password``: the sim_rw / agent_ro / agent_rw password (seed sets it on the roles).
- ``dbops/loadsim/env/<envName>``: the environment the UI lists (format: loadsim/environments.py). Its two
  passwords are CloudFormation dynamic references into the RDS master secret and the app-password secret, so the
  template never holds a value.
- ``dbops/loadsim/ui``: the UI sign-in and admin passwords, each a reference into its own generated secret
  (a generated secret can hold only one generated value).
"""

from __future__ import annotations

import aws_cdk as cdk
from aws_cdk import aws_secretsmanager as sm
from constructs import Construct

from .context import LoadsimContext
from .database import ADMIN_USER, DB_PORT, TestDatabase, instance_identifier

ENV_PREFIX = "dbops/loadsim/env/"
UI_SECRET_NAME = "dbops/loadsim/ui"
APP_PASSWORD_NAME = "dbops/loadsim/app-password"
ENV_TAG = "dbops:loadsim-env"
TABLE_PREFIX = "loadsim-"


def _generated(scope: Construct, construct_id: str, name: str, length: int, description: str) -> sm.Secret:
    return sm.Secret(scope, construct_id, secret_name=name, description=description,
                     generate_secret_string=sm.SecretStringGenerator(exclude_punctuation=True,
                                                                     password_length=length))


class LoadsimSecrets(Construct):
    """Exposes ``env_secret``, ``ui_secret`` and ``app_password``."""

    def __init__(self, scope: Construct, construct_id: str, *, ctx: LoadsimContext, db: TestDatabase) -> None:
        super().__init__(scope, construct_id)
        plain = cdk.SecretValue.unsafe_plain_text   # only for values that are not secret (endpoint, flags)

        self.app_password = _generated(self, "AppPassword", APP_PASSWORD_NAME, 32,
                                       "loadsim: password for the sim_rw, agent_ro and agent_rw database users")

        self.env_secret = sm.Secret(
            self, "Environment", secret_name=f"{ENV_PREFIX}{ctx.env_name}",
            description=f"loadsim environment {ctx.env_name} (created by the DbOpsLoadsim CDK stack)",
            secret_object_value={
                "host": plain(db.instance.db_instance_endpoint_address),
                "port": plain(str(DB_PORT)),
                "instance_id": plain(instance_identifier(ctx)),
                "region": plain(ctx.region),
                "admin_user": plain(ADMIN_USER),
                "admin_password": db.instance.secret.secret_value_from_json("password"),
                "app_password": self.app_password.secret_value,
                "dynamodb": plain("true" if ctx.enable_dynamodb else "false"),
                "table_prefix": plain(TABLE_PREFIX),
            })
        cdk.Tags.of(self.env_secret).add(ENV_TAG, "true")

        signin = _generated(self, "UiSignin", f"{UI_SECRET_NAME}-signin", 24, "loadsim UI sign-in password")
        admin = _generated(self, "UiAdmin", f"{UI_SECRET_NAME}-admin", 24, "loadsim UI admin password")
        self.ui_secret = sm.Secret(
            self, "Ui", secret_name=UI_SECRET_NAME,
            description="loadsim UI passwords: hand out signin_password; admin_password unlocks environment editing",
            secret_object_value={"signin_password": signin.secret_value, "admin_password": admin.secret_value})
