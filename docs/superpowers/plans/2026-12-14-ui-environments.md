# UI Environments (Secrets Manager) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a user run `uv run loadsim ui`, sign in, pick a database environment discovered from AWS Secrets Manager, and seed / observe / run scenarios against it, with no `setenv.sh` and no secret ever shown, logged or put in a process environment.

**Architecture:** A new `loadsim/environments.py` owns everything Secrets Manager: listing, reading, writing environment secrets and checking the UI passwords. `load_config(env=...)` builds a `Config` from `config/loadsim.simple.yaml` using values from the environment secret (in memory only). Child processes get only `LOADSIM_ENV=<name>` and resolve the secret themselves. The Streamlit UI keys its cached config/jobs/launcher by environment name, per browser session.

**Tech Stack:** Python 3.12, boto3 (Secrets Manager), psycopg 3, Streamlit, pytest + moto (`mock_aws`), uv.

**Spec:** `docs/superpowers/specs/2026-12-14-ui-environments-design.md`

## Global Constraints

- Environment secret name: `dbops/loadsim/env/<name>`; tag `dbops:loadsim-env=true`; dropdown text = secret Description.
- Environment JSON keys: required `host`, `instance_id`, `admin_password`, `app_password`; optional `port` (5432), `admin_user` (`postgres`), `region` (the secret's region), `dynamodb` (false), `table_prefix` (`loadsim-`).
- UI passwords secret: `dbops/loadsim/ui` with `signin_password` and `admin_password`. Fetched on every check, never cached.
- Secrets region: `LOADSIM_SECRETS_REGION`, else `AWS_REGION`, else `us-east-1`.
- Hosted mode: `LOADSIM_HOSTED=1`. When hosted, a missing or unreadable UI secret blocks the gate (fail closed). `LOADSIM_UI_PASSWORD` is removed from the code and docs.
- No secret value may appear in: a widget default, `logs/*.log`, `os.environ` of the UI process or of children, audit-log details, exception messages.
- Children receive `LOADSIM_ENV=<name>`, the name only.
- In environment mode the template is always `config/loadsim.simple.yaml`; `LOADSIM_LOCAL=1` together with an environment is refused.
- Delete uses `RecoveryWindowInDays=7`, never force-delete.
- Cache TTLs: environment secret values 60 s; `ListSecrets` 30 s. Both are cleared on save/delete.
- Last-picked environment: name only, in `$LOADSIM_STATE_DIR/ui.json`, else `~/.config/dbops-loadsim/ui.json`.
- No ECS changes.
- The project is not a git repository. Each task's last step is a checkpoint (full unit suite green). If the user runs `git init` first, commit at each checkpoint instead.

## Review Focus

1. **Passwords containing `@ / # % ? " ' ^ = :` and spaces.** Seed and connect must work, and YAML parsing must not break. Test in Task 2 (`test_env_password_special_characters`).
2. **No AWS credentials, or expired ones, on a laptop when the UI starts.** Listing environments must raise `EnvSecretError` with a hint, and the sidebar must show it rather than crash. Test in Task 1 (`test_list_without_credentials_raises_env_error`).
3. **An environment secret edited by hand into bad JSON, or missing a required key.** The error must name the environment and the key and never echo a value. Test in Task 1 (`test_invalid_secret_error_never_echoes_values`).
4. **An environment deleted by another admin while a session has it selected.** The next load must give a clear "not found" error, and the picker must drop the name. Test in Task 1 (`test_load_missing_environment`); UI handling in Task 6.
5. **The UI started with a stale `LOADSIM_ENV` in its own environment, using the shell-variable fallback.** Children must not inherit the stale name. Test in Task 5 (`test_spawn_without_env_strips_inherited_loadsim_env`).

---

### Task 1: Environment discovery and reading (`loadsim/environments.py`)

**Files:**
- Create: `loadsim/environments.py`
- Test: `tests/test_environments.py`

**Interfaces:**
- Produces:
  - `ENV_PREFIX = "dbops/loadsim/env/"`, `ENV_TAG = ("dbops:loadsim-env", "true")`, `UI_SECRET_ID = "dbops/loadsim/ui"`
  - `class EnvSecretError(RuntimeError)`: every user-facing failure in this module. Messages never contain secret values.
  - `secrets_region() -> str`
  - `secret_id_for(name: str) -> str`: accepts a bare name or a full id. A bare name must match `^[A-Za-z0-9_-]{1,64}$`, else `EnvSecretError`.
  - `list_environments(region: str | None = None) -> list[dict]`: dicts `{name, secret_id, description, last_changed}`, sorted by name. Only secrets with the tag and the prefix are listed. 30 s cache.
  - `load_environment(name: str, region: str | None = None) -> dict`: validated values with defaults applied. 60 s cache.
  - `clear_cache() -> None`
  - `remember_choice(name: str | None) -> None`, `last_choice() -> str | None`

- [ ] **Step 1: Write the failing tests** in `tests/test_environments.py`. Use a fixture that sets fake AWS keys, region `us-east-2` and `LOADSIM_STATE_DIR=tmp_path`, calls `clear_cache()`, and runs inside `mock_aws()`, following `tests/test_ddb.py:37-45`. Add a helper `make_env(name, tagged=True, **overrides)` that creates the secret with a valid JSON body (`host="h.example.com"`, `instance_id="i1"`, `admin_password="Adm!n@#1"`, `app_password="App/pw%2"`).
  - `test_list_returns_only_tagged_prefixed_secrets`: create `dev` (tagged), `untagged` (no tag) and `other/thing` (tagged, wrong prefix). Expect `[e["name"] for e in list_environments()] == ["dev"]`, and `description` round-trips.
  - `test_load_applies_defaults`: expect `port == 5432`, `admin_user == "postgres"`, `region == "us-east-2"`, `dynamodb is False`, `table_prefix == "loadsim-"`.
  - `test_load_missing_environment`: `load_environment("gone")` raises `EnvSecretError` with `"gone"` and `"not found"` in the message.
  - `test_invalid_secret_error_never_echoes_values`: a secret missing `host`, and one with body `"not json Adm!n@#1"`. Both raise `EnvSecretError`. The message names the environment (and `host` for the first) and does not contain `"Adm!n@#1"`.
  - `test_list_without_credentials_raises_env_error`: outside `mock_aws`, with all `AWS_*` variables removed and `AWS_CONFIG_FILE` / `AWS_SHARED_CREDENTIALS_FILE` pointed at an empty file, `list_environments()` raises `EnvSecretError` whose message mentions credentials.
  - `test_secret_id_for_validates_names`: `secret_id_for("dev") == "dbops/loadsim/env/dev"`; a full id passes through unchanged; `"a b"`, `"../x"` and `""` raise.
  - `test_remember_and_last_choice`: round-trips the name, the file contains only `{"env": "dev"}`, and `remember_choice(None)` clears it.
  - `test_region_precedence`: `LOADSIM_SECRETS_REGION` beats `AWS_REGION`, which beats `"us-east-1"`.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_environments.py -v`
  Expected: errors with `ModuleNotFoundError: loadsim.environments`

- [ ] **Step 3: Implement the module.** Use `boto3.client("secretsmanager", region_name=...)`. List with the paginator, using `Filters=[{"Key": "tag-key", "Values": ["dbops:loadsim-env"]}, {"Key": "name", "Values": [ENV_PREFIX]}]`, and re-check the tag value client-side. Map `ResourceNotFoundException` to "not found", and `NoCredentialsError` / `ExpiredToken*` / `UnrecognizedClient` to an `EnvSecretError` with the hint "AWS access keys missing or expired: paste fresh ones in the sidebar". Keep the caches as module-level dicts of `(timestamp, value)`.

- [ ] **Step 4: Run the tests and confirm they pass**
  Run: `uv run pytest tests/test_environments.py -v`
  Expected: all PASS

- [ ] **Step 5: Checkpoint.** Run `uv run pytest -q`. Expected: everything green; the integration tests are skipped.

### Task 2: Config built from an environment, plus `--env` on the CLI

**Files:**
- Modify: `loadsim/config.py` (`load_config`, `_from_spec`, `Config`)
- Modify: `config/loadsim.simple.yaml`: add `table_prefix: ${DDB_TABLE_PREFIX:-loadsim-}` under `orders-ddb`, and use `${DB_PORT:-5432}` in place of the literal `5432` in every DSN
- Modify: `loadsim/cli.py:79` area (global `--env` argument), `:115` (`load_config(a.config, env=a.env)`), and the `ui` branch (pass `LOADSIM_ENV` to the Streamlit child when `--env` is given)
- Test: `tests/test_environments.py`

**Interfaces:**
- Consumes: `load_environment`, `secret_id_for`, `EnvSecretError` (Task 1)
- Produces:
  - `load_config(path=None, env: str | None = None) -> Config`. With `env=None`, `LOADSIM_ENV` is used if set. `env=""` means explicitly no environment (shell-variable mode).
  - `Config.env_name: str | None` (a new dataclass field, default `None`)
  - `SIMPLE_TEMPLATE: Path` (`config/loadsim.simple.yaml`)

- [ ] **Step 1: Write the failing tests**
  - `test_env_config_builds_dsns`: build `load_config(env="dev")` for a `make_env("dev")` environment. Expect `cfg.env_name == "dev"`. `credentials_for(cfg, "orders-db", "sim_rw")` gives `.host == "h.example.com"`, `.username == "sim_rw"` and `.password == "App/pw%2"`. The admin credential's `.password == "Adm!n@#1"`. `ops_store_credentials(cfg).dbname == "opsstore"`.
  - `test_env_password_special_characters`: parametrize the passwords `'p@ss/w#rd?%^=:'`, `'with space'`, `'q"uote\'s'`. Admin and app credentials must round-trip exactly.
  - `test_env_mode_does_not_touch_os_environ`: snapshot `dict(os.environ)` before `load_config(env="dev")` and after it. They must be equal, and no value may contain either password.
  - `test_env_mode_ignores_config_path_and_refuses_local`: `load_config(path=<loadsim.local.yaml>, env="dev").path == SIMPLE_TEMPLATE`. With `LOADSIM_LOCAL=1`, it raises `EnvSecretError`.
  - `test_env_dynamodb_and_prefix`: an environment with `dynamodb=True` and `table_prefix="team2-"` makes `cfg.dynamo == ["orders-ddb"]` and `cfg.db("orders-ddb").options["table_prefix"] == "team2-"`.
  - `test_explicit_empty_env_ignores_loadsim_env_variable`: with `LOADSIM_ENV=dev` set, `load_config(path=<unit test yaml>, env="")` returns `env_name is None`.
  - `test_cli_env_flag`: `cli.main(["--env", "dev", "scenarios"])` returns 0.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_environments.py -k "env_" -v`
  Expected: FAIL (`load_config() got an unexpected keyword argument 'env'`)

- [ ] **Step 3: Implement.**
  - Refactor `_expand(value)` into `_expand(value, env: Mapping[str, str])`. The default call passes `os.environ`.
  - In environment mode, the mapping is `{**os.environ, **values}`, where `ADMIN_USER`, `ADMIN_PASSWORD` and `APP_PASSWORD` are `urllib.parse.quote(v, safe="")`. That also removes `"` and spaces, so the quoted YAML stays valid. The other keys are `RDS_HOST`, `RDS_INSTANCE_ID`, `AWS_REGION`, `DB_PORT`, `LOADSIM_DYNAMODB` (`"true"`/`"false"`) and `DDB_TABLE_PREFIX`.
  - `_from_spec` applies `urllib.parse.unquote` to `u.username` and `u.password`.
  - Log at INFO "environment <name>: using config/loadsim.simple.yaml" when a different path was given.

- [ ] **Step 4: Run the tests and confirm they pass.** Then run the existing suite as well (`uv run pytest -q`) to confirm that `unquote` and the `_expand` change break nothing.

- [ ] **Step 5: Checkpoint.** `uv run pytest -q` is green.

### Task 3: Saving and deleting environments

**Files:**
- Modify: `loadsim/environments.py`
- Test: `tests/test_environments.py`

**Interfaces:**
- Consumes: Task 1 helpers
- Produces:
  - `save_environment(name: str, values: dict, description: str = "", *, create: bool, region: str | None = None) -> None`
    - `create=True` fails if the name exists, including a name scheduled for deletion ("restore it in the AWS console or choose another name").
    - `create=False` merges `values` into the current secret. A key whose new value is `""` or `None` keeps the current value.
    - It validates the merged result like `load_environment`, tags the secret, and calls `clear_cache()`.
  - `delete_environment(name: str, region: str | None = None) -> None`: `DeleteSecret(RecoveryWindowInDays=7)`, then `clear_cache()`.
  - `prefix_in_use(prefix: str, except_name: str | None = None) -> list[str]`: names of other DynamoDB-enabled environments that use `prefix`.

- [ ] **Step 1: Write the failing tests**
  - `test_create_then_list_and_load`: create `qa` with a description, then `list_environments()` shows it with the tag, and `load_environment("qa")["host"]` matches.
  - `test_create_existing_name_fails`: raises `EnvSecretError` containing "exists".
  - `test_update_blank_password_keeps_current`: update `qa` with `{"admin_password": "", "host": "new.example.com"}`. `host` changes; `admin_password` is unchanged.
  - `test_update_cannot_remove_required_key`: updating with `{"host": None}` keeps `host` (blank means keep), while an update that ends with no `host` at all raises.
  - `test_delete_uses_recovery_window`: wrap the client with a spy, or check `describe_secret(...)["DeletedDate"]` is set. After that, `list_environments()` no longer contains it, and `save_environment(..., create=True)` with the same name raises with "restore".
  - `test_prefix_in_use`: two DynamoDB environments with the prefix `loadsim-` give `prefix_in_use("loadsim-", except_name="a") == ["b"]`, and non-DynamoDB environments are ignored.
  - `test_bad_names_rejected_on_save`: `"a b"` and `"x/y"` raise before any AWS call.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_environments.py -k "create or update or delete or prefix or bad_names" -v`
  Expected: FAIL (`save_environment` is not defined)

- [ ] **Step 3: Implement** with `create_secret(Name, Description, SecretString, Tags)`, `put_secret_value`, `update_secret(Description=...)`, `tag_resource` and `delete_secret`. Store `dynamodb` as a JSON boolean and `port` as an int.

- [ ] **Step 4: Run the tests and confirm they pass**

- [ ] **Step 5: Checkpoint.** `uv run pytest -q` is green.

### Task 4: Sign-in and admin password gates

**Files:**
- Modify: `loadsim/environments.py`
- Test: `tests/test_environments.py`

**Interfaces:**
- Produces:
  - `hosted() -> bool` (`LOADSIM_HOSTED == "1"`)
  - `gate_state(kind: Literal["signin", "admin"]) -> Literal["open", "locked", "disabled"]`:
    - Reads `UI_SECRET_ID` without caching. A missing or unreadable secret, or a missing key, counts as "absent".
    - When hosted: present → `"locked"`, absent → `"disabled"`.
    - When not hosted: present → `"locked"`, absent → `"open"`.
  - `check_ui_password(kind, entered: str) -> bool`: compares with `hmac.compare_digest` on UTF-8 bytes. Returns `False` when absent or when `entered` is empty. It never raises and never logs the value.

- [ ] **Step 1: Write the failing tests**
  - Parametrize `test_gate_state(hosted, body, kind, expected)` over:
    - hosted, no secret → `"disabled"`
    - hosted, `{"signin_password": "s"}` → signin `"locked"`, admin `"disabled"`
    - laptop, no secret → `"open"`
    - laptop, `{"admin_password": "a"}` → admin `"locked"`, signin `"open"`
    - laptop, body `"not json"` → `"open"`
    - hosted, body `"not json"` → `"disabled"`
  - `test_check_ui_password`: right password → True; wrong, empty or absent → False.
  - `test_rotation_takes_effect_immediately`: `put_secret_value` with a new password, and the next check accepts the new one and rejects the old.
  - `test_gate_without_credentials`: with no AWS credentials, laptop gives `"open"` and hosted gives `"disabled"`.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_environments.py -k "gate or ui_password or rotation" -v`

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run the tests and confirm they pass**

- [ ] **Step 5: Checkpoint.** `uv run pytest -q` is green.

### Task 5: Children run in the selected environment

**Files:**
- Modify: `loadsim/jobs.py` (`JobManager.__init__`, `spawn`)
- Modify: `loadsim/launcher.py:30` (`jobs or JobManager(cfg.path, env=cfg.env_name)`)
- Test: `tests/test_ui_backend.py`

**Interfaces:**
- Consumes: `Config.env_name` (Task 2)
- Produces: `JobManager(config_path, env: str | None = None)`. `spawn` sets `LOADSIM_ENV=<env>` in the child environment when `env` is set, and removes any inherited `LOADSIM_ENV` otherwise. The log header becomes `$ loadsim [--env <name>] <args>`.

- [ ] **Step 1: Write the failing tests** (follow the existing `JobManager` test in `tests/test_ui_backend.py`; use `LOADSIM_LOG_DIR=tmp_path`)
  - `test_spawn_passes_env_name_only`: monkeypatch `subprocess.Popen` in `loadsim.jobs` to capture `env`. With `JobManager(p, env="dev").spawn("x", ["scenarios"])`, the captured env has `LOADSIM_ENV == "dev"` and no key containing `PASSWORD` that the test didn't set. The log file's first line is `$ loadsim --env dev scenarios`.
  - `test_spawn_without_env_strips_inherited_loadsim_env`: with `LOADSIM_ENV=stale` set in the process, a `JobManager(p).spawn(...)` child env has no `LOADSIM_ENV`.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_ui_backend.py -v`

- [ ] **Step 3: Implement.**

- [ ] **Step 4: Run the tests and confirm they pass**

- [ ] **Step 5: Checkpoint.** `uv run pytest -q` is green.

### Task 6: Streamlit UI: sign-in, environment picker, Environments page

**Files:**
- Modify: `ui/app.py`
- Test: `tests/test_ui_app.py` (new; Streamlit `AppTest`)

**Interfaces:**
- Consumes: everything from Tasks 1–5
- Produces, inside `ui/app.py`:
  - `_config_for(env: str) -> Config`, `_jobs_for(env: str) -> JobManager`, `_launcher_for(env: str) -> Launcher`: `st.cache_resource` functions keyed by env name, where `""` means shell-variable mode.
  - `get_config()`, `get_jobs()` and `get_launcher()` keep their names and no-argument signatures, so the existing call sites stay unchanged. They read `st.session_state.get("env", "")` and call the keyed functions.
  - `shell_config_usable() -> bool`: True when `load_config(env="")` succeeds and every Postgres database's `sim_rw` host is non-empty. Any exception gives False.
  - The `PAGES` dict gains `"Environments": page_environments`.

- [ ] **Step 1: Write the failing tests** with `streamlit.testing.v1.AppTest.from_file("ui/app.py", default_timeout=30)`, run inside the moto fixture from Task 1, with `RDS_HOST` unset.
  - `test_no_environment_shows_pick_message`: no environments and no UI secret. `at.run()` raises no exception, and the main area shows text containing "Pick an environment".
  - `test_hosted_without_ui_secret_blocks_sign_in`: with `LOADSIM_HOSTED=1`, the page shows "not configured" and no sidebar radio.
  - `test_sign_in_against_secret`: create `dbops/loadsim/ui` with `signin_password`. Fill in name and password, submit, and the sidebar page radio appears. A wrong password shows the error.
  - `test_picker_lists_environments_and_hides_secrets`: create `dev`, sign-in open. The sidebar selectbox options include `dev`. No element's text or value anywhere contains `"Adm!n@#1"` or `"App/pw%2"` (walk `at.main` and `at.sidebar`, including text-input values).
  - If `AppTest` cannot run the `if __name__ == "__main__"` block, change that guard to `if login_gate():` at module level, since Streamlit runs scripts as `__main__` anyway, and note it in the checkpoint.

- [ ] **Step 2: Run the tests and confirm they fail**
  Run: `uv run pytest tests/test_ui_app.py -v`

- [ ] **Step 3: Implement the sign-in.** `login_gate()` uses `environments.gate_state("signin")`:
  - `"open"` → proceed.
  - `"disabled"` → `st.error` saying "This UI is not configured: ask an admin to create the dbops/loadsim/ui secret", and stop.
  - `"locked"` → keep the existing name + password form, checked with `check_ui_password("signin", ...)`, with the existing 1.5 s sleep and `ui.sign_in` audit (outcome and name only).
  - Delete `LOADSIM_UI_PASSWORD` from the code.

- [ ] **Step 4: Implement the sidebar picker.** It goes below the AWS status and the access-keys box.
  - Options come from `list_environments()`. On `EnvSecretError`, show `st.sidebar.warning(str(exc))` and offer only the fallback.
  - Labels are `name — description`. When `shell_config_usable()`, add a first option "From shell variables" (value `""`).
  - The default is `LOADSIM_ENV`, else `last_choice()`, else the only environment, else none. A remembered name that is no longer listed is dropped (Review Focus 4).
  - On change, if `_jobs_for(old).running("scenario") + running("baseline")` is not empty, show a confirm checkbox before switching. Then set `st.session_state["env"]` and call `remember_choice()`.
  - Show the environment name, `host` and `instance_id` as captions; never passwords.
  - When nothing is selected and `shell_config_usable()` is False, every page except Environments renders only `st.info("Pick an environment in the sidebar, or add one on the Environments page.")`.
  - If `_config_for(env)` raises `EnvSecretError`, show the message, clear the selection, and `clear_cache()`.

- [ ] **Step 5: Implement `page_environments()`.**
  - The table lists name, description, host, instance id, region, DynamoDB, table prefix and last changed, from `list_environments()` plus `load_environment()`.
  - An admin lock comes first, using `gate_state("admin")`:
    - `"disabled"` → `st.warning`, and no forms.
    - `"locked"` → a password form, `check_ui_password("admin", ...)` with the 1.5 s sleep on failure, then `st.session_state["admin"] = True` and a `ui.admin_unlock` audit. A "Lock" button clears it.
    - `"open"` → the forms are shown directly.
  - The Add form has the fields name, description, host, port, instance id, region, admin user, admin password, app password, DynamoDB and table prefix.
  - The Edit form fills in everything except the two passwords, which are blank with the help text "leave blank to keep the current password".
  - Delete needs a confirm checkbox.
  - After saving, warn if `prefix_in_use(...)` is non-empty, and offer "Check connections", which runs `_jobs_for(name).spawn("Check connections", ["check"], kind="task")` and shows `live_log`.
  - Audit `env.create|update|delete` with the name only.

- [ ] **Step 6: Run the tests and confirm they pass**
  Run: `uv run pytest tests/test_ui_app.py -v`

- [ ] **Step 7: Manual smoke test.**
  - Run `uv run loadsim ui` with real AWS keys in the user's account. If no environment exists yet, ask the user before creating any AWS resources.
  - Check that the picker lists environments, Setup → Check connections succeeds, and the log file contains no passwords: `grep -c "<app password>" logs/*.log` gives 0. Have the user run that grep themselves, so that we never type the password.

- [ ] **Step 8: Checkpoint.** `uv run pytest -q` is green.

### Task 7: Deployment files and docs

**Files:**
- Modify: `deploy/ec2/instance-role-policy.json`
- Modify: `deploy/ec2/loadsim.env.example`
- Modify: `README.md` (sections "Web UI", "Simplest start", "Hosting the UI on EC2")
- Modify: `CLAUDE.md` (configuration section, architecture, environment variables)

- [ ] **Step 1: Update the policy.** Add statements:
  - `ListEnvironments`: `secretsmanager:ListSecrets` on `*`.
  - `ReadLoadsimSecrets`: `secretsmanager:GetSecretValue` and `DescribeSecret` on `arn:aws:secretsmanager:*:*:secret:dbops/loadsim/env/*` and `arn:aws:secretsmanager:*:*:secret:dbops/loadsim/ui-*`.
  - `ManageEnvironments`: `CreateSecret`, `PutSecretValue`, `UpdateSecret`, `TagResource`, `DeleteSecret` on `arn:aws:secretsmanager:*:*:secret:dbops/loadsim/env/*`.

- [ ] **Step 2: Validate it.** Run `python -m json.tool deploy/ec2/instance-role-policy.json > /dev/null`. Expected: exit 0.

- [ ] **Step 3: Update `loadsim.env.example`.** It becomes `LOADSIM_HOSTED=1` and `AWS_REGION=...`, with an optional `LOADSIM_SECRETS_REGION`. `RDS_HOST`, `ADMIN_PASSWORD`, `APP_PASSWORD` and `LOADSIM_UI_PASSWORD` are removed. `LOADSIM_CONFIG` stays as a comment for shell mode.

- [ ] **Step 4: Update the README.**
  - "Simplest start" becomes:
    1. Create `dbops/loadsim/ui` (an `aws secretsmanager create-secret` example with placeholder values).
    2. Create an environment, from the UI's Environments page or with a CLI example that includes `--tags Key=dbops:loadsim-env,Value=true`.
    3. Run `uv run loadsim ui`, pick the environment, and go to Setup → Create databases → Seed.
  - Keep the `setenv.sh` route as "Alternative: shell variables".
  - Document `loadsim --env <name> <command>`.

- [ ] **Step 5: Update CLAUDE.md.**
  - Describe environment mode in "Configuration and environment".
  - Put `environments.py` in the architecture section, and note that `get_config()` in the UI is per-session.
  - Replace `LOADSIM_UI_PASSWORD` with `LOADSIM_HOSTED` and the `dbops/loadsim/ui` secret.

- [ ] **Step 6: Check for leftovers.** Run `grep -rn "LOADSIM_UI_PASSWORD\|LOADSIM_REQUIRE_ADMIN" --include=*.py --include=*.md --include=*.example --include=*.service . | grep -v docs/superpowers`. Expected: no output.

- [ ] **Step 7: Final checkpoint.** `uv run pytest -q` is green.
