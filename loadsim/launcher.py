"""Start and stop scenarios and the baseline from the UI.

A run is a sim_runs row in the ops store plus a process: an ECS task in AWS,
or a local `loadsim` process (launcher.mode: local) whose output goes to logs/.
Stop is graceful first (stop_requested, seen within ~5 s), forced after a delay.
"""
from __future__ import annotations

import logging
import subprocess
import threading

from .config import Config
from .control import Control, NullControl, RunConflict, make_control
from .guard import clamp_duration
from .jobs import JobManager
from .scenarios import SCENARIOS

log = logging.getLogger(__name__)


class Launcher:
    def __init__(self, cfg: Config, control: Control | None = None, ecs_client=None,
                 jobs: JobManager | None = None):
        self.cfg = cfg
        self.control = control or make_control(cfg)
        self.opts = cfg.section("launcher")
        self.mode = "local" if cfg.local_mode else self.opts.get("mode", "ecs")
        self._ecs = ecs_client
        self.jobs = jobs or JobManager(cfg.path, env=cfg.env_name)
        self._procs: dict[str, subprocess.Popen] = {}

    @property
    def has_ops_store(self) -> bool:
        return not isinstance(self.control, NullControl)

    @property
    def ecs(self):
        if self._ecs is None:
            import boto3
            self._ecs = boto3.client("ecs", region_name=self.cfg.region)
        return self._ecs

    # --- scenarios --------------------------------------------------------------
    def start(self, scenario: str, db: str, params: dict, duration_minutes: float, user: str) -> str:
        if not self.has_ops_store:
            raise RuntimeError("the UI needs the ops store to track runs; enable ops_store in the config")
        cls = SCENARIOS[scenario]
        resolved = cls.resolve_params(self.cfg, params)          # validate before anything starts
        if self.cfg.db(db).profile not in cls.profiles:
            raise ValueError(f"{scenario} cannot run on {db}")
        minutes = clamp_duration(self.cfg, duration_minutes)
        self.control.expire_stale(int(self.cfg.guard.get("heartbeat_stale_seconds", 120)))
        run_id = self.control.create_run(db, scenario, {**resolved, "duration_minutes": minutes}, user)
        try:
            if self.mode == "ecs":
                arn = self._run_ecs(run_id)
            else:
                job = self.jobs.spawn(f"{scenario} on {db}", ["run", "--run-id", run_id, "--user", user],
                                      kind="scenario", run_id=run_id)
                self._procs[run_id] = job.proc
                arn = f"local-pid-{job.proc.pid}"
            self.control.set_task_arn(run_id, arn)
        except Exception as exc:
            self.control.finish(run_id, "failed", f"launch failed: {exc}")
            raise
        self.control.audit(user, "simulator.launch", "ok", db=db, action_id=run_id,
                           details={"scenario": scenario, "task": arn})
        return run_id

    def _run_ecs(self, run_id: str) -> str:
        o = self.opts
        resp = self.ecs.run_task(
            cluster=o["cluster"], taskDefinition=o["task_definition"], launchType="FARGATE", count=1,
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": o.get("subnets", []), "securityGroups": o.get("security_groups", []),
                "assignPublicIp": "DISABLED"}},
            overrides={"containerOverrides": [{
                "name": o.get("container_name", "loadsim"),
                "command": ["loadsim", "run", "--run-id", run_id]}]},
            startedBy=f"loadsim-{run_id[:8]}", propagateTags="TASK_DEFINITION")
        if resp.get("failures"):
            raise RuntimeError(f"ECS run_task failed: {resp['failures']}")
        return resp["tasks"][0]["taskArn"]

    def stop(self, run_id: str, user: str, force_after_s: float = 45) -> bool:
        ok = self.control.request_stop(run_id, user)
        self.control.audit(user, "simulator.stop_request", "ok" if ok else "not-active", action_id=run_id)
        if not ok:
            return False
        row = self.control.get(run_id) or {}
        arn = row.get("ecs_task_arn") or ""
        if self.mode == "ecs" and arn.startswith("arn:"):
            # The task stops itself within a few seconds; StopTask only if it doesn't.
            def force():
                r = self.control.get(run_id) or {}
                if r.get("status") in ("running", "stopping"):
                    log.warning("run %s still %s after %ss; stopping ECS task", run_id, r.get("status"), force_after_s)
                    self.ecs.stop_task(cluster=self.opts["cluster"], task=arn, reason=f"stop by {user}")
            threading.Timer(force_after_s, force).start()
        else:
            job = self.jobs.for_run(run_id)
            if job:
                self.jobs.terminate_later(job, force_after_s)
        return True

    # --- baseline ---------------------------------------------------------------
    def baseline_run(self) -> dict | None:
        """The live baseline run, if any (expired heartbeats are failed first)."""
        self.control.expire_stale(int(self.cfg.guard.get("heartbeat_stale_seconds", 120)))
        return next((r for r in self.control.active_runs() if r["scenario"] == "baseline"), None)

    def start_baseline(self, user: str) -> None:
        if not self.has_ops_store:
            raise RuntimeError("the UI needs the ops store to track the baseline")
        if self.baseline_run() or self.jobs.running("baseline"):
            raise RunConflict("the baseline is already running")
        self.jobs.spawn("baseline", ["baseline"], kind="baseline")
        self.control.audit(user, "simulator.baseline.launch", "ok")

    def stop_baseline(self, user: str, force_after_s: float = 30) -> bool:
        run = self.baseline_run()
        ok = bool(run) and self.control.request_stop(str(run["run_id"]), user)
        for job in self.jobs.running("baseline"):
            self.jobs.terminate_later(job, force_after_s)
            ok = True
        self.control.audit(user, "simulator.baseline.stop_request", "ok" if ok else "not-running")
        return ok


__all__ = ["Launcher", "RunConflict"]
