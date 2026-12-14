"""Database environments and UI passwords kept in AWS Secrets Manager.

An environment is one secret, dbops/loadsim/env/<name>, tagged dbops:loadsim-env=true,
holding the connection details for one RDS instance (see config/loadsim.simple.yaml).
The UI lists them by tag; child processes get only the name (LOADSIM_ENV) and read the
secret themselves, so secret values never appear on screen, in logs or in environments.

Error messages raised here never contain secret values.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

ENV_PREFIX = "dbops/loadsim/env/"
ENV_TAG = ("dbops:loadsim-env", "true")
UI_SECRET_ID = "dbops/loadsim/ui"
REQUIRED = ("host", "instance_id", "admin_password", "app_password")
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LIST_TTL_S = 30
VALUE_TTL_S = 60
_CRED_HINT = "AWS access keys missing or expired: paste fresh ones in the sidebar"

_list_cache: dict[str, tuple[float, list[dict]]] = {}
_value_cache: dict[tuple[str, str], tuple[float, dict]] = {}


class EnvSecretError(RuntimeError):
    """A user-facing problem with an environment secret. Never carries secret values."""


def secrets_region() -> str:
    return os.environ.get("LOADSIM_SECRETS_REGION") or os.environ.get("AWS_REGION") or "us-east-1"


def secret_id_for(name: str) -> str:
    if name and name.startswith(ENV_PREFIX):
        name = name[len(ENV_PREFIX):]
    if not name or not _NAME.match(name):
        raise EnvSecretError(f"invalid environment name {name!r}: use letters, digits, '-' and '_' (max 64)")
    return ENV_PREFIX + name


def name_of(secret_id: str) -> str:
    return secret_id[len(ENV_PREFIX):] if secret_id.startswith(ENV_PREFIX) else secret_id


def clear_cache() -> None:
    _list_cache.clear()
    _value_cache.clear()


def _client(region: str | None):
    import boto3
    return boto3.client("secretsmanager", region_name=region or secrets_region())


def _aws_error(exc: Exception, what: str) -> EnvSecretError:
    """Translate a boto error into a message that names the problem but no values."""
    from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError

    if isinstance(exc, (NoCredentialsError, PartialCredentialsError)):
        return EnvSecretError(f"{what}: {_CRED_HINT}")
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "ResourceNotFoundException":
            return EnvSecretError(f"{what}: not found")
        if code in ("ExpiredTokenException", "ExpiredToken", "UnrecognizedClientException",
                    "InvalidClientTokenId", "InvalidSignatureException"):
            return EnvSecretError(f"{what}: {_CRED_HINT}")
        if code == "AccessDeniedException":
            return EnvSecretError(f"{what}: access denied (check the IAM permissions for Secrets Manager)")
        return EnvSecretError(f"{what}: {code or type(exc).__name__}")
    return EnvSecretError(f"{what}: {type(exc).__name__}")


# --- reading -------------------------------------------------------------------

def list_environments(region: str | None = None) -> list[dict]:
    """Environments visible to the current AWS identity: [{name, secret_id, description, last_changed}]."""
    region = region or secrets_region()
    hit = _list_cache.get(region)
    if hit and time.time() - hit[0] < LIST_TTL_S:
        return hit[1]
    out = []
    try:
        pages = _client(region).get_paginator("list_secrets").paginate(Filters=[
            {"Key": "tag-key", "Values": [ENV_TAG[0]]}, {"Key": "name", "Values": [ENV_PREFIX]}])
        for page in pages:
            for s in page.get("SecretList", []):
                tags = {t["Key"]: t["Value"] for t in s.get("Tags", [])}
                if (tags.get(ENV_TAG[0]) != ENV_TAG[1] or not s["Name"].startswith(ENV_PREFIX)
                        or s.get("DeletedDate")):
                    continue
                out.append({"name": name_of(s["Name"]), "secret_id": s["Name"],
                            "description": s.get("Description") or "",
                            "last_changed": s.get("LastChangedDate")})
    except EnvSecretError:
        raise
    except Exception as exc:
        raise _aws_error(exc, "listing environments") from None
    out.sort(key=lambda e: e["name"])
    _list_cache[region] = (time.time(), out)
    return out


def _validate(name: str, values: dict, region: str) -> dict:
    missing = [k for k in REQUIRED if values.get(k) in (None, "")]
    if missing:
        raise EnvSecretError(f"environment {name!r} is missing {', '.join(missing)}")
    out = dict(values)
    try:
        out["port"] = int(values.get("port") or 5432)
    except (TypeError, ValueError):
        raise EnvSecretError(f"environment {name!r}: port must be a number") from None
    out["admin_user"] = values.get("admin_user") or "postgres"
    out["region"] = values.get("region") or region
    dyn = values.get("dynamodb", False)
    out["dynamodb"] = dyn if isinstance(dyn, bool) else str(dyn).strip().lower() in ("true", "1", "yes", "on")
    out["table_prefix"] = values.get("table_prefix") or "loadsim-"
    return out


def _read(secret_id: str, region: str, what: str) -> dict:
    try:
        raw = _client(region).get_secret_value(SecretId=secret_id)["SecretString"]
    except Exception as exc:
        raise _aws_error(exc, what) from None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise EnvSecretError(f"{what}: secret is not valid JSON") from None
    if not isinstance(data, dict):
        raise EnvSecretError(f"{what}: secret must be a JSON object")
    return data


def load_environment(name: str, region: str | None = None) -> dict:
    """The environment's values with defaults applied. Cached for VALUE_TTL_S."""
    region = region or secrets_region()
    sid = secret_id_for(name)
    key = (region, sid)
    hit = _value_cache.get(key)
    if hit and time.time() - hit[0] < VALUE_TTL_S:
        return dict(hit[1])
    short = name_of(sid)
    values = _validate(short, _read(sid, region, f"environment {short!r}"), region)
    _value_cache[key] = (time.time(), values)
    return dict(values)


# --- last choice (name only) ----------------------------------------------------

def _state_file() -> Path:
    base = os.environ.get("LOADSIM_STATE_DIR")
    return (Path(base) if base else Path.home() / ".config" / "dbops-loadsim") / "ui.json"


def remember_choice(name: str | None) -> None:
    f = _state_file()
    if not name:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"env": name}))


def last_choice() -> str | None:
    try:
        return json.loads(_state_file().read_text()).get("env") or None
    except (OSError, ValueError, AttributeError):
        return None
