"""The Streamlit app, driven with Streamlit's AppTest against moto's Secrets Manager."""
import json
import os

import boto3
import pytest

pytest.importorskip("moto")
pytest.importorskip("streamlit")
from moto import mock_aws  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

from loadsim import environments as E  # noqa: E402

REGION = "us-east-2"
ADMIN_PW = "Adm!n@#1"
APP_PW = "App/pw%2"
APP = os.path.join(os.path.dirname(__file__), "..", "ui", "app.py")


@pytest.fixture
def aws(tmp_path, monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
                 "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION}.items():
        monkeypatch.setenv(k, v)
    for k in ("AWS_SESSION_TOKEN", "AWS_PROFILE", "LOADSIM_SECRETS_REGION", "LOADSIM_ENV", "LOADSIM_HOSTED",
              "LOADSIM_LOCAL", "RDS_HOST", "ADMIN_PASSWORD", "APP_PASSWORD", "LOADSIM_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LOADSIM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOADSIM_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LOADSIM_CONFIG", os.path.join(os.path.dirname(APP), "..", "config", "loadsim.simple.yaml"))
    E.clear_cache()
    with mock_aws():
        yield
    E.clear_cache()


def sm():
    return boto3.client("secretsmanager", region_name=REGION)


def make_env(name):
    sm().create_secret(Name=f"dbops/loadsim/env/{name}", Description=f"{name} box",
                       SecretString=json.dumps({"host": "h.example.com", "instance_id": "i1",
                                                "admin_password": ADMIN_PW, "app_password": APP_PW}),
                       Tags=[{"Key": "dbops:loadsim-env", "Value": "true"}])


def run():
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def texts(at) -> str:
    parts = []
    for kind in ("markdown", "caption", "info", "warning", "error", "success", "title", "header", "subheader"):
        parts += [str(getattr(e, "value", "")) for e in getattr(at, kind)]
    parts += [e.value.to_string() for e in at.dataframe]
    for w in list(at.text_input) + list(at.selectbox) + list(at.text_area):
        parts.append(str(w.value))
        parts += [str(o) for o in getattr(w, "options", [])]
    return "\n".join(parts)


def test_no_environment_shows_pick_message(aws):
    at = run()
    assert "Pick an environment" in texts(at)


def test_hosted_without_ui_secret_blocks_sign_in(aws, monkeypatch):
    monkeypatch.setenv("LOADSIM_HOSTED", "1")
    at = run()
    assert "not configured" in texts(at)
    assert len(at.sidebar.radio) == 0


def test_sign_in_against_secret(aws):
    sm().create_secret(Name="dbops/loadsim/ui", SecretString=json.dumps({"signin_password": "letmein"}))
    at = run()
    assert len(at.sidebar.radio) == 0
    at.text_input[0].input("Reviewer")
    at.text_input[1].input("wrong")
    at.button[0].click().run()
    assert any("correct password" in e.value for e in at.error)
    at.text_input[1].input("letmein")
    at.button[0].click().run()
    assert len(at.sidebar.radio) == 1


def test_picker_lists_environments_and_hides_secrets(aws):
    make_env("dev")
    at = run()
    picker = [s for s in at.sidebar.selectbox if s.label == "Environment"]
    assert picker and any("dev" in str(o) for o in picker[0].options)
    all_text = texts(at)
    assert ADMIN_PW not in all_text and APP_PW not in all_text
    at.sidebar.radio[0].set_value("Environments").run()
    assert not at.exception
    all_text = texts(at)
    assert "h.example.com" in all_text
    assert ADMIN_PW not in all_text and APP_PW not in all_text


def test_edit_elsewhere_is_picked_up(aws):
    make_env("dev")
    at = run()
    assert "h.example.com" in texts(at)
    sm().put_secret_value(SecretId="dbops/loadsim/env/dev", SecretString=json.dumps(
        {"host": "moved.example.com", "instance_id": "i1", "admin_password": ADMIN_PW, "app_password": APP_PW}))
    E.clear_cache()                       # stands in for the 60 s value cache expiring
    at.run()
    assert not at.exception
    assert "moved.example.com" in texts(at)
