# dbops-loadsim

Load simulator for the Database Ops Agent prototype (design doc section 6, use case 7).
It runs a steady **baseline** workload 24/7 and on-demand **stress scenarios** that push one
test database past a CloudWatch alarm threshold, so the alert path (alarm → EventBridge → SQS →
alert worker → dashboard) has something real to react to.

```
loadsim/
  config.py        YAML config, ${ENV} expansion, Secrets Manager / DSN credentials
  guard.py         tag check, sim_rw/no-DDL check, duration cap, storage monitor (fail closed)
  baseline.py      24/7 Poisson workload with a daily curve, per-database operation mixes
  runner.py        one scenario lifecycle: deadline, Stop, SIGTERM, guard aborts, heartbeat, audit
  scenarios/       cpu_spike, storage_growth, connection_storm, long_transaction, lock_contention
  control.py       sim_runs + audit_log in the ops store (NullControl for local use)
  launcher.py      UI side: create run row + ECS RunTask (or local subprocess), Stop
  seed.py          schemas, roles (least privilege), seed data generated server-side
  reset.py         drop demo indexes, truncate stress rows, reset pg_stat_statements, scrub sweep
  observe.py       what the DB probe / alarms would see right now
ui/app.py              Web UI: Health, Scenarios, Baseline, Data, Setup (`loadsim ui`)
sql/                   schemas for the three databases + ops store tables
deploy/                Dockerfile, docker-compose (local), ec2/ (systemd units + setup.sh for the host)
infra/                 AWS CDK app: test RDS, private simulator host, secrets, CloudFront link
tests/                 unit tests (mocked AWS) + integration tests (local PostgreSQL 16)
```

## Scenarios

| Scenario | Target | What it does | Signal / expected alarm |
|---|---|---|---|
| `cpu_spike` | orders-db | 20→40 sessions run `WHERE customer_id = $1 ORDER BY order_date DESC` (no index → seq scan) | CPU ≥ 85% + CPU anomaly; top statement in pg_stat_statements |
| `storage_growth` | billing-db | COPY wide random rows into `audit_events` (sim partition) at N MB/min; optional fast prefill | Storage used ≥ 80%; stops itself before 92% |
| `connection_storm` | any | Idle connections up to 95% of `max_connections`, capped to leave reserved slots | Connections ≥ 90% |
| `long_transaction` | analytics-db | Updates rows in one transaction, holds it 15 min, rolls back | Probe `LongestTransactionSeconds` > 300 |
| `lock_contention` | analytics-db | N sessions upsert the same hot `daily_rollups` rows, holding each lock `hold_ms` | Probe `BlockedSessions` > 5 (≈ sessions − hot_rows) |

`loadsim scenarios` prints every parameter with its default and limits.

## Web UI

```bash
uv sync                         # creates .venv with the UI and test tools (uv.lock pins versions)
uv run loadsim ui               # opens http://localhost:8501
```
Run any command through `uv run loadsim ...`, or activate `.venv` and use `loadsim ...` directly.
Start it from the terminal where your settings (setenv.ps1) are loaded. Pages:

| Page | What you can do |
|---|---|
| Health | Live connections, longest transaction, blocked sessions, size and top queries per database; RDS CPU/storage from CloudWatch |
| Scenarios | Pick a scenario, target and settings; Start; watch live stats and output; Stop; run history |
| Baseline | Start/Stop the normal traffic; per-database ops/s, response time and errors |
| Data | Tables with row counts and sizes, newest rows, exact counts, read-only SQL |
| Setup | Check connections, create databases, set up the ops store, seed (incl. --force), reset (dry run first) |
| Environments | List the database environments; add, edit or delete them (admin password, if one is set) |

The sidebar takes a pasted AWS access-keys block when the keys expire, so you don't have to restart.
The UI needs the ops store (`loadsim init-ops-store`, or Setup → Set up ops store); it's a small
`opsstore` database on the same instance. Runs started from the terminal show up in the UI too.

## Simplest start: pick an environment in the UI

