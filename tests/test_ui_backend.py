"""UI backend helpers that need no database."""
import sys
import time

import pytest

from loadsim.browse import run_query
from loadsim.jobs import JobManager
from loadsim.status import apply_access_keys, parse_access_keys


@pytest.mark.parametrize("text", [
    '$env:AWS_ACCESS_KEY_ID="AK"\n$env:AWS_SECRET_ACCESS_KEY="S/x+y"\n$env:AWS_SESSION_TOKEN="T=="',
    'export AWS_ACCESS_KEY_ID="AK"\nexport AWS_SECRET_ACCESS_KEY="S/x+y"\nexport AWS_SESSION_TOKEN="T=="',
    'set AWS_ACCESS_KEY_ID=AK\nset AWS_SECRET_ACCESS_KEY=S/x+y\nset AWS_SESSION_TOKEN=T==',
])
def test_access_key_blocks_from_every_portal_tab(text):
    assert parse_access_keys(text) == {"AWS_ACCESS_KEY_ID": "AK", "AWS_SECRET_ACCESS_KEY": "S/x+y",
                                       "AWS_SESSION_TOKEN": "T=="}


def test_incomplete_keys_rejected():
    with pytest.raises(ValueError):
        parse_access_keys("AWS_ACCESS_KEY_ID=only-one")


def test_apply_keys_sets_environment(monkeypatch):
    monkeypatch.setenv("AWS_PROFILE", "old")
    apply_access_keys({"AWS_ACCESS_KEY_ID": "A", "AWS_SECRET_ACCESS_KEY": "B"})
    import os
    assert os.environ["AWS_ACCESS_KEY_ID"] == "A" and "AWS_SESSION_TOKEN" not in os.environ
    assert "AWS_PROFILE" not in os.environ


@pytest.mark.parametrize("q", ["DELETE FROM t", "update t set x=1", "SELECT 1; DROP TABLE t",
                               "select pg_terminate_backend(123)", "SELECT set_config('a','b',false)", ""])
def test_browser_refuses_non_read_queries(q):
    with pytest.raises(ValueError):
        run_query(cfg=None, db="x", query=q)


def test_job_manager_captures_output(tmp_path, monkeypatch):
    monkeypatch.setenv("LOADSIM_LOG_DIR", str(tmp_path))
    jm = JobManager("unused.yaml")
    monkeypatch.setattr(sys, "executable", sys.executable)
    job = jm.spawn("version", ["--help"], kind="task")
    for _ in range(50):
        if not job.running:
            break
        time.sleep(0.1)
    assert job.status == "succeeded"
    assert "loadsim" in job.tail()
    assert jm.running("task") == []


def test_new_keys_replace_cached_ones(monkeypatch):
    """Regression: boto3's default session cached the first keys, so pasted keys were ignored."""
    import boto3
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "OLDKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "old")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    boto3.DEFAULT_SESSION = None

    def key():
        return boto3.client("sts", region_name="us-east-2")._request_signer._credentials.access_key
    assert key() == "OLDKEY"
    apply_access_keys(parse_access_keys('$env:AWS_ACCESS_KEY_ID="NEWKEY"\n$env:AWS_SECRET_ACCESS_KEY="new"'))
    assert key() == "NEWKEY"


class _FakePopen:
    captured: dict = {}

    def __init__(self, cmd, env=None, **kw):
        _FakePopen.captured = {"cmd": cmd, "env": env}
        self.pid = 1

    def poll(self):
        return 0


def test_spawn_passes_env_name_only(tmp_path, monkeypatch):
    import loadsim.jobs as J
    monkeypatch.setenv("LOADSIM_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(J.subprocess, "Popen", _FakePopen)
    job = JobManager("unused.yaml", env="dev").spawn("x", ["scenarios"])
    env = _FakePopen.captured["env"]
    assert env["LOADSIM_ENV"] == "dev"
    import os
    assert not [k for k in env if "PASSWORD" in k and k not in os.environ]
    assert job.log_path.read_text().splitlines()[0] == "$ loadsim --env dev scenarios"


def test_spawn_without_env_strips_inherited_loadsim_env(tmp_path, monkeypatch):
    import loadsim.jobs as J
    monkeypatch.setenv("LOADSIM_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("LOADSIM_ENV", "stale")
    monkeypatch.setattr(J.subprocess, "Popen", _FakePopen)
    job = JobManager("unused.yaml").spawn("x", ["scenarios"])
    assert "LOADSIM_ENV" not in _FakePopen.captured["env"]
    assert job.log_path.read_text().splitlines()[0] == "$ loadsim scenarios"
