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


# --- Task 2: config built from an environment ---------------------------------

from pathlib import Path  # noqa: E402

from loadsim import cli  # noqa: E402
from loadsim.config import SIMPLE_TEMPLATE, credentials_for, load_config, ops_store_credentials  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def test_env_config_builds_dsns(aws):
    make_env("dev")
    cfg = load_config(env="dev")
    assert cfg.env_name == "dev"
    sim = credentials_for(cfg, "orders-db", "sim_rw")
    assert (sim.host, sim.username, sim.password, sim.port) == ("h.example.com", "sim_rw", APP_PW, 5432)
    adm = credentials_for(cfg, "billing-db", "admin")
    assert (adm.username, adm.password, adm.dbname) == ("postgres", ADMIN_PW, "billing")
    assert ops_store_credentials(cfg).dbname == "opsstore"
    assert ops_store_credentials(cfg).password == ADMIN_PW
    assert cfg.db("orders-db").instance_id == "i1"
    assert cfg.region == REGION


@pytest.mark.parametrize("pw", ["p@ss/w#rd?%^=:", "with space", "q\"uote's"])
def test_env_password_special_characters(aws, pw):
    make_env("dev", admin_password=pw, app_password=pw + "2", port=6543, admin_user="ad@min")
    cfg = load_config(env="dev")
    assert credentials_for(cfg, "orders-db", "admin").password == pw
    assert credentials_for(cfg, "orders-db", "admin").username == "ad@min"
    assert credentials_for(cfg, "orders-db", "agent_ro").password == pw + "2"
    assert credentials_for(cfg, "orders-db", "agent_ro").port == 6543


def test_env_mode_does_not_touch_os_environ(aws):
    make_env("dev")
    before = dict(os.environ)
    load_config(env="dev")
    assert dict(os.environ) == before
    assert not any(ADMIN_PW in v or APP_PW in v for v in os.environ.values())


def test_env_mode_ignores_config_path_and_refuses_local(aws, monkeypatch):
    make_env("dev")
    cfg = load_config(REPO / "config" / "loadsim.local.yaml", env="dev")
    assert cfg.path == SIMPLE_TEMPLATE
    monkeypatch.setenv("LOADSIM_LOCAL", "1")
    with pytest.raises(EnvSecretError):
        load_config(env="dev")


def test_env_dynamodb_and_prefix(aws):
    make_env("dev", dynamodb=True, table_prefix="team2-")
    cfg = load_config(env="dev")
    assert cfg.dynamo == ["orders-ddb"]
    assert cfg.db("orders-ddb").options["table_prefix"] == "team2-"
    make_env("nodyn")
    assert load_config(env="nodyn").dynamo == []


def test_explicit_empty_env_ignores_loadsim_env_variable(aws, monkeypatch):
    make_env("dev")
    monkeypatch.setenv("LOADSIM_ENV", "dev")
    assert load_config(env="dev").env_name == "dev"
    assert load_config().env_name == "dev"                     # from LOADSIM_ENV
    p = aws / "c.yaml"
    p.write_text("region: us-east-1\nops_store: {enabled: false}\ndatabases: {}\n")
    assert load_config(p, env="").env_name is None


def test_cli_env_flag(aws, capsys):
    make_env("dev")
    assert cli.main(["--env", "dev", "scenarios"]) == 0
    assert "cpu_spike" in capsys.readouterr().out


# --- Task 3: save / delete -----------------------------------------------------

VALID = {"host": "q.example.com", "instance_id": "qa-1", "admin_password": ADMIN_PW, "app_password": APP_PW}


def test_create_then_list_and_load(aws):
    E.save_environment("qa", VALID, "QA box", create=True)
    envs = E.list_environments()
    assert [(e["name"], e["description"]) for e in envs] == [("qa", "QA box")]
    tags = {t["Key"]: t["Value"] for t in sm().describe_secret(SecretId="dbops/loadsim/env/qa")["Tags"]}
    assert tags == {"dbops:loadsim-env": "true"}
    assert E.load_environment("qa")["host"] == "q.example.com"


