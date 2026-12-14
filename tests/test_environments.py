"""Environments stored in AWS Secrets Manager (moto; no AWS account needed)."""
import json
import os

import boto3
import pytest

moto = pytest.importorskip("moto")
from moto import mock_aws  # noqa: E402

from loadsim import environments as E  # noqa: E402
from loadsim.environments import EnvSecretError  # noqa: E402

ADMIN_PW = "Adm!n@#1"
APP_PW = "App/pw%2"
REGION = "us-east-2"


@pytest.fixture
def aws(tmp_path, monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                 "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    for k in ("AWS_SESSION_TOKEN", "AWS_PROFILE", "LOADSIM_SECRETS_REGION", "LOADSIM_ENV",
              "LOADSIM_HOSTED", "LOADSIM_LOCAL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LOADSIM_STATE_DIR", str(tmp_path / "state"))
    E.clear_cache()
    with mock_aws():
        yield tmp_path
    E.clear_cache()


def sm():
    return boto3.client("secretsmanager", region_name=REGION)


def make_env(name, tagged=True, body=None, description="", full_id=None, **overrides):
    values = {"host": "h.example.com", "instance_id": "i1",
              "admin_password": ADMIN_PW, "app_password": APP_PW, **overrides}
    values = {k: v for k, v in values.items() if v is not None}
    kw = {"Name": full_id or f"dbops/loadsim/env/{name}",
          "SecretString": body if body is not None else json.dumps(values),
          "Description": description}
    if tagged:
        kw["Tags"] = [{"Key": "dbops:loadsim-env", "Value": "true"}]
    sm().create_secret(**kw)


# --- Task 1: discovery and reading ---------------------------------------------

def test_list_returns_only_tagged_prefixed_secrets(aws):
    make_env("dev", description="Dev RDS")
    make_env("untagged", tagged=False)
    make_env("x", full_id="other/thing")
    envs = E.list_environments()
    assert [e["name"] for e in envs] == ["dev"]
    assert envs[0]["description"] == "Dev RDS"
    assert envs[0]["secret_id"] == "dbops/loadsim/env/dev"


def test_load_applies_defaults(aws):
    make_env("dev")
    v = E.load_environment("dev")
    assert v["port"] == 5432
    assert v["admin_user"] == "postgres"
    assert v["region"] == REGION
    assert v["dynamodb"] is False
    assert v["table_prefix"] == "loadsim-"
    assert v["host"] == "h.example.com"


def test_load_missing_environment(aws):
    with pytest.raises(EnvSecretError) as ei:
        E.load_environment("gone")
    assert "gone" in str(ei.value) and "not found" in str(ei.value)


def test_invalid_secret_error_never_echoes_values(aws):
    make_env("nohost", host=None)
    make_env("notjson", body=f"not json {ADMIN_PW}")
    with pytest.raises(EnvSecretError) as ei:
        E.load_environment("nohost")
    assert "nohost" in str(ei.value) and "host" in str(ei.value)
    assert ADMIN_PW not in str(ei.value)
    with pytest.raises(EnvSecretError) as ei:
        E.load_environment("notjson")
    assert "notjson" in str(ei.value)
    assert ADMIN_PW not in str(ei.value)


def test_list_without_credentials_raises_env_error(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k)
    empty = tmp_path / "empty"
    empty.write_text("")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(empty))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    boto3.DEFAULT_SESSION = None
    E.clear_cache()
    with pytest.raises(EnvSecretError) as ei:
        E.list_environments()
    assert "credentials" in str(ei.value).lower() or "access keys" in str(ei.value).lower()


def test_secret_id_for_validates_names():
    assert E.secret_id_for("dev") == "dbops/loadsim/env/dev"
    assert E.secret_id_for("dbops/loadsim/env/dev") == "dbops/loadsim/env/dev"
    for bad in ("a b", "../x", "", "x/y"):
        with pytest.raises(EnvSecretError):
            E.secret_id_for(bad)


def test_remember_and_last_choice(aws):
    assert E.last_choice() is None
    E.remember_choice("dev")
    assert E.last_choice() == "dev"
    state = json.loads((aws / "state" / "ui.json").read_text())
    assert state == {"env": "dev"}
    E.remember_choice(None)
    assert E.last_choice() is None


def test_region_precedence(monkeypatch):
    monkeypatch.delenv("LOADSIM_SECRETS_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    assert E.secrets_region() == "us-east-1"
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert E.secrets_region() == "eu-west-1"
    monkeypatch.setenv("LOADSIM_SECRETS_REGION", "ap-south-1")
    assert E.secrets_region() == "ap-south-1"
