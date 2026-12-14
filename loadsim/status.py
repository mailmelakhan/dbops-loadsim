"""AWS-side status for the UI: who we are signed in as, and how each RDS instance is doing."""
from __future__ import annotations

import os
import re

from .config import Config

KEY_NAMES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
_KEY_RE = re.compile(r"(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN)\s*=\s*[\"']?([^\"'\s]+)")


def parse_access_keys(text: str) -> dict[str, str]:
    """Pulls the three values out of the access portal's PowerShell, bash or cmd block."""
    found = {k: v for k, v in _KEY_RE.findall(text or "")}
    missing = [k for k in KEY_NAMES[:2] if k not in found]
    if missing:
        raise ValueError(f"couldn't find {', '.join(missing)} in the pasted text")
    return found


def apply_access_keys(values: dict[str, str]) -> None:
    """Sets the keys for this process and every operation it starts from now on."""
    for k in KEY_NAMES:
        if k in values:
            os.environ[k] = values[k]
        elif k == "AWS_SESSION_TOKEN":
            os.environ.pop(k, None)
    os.environ.pop("AWS_PROFILE", None)
    # boto3's default session caches the credentials it found first; drop it so every
    # AWS call from now on (in this process too, not just new ones) uses the new keys.
    import boto3
    boto3.DEFAULT_SESSION = None


def aws_identity(cfg: Config) -> dict:
    """{'ok': True, 'arn': ...} or {'ok': False, 'error': ...}"""
    try:
        import boto3
        ident = boto3.client("sts", region_name=cfg.region).get_caller_identity()
        return {"ok": True, "arn": ident["Arn"], "account": ident["Account"]}
    except Exception as exc:
        msg = str(exc)
        hint = ""
        if "ExpiredToken" in msg or "expired" in msg.lower():
            hint = "Your access keys have expired: paste fresh ones."
        elif "Unable to locate credentials" in msg or "NoCredentials" in msg:
            hint = "No AWS access keys yet: paste them."
        return {"ok": False, "error": msg.splitlines()[0][:300], "hint": hint}


def instances(cfg: Config) -> list[dict]:
    """One entry per distinct RDS instance in the config, with live CloudWatch numbers."""
    from .aws import CloudWatchProvider, RdsProvider

    rds, cw = RdsProvider(cfg.region), CloudWatchProvider(cfg.region)
    out = []
    for iid in sorted({cfg.db(n).instance_id for n in cfg.postgres}):
        entry = {"instance": iid, "databases": [n for n in cfg.postgres if cfg.db(n).instance_id == iid]}
        try:
            inst = rds.describe(iid)
            alloc = int(inst["AllocatedStorage"]) * 1024 ** 3
            entry.update(status=inst.get("DBInstanceStatus"), instance_class=inst.get("DBInstanceClass"),
                         allocated_gb=int(inst["AllocatedStorage"]),
                         tagged=rds.tags(inst).get(cfg.guard.get("required_tag", {}).get("key", "dbops:simulation"))
                         == cfg.guard.get("required_tag", {}).get("value", "allowed"))
            free = cw.latest(iid, "FreeStorageSpace")
            cpu = cw.latest(iid, "CPUUtilization", stat="Average")
            conns = cw.latest(iid, "DatabaseConnections", stat="Maximum")
            entry["storage_used_pct"] = round(100 * (alloc - free[1]) / alloc, 1) if free else None
            entry["cpu_pct"] = round(cpu[1], 1) if cpu else None
            entry["connections"] = int(conns[1]) if conns else None
        except Exception as exc:
            entry["error"] = str(exc).splitlines()[0][:300]
        out.append(entry)
    return out
