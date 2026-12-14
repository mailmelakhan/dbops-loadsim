# Design: pick a database environment from the UI (Secrets Manager)

Date: 2026-12-14 · Status: draft for approval (builder check done)

## Intent

Today the UI only works if it is started from a terminal where `setenv.sh` has exported `RDS_HOST`,
`ADMIN_PASSWORD`, `APP_PASSWORD`, `RDS_INSTANCE_ID`, `AWS_REGION` and `LOADSIM_CONFIG`. Without them every
DSN in `config/loadsim.simple.yaml` expands to empty strings and every operation fails.

Goal: a user runs `uv run loadsim ui`, signs in, picks a database **environment** from a dropdown, and can
seed, check health, browse data, run the baseline and simulate scenarios against it. Connection details
(hosts, passwords) live in AWS Secrets Manager and are **never shown in the UI, put in environment
variables, or written to logs**. This must work both on a laptop and on the shared EC2-hosted UI used by
reviewers.

## Goals

- Environments are discovered from Secrets Manager, not typed in.
- Selecting an environment makes every page and every background operation (seed, check, reset, baseline,
  scenario runs) use it.
- Admins can add, edit and delete environments from the UI; on EC2 this is locked behind an admin
  password that is itself stored in Secrets Manager.
- Works on a laptop (pasted AWS keys or an AWS profile) and on EC2 (instance role).

## Non-goals

- Changing the scenarios, the baseline, the guard rails or the ops store schema.
- Per-role least-privilege secrets for this path (the existing `config/loadsim.yaml` per-role layout stays
  available for ECS deployments that want it).
- Managing AWS credentials beyond what the sidebar already does (paste access keys).
- ECS. Environments apply to operations started as local processes (laptop and the EC2 UI, both
  `launcher.mode: local`). ECS deployments keep using `config/loadsim.yaml` and its per-role secrets,
  unchanged. *(Decided by the user.)*

## Anti-goals (failure even if it "works")

- Any secret value (password, full DSN) visible on a page, in a widget's default value, in `logs/*.log`,
  in `ps` output / child process environment, or in the audit log.
- A reviewer on EC2 being able to point the simulator at a database that has no environment secret, or
  to edit environments without the admin password.
- The admin lock failing open on EC2 because the admin secret is missing or unreadable.

## Constraints (from the current code)

- `load_config()` expands `${VAR}` from `os.environ` in the raw YAML text, then builds `DatabaseConfig`s.
  Credentials are resolved lazily by `credentials_for()` → `_from_spec()` (DSN or `secret_id`).
- The UI caches config, `JobManager` and `Launcher` with `st.cache_resource` (process-wide, shared by all
  browser sessions).
- Every operation runs as a child `python -m loadsim.cli --config <path> ...` process (`jobs.JobManager.spawn`),
  inheriting `os.environ`; on AWS, scenario runs are ECS tasks started by `Launcher._run_ecs`.
- `_from_spec` uses `urlparse(...).password` without unquoting, and DSNs are built by string
  interpolation, so passwords with URL-special characters (`@ / # % ?`) break today. Real admin passwords
  contain such characters.
- The UI already handles AWS identity (`status.aws_identity`, pasted keys reset `boto3.DEFAULT_SESSION`).

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **One secret per environment**, discovered by tag; children receive only the secret *name* | Simple to add an environment (one secret). Admin and app passwords share one secret, so ECS scenario tasks can't be limited to `sim_rw`-only access. |
| B | Reuse the per-role layout (`dbops/<env>/<db>/<role>`, ~13 secrets per environment) | Keeps Terraform's least-privilege split, but setting up an environment is tedious and discovery is by prefix. |
| C | One config file per environment, dropdown lists files | No discovery; adding an environment means editing the repo, which defeats "just run the UI". |

The user picked **A**.

## Design

### 1. Environment secret

- Name: `dbops/loadsim/env/<env-name>` (e.g. `dbops/loadsim/env/dev-rds`). Tag `dbops:loadsim-env=true`.
  The secret's **Description** is what the dropdown shows next to the name.
- SecretString (JSON):

