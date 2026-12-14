# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`dbops-loadsim` is a load simulator for the Database Ops Agent prototype. It runs a steady 24/7 **baseline** workload and on-demand **stress scenarios** that push a test database (RDS PostgreSQL, or DynamoDB) past a CloudWatch alarm threshold. That gives the alert path (alarm → EventBridge → SQS → alert worker → dashboard) something real to react to. Python ≥ 3.11, psycopg 3, boto3, Streamlit UI. The README is detailed and current: read it for the scenario table, the AWS setup steps and the guard-rail list.

## Commands

The project is managed with **uv**. `uv.lock` pins every dependency and `.python-version` pins Python 3.12. The `ui` extra (streamlit, pandas) is a runtime dependency used by deployments. The `dev` dependency group pulls in `[ui]`, pytest and moto, and `uv sync` installs it by default. Add dependencies with `uv add <pkg>` (`--optional ui` or `--dev` as needed) so the lock file stays in sync, rather than editing `pyproject.toml` by hand.

```bash
uv sync                                 # create/refresh .venv (UI + test tools)

# Tests
uv run pytest tests/test_unit.py        # no DB/AWS needed (providers are faked)
uv run pytest tests/test_unit.py::test_duration_is_capped     # one test
uv run pytest tests/test_ddb.py         # DynamoDB via moto
(cd infra && uv run pytest)             # CDK stack tests (own uv project, no AWS calls)
LOADSIM_TEST_PG=1 LOADSIM_LOCAL=1 LOADSIM_CONFIG=config/loadsim.local.yaml uv run pytest -m integration
                                        # needs local PostgreSQL 16 with pg_stat_statements preloaded

# Local stack
docker compose -f deploy/docker-compose.yml up -d postgres
docker compose -f deploy/docker-compose.yml run --rm seed      # seed + init-ops-store
docker compose -f deploy/docker-compose.yml up -d baseline ui  # UI on :8501

# CLI (full list in the loadsim/cli.py docstring); prefix with `uv run` or activate .venv
loadsim scenarios                       # every scenario parameter with its default and limits
loadsim run cpu_spike --db orders-db --duration 10 --set sessions_max=30
loadsim observe --watch 10
loadsim reset --dry-run
loadsim ui
```

The project has no linter or formatter configured.

## Configuration and environment

- **Environment mode** (the normal UI route): `--env NAME` / `LOADSIM_ENV` names a Secrets Manager secret `dbops/loadsim/env/<name>` (tag `dbops:loadsim-env=true`; JSON with `host`, `instance_id`, `admin_password`, `app_password`, optional `port`, `admin_user`, `region`, `dynamodb`, `table_prefix`). `load_config(env=...)` then **always** uses `config/loadsim.simple.yaml` as the template and expands its `${...}` from the secret in memory: values never go into `os.environ`, and passwords are percent-encoded into DSNs (`_from_spec` unquotes them). `env=None` means "use `LOADSIM_ENV`"; `env=""` means explicitly no environment. `LOADSIM_LOCAL=1` with an environment is refused. All Secrets Manager code is in `loadsim/environments.py`; its errors (`EnvSecretError`) must never include secret values.
- Without an environment, the config file comes from `--config`, then `$LOADSIM_CONFIG`, then `config/loadsim.yaml`. `${VAR}` and `${VAR:-default}` are expanded in the **raw YAML text before parsing**, so numbers and booleans can come from env vars.
- There are three configs:
  - `loadsim.yaml`: full AWS setup with Secrets Manager `secret_id`s, ECS launcher and ops store.
  - `loadsim.simple.yaml`: one RDS instance with DSNs built from `RDS_HOST`, `ADMIN_PASSWORD` and `APP_PASSWORD`, and the local launcher.
  - `loadsim.local.yaml`: local Postgres, used with `LOADSIM_LOCAL=1`.
- Each credential spec is either `{dsn: ...}` or `{secret_id: ...}` (RDS-style JSON, cached with `lru_cache`). Each database has the roles `sim_rw`, `agent_ro`, `agent_rw` and `admin`.
- `LOADSIM_LOCAL=1` replaces the RDS tag check with the `guard.local_hosts` allowlist. It also makes `StorageMonitor` use `pg_database_size` and the launcher run local subprocesses instead of ECS.
- Other env vars:
  - `LOADSIM_HOSTED=1` (EC2; also true/yes/on, and a leftover `LOADSIM_UI_PASSWORD` counts as hosted so un-migrated servers fail closed): the UI sign-in and environment editing need `signin_password` / `admin_password` from the `dbops/loadsim/ui` secret and are blocked if it's missing. On a laptop those gates apply only if the secret exists. Passwords are fetched on every check, never cached.
  - `LOADSIM_SECRETS_REGION` (else `AWS_REGION`): where the secrets are. `LOADSIM_STATE_DIR`: where the UI remembers the last-picked environment name (default `~/.config/dbops-loadsim`).
  - `LOADSIM_LOG_DIR`: job logs (default `./logs`).
  - `LOADSIM_DYNAMODB=true`: enables the `orders-ddb` target. A database entry with `enabled: false` is dropped at load time.
