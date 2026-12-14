"""Configuration loading and credential resolution."""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "loadsim.yaml"
# Environments (loadsim.environments) always use this template: its ${...} names match the secret's fields.
SIMPLE_TEMPLATE = DEFAULT_PATH.parent / "loadsim.simple.yaml"
log = logging.getLogger(__name__)


def _expand(value: Any, env: Mapping[str, str] | None = None) -> Any:
    env = os.environ if env is None else env
    if isinstance(value, str):
        return _ENV.sub(lambda m: env.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, env) for v in value]
    return value


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str
    host: str
    port: int
    dbname: str

    def dsn(self, application_name: str = "loadsim") -> str:
        return (
            f"postgresql://{quote(self.username, safe='')}:{quote(self.password, safe='')}"
            f"@{self.host}:{self.port}/{self.dbname}"
            f"?application_name={quote(application_name, safe='')}&connect_timeout=20"
        )


@dataclass
class DatabaseConfig:
    name: str
    instance_id: str
    profile: str
    dbname: str
    credentials: dict[str, dict]
    engine: str = "postgres"          # postgres | dynamodb
    options: dict = field(default_factory=dict)   # engine-specific settings (DynamoDB: tables, capacity...)

    @property
    def is_postgres(self) -> bool:
        return self.engine == "postgres"

    @property
    def is_dynamodb(self) -> bool:
        return self.engine == "dynamodb"


@dataclass
class Config:
    raw: dict
    path: Path
    databases: dict[str, DatabaseConfig] = field(default_factory=dict)
    env_name: str | None = None        # set when built from a Secrets Manager environment

    @property
    def region(self) -> str:
        return self.raw.get("region") or "us-east-1"

    @property
    def guard(self) -> dict:
        return self.raw.get("guard", {})

    @property
    def local_mode(self) -> bool:
        return os.environ.get("LOADSIM_LOCAL") == "1"

    def section(self, name: str) -> dict:
        return self.raw.get(name, {}) or {}

    @property
    def postgres(self) -> list[str]:
        return [n for n, d in self.databases.items() if d.is_postgres]

    @property
    def dynamo(self) -> list[str]:
        return [n for n, d in self.databases.items() if d.is_dynamodb]

    def db(self, name: str) -> DatabaseConfig:
        if name not in self.databases:
            raise KeyError(f"unknown database {name!r}; configured: {', '.join(self.databases)}")
        return self.databases[name]


def _environment_vars(name: str) -> dict[str, str]:
    """Template variables for an environment secret. Kept in memory, never put in os.environ."""
    from .environments import EnvSecretError, load_environment

    if os.environ.get("LOADSIM_LOCAL") == "1":
        raise EnvSecretError("LOADSIM_LOCAL=1 cannot be combined with an environment (environments are RDS)")
    v = load_environment(name)
    enc = lambda s: quote(str(s), safe="")      # noqa: E731  (values that land inside DSNs)
    return {"RDS_HOST": str(v["host"]), "RDS_INSTANCE_ID": str(v["instance_id"]),
            "DB_PORT": str(v["port"]), "AWS_REGION": str(v["region"]),
            "ADMIN_USER": enc(v["admin_user"]), "ADMIN_PASSWORD": enc(v["admin_password"]),
            "APP_PASSWORD": enc(v["app_password"]),
            "LOADSIM_DYNAMODB": "true" if v["dynamodb"] else "false",
            "DDB_TABLE_PREFIX": str(v["table_prefix"])}


def load_config(path: str | os.PathLike | None = None, env: str | None = None) -> Config:
    """Load the config. env names a Secrets Manager environment; None means use LOADSIM_ENV,
    and "" means explicitly no environment (shell variables)."""
    env_name = os.environ.get("LOADSIM_ENV") if env is None else env
    if env_name:
        from .environments import name_of, secret_id_for
        env_name = name_of(secret_id_for(env_name))
        p = SIMPLE_TEMPLATE
        if path and Path(path).resolve() != p.resolve():
            log.info("environment %s: using %s (ignoring %s)", env_name, p.name, path)
        variables: Mapping[str, str] = {**os.environ, **_environment_vars(env_name)}
    else:
        env_name = None
        p = Path(path or os.environ.get("LOADSIM_CONFIG") or DEFAULT_PATH)
        variables = os.environ
    # Expand ${VAR} in the text first so numeric settings can come from the environment.
    text = _expand(p.read_text(), variables)
    if env_name:
        try:
            raw = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            # PyYAML quotes the failing line, which can hold an (encoded) password: never show it.
            from .environments import EnvSecretError
            raise EnvSecretError(f"environment {env_name!r}: a value breaks the config template "
                                 "(check host, instance_id and table_prefix)") from None
    else:
        raw = yaml.safe_load(text) or {}
    cfg = Config(raw=raw, path=p, env_name=env_name)
    for name, d in (raw.get("databases") or {}).items():
        if str(d.get("enabled", True)).strip().lower() in ("false", "0", "no", "off", ""):
            continue                                   # target switched off (e.g. DynamoDB until opted in)
        cfg.databases[name] = DatabaseConfig(
            name=name,
            instance_id=d.get("instance_id", name),
            profile=d["profile"],
            dbname=d.get("dbname", "postgres"),
            credentials=d.get("credentials", {}),
            engine=d.get("engine", "postgres"),
            options={k: v for k, v in d.items()
                     if k not in ("instance_id", "profile", "dbname", "credentials", "engine", "enabled")},
        )
    return cfg


# --- credentials --------------------------------------------------------------

@lru_cache(maxsize=64)
def _secret_json(secret_id: str, region: str) -> dict:
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    return json.loads(sm.get_secret_value(SecretId=secret_id)["SecretString"])


def _from_spec(spec: dict, region: str, default_db: str, decode: bool = False) -> Credentials:
    """decode: the DSN's user/password are percent-encoded (environment mode builds them that way)."""
    if spec.get("dsn"):
        u = urlparse(spec["dsn"])
        dec = unquote if decode else (lambda s: s)
        return Credentials(dec(u.username or ""), dec(u.password or ""), u.hostname or "localhost",
                           u.port or 5432, (u.path or "/").lstrip("/") or default_db)
    if spec.get("secret_id"):
        s = _secret_json(spec["secret_id"], region)
        return Credentials(s["username"], s["password"], s["host"], int(s.get("port", 5432)),
                           s.get("dbname") or default_db)
    raise ValueError("credential spec needs 'dsn' or 'secret_id'")


def credentials_for(cfg: Config, db: str, role: str) -> Credentials:
    d = cfg.db(db)
    if role not in d.credentials:
        raise KeyError(f"no {role} credentials configured for {db}")
    return _from_spec(d.credentials[role], cfg.region, d.dbname, decode=cfg.env_name is not None)


def ops_store_credentials(cfg: Config) -> Credentials | None:
    ops = cfg.section("ops_store")
    if not ops.get("enabled", True) or not (ops.get("dsn") or ops.get("secret_id")):
        return None
    return _from_spec(ops, cfg.region, "opsstore", decode=cfg.env_name is not None)
