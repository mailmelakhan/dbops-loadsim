"""The EC2 host's systemd units and setup script (installed by deploy/ec2/setup.sh, used by the CDK host)."""
import configparser
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EC2 = ROOT / "deploy" / "ec2"
UI_PROXY_FLAGS = ("--server.enableCORS false", "--server.enableXsrfProtection false")


def unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((EC2 / name).read_text())
    return cp


def test_baseline_unit_restarts_on_failure_only():
    s = unit("loadsim-baseline.service")["Service"]
    assert s["Restart"] == "on-failure" and s["RestartSec"] == "60"
    assert s["ExecStart"].endswith("-m loadsim.cli baseline")


def test_baseline_already_running_is_a_clean_exit():
    # `loadsim baseline` exits 3 when another baseline (e.g. one started from the UI) is running.
    assert unit("loadsim-baseline.service")["Service"]["SuccessExitStatus"] == "3"


def test_baseline_waits_for_seeded_databases():
    # check fails until seed has created the sim_rw users and the DynamoDB tables; a failing
    # ExecStartPre counts as a failure, so Restart=on-failure retries every minute.
    assert unit("loadsim-baseline.service")["Service"]["ExecStartPre"].endswith("-m loadsim.cli check")


def test_prune_timer_daily_0330_utc():
    t = unit("loadsim-prune.timer")["Timer"]
    assert t["OnCalendar"] == "*-*-* 03:30:00 UTC" and t["Persistent"] == "true"
    assert t["Unit"] == "loadsim-prune.service"


def test_prune_service_is_oneshot():
    s = unit("loadsim-prune.service")["Service"]
    assert s["Type"] == "oneshot" and s["ExecStart"].endswith("-m loadsim.cli prune")


def test_ui_unit_has_proxy_flags():
    start = unit("loadsim-ui.service")["Service"]["ExecStart"]
    for flag in UI_PROXY_FLAGS:
        assert flag in start


def test_units_share_env_file():
    for name in ("loadsim-ui.service", "loadsim-baseline.service", "loadsim-prune.service"):
        assert unit(name)["Service"]["EnvironmentFile"] == "__APP_DIR__/loadsim.env"


def test_setup_sh_parses():
    assert subprocess.run(["bash", "-n", str(EC2 / "setup.sh")]).returncode == 0


def test_setup_sh_non_interactive_installs_all_units():
    text = (EC2 / "setup.sh").read_text()
    assert "--non-interactive" in text
    for name in ("loadsim-ui.service", "loadsim-baseline.service", "loadsim-prune.service", "loadsim-prune.timer"):
        assert name in text
    # The baseline's ExecStartPre (loadsim check) fails until seeded: --no-block keeps that from failing setup.
    assert "enable --now loadsim-ui loadsim-prune.timer" in text
    assert "enable --now --no-block loadsim-baseline" in text
    assert "enable --now loadsim-ui loadsim-baseline" not in text


def test_no_terraform_left():
    assert not (ROOT / "deploy" / "terraform").exists()
    readme = (ROOT / "README.md").read_text()
    assert "infra/" in readme and "cdk deploy" in readme and "loadsim.tf" not in readme


def test_readme_first_time_setup_order_and_button_names():
    # Seed connects to orders/billing/analytics directly; on a new RDS instance they must be created first.
    readme = (ROOT / "README.md").read_text()
    section = readme[readme.index("First-time setup"):readme.index("Share `UiUrl`")]
    steps = [section.index(label) for label in ("Create Postgres databases", "Set up ops store", "*Seed*")]
    assert steps == sorted(steps)
    assert "Init ops store" not in readme