- `setenv.sh` and `setenv.ps1` hold real credentials and are gitignored. Never copy their contents into code, configs or docs.

## Architecture

**Targets and profiles.** `Config.databases` maps a target name (`orders-db`, `billing-db`, `analytics-db`, `orders-ddb`) to a `DatabaseConfig` with an `engine` (`postgres` | `dynamodb`) and a `profile` (`orders` | `billing` | `analytics` | `ddb_orders`). Profiles decide which schema (`sql/<profile>.sql`), which seed function (`seed.PROFILES`), which baseline operation mix (`baseline.py`) and which scenarios (`Scenario.profiles`) apply. Engine-specific keys (DynamoDB `table_prefix`, `capacity`, …) end up in `DatabaseConfig.options`.

**Scenario framework** (`loadsim/scenario_base.py`; `scenarios/base.py` only re-exports it for compatibility):
- A scenario subclasses `Scenario`. It declares `name`, `description`, `expected_alarm`, `profiles`, `engine` and `PARAMS: dict[str, Param]`, and implements `start()`. It can also override `tick()` (called every 2 s; raise `GuardError` to abort).
- Parameters are resolved in three layers: `Param` defaults, then `config.scenarios.<name>`, then CLI/UI overrides. All of them are coerced and checked against `min`/`max`/`choices`. Unknown keys raise an error.
- Workers are started with `self.spawn()`. If a `GuardError` happens inside a worker thread, `abort_reason` is set and the runner aborts. Connections must come from `self.connect()`. It runs `check_session_role` on the first connection and tracks every connection so `stop()` can cancel it. After that, `stop()` terminates any server-side sessions left with the run's `application_name` (`loadsim/<scenario>/<run_id[:8]>`, from `db.app_name`). Reset and Stop find sessions by that same name.
- A scenario may end itself by setting `self.finished = True`. Stats go through `self.stats` (`workload.Stats`).
- To add a scenario, register the class in the `SCENARIOS` dict in `loadsim/scenarios/__init__.py`. DynamoDB scenarios (`ddb/scenarios.py`, `DdbScenario`) are merged into that dict too. Their SDK retries are off so every throttle is counted.

**Run lifecycle** (`runner.run_scenario`):
1. Resolve params and clamp the duration (default 20 min, cap 60).
2. Create the `sim_runs` row.
3. Run `check_target` (RDS tag, engine, status, and secret host = instance endpoint), or `ddb.common.check_tables` for DynamoDB.
4. Run `check_profile`, then `start()`.
5. Loop every 2 s:
   - Stop on SIGINT/SIGTERM, `finished`, the deadline or a guard abort.
   - Every 5 s, send a heartbeat to the control. The heartbeat returns `True` if a stop was requested.
   - Optionally publish CloudWatch metrics.
6. `finally`: `stop()`, `control.finish`, and an audit entry.

Every refusal is still recorded as an `aborted` run plus an audit row.

**Control plane** (`control.py`):
- `make_control(cfg)` returns `OpsStoreControl` when the ops store (the `opsstore` database, tables in `sql/opsstore_sim.sql`) is configured and initialised. Otherwise it returns the in-memory `NullControl`.
- The ops store holds `sim_runs` (with a unique index that allows one active stress scenario per database, raising `RunConflict`) and `audit_log`.
- A run whose heartbeat goes stale (`heartbeat_stale_seconds`) is expired.

**UI path:** `ui/app.py` (Streamlit, one file, pages Health/Scenarios/Baseline/Data/Setup/Environments) → `launcher.Launcher`:
- Each browser session picks an environment in the sidebar (`st.session_state["env"]`, `""` = shell variables). `get_config()`, `get_jobs()` and `get_launcher()` read it and call `st.cache_resource` functions keyed by environment name (`_config_for` etc.). Call `forget_environment_caches()` after changing environments. Pages other than Environments show only a "pick an environment" message until one is usable.
- `JobManager(config_path, env=...)` passes only `LOADSIM_ENV=<name>` to children and strips an inherited one otherwise.
- It writes a `requested` `sim_runs` row, then starts `loadsim run --run-id <id>`. That process is either an ECS RunTask or, in local mode, a subprocess through `jobs.JobManager` (output goes to `logs/*.log` and is streamed in the UI).
- With `--run-id`, the runner reads the scenario, db and params from the row, and the row must still be `requested`.
- Stop sets `stop_requested` first and falls back to ECS StopTask after about 45 s.
- Child processes inherit the UI's environment. That is why the sidebar's "paste AWS keys" box (`status.apply_access_keys`) changes `os.environ`.