def test_create_existing_name_fails(aws):
    E.save_environment("qa", VALID, create=True)
    with pytest.raises(EnvSecretError, match="exists"):
        E.save_environment("qa", VALID, create=True)


def test_update_blank_password_keeps_current(aws):
    E.save_environment("qa", VALID, "old", create=True)
    E.save_environment("qa", {"admin_password": "", "host": "new.example.com"}, "new", create=False)
    v = E.load_environment("qa")
    assert v["host"] == "new.example.com"
    assert v["admin_password"] == ADMIN_PW
    assert E.list_environments()[0]["description"] == "new"


def test_update_cannot_remove_required_key(aws):
    E.save_environment("qa", VALID, create=True)
    E.save_environment("qa", {"host": None}, create=False)
    assert E.load_environment("qa")["host"] == "q.example.com"
    make_env("broken", host=None)
    with pytest.raises(EnvSecretError, match="host"):
        E.save_environment("broken", {"instance_id": "x"}, create=False)


def test_delete_uses_recovery_window(aws):
    E.save_environment("qa", VALID, create=True)
    E.delete_environment("qa")
    assert sm().describe_secret(SecretId="dbops/loadsim/env/qa").get("DeletedDate")
    assert E.list_environments() == []
    with pytest.raises(EnvSecretError, match="restore"):
        E.save_environment("qa", VALID, create=True)


def test_prefix_in_use(aws):
    E.save_environment("a", {**VALID, "dynamodb": True}, create=True)
    E.save_environment("b", {**VALID, "dynamodb": True}, create=True)
    E.save_environment("c", VALID, create=True)
    assert E.prefix_in_use("loadsim-", except_name="a") == ["b"]
    assert E.prefix_in_use("other-") == []


def test_bad_names_rejected_on_save(aws, monkeypatch):
    calls = []
    monkeypatch.setattr(E, "_client", lambda *a: calls.append(a))
    for bad in ("a b", "x/y"):
        with pytest.raises(EnvSecretError):
            E.save_environment(bad, VALID, create=True)
    assert calls == []


# --- Task 4: sign-in and admin gates --------------------------------------------

def make_ui_secret(body):
    sm().create_secret(Name="dbops/loadsim/ui", SecretString=body if isinstance(body, str) else json.dumps(body))


@pytest.mark.parametrize("hosted,body,kind,expected", [
    (True, None, "signin", "disabled"),
    (True, None, "admin", "disabled"),
    (True, {"signin_password": "s"}, "signin", "locked"),
    (True, {"signin_password": "s"}, "admin", "disabled"),
    (False, None, "signin", "open"),
    (False, {"admin_password": "a"}, "admin", "locked"),
    (False, {"admin_password": "a"}, "signin", "open"),
    (False, "not json", "admin", "open"),
    (True, "not json", "signin", "disabled"),
])
def test_gate_state(aws, monkeypatch, hosted, body, kind, expected):
    if hosted:
        monkeypatch.setenv("LOADSIM_HOSTED", "1")
    if body is not None:
        make_ui_secret(body)
    assert E.gate_state(kind) == expected


def test_check_ui_password(aws):
    assert E.check_ui_password("signin", "s3cret") is False          # absent
    make_ui_secret({"signin_password": "s3cret", "admin_password": "adm!n"})
    assert E.check_ui_password("signin", "s3cret") is True
    assert E.check_ui_password("signin", "wrong") is False
    assert E.check_ui_password("signin", "") is False
    assert E.check_ui_password("admin", "adm!n") is True
    assert E.check_ui_password("admin", "s3cret") is False


def test_rotation_takes_effect_immediately(aws):
    make_ui_secret({"signin_password": "old"})
    assert E.check_ui_password("signin", "old")
    sm().put_secret_value(SecretId="dbops/loadsim/ui", SecretString=json.dumps({"signin_password": "new"}))
    assert E.check_ui_password("signin", "new")
    assert not E.check_ui_password("signin", "old")


