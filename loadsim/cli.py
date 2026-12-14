"""loadsim command line.

  loadsim seed [--db orders-db] [--force]        create schema, roles, seed data (admin)
  loadsim init-ops-store                         create sim_runs / audit_log tables
  loadsim baseline [--db ...]                    run the 24/7 baseline workload
  loadsim run cpu_spike --db orders-db --duration 15 --set sessions_max=30
  loadsim run --run-id <uuid>                    run a scenario requested from the UI (ECS entry point)
  loadsim stop <run-id>                          request a stop via the ops store
  loadsim status                                 active and recent runs
  loadsim observe [--db ...] [--watch 10]        what the probe / alarms would see now
  loadsim reset [--db ...] [--dry-run] [--delete-scrub-instances]
  loadsim prune [--db ...] [--keep-days 7] [--dry-run]   delete baseline rows older than N days (admin)
  loadsim scenarios                              list scenarios and their parameters
  loadsim check | create-dbs | ui                 test connections · create Postgres DBs · web UI
  loadsim ddb-index create|drop [--db orders-ddb] the DynamoDB customer index (the agent's fix)
  loadsim teardown --db orders-ddb --yes          delete the DynamoDB tables

seed, check, observe, baseline and reset cover DynamoDB targets too (engine: dynamodb in the config).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from .config import load_config


def _kv(items: list[str] | None) -> dict:
    out = {}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"--set expects key=value, got {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="loadsim", description="DB Ops Agent load simulator")
    ap.add_argument("--config", help="path to loadsim.yaml (or LOADSIM_CONFIG)")
    ap.add_argument("--env", help="Secrets Manager environment name (or LOADSIM_ENV); replaces --config")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="test that every database and user can connect")
    p = sub.add_parser("create-dbs", help="create the empty databases on the server (admin)")
    p.add_argument("--db", action="append")
    p = sub.add_parser("seed"); p.add_argument("--db", action="append")
    p.add_argument("--force", action="store_true", help="truncate and reseed data")
    p.add_argument("--roles-only", action="store_true")
    sub.add_parser("init-ops-store")
    p = sub.add_parser("baseline"); p.add_argument("--db", action="append")
    p = sub.add_parser("run"); p.add_argument("scenario", nargs="?")
    p.add_argument("--db"); p.add_argument("--duration", type=float, help="minutes")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="scenario parameter")
    p.add_argument("--run-id"); p.add_argument("--user", default="cli")
    p = sub.add_parser("stop"); p.add_argument("run_id"); p.add_argument("--user", default="cli")
    sub.add_parser("status")
    p = sub.add_parser("observe"); p.add_argument("--db", action="append")
    p.add_argument("--watch", type=float, help="refresh every N seconds"); p.add_argument("--role", default="agent_ro")
    p = sub.add_parser("reset"); p.add_argument("--db", action="append")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--stop-baseline", action="store_true")
    p.add_argument("--delete-scrub-instances", action="store_true")
    p = sub.add_parser("prune", help="keep test databases at seeded size: delete old baseline rows (admin)")
    p.add_argument("--db", action="append"); p.add_argument("--keep-days", type=int)
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("scenarios")
    p = sub.add_parser("ddb-index", help="add or remove the DynamoDB customer index (the agent's fix)")
    p.add_argument("action", choices=["create", "drop"]); p.add_argument("--db", action="append")
    p.add_argument("--user", default="cli")
    p = sub.add_parser("teardown", help="delete the DynamoDB tables (stops their cost)")
    p.add_argument("--db", action="append"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("ui", help="open the web UI in your browser")
    p.add_argument("--port", type=int, default=8501)

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("botocore").setLevel(logging.WARNING)
    from .environments import EnvSecretError
    try:
        # The UI picks environments itself: don't fetch a (possibly stale) LOADSIM_ENV just to start it.
        cfg = load_config(a.config, env="" if a.cmd == "ui" else a.env)
    except EnvSecretError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    if a.cmd == "ui":
        import os
        import subprocess
        from pathlib import Path
        app = Path(__file__).resolve().parent.parent / "ui" / "app.py"
        os.environ["LOADSIM_CONFIG"] = str(cfg.path)
        if a.env:
            os.environ["LOADSIM_ENV"] = a.env             # the UI's default selection (name only)
        url = f"http://localhost:{a.port}"
        print(f"Starting the load simulator UI on {url}  (Ctrl+C here stops it)")
        import threading
        import webbrowser
        threading.Timer(4, lambda: webbrowser.open(url)).start()
        # headless: skips Streamlit's first-run email prompt, which would otherwise wait for input
        return subprocess.call([sys.executable, "-m", "streamlit", "run", str(app),
                                "--server.port", str(a.port), "--server.headless", "true",
                                "--browser.gatherUsageStats", "false",
                                "--client.toolbarMode", "minimal"])

    if a.cmd == "scenarios":
        from .scenarios import SCENARIOS
        for name, cls in SCENARIOS.items():
            print(f"{name}  [{cls.engine}: {'/'.join(sorted(cls.profiles))}]  default db: {cls.default_db(cfg)}")
            print(f"    {cls.description}; expected alarm: {cls.expected_alarm}")
            for k, prm in cls.PARAMS.items():
                rng = f" [{prm.min}..{prm.max}]" if prm.min is not None else ""
                ch = f" {{{'|'.join(prm.choices)}}}" if prm.choices else ""
                print(f"      {k:<22} {prm.type.__name__:<6} default={prm.default}{rng}{ch}  {prm.help}")
        return 0

    if a.cmd == "create-dbs":
        import dataclasses

        import psycopg

        from .config import credentials_for
        for db in a.db or cfg.postgres:
            if not cfg.db(db).is_postgres:
                print(f"{db}: DynamoDB needs no database; `loadsim seed --db {db}` creates its tables")
                continue
            creds = credentials_for(cfg, db, "admin")
            server = dataclasses.replace(creds, dbname="postgres")
            with psycopg.connect(server.dsn("loadsim/create-dbs"), autocommit=True) as conn:
                name = cfg.db(db).dbname
                if conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).fetchone():
                    print(f"{db}: database '{name}' already exists")
                else:
                    conn.execute(f'CREATE DATABASE "{name}"')
                    print(f"{db}: created database '{name}'")
        return 0

    if a.cmd == "check":
        from .config import credentials_for
        from .db import session
        failed = 0
        for db in cfg.postgres:
            for role in cfg.db(db).credentials:
                try:
                    with session(cfg, db, role, "loadsim/check") as conn:
                        conn.execute("SELECT 1")
                    print(f"OK    {db:<13} as {role}")
                except Exception as exc:
                    failed += 1
                    try:
                        host = credentials_for(cfg, db, role).host
                    except Exception:
                        host = "credentials not found"
                    msg = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                    print(f"FAIL  {db:<13} as {role:<9} ({host}): {msg}")
        if not cfg.local_mode:
            from .guard import check_target
            for db in cfg.postgres:
                try:
                    check_target(cfg, db)
                    print(f"OK    {db:<13} is tagged for simulation")
                except Exception as exc:
                    failed += 1
                    print(f"FAIL  {db:<13} tag/AWS check: {exc}")
        for db in cfg.dynamo:
            from .ddb.common import check_tables
            try:
                tables = check_tables(cfg, db)
                print(f"OK    {db:<13} DynamoDB tables {', '.join(t['TableName'] for t in tables.values())} "
                      "exist and are tagged for simulation")
            except Exception as exc:
                failed += 1
                print(f"FAIL  {db:<13} DynamoDB: {(str(exc).splitlines() or ['?'])[0]}")
        from .config import ops_store_credentials
        if ops_store_credentials(cfg) is not None:
            from .control import OpsStoreControl, make_control
            if isinstance(make_control(cfg), OpsStoreControl):
                print("OK    ops store (run history and Start/Stop for the UI)")
            else:
                failed += 1
                print("FAIL  ops store not ready: run `loadsim init-ops-store`")
        return 1 if failed else 0

    if a.cmd == "seed":
        from .seed import seed_database
        for db in a.db or list(cfg.databases):
            if cfg.db(db).is_dynamodb:
                if not a.roles_only:
                    from .ddb.admin import seed as ddb_seed
                    ddb_seed(cfg, db, force=a.force)
            else:
                seed_database(cfg, db, force=a.force, roles_only=a.roles_only)
        return 0

    if a.cmd == "init-ops-store":
        from .seed import init_ops_store
        init_ops_store(cfg)
        return 0

    from .control import make_control

    if a.cmd == "baseline":
        from .baseline import BaselineAlreadyRunning, run_baseline
        try:
            run_baseline(cfg, a.db, make_control(cfg))
        except BaselineAlreadyRunning as exc:
            print(f"baseline not started: {exc}")
            return 3   # SuccessExitStatus in loadsim-baseline.service: systemd neither retries nor fails
        return 0

    if a.cmd == "run":
        from .runner import run_scenario
        if not a.run_id and not a.scenario:
            raise SystemExit("give a scenario name or --run-id")
        res = run_scenario(cfg, a.scenario, a.db, _kv(a.set), a.duration, make_control(cfg),
                           run_id=a.run_id, requested_by=a.user)
        print(json.dumps({k: res[k] for k in ("run_id", "status", "reason")}))
        return 0 if res["status"] in ("completed", "stopped") else 2

    if a.cmd == "stop":
        ok = make_control(cfg).request_stop(a.run_id, a.user)
        print("stop requested" if ok else "run is not active")
        return 0 if ok else 1

    if a.cmd == "status":
        ctl = make_control(cfg)
        ctl.expire_stale(int(cfg.guard.get("heartbeat_stale_seconds", 120)))
        for r in ctl.recent_runs(20):
            s = r.get("stats") or {}
            print(f"{str(r['run_id'])[:8]}  {r['status']:<9} {r['scenario']:<17} {r['db']:<13} "
                  f"{str(r.get('requested_at'))[:19]}  by {r['requested_by']:<10} "
                  f"{(r.get('message') or '')[:60]}  ops={s.get('ops_total', '-')}")
        return 0

    if a.cmd == "observe":
        from .observe import format_observation, observe
        while True:
            for db in a.db or list(cfg.databases):
                try:
                    if cfg.db(db).is_dynamodb:
                        from .ddb.observe import format_ddb, observe_ddb
                        print(format_ddb(observe_ddb(cfg, db)))
                        continue
                    print(format_observation(db, observe(cfg, db, a.role)))
                except Exception as exc:
                    print(f"{db}: unavailable ({exc})")
            if not a.watch:
                return 0
            print("-" * 100)
            time.sleep(a.watch)

    if a.cmd == "reset":
        from .reset import reset_database, reset_scrub_instances
        ctl = make_control(cfg)
        for r in ctl.active_runs():
            if r["scenario"] != "baseline" or a.stop_baseline:
                ctl.request_stop(str(r["run_id"]), "reset")
        for db in a.db or list(cfg.databases):
            if cfg.db(db).is_dynamodb:
                from .ddb.admin import reset as ddb_reset
                from .guard import GuardError
                try:
                    ddb_reset(cfg, db, dry_run=a.dry_run)
                except GuardError as exc:
                    if a.db:
                        raise
                    print(f"{db}: skipped ({exc})")
            else:
                reset_database(cfg, db, keep_baseline=not a.stop_baseline, dry_run=a.dry_run)
        reset_scrub_instances(cfg, delete=a.delete_scrub_instances and not a.dry_run)
        ctl.audit("reset", "simulator.reset", "dry-run" if a.dry_run else "ok",
                  details={"dbs": a.db or list(cfg.databases)})
        return 0
    if a.cmd == "ddb-index":
        from .ddb.admin import create_customer_index, drop_customer_index
        for db in a.db or cfg.dynamo:
            msg = create_customer_index(cfg, db) if a.action == "create" else drop_customer_index(cfg, db)
            make_control(cfg).audit(a.user, f"ddb.index.{a.action}", "ok", db=db, details={"result": msg})
            print(f"{db}: {msg}")
        return 0

    if a.cmd == "prune":
        from . import prune as P
        ctl = make_control(cfg)
        keep_days = a.keep_days if a.keep_days is not None else int(cfg.section("prune").get("keep_days", 7))
        busy = {r["db"]: r["scenario"] for r in ctl.active_runs() if r["scenario"] != "baseline"}
        rc = 0
        for db in a.db or cfg.postgres:
            if cfg.db(db).is_dynamodb:
                print(f"{db}: skipped (DynamoDB is not pruned)")
                continue
            if db in busy:
                print(f"{db}: refused (a {busy[db]} run is active; prune it after the run ends)")
                ctl.audit("cli", "simulator.prune", "refused", db=db, details={"scenario": busy[db]})
                rc = 2
                continue
            try:
                r = P.prune_database(cfg, db, keep_days, dry_run=a.dry_run)
            except Exception as exc:
                print(f"{db}: failed ({exc})")
                ctl.audit("cli", "simulator.prune", "failed", db=db, details={"error": str(exc)})
                rc = 2
                continue
            print(f"{db}: {r['status']} {r['deleted'] or ''} {r['message']}".rstrip())
            ctl.audit("cli", "simulator.prune", r["status"], db=db,
                      details={"keep_days": keep_days, "deleted": r["deleted"]})
        return rc
    if a.cmd == "teardown":
        from .ddb.admin import teardown
        if not a.yes:
            raise SystemExit("teardown deletes the DynamoDB tables and all their data; add --yes to confirm")
        for db in a.db or cfg.dynamo:
            gone = teardown(cfg, db)
            print(f"{db}: deleting {', '.join(gone) if gone else 'nothing (no tables)'}")
        return 0
    return 1


def entry() -> int:
    from .control import RunConflict
    from .environments import EnvSecretError
    from .guard import GuardError
    try:
        return main()
    except (GuardError, RunConflict, EnvSecretError, ValueError, KeyError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(entry())