**Guard rails** (`guard.py`): the rules are meant to fail closed. Keep that property when changing them.
- `check_session_role` requires `current_user = sim_rw`, not a superuser or `rds_superuser`, and no CREATE privilege.
- `StorageMonitor` estimates live storage from CloudWatch `FreeStorageSpace` plus the bytes written since that datapoint. It raises `GuardError` if storage stays unknown for longer than `storage_unknown_abort_seconds`.
- `storage_growth` stops before 92%.
- `connection_storm` leaves the reserved and headroom slots free.

**Other modules:**
- `baseline.py`: Poisson arrivals × a daily sine curve (`workload.daily_multiplier`), per-profile weighted operation mixes, reconnecting worker threads. `ddb/baseline.py` is the DynamoDB counterpart.
- `seed.py`: least-privilege roles (`app_owner`, `sim_rw`, `agent_ro` with no PII access, `agent_rw` as a member of `app_owner` for CREATE INDEX). Seed data is generated server-side.
- `reset.py`: drops the demo indexes, truncates stress rows, resets `pg_stat_statements` and sweeps scrub instances.
- `prune.py`: `loadsim prune` (admin, nightly on the CDK host) deletes baseline rows older than `prune.keep_days` but only above the per-table high-water mark `seed_database` writes to `loadsim_admin.seed_marks` (admin-only schema) (seed rows carry old timestamps on purpose). Refused per database while a stress scenario runs. A new baseline-insert table needs a `PruneTarget`.
- `observe.py` / `browse.py`: what the agent's probe would see, and the UI's Data page.
- `aws.py`: thin `RdsProvider` and `CloudWatchProvider` wrappers. Tests inject fakes through the constructor's `client` argument or the provider arguments.
- `ddb/`: the parallel DynamoDB implementation (`admin`: seed, GSI create/drop, reset, teardown; `common`: clients, tag/prefix/on-demand guards, error classification).

## Conventions and gotchas

- Workload sessions register `Int8Dumper` for ints (`db.connect`), so each statement has a single `pg_stat_statements` entry. Keep this when adding queries.
- Every simulator connection needs the `loadsim/...` `application_name`, so Stop and Reset can find it in `pg_stat_activity`.
- Scenarios may only use `sim_rw`. That role has no DELETE, TRUNCATE or DDL, so cleanup belongs in `reset.py` (admin), not in a scenario.
- `cli.entry()` turns `GuardError`, `RunConflict`, `ValueError` and `KeyError` into a `refused: ...` message with exit code 2. The installed `loadsim` script in `pyproject.toml` points at `cli:main` instead, so those errors show up as tracebacks.
- Exit codes: `loadsim run` returns 0 for `completed`/`stopped` and 2 otherwise. `loadsim check` returns 1 if any check fails. `loadsim baseline` returns 3 when another baseline run has a fresh heartbeat (one at a time; `loadsim-baseline.service` lists 3 in `SuccessExitStatus`). `loadsim prune` returns 2 if any database was refused or failed.
- Deployment files live in `deploy/`: the Dockerfile (installs from `uv.lock` with `uv sync --locked --no-dev --extra ui`; regenerate the lock after changing dependencies or the image build fails), docker-compose, and `deploy/ec2/` (`setup.sh [--non-interactive]` plus systemd units `loadsim-ui`, `loadsim-baseline` (waits for `loadsim check`), `loadsim-prune.service`/`.timer`).
- `infra/` is a separate uv project: the AWS CDK app (`aws-cdk-lib==2.278.0`, pattern from the db-ops repo) with one stack, `DbOpsLoadsim`, in the existing DB Ops VPC: RDS (parameter group with `pg_stat_statements`, `max_connections=100`, `reserved_connections=5`; the only resource tagged `dbops:simulation`/`dbops:managed`), a private EC2 host that gets the repo as an S3 asset (`REPO_ASSET_EXCLUDES` keeps credentials out) and runs `setup.sh --non-interactive`, generated secrets (`dbops/loadsim/env/<envName>` with dynamic references, `dbops/loadsim/ui`) and a CloudFront VPC origin. All context is parsed in `infra/loadsim_infra/context.py`; tests fake the VPC and prefix-list lookups in `infra/tests/infra_fakes.py`. Deploy with `npx aws-cdk@2 deploy` from `infra/`.
