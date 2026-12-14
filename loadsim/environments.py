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
# Values that are put into the YAML template / DSNs as-is must be plain tokens.
_SAFE = {"host": re.compile(r"^[A-Za-z0-9.-]{1,253}$"),
         "instance_id": re.compile(r"^[A-Za-z0-9_.-]{1,128}$"),
         "region": re.compile(r"^[a-z0-9-]{1,32}$"),
         "table_prefix": re.compile(r"^[A-Za-z0-9_.-]{1,200}$"),
         "admin_user": re.compile(r"^[A-Za-z0-9_@.$-]{1,63}$")}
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
    values = {k: (v.strip() if isinstance(v, str) and k in _SAFE else v) for k, v in values.items()}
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
    for field, pattern in _SAFE.items():
        if not pattern.match(str(out[field])):
            raise EnvSecretError(f"environment {name!r}: {field} contains characters that are not allowed")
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


# --- writing -------------------------------------------------------------------

def save_environment(name: str, values: dict, description: str = "", *, create: bool,
                     region: str | None = None) -> None:
    """Create a new environment, or update one: on update, a blank ("" or None) value keeps the current one."""
    region = region or secrets_region()
    sid = secret_id_for(name)
    short = name_of(sid)
    sm = _client(region)
    if create:
        merged = {k: v for k, v in values.items() if v not in (None, "")}
    else:
        current = _read(sid, region, f"environment {short!r}")
        merged = {**current, **{k: v for k, v in values.items() if v not in (None, "")}}
    body = json.dumps(_validate(short, merged, region))
    tags = [{"Key": ENV_TAG[0], "Value": ENV_TAG[1]}]
    try:
        if create:
            sm.create_secret(Name=sid, Description=description, SecretString=body, Tags=tags)
        else:
            sm.put_secret_value(SecretId=sid, SecretString=body)
            sm.update_secret(SecretId=sid, Description=description)
            sm.tag_resource(SecretId=sid, Tags=tags)
    except Exception as exc:
        from botocore.exceptions import ClientError
        code = exc.response.get("Error", {}).get("Code", "") if isinstance(exc, ClientError) else ""
        msg = str(exc).lower()
        if code == "ResourceExistsException":
            pending = False
            try:
                pending = bool(sm.describe_secret(SecretId=sid).get("DeletedDate"))
            except Exception:
                pass
            if not pending:
                raise EnvSecretError(f"environment {short!r} already exists") from None
        if code == "ResourceExistsException" or (code == "InvalidRequestException" and "delet" in msg):
            raise EnvSecretError(f"environment {short!r} was deleted recently: restore it in the AWS console "
                                 "or choose another name") from None
        raise _aws_error(exc, f"saving environment {short!r}") from None
    finally:
        clear_cache()


def delete_environment(name: str, region: str | None = None) -> None:
    """Schedule deletion with a 7-day recovery window (restorable in the AWS console)."""
    sid = secret_id_for(name)
    try:
        _client(region).delete_secret(SecretId=sid, RecoveryWindowInDays=7)
    except Exception as exc:
        raise _aws_error(exc, f"deleting environment {name_of(sid)!r}") from None
    finally:
        clear_cache()


def prefix_in_use(prefix: str, except_name: str | None = None, region: str | None = None) -> list[str]:
    """Other DynamoDB-enabled environments whose tables use this prefix."""
    out = []
    for e in list_environments(region):
        if e["name"] == except_name:
            continue
        try:
            v = load_environment(e["name"], region)
        except EnvSecretError:
            continue
        if v["dynamodb"] and v["table_prefix"] == prefix:
            out.append(e["name"])
    return out


def fingerprint(name: str, region: str | None = None) -> str:
    """Changes when the environment's secret changes (seen within VALUE_TTL_S); "" for no environment.
    Used as a cache key so the UI rebuilds connections after an edit made elsewhere."""
    if not name:
        return ""
    import hashlib
    body = json.dumps(load_environment(name, region), sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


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


# --- UI passwords (sign-in and admin), never cached -----------------------------

_GATE_KEYS = {"signin": "signin_password", "admin": "admin_password"}


def hosted() -> bool:
    """Hosted (EC2) mode. A leftover LOADSIM_UI_PASSWORD (un-migrated loadsim.env) also counts, so an
    upgraded server fails closed instead of opening without a sign-in."""
    flag = os.environ.get("LOADSIM_HOSTED", "").strip().lower() in ("1", "true", "yes", "on")
    return flag or bool(os.environ.get("LOADSIM_UI_PASSWORD"))


def _ui_password(kind: str) -> str | None:
    """The configured password for kind, or None if the secret/key is missing or unreadable."""
    try:
        data = _read(UI_SECRET_ID, secrets_region(), "UI passwords")
    except Exception:
        return None
    value = data.get(_GATE_KEYS[kind])
    return value if isinstance(value, str) and value else None


def gate_state(kind: str) -> str:
    """"open" (no password needed), "locked" (password needed) or "disabled" (hosted, not configured)."""
    if _ui_password(kind) is not None:
        return "locked"
    return "disabled" if hosted() else "open"


def check_ui_password(kind: str, entered: str) -> bool:
    import hmac
    expected = _ui_password(kind)
    if not expected or not entered:
        return False
    return hmac.compare_digest(entered.encode("utf-8"), expected.encode("utf-8"))