```json
{
  "host": "dbops-loadsim.xxxx.us-east-2.rds.amazonaws.com",
  "port": 5432,
  "instance_id": "dbops-loadsim",
  "region": "us-east-2",
  "admin_user": "postgres",
  "admin_password": "...",
  "app_password": "...",
  "dynamodb": false,
  "table_prefix": "loadsim-"
}
```

  `app_password` is the password `seed` gives `sim_rw`, `agent_ro` and `agent_rw` (same as `APP_PASSWORD`
  today). Required keys: `host`, `instance_id`, `admin_password`, `app_password`. Defaults: `port` 5432,
  `admin_user` `postgres`, `region` = the secret's own region, `dynamodb` false, `table_prefix`
  `loadsim-` (so existing tables keep working; two DynamoDB environments in one account/region must use
  different prefixes, and the Environments form warns when a prefix is already used by another
  environment). *(Builder-check call: prefix is a secret key rather than derived from the name.)*
- Secrets are read from the region in `LOADSIM_SECRETS_REGION`, else `AWS_REGION`, else `us-east-1`.

### 2. UI passwords secret (sign-in and admin)

- One secret: `dbops/loadsim/ui`, SecretString `{"signin_password": "...", "admin_password": "..."}`.
  It replaces both `LOADSIM_UI_PASSWORD` (removed from `loadsim.env` and the code) and the idea of an
  `LOADSIM_ADMIN_PASSWORD` variable. *(Decided by the user: both passwords live in Secrets Manager.)*
- Entered passwords are checked with `hmac.compare_digest`; a failed attempt sleeps 1.5 s (as the sign-in
  does today). The secret is fetched on each check (not cached), so a rotated password takes effect
  immediately. Neither value is ever logged or audited; the audit log records only sign-in/unlock
  outcomes and the user's name.
- **Hosted mode** is `LOADSIM_HOSTED=1`, set in `deploy/ec2/loadsim.env` (replaces the earlier
  `LOADSIM_REQUIRE_ADMIN`). The EC2 UI reads the secret with its instance role.
  - Sign-in: in hosted mode the sign-in screen is always shown. If the secret or its `signin_password` is
    missing or unreadable, nobody can sign in and the screen says the UI is not configured (fail closed).
  - Admin: in hosted mode, environment editing needs `admin_password`; if it is missing or unreadable,
    editing is disabled (fail closed).
- **Laptop** (no `LOADSIM_HOSTED`): AWS keys may not be available until the user pastes them, which
  happens after sign-in, so the sign-in screen is shown only if the secret can be read and has
  `signin_password`; otherwise the UI opens directly. Editing needs the admin password only if
  `admin_password` exists; otherwise it is open.
- Sign-in and admin unlock last for the browser session (`st.session_state`); "Sign out" and "Lock"
  buttons end them.
- The UI does not edit this secret (rotate it in the AWS console or CLI); the README shows how to create it.

### 3. Config resolution from an environment

- New module `loadsim/environments.py`:
  - `list_environments(region) -> list[{name, secret_id, description}]` via `ListSecrets` filtered by
    the tag (no secret values read).
  - `load_environment(secret_id, region) -> dict` (GetSecretValue + validation, cached per process with a
    short TTL so edits are seen).
  - `save_environment(name, values, description)` / `delete_environment(name)` (Create/PutSecretValue/
    TagResource/DeleteSecret with a recovery window, not force-delete).
  - `check_ui_password(kind, entered) -> bool` (kind = signin | admin) and `gate_state(kind) -> "open" | "locked" | "disabled"`.
- `load_config(path, env=None)`: if `env` (or `LOADSIM_ENV`) names an environment, load the environment
  secret and **always** use `config/loadsim.simple.yaml` as the template (`--config`/`LOADSIM_CONFIG` are
  ignored in environment mode, with a log line saying so; `LOADSIM_LOCAL=1` with an environment is
  refused, since environments are RDS). *(Builder-check call: one template, because its `${...}`
  variables match the secret's fields; `loadsim.yaml` and `loadsim.local.yaml` keep working only when no
  environment is selected.)* The template gains `table_prefix: ${DDB_TABLE_PREFIX:-loadsim-}`. It expands its `${...}` variables from a
  dict built from the secret (`RDS_HOST`, `RDS_INSTANCE_ID`, `ADMIN_USER`, `ADMIN_PASSWORD`,
  `APP_PASSWORD`, `AWS_REGION`, `LOADSIM_DYNAMODB`, `DDB_TABLE_PREFIX`, port) layered over `os.environ` — **without writing them
  into `os.environ`**. `Config` records `env_name` for display.