An **environment** is one AWS Secrets Manager secret, `dbops/loadsim/env/<name>`, tagged
`dbops:loadsim-env=true`, holding the connection details for one RDS PostgreSQL instance. The UI lists
them in a sidebar dropdown; passwords are read by the simulator itself and never shown, logged or put in
environment variables.

1. (Optional) UI passwords: the sign-in and admin passwords live in `dbops/loadsim/ui`. Without it, a
   laptop UI opens without sign-in and anyone can edit environments; a hosted UI (`LOADSIM_HOSTED=1`)
   refuses to open.
   ```bash
   aws secretsmanager create-secret --name dbops/loadsim/ui \
     --secret-string '{"signin_password":"<sign-in password>","admin_password":"<admin password>"}'
   ```
2. Create an environment, either on the UI's **Environments** page or with the CLI:
   ```bash
   aws secretsmanager create-secret --name dbops/loadsim/env/dev-rds \
     --description "Dev RDS (us-east-2)" \
     --tags Key=dbops:loadsim-env,Value=true \
     --secret-string '{"host":"<rds endpoint>","port":5432,"instance_id":"<rds instance id>",
                       "region":"us-east-2","admin_user":"postgres","admin_password":"<master password>",
                       "app_password":"<password for sim_rw/agent_ro/agent_rw>","dynamodb":false}'
   ```
   Optional keys: `dynamodb` (true adds the `orders-ddb` target) and `table_prefix` (default `loadsim-`;
   give each DynamoDB environment in one account its own prefix). Any characters work in passwords.
3. `uv run loadsim ui`, paste AWS access keys in the sidebar if asked, pick the environment, then
   Setup → Create Postgres databases → Set up ops store → Seed.

The same environments work from the terminal: `loadsim --env dev-rds check` (or `LOADSIM_ENV=dev-rds`).
Secrets are read from `LOADSIM_SECRETS_REGION`, else `AWS_REGION`, else us-east-1.

### Alternative: shell variables

Use `config/loadsim.simple.yaml` without Secrets Manager. Set `RDS_HOST`, `RDS_INSTANCE_ID`,
`ADMIN_PASSWORD` and `APP_PASSWORD` (letters and digits only in passwords on this route), then run
`loadsim create-dbs`, `loadsim seed`, `loadsim check` and `loadsim baseline`. The UI offers this as
"From shell variables" in the dropdown when those variables are set.

## Quick start (local)

```bash
docker compose -f deploy/docker-compose.yml up -d postgres
docker compose -f deploy/docker-compose.yml run --rm seed
docker compose -f deploy/docker-compose.yml up -d baseline ui      # UI on :8501
```
or without Docker, against any local PostgreSQL 16 with `pg_stat_statements` preloaded:
```bash
uv sync
source .venv/bin/activate
export LOADSIM_LOCAL=1 LOADSIM_CONFIG=config/loadsim.local.yaml PGPASSWORD=postgres
loadsim seed && loadsim init-ops-store
loadsim baseline &                                   # 24/7 workload
loadsim run cpu_spike --duration 10 --set sessions_max=30
loadsim observe --watch 10                           # connections, longest txn, blocked, top SQL
loadsim reset
loadsim prune --dry-run                              # what the nightly prune would delete
```
`LOADSIM_LOCAL=1` replaces the RDS tag check with the `guard.local_hosts` allowlist. It is
refused for any other host.

## On AWS (CDK)

`infra/` is a self-contained AWS CDK app (Python, uv) that deploys everything the simulator needs into
the existing **DB Ops VPC**, for about **$47 a month** (us-east-1 prices):

| Resource | Notes |
|---|---|
| RDS PostgreSQL 16 `db.t4g.micro`, 20 GiB gp3 | `orders`, `billing`, `analytics` and `opsstore` databases; tagged `dbops:simulation=allowed` and `dbops:managed=true`; parameter group with `pg_stat_statements`, `max_connections=100`, `reserved_connections=5`; private, 5432 only from the host (and optional DB Ops agent security groups) |
| EC2 `t4g.small`, private, no public IP | runs `loadsim-ui`, `loadsim-baseline` (24/7) and the nightly `loadsim-prune.timer`; shell with `aws ssm start-session` |
| Secrets Manager | `dbops/loadsim/env/<envName>` (the environment the UI lists), `dbops/loadsim/ui` (sign-in and admin passwords), all generated: nobody types a password |
| CloudFront | `https://<id>.cloudfront.net` link to the UI for people without AWS accounts (VPC origin: the host stays private) |

