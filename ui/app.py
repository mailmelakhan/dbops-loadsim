"""Load simulator web UI.

    loadsim ui                      (or: streamlit run ui/app.py)

Pages: Health · Scenarios · Baseline · Data · Setup · Environments. The database
environment is picked in the sidebar from AWS Secrets Manager (loadsim.environments),
per browser session; secret values are never shown. Every operation runs as a
`loadsim` process in the background (output in logs/), tracked in the ops store,
so the same runs show up whether they were started here or from the terminal.
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # works even without `pip install -e .`

import pandas as pd  # noqa: E402
import streamlit as st

from loadsim import browse
from loadsim import environments as envs
from loadsim.environments import EnvSecretError
from loadsim.config import credentials_for, load_config
from loadsim.control import RunConflict
from loadsim.jobs import Job, JobManager
from loadsim.launcher import Launcher
from loadsim.observe import observe
from loadsim.scenarios import SCENARIOS
from loadsim.status import apply_access_keys, aws_identity, instances, parse_access_keys

st.set_page_config(page_title="Load simulator", page_icon="🗄️", layout="wide")

LOOK_FOR = {
    "cpu_spike": "Health → orders: one query takes ~90% of the time; CPU rises on the instance card within 2–3 min.",
    "storage_growth": "Active run shows storage_used_pct climbing (prefill → steady); storage % rises on the instance card.",
    "connection_storm": "Health → connections climb toward the maximum. A note that 90% can't be reached is expected.",
    "long_transaction": "Health → analytics: Longest transaction keeps climbing until the hold time ends.",
    "lock_contention": "Health → analytics: Blocked sessions ≈ sessions − hot rows (about 13 by default).",
    "ddb_scan_spike": "The run shows throttled climbing and access_path 'full Scan'; Health → DynamoDB: orders reads at "
                      "the capacity limit with read throttles. Apply the fix (Setup → Create customer index): once "
                      "ACTIVE, access_path becomes 'Query on index' and reads drop.",
    "ddb_write_throttle": "The run shows throttled climbing; Health → DynamoDB: events writes pinned at capacity "
                          "with write throttles.",
    "ddb_hot_key": "The run shows conflicts (and throttled) climbing; Health → DynamoDB: counters show transaction "
                   "conflicts.",
}


# --- shared services -------------------------------------------------------------

# Config, jobs and launcher are cached per environment name ("" = shell variables); each
# browser session picks its environment in the sidebar (st.session_state["env"]).

# Config and launcher are also keyed by the secret's fingerprint, so an edit made elsewhere (another
# UI, the AWS console) is picked up within the environment value cache's TTL. Jobs stay keyed by name.

@st.cache_resource
def _config_for(env: str, fingerprint: str = ""):
    return load_config(env=env)


def _config_now(env: str):
    return _config_for(env, envs.fingerprint(env))


@st.cache_resource
def _jobs_for(env: str) -> JobManager:
    return JobManager(_config_now(env).path, env=env or None)


@st.cache_resource
def _launcher_for(env: str, fingerprint: str = "") -> Launcher:
    return Launcher(_config_for(env, fingerprint), jobs=_jobs_for(env))


def current_env() -> str:
    return st.session_state.get("env", "")


def get_config():
    return _config_now(current_env())


def get_jobs() -> JobManager:
    return _jobs_for(current_env())


def get_launcher() -> Launcher:
    env = current_env()
    return _launcher_for(env, envs.fingerprint(env))


def forget_environment_caches() -> None:
    envs.clear_cache()
    _config_for.clear()
    _launcher_for.clear()
    shell_config_usable.clear()


@st.cache_data(ttl=30, show_spinner=False)
def shell_config_usable() -> bool:
    """True when the shell variables / LOADSIM_CONFIG describe usable databases (the old setenv.sh route)."""
    from urllib.parse import urlparse
    try:
        cfg = load_config(env="")
        if not cfg.postgres:
            return False
        for d in cfg.postgres:
            spec = cfg.db(d).credentials.get("sim_rw") or {}
            if spec.get("dsn"):
                if not urlparse(spec["dsn"]).hostname:    # ${RDS_HOST} unset
                    return False
            elif not credentials_for(cfg, d, "sim_rw").host:   # secret_id: must exist and be readable
                return False
        return True
    except Exception:
        return False


def env_ready() -> bool:
    return bool(current_env()) or shell_config_usable()


def audit(event: str, outcome: str = "ok", details: dict | None = None) -> None:
    try:
        get_launcher().control.audit(current_user(), event, outcome, details=details)
    except Exception:
        pass


@st.cache_data(ttl=60, show_spinner=False)
def cached_identity(_stamp: float) -> dict:
    return aws_identity(SimpleNamespace(region=envs.secrets_region()))


@st.cache_data(ttl=30, show_spinner=False)
def cached_instances(_stamp: float) -> list[dict]:
    return instances(get_config())


def current_user() -> str:
    if st.session_state.get("user"):
        return st.session_state["user"]
    headers = getattr(st.context, "headers", {}) or {}
    return (headers.get("X-Amzn-Oidc-Identity") or headers.get("x-amzn-oidc-identity")
            or os.environ.get("USERNAME") or os.environ.get("USER") or "local-user")


def login_gate() -> bool:
    """Shared-password sign-in. The password is the signin_password in the dbops/loadsim/ui secret;
    hosted (LOADSIM_HOSTED=1) without that secret, nobody can sign in."""
    if st.session_state.get("authed"):
        return True
    state = envs.gate_state("signin")
    if state == "open":
        return True
    st.title("🗄️ Load simulator")
    if state == "disabled":
        st.error(f"This UI is not configured: ask an admin to create the {envs.UI_SECRET_ID} secret "
                 "with a signin_password.")
        return False
    st.caption("DB Ops Agent prototype · sign in to continue")
    with st.form("login"):
        name = st.text_input("Your name", help="Shown in the run history next to what you start or stop")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            if name.strip() and envs.check_ui_password("signin", password):
                st.session_state.update(authed=True, user=name.strip()[:60])
                audit("ui.sign_in")
                st.rerun()
            time.sleep(1.5)   # slows down password guessing
            st.error("Enter your name and the correct password.")
    return False


def age(ts) -> str:
    if not ts:
        return "–"
    s = int((datetime.now(timezone.utc) - ts).total_seconds())
    return f"{s}s" if s < 120 else f"{s // 60} min"


def show_log(job: Job, height: int = 320) -> None:
    text = job.tail()
    st.code(text[-15000:] or "(no output yet)", language=None, height=height)


def live_log(job: Job, key: str) -> None:
    """Log that refreshes every 2 s while the job runs."""
    @st.fragment(run_every=2 if job.running else None)
    def _inner():
        st.caption(f"{job.label} · {job.status} · started {time.strftime('%H:%M:%S', time.localtime(job.started_at))}"
                   f" · log file {job.log_path.name}")
        show_log(job)
    _inner()


def stamp() -> float:
    return st.session_state.get("aws_stamp", 0.0)


# --- sidebar ---------------------------------------------------------------------

def sidebar() -> str:
    st.sidebar.title("🗄️ Load simulator")
    if st.session_state.get("authed"):
        c1, c2 = st.sidebar.columns([3, 2])
        c1.caption(f"Signed in as **{st.session_state['user']}**")
        if c2.button("Sign out"):
            st.session_state.clear()
            st.rerun()
    page = st.sidebar.radio("Page", list(PAGES), label_visibility="collapsed")
    st.sidebar.divider()

    ident = cached_identity(stamp())
    if ident["ok"]:
        st.sidebar.success(f"AWS: signed in\n\n{ident['arn'].split('/')[-1]}")
    else:
        st.sidebar.error(f"AWS: {ident.get('hint') or ident['error']}")
    with st.sidebar.expander("Paste AWS access keys", expanded=not ident["ok"]):
        st.caption("Access portal → Access keys → any tab → copy Option 1, paste here. "
                   "Applies to every operation started from now on.")
        with st.form("keys", clear_on_submit=True):
            text = st.text_area("Access keys block", height=120, label_visibility="collapsed")
            if st.form_submit_button("Use these keys"):
                try:
                    apply_access_keys(parse_access_keys(text))
                    st.session_state["aws_stamp"] = time.time()
                    st.session_state["keys_msg"] = True
                    cached_identity.clear()
                    cached_instances.clear()
                    st.rerun()
                except ValueError as exc:
                    st.error(f"{exc}. Copy the whole Option 1 block, including the lines with "
                             "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY.")
        if st.session_state.pop("keys_msg", False):
            if ident["ok"]:
                st.success("New keys are in use.")
            else:
                st.error("Those keys didn't work either. Copy a fresh Option 1 block from the access portal.")

    environment_picker()
    if not env_ready():
        return page
    try:
        cfg = get_config()
        launcher = get_launcher()
    except EnvSecretError as exc:
        st.sidebar.error(str(exc))
        st.session_state["env"] = ""
        forget_environment_caches()
        return page
    if launcher.has_ops_store:
        st.sidebar.caption("Ops store: connected")
    else:
        st.sidebar.warning("Ops store not set up: Start/Stop is disabled. Open **Setup**.")
    try:
        host = credentials_for(cfg, cfg.postgres[0], "sim_rw").host
    except Exception:
        host = "?"
    where = f"Environment: `{cfg.env_name}`" if cfg.env_name else f"Environment: from shell variables (`{cfg.path.name}`)"
    instance = cfg.db(cfg.postgres[0]).instance_id if cfg.postgres else "?"
    st.sidebar.caption(f"{where}\n\nDatabase host: `{host}`\n\nRDS instance: `{instance}`")
    return page


def environment_picker() -> None:
    """Sidebar dropdown of the environments in Secrets Manager (names and descriptions only)."""
    try:
        listed, problem = envs.list_environments(), None
    except EnvSecretError as exc:
        listed, problem = [], str(exc)
    names = [e["name"] for e in listed]
    desc = {e["name"]: e["description"] for e in listed}
    if "env" not in st.session_state:             # first visit in this browser session
        single = names[0] if len(names) == 1 else None
        st.session_state["env"] = next((c for c in (os.environ.get("LOADSIM_ENV"), envs.last_choice(), single)
                                        if c and c in names), "")
    cur = current_env()
    if cur and cur not in names and not problem:   # deleted (e.g. by another admin)
        st.sidebar.warning(f"Environment `{cur}` no longer exists.")
        if envs.last_choice() == cur:
            envs.remember_choice(None)
        st.session_state["env"] = cur = ""
        forget_environment_caches()
    if problem:
        st.sidebar.warning(problem)
    options = ([""] if shell_config_usable() else []) + names
    if cur and cur not in options:
        options.append(cur)
    if not options:
        st.sidebar.info("No environments yet: add one on the **Environments** page.")
        return
    chosen = st.sidebar.selectbox(
        "Environment", options, index=options.index(cur) if cur in options else None,
        placeholder="Pick an environment",
        format_func=lambda n: "From shell variables" if n == "" else (f"{n} — {desc[n]}" if desc.get(n) else n))
    if chosen is None or chosen == cur:
        return
    running = _jobs_for(cur).running("scenario") + _jobs_for(cur).running("baseline")
    if running and not st.sidebar.checkbox(
            f"{len(running)} run(s) started here are still going in `{cur or 'shell variables'}`; they keep "
            "running there. Switch anyway?"):
        return
    st.session_state["env"] = chosen
    envs.remember_choice(chosen or None)
    st.rerun()


# --- Health ----------------------------------------------------------------------

def page_health() -> None:
    cfg = get_config()
    st.header("Health")
    c1, c2 = st.columns([4, 1])
    c1.caption("What the database looks like right now: the same numbers as `loadsim observe`, "
               "plus the RDS instance from CloudWatch (1–3 minutes behind).")
    auto = c2.toggle("Auto-refresh (15 s)", value=False)

    @st.fragment(run_every=15 if auto else None)
    def body():
        if st.button("Refresh now"):
            cached_instances.clear()
        ident = cached_identity(stamp())
        if ident["ok"]:
            for inst in cached_instances(stamp()):
                with st.container(border=True):
                    st.subheader(f"RDS instance: {inst['instance']}")
                    if inst.get("error"):
                        st.warning(inst["error"])
                        continue
                    m = st.columns(5)
                    m[0].metric("Status", inst["status"])
                    m[1].metric("CPU", f"{inst['cpu_pct']}%" if inst["cpu_pct"] is not None else "–")
                    m[2].metric("Storage used", f"{inst['storage_used_pct']}%" if inst["storage_used_pct"] is not None
                                else "–", help=f"of {inst['allocated_gb']} GB")
                    m[3].metric("Connections", inst["connections"] if inst["connections"] is not None else "–")
                    m[4].metric("Safety tag", "present" if inst["tagged"] else "MISSING")
        else:
            st.info("Paste AWS access keys in the sidebar to see the RDS instance (CPU, storage).")

        active = get_launcher().control.active_runs() if get_launcher().has_ops_store else []
        running = [f"**{r['scenario']}** on {r['db']}" for r in active]
        st.markdown("Running now: " + (", ".join(running) if running else "nothing"))

        for db in cfg.dynamo:
            ddb_health(db)
        for db in cfg.postgres:
            with st.container(border=True):
                st.subheader(f"{db} · PostgreSQL")
                try:
                    o = observe(cfg, db)
                except Exception as exc:
                    st.error(f"Can't reach {db}: {str(exc).strip().splitlines()[0]}")
                    continue
                m = st.columns(4)
                m[0].metric("Connections", f"{o['connections']} / {o['max_connections']}",
                            help=f"{o['connections_pct']}% of the maximum · {o['idle']} idle")
                m[1].metric("Longest transaction", f"{o['longest_txn_s']} s")
                m[2].metric("Blocked sessions", o["blocked_sessions"])
                m[3].metric("Database size", f"{o['db_bytes'] / 2**20:,.0f} MB")
                if isinstance(o["top_statements"], list) and o["top_statements"]:
                    st.caption("Top queries by share of total time")
                    st.dataframe(pd.DataFrame(o["top_statements"]).rename(columns={
                        "pct": "% of time", "calls": "calls", "mean_ms": "avg ms", "query": "query"}),
                        hide_index=True, width="stretch")
    body()


@st.cache_data(ttl=15, show_spinner=False)
def cached_ddb(db: str, _stamp: float) -> dict:
    from loadsim.ddb.observe import observe_ddb
    return observe_ddb(get_config(), db)


def ddb_health(db: str) -> None:
    with st.container(border=True):
        st.subheader(f"{db} · DynamoDB")
        try:
            o = cached_ddb(db, stamp())
        except Exception as exc:
            st.error(f"Can't reach DynamoDB for {db}: {str(exc).strip().splitlines()[0]}")
            return
        rows = []
        for t in o["tables"]:
            if t["status"] == "MISSING":
                rows.append({"table": t["name"], "status": "MISSING: run Seed"})
                continue
            m = t.get("metrics") or {}
            rows.append({"table": t["name"], "status": t["status"], "mode": t["mode"],
                         "capacity R/W": f"{t['rcu']}/{t['wcu']}",
                         "reads/s": m.get("ConsumedReadCapacityUnits"), "writes/s": m.get("ConsumedWriteCapacityUnits"),
                         "read throttles": m.get("ReadThrottleEvents"), "write throttles": m.get("WriteThrottleEvents"),
                         "txn conflicts": m.get("TransactionConflict"), "items (approx.)": t["items_approx"],
                         "index": t["indexes"]})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        errs = {t.get("metrics_error") for t in o["tables"] if t.get("metrics_error")}
        st.caption("Load columns are CloudWatch's last minute (about 1 minute behind); throttles and conflicts are "
                   "counts in that minute. Item counts are refreshed by AWS only every ~6 hours."
                   + (f" Metrics unavailable: {next(iter(errs))}" if errs else ""))


# --- Scenarios -------------------------------------------------------------------

def page_scenarios() -> None:
    cfg, launcher = get_config(), get_launcher()
    st.header("Scenarios")
    st.caption("Cause one problem on one database for a set time. Only one scenario per database at a time.")
    if not launcher.has_ops_store:
        st.warning("Set up the ops store on the **Setup** page first; it tracks runs and Stop requests.")

    c1, c2 = st.columns(2)
    engine_label = {"postgres": "PostgreSQL", "dynamodb": "DynamoDB"}
    available = [s for s, c in SCENARIOS.items() if any(dc.profile in c.profiles for dc in cfg.databases.values())]
    scenario = c1.selectbox("Scenario", available,
                            format_func=lambda s: f"[{engine_label[SCENARIOS[s].engine]}] {s} — "
                                                  f"{SCENARIOS[s].description}")
    cls = SCENARIOS[scenario]
    dbs = [d for d, dc in cfg.databases.items() if dc.profile in cls.profiles]
    default_db = cls.default_db(cfg)
    db = c2.selectbox("Target database", dbs, index=dbs.index(default_db) if default_db in dbs else 0)
    st.info(f"**What to look for:** {LOOK_FOR.get(scenario, cls.expected_alarm)}")

    with st.form(f"start-{scenario}"):
        duration = st.number_input("Duration (minutes)", 1.0, float(cfg.guard.get("max_duration_minutes", 60)),
                                   float(cfg.guard.get("default_duration_minutes", 20)), step=1.0)
        defaults = cls.resolve_params(cfg, {})
        params = {}
        cols = st.columns(3)
        shown = [(n, p) for n, p in cls.PARAMS.items() if not (n == "local_allocated_gb" and not cfg.local_mode)]
        for i, (name, p) in enumerate(shown):
            col = cols[i % 3]
            if p.type is bool:
                params[name] = col.checkbox(name, defaults[name], help=p.help)
            elif p.choices:
                params[name] = col.selectbox(name, p.choices, p.choices.index(defaults[name]), help=p.help)
            else:
                params[name] = col.number_input(name, min_value=p.type(p.min), max_value=p.type(p.max),
                                                value=p.type(defaults[name]), step=p.type(1), help=p.help)
        if st.form_submit_button("▶ Start scenario", type="primary", disabled=not launcher.has_ops_store):
            try:
                run_id = launcher.start(scenario, db, params, duration, current_user())
                st.success(f"Started {scenario} on {db} (run {run_id[:8]}). It appears below in a few seconds.")
            except RunConflict as exc:
                st.error(f"{exc}. Stop it first.")
            except Exception as exc:
                st.error(f"Could not start: {exc}")

    runs_panel()


@st.fragment(run_every=5)
def runs_panel() -> None:
    launcher = get_launcher()
    if not launcher.has_ops_store:
        return
    ctl = launcher.control
    ctl.expire_stale(int(get_config().guard.get("heartbeat_stale_seconds", 120)))
    st.subheader("Running")
    active = [r for r in ctl.active_runs() if r["scenario"] != "baseline"]
    if not active:
        st.caption("No scenario running.")
    for r in active:
        s = r.get("stats") or {}
        with st.container(border=True):
            c1, c2 = st.columns([6, 1])
            left = ""
            if r.get("deadline"):
                mins = max(0, int((r["deadline"] - datetime.now(timezone.utc)).total_seconds() // 60))
                left = f" · {mins} min left"
            c1.markdown(f"**{r['scenario']}** on **{r['db']}** · {r['status']}{left} · started by "
                        f"{r['requested_by']} · last heartbeat {age(r.get('heartbeat_at'))} ago")
            keys = ("ops_per_sec", "open_sessions", "p95_ms", "access_path", "throttled", "conflicts",
                    "capacity_used_per_sec", "target_writes_per_sec", "storage_used_pct", "phase", "written_mb",
                    "current_pct", "held", "txn_age_s", "errors_total", "last_error")
            shown = {k: s[k] for k in keys if s.get(k) not in (None, "")}
            if shown:
                c1.dataframe(pd.DataFrame([shown]), hide_index=True, width="stretch")
            if c2.button("■ Stop", key=f"stop-{r['run_id']}", disabled=r["status"] == "stopping"):
                launcher.stop(str(r["run_id"]), current_user())
                st.rerun(scope="fragment")
            job = launcher.jobs.for_run(str(r["run_id"]))
            if job:
                with st.expander("Output"):
                    show_log(job, height=240)

    st.subheader("Recent runs")
    rows = [{"run": str(r["run_id"])[:8], "scenario": r["scenario"], "database": r["db"], "status": r["status"],
             "by": r["requested_by"], "started": r.get("started_at"), "ended": r.get("ended_at"),
             "result": r.get("message")}
            for r in ctl.recent_runs(20) if r["scenario"] != "baseline"]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No runs yet.")


# --- Baseline --------------------------------------------------------------------

def page_baseline() -> None:
    cfg, launcher = get_config(), get_launcher()
    st.header("Baseline")
    st.caption("Normal app traffic on every database: inserts, updates and lookups a few times per second, "
               "busier in the afternoon. Leave it running so the monitoring has a normal pattern to compare with.")
    if not launcher.has_ops_store:
        st.warning("Set up the ops store on the **Setup** page first.")
        return
    rates = cfg.section("baseline").get("ops_per_sec") or {}
    st.caption("Configured average rates: " + ", ".join(f"{d} {v}/s" for d, v in rates.items()))

    @st.fragment(run_every=5)
    def body():
        run = launcher.baseline_run()
        starting = launcher.jobs.running("baseline")
        c1, c2 = st.columns([5, 1])
        if run:
            c1.success(f"Running · {run['status']} · started by {run['requested_by']} · "
                       f"last heartbeat {age(run.get('heartbeat_at'))} ago")
            if c2.button("■ Stop baseline", disabled=run["status"] == "stopping"):
                launcher.stop_baseline(current_user())
                st.rerun(scope="fragment")
            stats = run.get("stats") or {}
            rows = [{"database": db, "ops/s": s.get("ops_per_sec"), "total ops": s.get("ops_total"),
                     "p95 ms": s.get("p95_ms"), "errors": s.get("errors_total"), "last error": s.get("last_error")}
                    for db, s in stats.items() if isinstance(s, dict)]
            if rows:
                st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        elif starting:
            c1.info("Starting… (checking the databases and the safety tag)")
            if c2.button("■ Cancel"):
                launcher.stop_baseline(current_user(), force_after_s=1)
        else:
            c1.info("Not running.")
            if c2.button("▶ Start baseline", type="primary"):
                try:
                    launcher.start_baseline(current_user())
                except Exception as exc:
                    st.error(str(exc))
                st.rerun(scope="fragment")
        jobs = launcher.jobs.list("baseline")
        if jobs:
            with st.expander("Output of the latest baseline started here", expanded=not run):
                show_log(jobs[0], height=260)
    body()


# --- Data ------------------------------------------------------------------------

def page_data() -> None:
    cfg = get_config()
    st.header("Data")
    st.caption("Look at the tables and rows. Read-only: nothing here can change the data.")
    db = st.selectbox("Database", list(cfg.databases),
                      format_func=lambda d: f"{d} ({'DynamoDB' if cfg.db(d).is_dynamodb else 'PostgreSQL'})")
    if cfg.db(db).is_dynamodb:
        ddb_data(db)
        return
    try:
        tables = browse.list_tables(cfg, db)
    except Exception as exc:
        st.error(f"Can't read {db}: {str(exc).strip().splitlines()[0]}")
        return
    if not tables:
        st.info("No tables yet. Run **Seed** on the Setup page.")
        return
    st.dataframe(pd.DataFrame(tables).rename(columns={"approx_rows": "rows (approx.)", "size_mb": "size MB"}),
                 hide_index=True, width="stretch")

    c1, c2, c3 = st.columns([3, 1, 1])
    table = c1.selectbox("Table", [t["table"] for t in tables])
    limit = c2.number_input("Rows", 10, 500, 50, step=10)
    if c3.button("Exact row count"):
        with st.spinner("Counting…"):
            st.session_state["count"] = (db, table, browse.exact_count(cfg, db, table))
    cnt = st.session_state.get("count")
    if cnt and cnt[:2] == (db, table):
        st.caption(f"{table}: exactly {cnt[2]:,} rows")
    try:
        cols, rows = browse.preview(cfg, db, table, int(limit))
        st.caption(f"Newest {len(rows)} rows of {table}")
        st.dataframe(pd.DataFrame(rows, columns=cols), hide_index=True, width="stretch")
    except Exception as exc:
        st.warning(f"Can't show {table}: {str(exc).strip().splitlines()[0]}")

    st.subheader("Run your own query")
    examples = {
        "orders": "SELECT * FROM customer_orders WHERE customer_id = 42",
        "billing": "SELECT status, count(*), sum(total) FROM invoices GROUP BY status",
        "analytics": "SELECT day, metric, value FROM daily_rollups ORDER BY day DESC, metric LIMIT 20",
    }
    with st.form(f"query-{db}"):
        q = st.text_area("SQL (read-only)", value=examples.get(cfg.db(db).profile, "SELECT 1"), height=110)
        if st.form_submit_button("Run query"):
            try:
                t0 = time.time()
                cols, rows, cut = browse.run_query(cfg, db, q)
                st.caption(f"{len(rows)} rows in {time.time() - t0:.2f} s" + (" (first 500 shown)" if cut else ""))
                st.dataframe(pd.DataFrame(rows, columns=cols), hide_index=True, width="stretch")
            except Exception as exc:
                st.error(str(exc).strip().splitlines()[0])


def ddb_data(db: str) -> None:
    from loadsim.ddb import browse as dbrowse

    cfg = get_config()
    try:
        tables = dbrowse.list_tables(cfg, db)
    except Exception as exc:
        st.error(f"Can't read DynamoDB for {db}: {str(exc).strip().splitlines()[0]}")
        return
    st.dataframe(pd.DataFrame(tables), hide_index=True, width="stretch")
    if any(t["status"] == "MISSING" for t in tables):
        st.info("Some tables are missing. Run **Seed** for this target on the Setup page.")
        return
    c1, c2 = st.columns([3, 1])
    table = c1.selectbox("Table", [t["table"] for t in tables])
    limit = c2.number_input("Items", 10, 200, 50, step=10, help="A small Scan: costs about 1 read unit per 8 KB")
    try:
        items = dbrowse.preview(cfg, db, table, int(limit))
        st.caption(f"{len(items)} items from {table} (DynamoDB has no order; these are the first the Scan returned)")
        st.dataframe(pd.DataFrame(items), hide_index=True, width="stretch")
    except Exception as exc:
        st.warning(f"Can't show {table}: {str(exc).strip().splitlines()[0]}")

    st.subheader("Look up by key")
    from loadsim.ddb.admin import KEYS
    c1, c2 = st.columns(2)
    with c1.form(f"get-{db}"):
        t = st.selectbox("Table", list(KEYS), key="get_table")
        key = st.text_input(f"Key value ({', '.join(f'{k}: {v}' for k, v in KEYS.items())})", "O00000042")
        if st.form_submit_button("Get item"):
            try:
                item = dbrowse.get_item(cfg, db, t, key.strip())
                if item:
                    st.json(item)
                else:
                    st.info("No item with that key.")
            except Exception as exc:
                st.error(str(exc).strip().splitlines()[0])
    with c2.form(f"cust-{db}"):
        cust = st.text_input("Orders for customer", "C000042")
        if st.form_submit_button("Find orders"):
            try:
                items, how = dbrowse.orders_for_customer(cfg, db, cust.strip())
                st.caption(how)
                if items:
                    st.dataframe(pd.DataFrame(items), hide_index=True, width="stretch")
            except Exception as exc:
                st.error(str(exc).strip().splitlines()[0])


# --- Setup -----------------------------------------------------------------------

def page_setup() -> None:
    cfg, jobs = get_config(), get_jobs()
    st.header("Setup and maintenance")
    st.caption("Each button runs the matching `loadsim` command in the background; its output appears below.")
    busy = jobs.running("task")
    if busy:
        st.info(f"Running: **{busy[0].label}**. Other setup tasks wait until it finishes.")

    def task(label: str, args: list[str]):
        jobs.spawn(label, args, kind="task")
        st.rerun()

    st.subheader("1 · Prepare")
    c = st.columns(3)
    if c[0].button("Check connections", disabled=bool(busy), width="stretch",
                   help="loadsim check: every database login, the safety tag and the ops store"):
        task("Check connections", ["check"])
    if c[1].button("Create Postgres databases", disabled=bool(busy), width="stretch",
                   help="loadsim create-dbs: the empty orders, billing and analytics databases "
                        "(DynamoDB tables are created by Seed)"):
        task("Create databases", ["create-dbs"])
    if c[2].button("Set up ops store", disabled=bool(busy), width="stretch",
                   help="loadsim init-ops-store: run history and Start/Stop for this UI"):
        task("Set up ops store", ["init-ops-store"])
    if not get_launcher().has_ops_store:
        if st.button("I've set up the ops store: reconnect"):
            _launcher_for.clear()
            st.rerun()

    st.subheader("2 · Fill with data")
    with st.form("seed"):
        dbs = st.multiselect("Databases", list(cfg.databases), default=list(cfg.databases))
        force = st.checkbox("Start over: empty the tables and fill them again (--force)")
        roles_only = st.checkbox("Only re-create users and passwords (--roles-only)")
        if st.form_submit_button("Seed", disabled=bool(busy)):
            args = ["seed"] + [x for d in dbs for x in ("--db", d)]
            if force:
                args.append("--force")
            if roles_only:
                args.append("--roles-only")
            task("Seed " + ", ".join(dbs) + (" (force)" if force else ""), args)

    if cfg.dynamo:
        st.subheader("DynamoDB: the agent's fix")
        st.caption("ddb_scan_spike looks up a customer's orders with full-table Scans. The fix is a secondary index "
                   "on customer_id; once it is ACTIVE (a few minutes) the running scenario switches to Query.")
        c = st.columns(2)
        if c[0].button("Create customer index", disabled=bool(busy), width="stretch"):
            task("Create DynamoDB customer index", ["ddb-index", "create", "--user", current_user()])
        if c[1].button("Remove customer index", disabled=bool(busy), width="stretch"):
            task("Remove DynamoDB customer index", ["ddb-index", "drop", "--user", current_user()])

    st.subheader("3 · Clean up")
    st.caption("Ends leftover scenario sessions, drops demo indexes, empties filler data and resets query statistics. "
               "The seeded data stays.")
    c = st.columns(2)
    if c[0].button("Preview reset (dry run)", disabled=bool(busy), width="stretch"):
        task("Reset (dry run)", ["reset", "--dry-run"])
    confirm = c[1].checkbox("Yes, really reset")
    if c[1].button("Reset", disabled=bool(busy) or not confirm, width="stretch"):
        task("Reset", ["reset"])
    if cfg.dynamo:
        c = st.columns(2)
        c[0].caption("Delete the DynamoDB tables and their data to stop their cost. Seed creates them again.")
        sure = c[1].checkbox("Yes, delete the DynamoDB tables")
        if c[1].button("Delete DynamoDB tables", disabled=bool(busy) or not sure, width="stretch"):
            task("Delete DynamoDB tables", ["teardown", "--yes"] + [x for d in cfg.dynamo for x in ("--db", d)])

    st.subheader("Output")
    all_tasks = jobs.list("task")
    if not all_tasks:
        st.caption("Nothing run yet.")
        return
    labels = {j.id: f"{time.strftime('%H:%M:%S', time.localtime(j.started_at))} · {j.label} · {j.status}"
              for j in all_tasks}
    chosen = st.selectbox("Task", list(labels), format_func=labels.get, label_visibility="collapsed")
    live_log(jobs.jobs[chosen], key=chosen)


# --- Environments ----------------------------------------------------------------

def admin_unlocked() -> bool:
    """Editing environments needs the admin_password from the dbops/loadsim/ui secret, when one is set."""
    state = envs.gate_state("admin")
    if state == "disabled":
        st.warning(f"Editing is disabled: this hosted UI has no admin password ({envs.UI_SECRET_ID} secret).")
        return False
    if state == "open":
        return True
    if st.session_state.get("admin"):
        if st.button("Lock editing"):
            st.session_state.pop("admin", None)
            st.rerun()
        return True
    with st.form("admin-unlock"):
        pw = st.text_input("Admin password", type="password", key="admin-pw")
        if st.form_submit_button("Unlock editing"):
            if envs.check_ui_password("admin", pw):
                st.session_state["admin"] = True
                audit("ui.admin_unlock")
                st.rerun()
            time.sleep(1.5)
            audit("ui.admin_unlock", "failed")
            st.error("Wrong admin password.")
    return False


def _env_fields(prefix: str, v: dict | None) -> dict:
    """Form fields for an environment. Passwords are never pre-filled."""
    v = v or {}
    keep = "Leave blank to keep the current password." if v else None
    c = st.columns(2)
    out = {
        "host": c[0].text_input("Host (RDS endpoint)", v.get("host", ""), key=f"{prefix}-host"),
        "port": int(c[1].number_input("Port", 1, 65535, int(v.get("port", 5432)), key=f"{prefix}-port")),
        "instance_id": c[0].text_input("RDS instance id", v.get("instance_id", ""), key=f"{prefix}-iid"),
        "region": c[1].text_input("AWS region", v.get("region") or envs.secrets_region(), key=f"{prefix}-region"),
        "admin_user": c[0].text_input("Admin user", v.get("admin_user", "postgres"), key=f"{prefix}-auser"),
        "admin_password": c[1].text_input("Admin password", "", type="password", key=f"{prefix}-apw", help=keep),
        "app_password": c[0].text_input("App password (sim_rw, agent_ro, agent_rw)", "", type="password",
                                        key=f"{prefix}-ppw", help=keep or "Seed gives the three app users this password."),
        "table_prefix": c[1].text_input("DynamoDB table prefix", v.get("table_prefix", "loadsim-"), key=f"{prefix}-tp"),
    }
    out["dynamodb"] = st.checkbox("Also use DynamoDB (tables with the prefix above)", bool(v.get("dynamodb")),
                                  key=f"{prefix}-ddb")
    return out


def _save_environment(name: str, values: dict, description: str, create: bool) -> None:
    try:
        envs.save_environment(name, values, description, create=create)
    except EnvSecretError as exc:
        st.error(str(exc))
        return
    forget_environment_caches()
    audit(f"env.{'create' if create else 'update'}", details={"env": name})
    msg = f"Saved environment `{name}`."
    if values.get("dynamodb"):
        others = envs.prefix_in_use(values.get("table_prefix") or "loadsim-", except_name=name)
        if others:
            msg += (f" Warning: {', '.join(others)} use the same DynamoDB table prefix, so they share tables "
                    "(seed --force, reset and teardown affect both).")
    st.session_state["env_msg"] = msg
    st.session_state["env_saved"] = name
    st.rerun()


def page_environments() -> None:
    st.header("Environments")
    st.caption(f"Each environment is one AWS Secrets Manager secret ({envs.ENV_PREFIX}<name>, tagged "
               f"{envs.ENV_TAG[0]}={envs.ENV_TAG[1]}) holding the connection details for one RDS instance. "
               "Passwords stay in Secrets Manager and are never shown here.")
    try:
        listed = envs.list_environments()
    except EnvSecretError as exc:
        st.warning(str(exc))
        return
    rows, values = [], {}
    for e in listed:
        try:
            v = values[e["name"]] = envs.load_environment(e["name"])
            rows.append({"name": e["name"], "description": e["description"], "host": v["host"], "port": v["port"],
                         "instance id": v["instance_id"], "region": v["region"],
                         "DynamoDB": f"on ({v['table_prefix']}*)" if v["dynamodb"] else "off",
                         "last changed": (e["last_changed"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                                          if e["last_changed"] else "")})
        except EnvSecretError as exc:
            rows.append({"name": e["name"], "description": e["description"], "host": f"problem: {exc}"})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.info("No environments yet. Add one below (or create the secret with the AWS CLI; see the README).")
    if msg := st.session_state.pop("env_msg", None):
        (st.warning if "Warning" in msg else st.success)(msg)
    saved = st.session_state.get("env_saved")
    if saved:
        if st.button(f"Check connections for `{saved}`"):
            job = _jobs_for(saved).spawn(f"Check connections ({saved})", ["check"], kind="task")
            st.session_state["env_check_job"] = (saved, job.id)
        if st.session_state.get("env_check_job"):
            env_name, job_id = st.session_state["env_check_job"]
            job = _jobs_for(env_name).jobs.get(job_id)
            if job:
                live_log(job, key=job_id)

    if not admin_unlocked():
        return
    add, edit, delete = st.tabs(["Add", "Edit", "Delete"])
    with add, st.form("env-add", clear_on_submit=False):
        name = st.text_input("Name", key="add-name", help="Letters, digits, '-' and '_'; becomes "
                             f"{envs.ENV_PREFIX}<name>")
        description = st.text_input("Description (shown in the dropdown)", key="add-desc")
        fields = _env_fields("add", None)
        if st.form_submit_button("Create environment", type="primary"):
            _save_environment(name.strip(), fields, description.strip(), create=True)
    names = [e["name"] for e in listed]
    if not names:
        return
    with edit:
        target = st.selectbox("Environment to edit", names, key="edit-target")
        with st.form(f"env-edit-{target}"):
            current_desc = next((e["description"] for e in listed if e["name"] == target), "")
            description = st.text_input("Description", current_desc, key=f"edit-desc-{target}")
            fields = _env_fields(f"edit-{target}", values.get(target) or {})
            if st.form_submit_button("Save changes", type="primary"):
                _save_environment(target, fields, description.strip(), create=False)
    with delete:
        target = st.selectbox("Environment to delete", names, key="del-target")
        st.caption("The secret is scheduled for deletion with a 7-day recovery window (restorable in the AWS console).")
        sure = st.checkbox(f"Yes, delete `{target}`", key=f"del-sure-{target}")
        if st.button("Delete environment", disabled=not sure, key="del-btn"):
            try:
                envs.delete_environment(target)
            except EnvSecretError as exc:
                st.error(str(exc))
                return
            audit("env.delete", details={"env": target})
            if current_env() == target:
                st.session_state["env"] = ""
            if envs.last_choice() == target:
                envs.remember_choice(None)
            forget_environment_caches()
            st.session_state["env_msg"] = f"Deleted environment `{target}`."
            st.rerun()


PAGES = {"Health": page_health, "Scenarios": page_scenarios, "Baseline": page_baseline,
         "Data": page_data, "Setup": page_setup, "Environments": page_environments}

if __name__ == "__main__" and login_gate():
    chosen_page = sidebar()
    if chosen_page != "Environments" and not env_ready():
        st.info("Pick an environment in the sidebar, or add one on the Environments page.")
    else:
        PAGES[chosen_page]()
