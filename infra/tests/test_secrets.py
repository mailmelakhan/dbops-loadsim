"""Generated secrets: the environment the UI lists, the UI passwords, and no plaintext anywhere."""

from __future__ import annotations

import json

from stack_helpers import build, render, resources, secret_json, secret_named, tags

RESOLVE = "{{resolve:secretsmanager:"
PASSWORD_KEYS = {"password", "admin_password", "app_password", "signin_password"}


def test_env_secret_shape():
    _, t = build()
    res = secret_named(t, "dbops/loadsim/env/aws")
    assert tags(res)["dbops:loadsim-env"] == "true"
    values = secret_json(t, "dbops/loadsim/env/aws")
    assert set(values) == {"host", "port", "instance_id", "region", "admin_user", "admin_password",
                           "app_password", "dynamodb", "table_prefix"}
    assert values["admin_password"].startswith(RESOLVE) and values["app_password"].startswith(RESOLVE)
    assert values["dynamodb"] == "true" and values["table_prefix"] == "loadsim-"
    assert values["port"] == "5432" and values["admin_user"] == "postgres" and values["region"] == "us-east-2"
    assert values["instance_id"] == "dbops-loadsim-aws"


def test_env_secret_dynamodb_false():
    _, t = build(enableDynamoDb="false")
    assert secret_json(t, "dbops/loadsim/env/aws")["dynamodb"] == "false"


def test_env_name_sets_secret_name():
    _, t = build(envName="demo")
    assert secret_json(t, "dbops/loadsim/env/demo")["instance_id"] == "dbops-loadsim-demo"


def test_ui_secret_generated():
    _, t = build()
    values = secret_json(t, "dbops/loadsim/ui")
    assert set(values) == {"signin_password", "admin_password"}
    assert all(v.startswith(RESOLVE) for v in values.values())
    for name in ("dbops/loadsim/ui-signin", "dbops/loadsim/ui-admin"):
        gen = secret_named(t, name)["Properties"]["GenerateSecretString"]
        assert gen["ExcludePunctuation"] is True and gen["PasswordLength"] == 24


def test_app_password_generated():
    _, t = build()
    gen = secret_named(t, "dbops/loadsim/app-password")["Properties"]["GenerateSecretString"]
    assert gen["ExcludePunctuation"] is True and gen["PasswordLength"] == 32


def test_no_plaintext_passwords():
    _, t = build()
    for logical_id, res in resources(t, "AWS::SecretsManager::Secret").items():
        string = res["Properties"].get("SecretString")
        if string is None:
            assert "GenerateSecretString" in res["Properties"], logical_id
            continue
        values = json.loads(render(string))
        for key in PASSWORD_KEYS & set(values):
            assert values[key].startswith(RESOLVE), f"{logical_id}.{key} is not a dynamic reference"


def test_master_secret_retained():
    _, t = build()
    attached = [res for res in resources(t, "AWS::SecretsManager::Secret").values()
                if "Name" not in res["Properties"]]
    assert len(attached) == 1 and attached[0]["DeletionPolicy"] == "Retain"