Deploy:

```bash
cd infra
cp cdk.context.example.json cdk.context.json   # account, region, vpcId, appSubnetIds, dbSubnetIds, ...
uv sync
npx aws-cdk@2 bootstrap                         # once per account/region
npx aws-cdk@2 deploy DbOpsLoadsim               # prints UiUrl, HostInstanceId, ...
```
(With the CDK CLI installed globally, `cdk deploy DbOpsLoadsim` does the same.)

`appSubnetIds` are DB Ops' private subnets with NAT egress; `dbSubnetIds` its isolated database
subnets (2 AZs each). `agentSecurityGroupIds` (optional) lets DB Ops' tasks reach the database on 5432.

First-time setup, once the deploy finishes:

1. Read `signin_password` and `admin_password` from the `dbops/loadsim/ui` secret in the Secrets Manager
   console.
2. Open `UiUrl`, sign in, pick the `aws` environment. On **Setup**, in this order:
   *Create Postgres databases*, *Set up ops store*, then *Seed* (all databases, including DynamoDB).
   A new instance has only the `postgres` database, and Seed connects to `orders`, `billing` and
   `analytics` directly.
3. The baseline service starts within a minute of seeding finishing (it waits until `loadsim check`
   passes). Give it 7 days before relying on the CloudWatch anomaly alarms.

Share `UiUrl` and the sign-in password with reviewers. Treat the CDK-created environment as read-only
on the **Environments** page: CloudFormation does not restore a secret edited by hand.

Every night at 03:30 UTC `loadsim prune` deletes rows the baseline added more than 7 days ago
(`prune.keep_days`), so the database stays at its seeded size and the storage alarm only fires when a
scenario causes it. A code change (or a new Amazon Linux image) replaces the host on the next deploy;
nothing on it needs keeping.

