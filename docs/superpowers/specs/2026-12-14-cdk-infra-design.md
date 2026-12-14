# Design: AWS CDK deployment for the load simulator (replaces deploy/terraform)

Date: 2026-12-14 · Status: draft for approval (builder check done)

## Intent

The load simulator needs a small, always-on AWS footprint that gives the DB Ops alert path real databases to
react to: an RDS PostgreSQL instance and DynamoDB tables carrying steady baseline load 24/7, plus a UI that
people **without AWS accounts** can open to run stress scenarios. It must be cheap, and it must be
reproducible from code instead of hand-built servers and hand-made databases.

`deploy/terraform/loadsim.tf` no longer fits: it builds ECS task definitions, a Fargate baseline service and
roles for an app that starts ECS tasks, and the project has dropped ECS (local launcher only). It never
created the databases. Only its RDS parameter group is still needed.

## Goals

- One `cdk deploy` creates everything the simulator needs, in the existing **DB Ops VPC**:
  - one RDS PostgreSQL 16 instance holding the `orders`, `billing`, `analytics` and `opsstore` databases;
  - one EC2 host running the UI and the 24/7 baseline as systemd services;
  - the Secrets Manager secrets the UI reads (`dbops/loadsim/ui` and one `dbops/loadsim/env/<name>`),
    with every password generated, so nobody types or sees one;
  - a CloudFront HTTPS link to the UI that works for people outside AWS.
- The databases are visible to DB Ops (`dbops:managed=true`) and allowed for simulation
  (`dbops:simulation=allowed`). The DB Ops agent can reach RDS over the network.