- Passwords must survive any characters: values substituted into a DSN are percent-encoded, and
  `_from_spec` unquotes the username/password it parses back out. Add a unit test with `@/#%?^_=`.

### 4. Passing the environment to children

- `JobManager.spawn` adds `LOADSIM_ENV=<secret-id>` to the child environment (name only). The CLI gains
  `--env NAME` as well, so terminal users can do `loadsim --env dev-rds check` without `setenv.sh`.
- `JobManager` keeps passing `--config`, but in environment mode the child ignores it (see section 3).
- No ECS changes (non-goal).
- `logs/*.log` keep the `$ loadsim ...` header line; it shows the environment name, never values.

### 5. UI

- **Environment picker** at the top of the sidebar, below AWS sign-in status: a selectbox of
  `name — description`. Selection is **per browser session** (`st.session_state["env"]`), so two reviewers
  can work on different environments. `get_config`, `get_jobs` and `get_launcher` become
  `st.cache_resource` functions keyed by environment name.
- Default selection: the last environment picked on this machine, stored as a name only in
  `~/.config/dbops-loadsim/ui.json` (or `LOADSIM_STATE_DIR`); else the only environment if there is one;
  else none.
- With no environment selected and no `setenv.sh`-style variables present, pages show a short "Pick an
  environment in the sidebar (or add one on the Environments page)" message instead of failing
  connections. If the old environment variables *are* set and nothing is picked, the UI behaves as today
  (fallback, shown as "Environment: from shell variables").
- The sidebar shows the selected environment's name, host and instance id (host is not secret), never
  passwords.
- Switching environments while that session has scenario or baseline jobs running asks for confirmation;
  running jobs keep going against their original environment (they carry their own `LOADSIM_ENV`).
- **New page "Environments"**: lists environments (name, description, host, instance id, region,
  DynamoDB on/off, last changed). Add / Edit / Delete forms behind the admin lock. Edit forms never
  pre-fill passwords: blank password fields mean "keep the current value". After saving, offer "Check
  connections" for that environment (runs `loadsim --env <name> check` as a background task).
- The sign-in screen keeps its current form (name + password) but checks against the secret (section 2).

### 6. Deployment and docs

- `deploy/ec2/instance-role-policy.json`: add `secretsmanager:ListSecrets` (resource `*`; it cannot be
  scoped), `GetSecretValue` on `dbops/loadsim/env/*` and `dbops/loadsim/ui*`, and
  `CreateSecret`, `PutSecretValue`, `UpdateSecret`, `TagResource`, `DeleteSecret` on
  `dbops/loadsim/env/*`.
- `deploy/ec2/loadsim.env.example`: drop `RDS_HOST`/`ADMIN_PASSWORD`/`APP_PASSWORD`, add
  `LOADSIM_HOSTED=1`; drop `LOADSIM_UI_PASSWORD`.
- README: "Simplest start" becomes: create the admin secret and one environment (UI or `aws` CLI
  example), `uv run loadsim ui`, pick it, Setup → Create databases → Seed. Keep the `setenv.sh` route as
  an alternative. Update CLAUDE.md.

### 7. Tests

- `tests/test_environments.py` with moto: list by tag ignores untagged secrets; load validates required
  keys; config built from an environment has correct DSNs, including special-character passwords; no
  secret value appears in `os.environ` after `load_config`; `JobManager.spawn` passes only
  `LOADSIM_ENV`; sign-in gate and admin lock states (open / locked / disabled when hosted and the secret is missing); save/delete.

## Left to the builder

- Exact widget layout and wording on the Environments page and sidebar.
- TTL for the environment-secret cache (suggest 60 s) and the `ListSecrets` cache (suggest 30 s, cleared
  on save/delete).
- Whether `Config` keeps a reference to the expansion dict or re-reads the secret on demand.