Tear down: run `loadsim --env aws teardown --yes` (or the UI's teardown) first, because the DynamoDB
tables are created by `loadsim seed`, not CloudFormation, and keep costing about $17 a month. Then
`npx aws-cdk@2 destroy DbOpsLoadsim` (a final RDS snapshot and the master secret are kept).

### Manual setup with per-role secrets (`config/loadsim.yaml`)

1. **Parameter group**: `pg_stat_statements`, `max_connections=100`, `reserved_connections=5`,
   `track_activity_query_size=4096`, `log_lock_waits=1` (see `infra/loadsim_infra/database.py`).
   Tag each test instance `dbops:simulation=allowed`.
2. **Secrets**: one RDS-style JSON secret per database per role (`sim_rw`, `agent_ro`, `agent_rw`,
   `admin`) and one for the ops store. Names are in `config/loadsim.yaml`.
3. **Seed** (admin): `loadsim seed` then `loadsim init-ops-store`. This creates `app_owner`
   (owns the tables), `sim_rw` (SELECT/INSERT/UPDATE, no DELETE/DDL, connection limit 96%),
   `agent_ro` (pg_monitor, no access to PII columns, `pg_use_reserved_connections`) and
   `agent_rw` (member of `app_owner`, needed for `CREATE INDEX`). It also records each table's highest
   id in `loadsim_admin.seed_marks` (admin-only schema), which `loadsim prune` never goes below.
4. **Baseline**: `loadsim baseline`, running 24/7 (the CDK host's `loadsim-baseline` service). Start it
   at least 24 hours before a demo (7 days for the full baseline), and run `loadsim prune` nightly.
5. **Scenarios**: started from the Scenarios page. The page writes a `sim_runs` row and starts
   `loadsim run --run-id <id>`. Stop sets `stop_requested`, which the run sees within about 5 s.
6. **Before a storage demo**: run `storage_growth` with `prefill_to_pct=70`. At 200 MB/min, filling
   a 20 GB volume from empty to the 80% alarm takes about 80 minutes.

## Guard rails (as implemented)

* Target must be tagged `dbops:simulation=allowed`, `available`, PostgreSQL, and the sim_rw
  secret's host must equal the tagged instance's endpoint.
* Every session is checked: `current_user = sim_rw`, not superuser/rds_superuser, no CREATE on the
  database or schema. The role also has no DELETE/TRUNCATE privileges.
* Max duration 60 min (default 20); one stress scenario per database (unique index in the ops store).
* `storage_growth` checks storage every 5 s **and** every 0.25% of the volume written. It stops
  when the next write window could cross 92%. It fails closed if storage can't be measured for 2 minutes.
  The CloudWatch value is carried forward with the bytes written since its timestamp.
* `connection_storm` never takes superuser/reserved slots and keeps 4 slots free when
  `reserved_connections` is 0.
* `long_transaction` sets `idle_in_transaction_session_timeout`, so PostgreSQL ends the transaction
  itself if the task dies.
* Stop cancels in-flight statements client-side, then terminates any leftover `loadsim/<scenario>/<run>`
  sessions server-side.
* Start, stop, refusals and resets are written to `audit_log`.

## Tests

```bash
uv run pytest tests/test_unit.py tests/test_ddb.py                      # no DB/AWS (DynamoDB via moto)
(cd infra && uv run pytest)                                             # CDK stack (no AWS calls)
LOADSIM_TEST_PG=1 LOADSIM_LOCAL=1 LOADSIM_CONFIG=config/loadsim.local.yaml uv run pytest -m integration
```

## Hosting the UI on EC2 (for reviewers)

The CDK stack (above) builds this host for you. To build one by hand, `deploy/ec2/` holds everything: `setup.sh` (installs uv, which installs Python and the locked dependencies, then the simulator and a
`loadsim-ui` systemd service on Amazon Linux 2023), `loadsim.env.example` (settings, including
`LOADSIM_HOSTED=1`, which requires the sign-in and admin passwords from the `dbops/loadsim/ui` secret
and blocks the UI if that secret is missing) and `instance-role-policy.json` (the read-only
RDS/CloudWatch permissions plus the Secrets Manager access the server's IAM role needs:
`ListSecrets`, which AWS cannot limit to a prefix, so the role can see every secret's *name*; reading
`dbops/loadsim/env/*` and `dbops/loadsim/ui`; and managing `dbops/loadsim/env/*`). The UI listens on port 8501.

## Second engine: DynamoDB

A target with `engine: dynamodb` in the config (see `orders-ddb` in `config/loadsim.simple.yaml`) is
three tables sharing a prefix (`loadsim-orders`, `loadsim-counters`, `loadsim-events`), created by
`loadsim seed` in PROVISIONED mode (10 RCU / 10 WCU; 200 WCU only while seeding) and tagged
`dbops:simulation=allowed`. No network setup: it is reached over HTTPS with your AWS keys.

| Scenario | Imitates | Postgres twin | Signal | Fix |
|---|---|---|---|---|
| `ddb_scan_spike` | customer lookup done as full-table Scans | cpu_spike | read throttles, capacity maxed | `loadsim ddb-index create` (GSI); the run switches to Query |
| `ddb_write_throttle` | writes at N× the events table's capacity | connection_storm | write throttles | more capacity / on-demand |
| `ddb_hot_key` | transactions on the same counter items | lock_contention | transaction conflicts | spread or batch the key |

Guard rails: tables must carry the tag and the prefix; scenarios refuse on-demand tables (no
throttling, only cost) and cap their own request rates; scenario clients have SDK retries off so every
throttle is counted. `seed`, `check`, `observe`, `baseline`, `reset` cover DynamoDB too;
`loadsim teardown --db orders-ddb --yes` deletes the tables. Tests: `tests/test_ddb.py` (moto).
