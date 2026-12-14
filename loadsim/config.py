"""Configuration loading and credential resolution."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "loadsim.yaml"


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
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


def load_config(path: str | os.PathLike | None = None) -> Config:
    p = Path(path or os.environ.get("LOADSIM_CONFIG") or DEFAULT_PATH)
    # Expand ${VAR} in the text first so numeric settings can come from the environment.
    raw = yaml.safe_load(_expand(p.read_text())) or {}
    cfg = Config(raw=raw, path=p)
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


def _from_spec(spec: dict, region: str, default_db: str) -> Credentials:
    if spec.get("dsn"):
        u = urlparse(spec["dsn"])
        return Credentials(u.username or "", u.password or "", u.hostname or "localhost",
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
    return _from_spec(d.credentials[role], cfg.region, d.dbname)


def ops_store_credentials(cfg: Config) -> Credentials | None:
    ops = cfg.section("ops_store")
    if not ops.get("enabled", True) or not (ops.get("dsn") or ops.get("secret_id")):
        return None
    return _from_spec(ops, cfg.region, "opsstore")