- Running cost about **$45–50 a month** (us-east-1 prices).
- `cdk destroy` removes it, keeping a final RDS snapshot. The DynamoDB tables are created by `loadsim seed`, not
  CloudFormation, so the README tells the operator to run `loadsim teardown` (or the UI's teardown) first.
- The test database stays the same size month after month, so the storage alarm only fires when a scenario causes it.

## Non-goals

- ECS, Fargate, ECR or a container image for the cloud deployment (the Dockerfile stays for local use).
- A CI/CD pipeline (db-ops has one; this project deploys by hand with `cdk deploy`).
- Creating the VPC, NAT, subnets, alarms or anything else DB Ops owns. DB Ops' health-analytics creates the
  alarms for databases tagged `dbops:managed=true`.
- Per-person logins. The UI keeps its single shared sign-in password.
- Multiple test RDS instances or high availability.

## Anti-goals (a failure even if it works)

- Any port on the EC2 host reachable from the internet, or a public IP on it.
- RDS reachable from anything except the simulator host and the DB Ops agent.
- A password in the CloudFormation template, CDK context, user data, `cdk.out`, or the instance's
  environment variables.
- Changing any resource the DB Ops stacks own (its VPC, route tables, load balancer, Cognito, security groups).
- Cost creep: no NAT gateway, no load balancer, no Multi-AZ, no interface endpoints.

## Starting point

No loadsim resources exist yet in the target account and region (confirmed): no hand-built host, secrets,
RDS instance or `loadsim-*` tables. There is no migration or `cdk import` step.

## Constraints

- Python CDK, managed with uv, in a new `infra/` folder with its own `pyproject.toml` and `uv.lock`, following
  `/Users/lakhan/codebase/db-ops/infra`: `aws-cdk-lib==2.278.0`, `constructs>=10,<11`, Python 3.12, an
  `app.py` → `loadsim_infra/main.py` entry point, all context parsed and validated in one `context.py`,
  `cdk.context.example.json` committed and `cdk.context.json` gitignored, tests with
  `aws_cdk.assertions.Template`.
- VPC imported with `ec2.Vpc.from_lookup` by `vpcId`; subnets picked by ID out of the lookup result (the same
  approach as db-ops `network.import_network`, including its dummy-lookup pass). The app subnets have outbound
  internet through DB Ops' NAT; the db subnets have no route out.
- The simulator code and the guard rails are unchanged except the small additions listed under
  "Changes to the simulator".

## Approaches considered

**Network: where the stack lives.**
- *Own new VPC, no NAT, UI over an SSM tunnel*: self-contained, but people without AWS access can't open the UI,
  and the DB Ops agent can't reach RDS without peering.
- **Import the DB Ops VPC (chosen).** The agent can reach the test databases directly (for example to create an
  index as a fix), and the NAT that DB Ops already pays for gives the host outbound access at no extra fixed cost.
  Cost: this stack depends on DB Ops' VPC IDs. It only adds resources inside that VPC and changes nothing DB Ops owns.
- *Default VPC*: every subnet is public, and some accounts have deleted it.

**UI access for people without AWS accounts.**
- **CloudFront with a VPC origin to the private EC2 host (chosen).** HTTPS on a `*.cloudfront.net` link, no
  domain or certificate, no public IP on the host, cents a month. The UI's own password protects it.
- *Host rule and Cognito on the DB Ops load balancer*: per-person logins, but it edits DB Ops' listener,
  certificates and user pool, coupling the two projects.
- *Public IP and port 8501*: plain HTTP sends the password unencrypted. Rejected.

**Running cost.** Always-on (chosen) over deploy-per-session, so the baseline builds the 7-day history that the
CloudWatch anomaly alarms need.

## The design

### Stack

One stack, `LoadsimStack` (stack name `DbOpsLoadsim`), in the account and region from context. Tags on the stack:
`app=dbops-loadsim`. The `dbops:*` tags go only on the resources listed below, never on the whole app.

### Context (all parsed in `context.py`, each with a clear error)

| Key | Required | Default | Meaning |
|---|---|---|---|
| `account`, `region` | no | `CDK_DEFAULT_ACCOUNT` / `us-east-2` | where to deploy (DB Ops' region) |
| `vpcId` | yes | | the DB Ops VPC |
| `appSubnetIds` | yes | | private subnets with NAT egress, for the EC2 host (2 AZs) |
| `dbSubnetIds` | yes | | isolated subnets for RDS (2 AZs) |
| `agentSecurityGroupIds` | no | `[]` | DB Ops security groups allowed to connect to RDS on 5432 (the executor's) |
| `envName` | no | `aws` | the environment name: secret `dbops/loadsim/env/<envName>` |
| `dbInstanceClass` | no | `t4g.micro` | RDS class |
| `hostInstanceType` | no | `t4g.small` | EC2 type (arm64) |
| `enableDynamoDb` | no | `true` | writes `"dynamodb": true` into the environment secret |
| `wafRateLimit` | no | `false` | attach a WAF web ACL with a per-IP rate rule to CloudFront (about $6 a month; must be deployed in us-east-1, see below) |

Lists accept a JSON list or a comma-separated string, booleans accept `true`/`false` strings (as in db-ops).

### RDS

- `rds.DatabaseInstance`, PostgreSQL 16, `dbInstanceClass`, Single-AZ, gp3, **20 GiB, storage autoscaling off**.
  The `storage_growth` scenario must hit a fixed size, and it stops itself at 92%.
- The parameter group carries over from Terraform exactly: `shared_preload_libraries=pg_stat_statements`,
  `track_activity_query_size=4096`, `max_connections=100`, `reserved_connections=5`, `log_lock_waits=1`.
- In `dbSubnetIds`, not publicly accessible, encrypted, backup retention 1 day, deletion protection off,
  removal policy `SNAPSHOT`. Performance Insights and Enhanced Monitoring off.
- Master user `postgres`, password generated by CDK into a secret (`credentials=Credentials.from_generated_secret`).
- Tags: `dbops:simulation=allowed`, `dbops:managed=true`.
- Security group: inbound 5432 only from the host's security group and each of `agentSecurityGroupIds`.
  No outbound.
- DB Ops today reaches managed databases only through AWS APIs; it never opens a SQL connection. So the stack
  shares **no database credentials** with DB Ops. `agentSecurityGroupIds` is only a network allowance for later.
  (My call, from the builder check.)

### Secrets (all generated; nothing typed)

- **RDS master secret**: from CDK, retained on destroy, like db-ops does.
- **App password secret** (`dbops/loadsim/app-password`): a generated password for `sim_rw`, `agent_ro` and
  `agent_rw`. Exclude characters that cause trouble in shell or URL contexts. The simulator percent-encodes
  anyway, but keep it simple.
- **Environment secret** `dbops/loadsim/env/<envName>`, tagged `dbops:loadsim-env=true`, JSON:
  `host`, `port`, `instance_id`, `region`, `admin_user`, `admin_password`, `app_password`, `dynamodb`,
  `table_prefix` (`loadsim-`). The two passwords are CloudFormation dynamic references
  (`{{resolve:secretsmanager:...}}`) into the two secrets above, so the template never holds the values.
- **UI secret** `dbops/loadsim/ui`: `signin_password` and `admin_password`, both generated. The operator reads
  them once in the Secrets Manager console and hands out the sign-in password.
- Editing or deleting the environment from the UI's Environments page changes a CDK-owned secret. The next
  `cdk deploy` does not restore it, because CloudFormation only rewrites a secret when its template changes.
  The README says to treat the CDK environment as read-only in the UI.

### EC2 host

- Amazon Linux 2023 arm64, `hostInstanceType`, in `appSubnetIds`, **no public IP**, IMDSv2 required,
  8 GiB gp3 encrypted root volume.
- Security group: inbound 8501 only from CloudFront's VPC origin (see CloudFront). Outbound all (through NAT).
- Instance role: `AmazonSSMManagedInstanceCore` (so an operator can get a shell with Session Manager, no SSH
  key), plus the statements in `deploy/ec2/instance-role-policy.json`, scoped where CDK knows the ARNs.
  `rds:DescribeDBInstances` and `ListTagsForResource` stay on `*` (the scrub sweep lists instances).
  The DynamoDB statement stays on `table/loadsim-*`. Secrets read on `dbops/loadsim/env/*` and
  `dbops/loadsim/ui-*`. Manage on `env/*`. `cloudwatch:PutMetricData` with the `DBOps/Simulator` namespace
  condition is added (the runner can publish metrics). `rds:DeleteDBInstance` on
  `arn:aws:rds:<region>:<account>:db:*-scrub-*` only, as the Terraform admin role had, so Reset's scrub sweep
  can delete leftover scrub copies. (My call, from the builder check.)
- **Code delivery:** the repo (minus `.venv`, `.git`, `logs`, `cdk.out`, `infra/`, `setenv.*`, `*.env`) is a
  CDK S3 asset. User data downloads and unpacks it into `/opt/dbops-loadsim`, writes `loadsim.env` with
  `LOADSIM_HOSTED=1`, `AWS_REGION=<region>` and `LOADSIM_ENV=<envName>`, runs `deploy/ec2/setup.sh`, then starts
  the services. **A code change replaces the instance** (`user_data_causes_replacement=True`). The host holds
  nothing that needs keeping: run history lives in the `opsstore` database, and job logs and the remembered
  environment choice are disposable.
- **Services:** the existing `loadsim-ui.service`, plus a new `loadsim-baseline.service` running
  `loadsim baseline` with `Restart=on-failure` and `RestartSec=60`. So:
  - a crash, or the database not seeded yet, retries every minute;
  - a Stop from the UI's Baseline page ends the process cleanly (exit 0) and systemd leaves it stopped until the
    next reboot or instance replacement.

  `setup.sh` installs both units, and gains a non-interactive mode for user data (no prompts, no "next steps" text).
- **Nightly prune:** `loadsim-prune.service` and `loadsim-prune.timer` (daily at 03:30 UTC, `Persistent=true`)
  run the new `loadsim prune` command (see "Changes to the simulator").
- **First-time setup after the first deploy:** open the UI, then Setup → Create Postgres databases → Set up ops
  store → Seed (all databases, and DynamoDB). The baseline service picks up within a minute. The README documents this.

### CloudFront

- A distribution with one origin: `origins.VpcOrigin.with_ec2_instance(host, http_port=8501,
  protocol_policy=HTTP_ONLY)`. Viewer protocol: redirect to HTTPS. Cache policy `CACHING_DISABLED`, origin
  request policy `ALL_VIEWER_EXCEPT_HOST_HEADER`, all HTTP methods allowed, price class 100, IPv6 on.
  Default `*.cloudfront.net` certificate.
- The host security group allows 8501 from the CloudFront VPC origins service security group. Wire this the
  way CDK 2.278 documents for VPC origins; if that needs the AWS-managed prefix list
  `com.amazonaws.global.cloudfront.origin-facing` instead, use that.
- Streamlit runs over a WebSocket (`/_stcore/stream`). Pass whatever Streamlit server flags the proxy needs
  (for example `--server.enableCORS false`, and XSRF settings) through `loadsim-ui.service`. Keep the
  sign-in and admin gates as they are.
- **Optional WAF** (`wafRateLimit=true`): a CloudFront-scope web ACL with one rate-based rule (2000 requests per
  IP per 5 minutes). CloudFront-scope web ACLs only exist in us-east-1. If the stack region isn't us-east-1,
  synth fails with a clear message saying so. (A cross-region WAF stack is left for later.)

### Outputs

`UiUrl` (`https://<distribution>.cloudfront.net`), `RdsEndpoint`, `RdsInstanceId`, `EnvironmentSecretName`,
`UiSecretName`, `HostInstanceId` (for `aws ssm start-session`).

### Changes to the simulator

1. `ddb/admin.py` tags new tables with any extra tags from config, and `config/loadsim.simple.yaml` adds
   `dbops:managed=true`. DB Ops then sees the DynamoDB tables too. The required simulation tag stays as it is.
2. `deploy/ec2/`: `loadsim-baseline.service` (new); `setup.sh` gets a `--non-interactive` flag and installs both
   units; `loadsim-ui.service` gets the proxy flags. `instance-role-policy.json` stays for hand-built hosts.
3. **`loadsim prune [--db ...] [--keep-days 7] [--dry-run]`**, new. It keeps each Postgres test database at its
   seeded size by deleting rows **the baseline added** that are older than `keep_days` (default 7, config
   `prune.keep_days`). Seed rows carry historical timestamps, so age alone can't tell them apart. The rule is:
   only rows above the seed's high-water mark (recorded per table when `loadsim seed` finishes), and older than
   `keep_days`. Tables:
   - `customer_orders`
   - `invoices` with their `invoice_lines`
   - `audit_events_app`
   - `events`
   - `daily_rollups` is bounded already and is left alone.

   Rules:
   - Runs as the admin role (`sim_rw` has no DELETE) with `application_name` `loadsim/prune/<id>`.
   - Deletes in small batches with short pauses, so it doesn't cause the CPU or I/O spikes the alarms watch.
   - Ends with a plain `VACUUM` (not FULL) so Postgres reuses the space and the disk stays flat.
   - Writes an audit row with the counts.
   - Skips a database cleanly if it isn't seeded or has no high-water mark yet.
   - Refuses during an active stress scenario on that database, like Reset.
   - DynamoDB is not pruned (storage there costs cents); noted in the README.
4. `deploy/terraform/` is deleted. README and CLAUDE.md swap their Terraform paragraphs for an `infra/` section:
   context, `cdk deploy`, first-time seed, sharing the link and the sign-in password, cost, and destroy.

### Rough monthly cost (us-east-1, always on)

| Item | $/month |
|---|---|
| RDS db.t4g.micro and 20 GiB gp3 | ~14 |
| EC2 t4g.small and 8 GiB gp3 | ~13 |
| DynamoDB: 3 tables at 10 read / 10 write provisioned (seed's normal capacity) | ~17 |
| Secrets Manager: 4 secrets | ~1.6 |
| CloudFront, NAT data, logs, S3 asset | ~1 |
| **Total** | **~47** |

DynamoDB is the largest single line. Lowering `capacity` in the config to 5/5 roughly halves it, at the cost of
throttling scenarios starting closer to the baseline.

## Risks

- **Prune vs. the baseline's own history.** Deleting baseline rows changes nothing the anomaly alarms watch
  (CPU, connections, IOPS, latency), except a small nightly bump that batching keeps low. If the bump shows
  in the alarms, move the timer or slow the batches.

## Risk to prove first

Streamlit's WebSocket through a CloudFront VPC origin. The first task is a throwaway deploy of just the host
and the distribution. It proves the UI loads, the sign-in works, and a long job's streamed log keeps updating
for 5+ minutes. Any Streamlit flags it needs go into the design.

## Left to the builder

- Construct layout inside `loadsim_infra/` (stack and helper modules), test structure, exact user data script.
- The asset exclude list details and how user data finds the asset (`s3_asset.bucket_name/object_key` with
  `add_s3_download_command`).
- How the CloudFront VPC origin security group is referenced in CDK 2.278.
- Whether a `cdk-nag` style check is worth adding (not required).
- Where the seed's high-water marks are stored (a small table in each test database written by the admin role,
  or the ops store), batch size and pause.