def test_gate_without_credentials(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_") or k == "LOADSIM_HOSTED":
            monkeypatch.delenv(k)
    empty = tmp_path / "empty"
    empty.write_text("")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(empty))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    boto3.DEFAULT_SESSION = None
    assert E.gate_state("signin") == "open"
    monkeypatch.setenv("LOADSIM_HOSTED", "1")
    assert E.gate_state("signin") == "disabled"
    assert E.check_ui_password("signin", "x") is False


# --- Final review fixes ----------------------------------------------------------

@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE"])
def test_hosted_truthy_spellings(aws, monkeypatch, value):
    monkeypatch.setenv("LOADSIM_HOSTED", value)
    assert E.gate_state("signin") == "disabled"


def test_legacy_ui_password_env_means_hosted(aws, monkeypatch):
    monkeypatch.setenv("LOADSIM_UI_PASSWORD", "old-style")       # an un-migrated EC2 loadsim.env
    assert E.hosted()
    assert E.gate_state("signin") == "disabled"
    assert E.gate_state("admin") == "disabled"


@pytest.mark.parametrize("field,value", [
    ("host", '"h.example.com"'), ("host", "h ex.com"), ("instance_id", "a: b"),
    ("table_prefix", "my pre #2"), ("region", "us east"), ("admin_user", "x\ny"),
])
def test_unsafe_values_rejected(aws, field, value):
    make_env("bad", **{field: value})
    with pytest.raises(EnvSecretError) as ei:
        E.load_environment("bad")
    assert field in str(ei.value) and ADMIN_PW not in str(ei.value) and value not in str(ei.value)
    with pytest.raises(EnvSecretError):
        E.save_environment("new", {**VALID, field: value}, create=True)


def test_whitespace_is_stripped(aws):
    make_env("ws", host="  h.example.com ", instance_id=" i1 ")
    v = E.load_environment("ws")
    assert (v["host"], v["instance_id"]) == ("h.example.com", "i1")


def test_yaml_error_in_env_mode_never_shows_password(aws, monkeypatch):
    bad = {"host": 'h"x', "instance_id": "i1", "admin_password": ADMIN_PW, "app_password": APP_PW, "port": 5432,
           "admin_user": "postgres", "region": REGION, "dynamodb": False, "table_prefix": "loadsim-"}
    monkeypatch.setattr(E, "load_environment", lambda *a, **k: dict(bad))
    with pytest.raises(EnvSecretError) as ei:
        load_config(env="dev")
    from urllib.parse import quote
    assert ADMIN_PW not in str(ei.value) and quote(ADMIN_PW, safe="") not in str(ei.value)
    assert ei.value.__cause__ is None and ei.value.__context__ is None or ei.value.__suppress_context__


def test_shell_route_percent_in_password_not_decoded(tmp_path, monkeypatch):
    monkeypatch.delenv("LOADSIM_ENV", raising=False)
    p = tmp_path / "c.yaml"
    p.write_text('region: us-east-1\nops_store: {enabled: false}\ndatabases:\n  orders-db:\n    profile: orders\n'
                 '    dbname: orders\n    credentials:\n      sim_rw: {dsn: "postgresql://sim_rw:ab%41c@db:5432/orders"}\n')
    cfg = load_config(p, env="")
    assert credentials_for(cfg, "orders-db", "sim_rw").password == "ab%41c"


def test_cli_ui_does_not_fetch_environment(aws, monkeypatch):
    import subprocess
    import threading
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda cmd, **k: calls.append(cmd) or 0)
    monkeypatch.setattr(threading, "Timer", lambda *a, **k: type("T", (), {"start": lambda self: None})())
    monkeypatch.setenv("LOADSIM_ENV", "gone")                     # stale; no such secret
    assert cli.main(["ui"]) == 0
    assert calls and os.environ["LOADSIM_ENV"] == "gone"


def test_cli_environment_error_exits_2(aws, capsys):
    assert cli.main(["--env", "gone", "check"]) == 2
    err = capsys.readouterr().err
    assert "gone" in err and "not found" in err
