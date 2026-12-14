"""Background jobs for the UI: each operation runs as `loadsim <args>` in its own process.

Output goes to logs/<job>.log so the UI can show it live. Child processes
inherit the UI's environment (RDS_HOST, passwords, AWS keys), so they see the
same settings as the terminal the UI was started from.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path


def log_dir() -> Path:
    d = Path(os.environ.get("LOADSIM_LOG_DIR") or Path.cwd() / "logs")
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass
class Job:
    id: str
    label: str
    kind: str                 # task | scenario | baseline
    args: list[str]
    log_path: Path
    proc: subprocess.Popen
    started_at: float = field(default_factory=time.time)
    run_id: str | None = None

    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    @property
    def exit_code(self) -> int | None:
        return self.proc.poll()

    @property
    def status(self) -> str:
        code = self.exit_code
        if code is None:
            return "running"
        return "succeeded" if code == 0 else f"failed (exit {code})"

    def tail(self, max_bytes: int = 64_000) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - max_bytes))
                return f.read().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return ""


class JobManager:
    def __init__(self, config_path: str | os.PathLike, env: str | None = None):
        self.config_path = str(config_path)
        self.env = env or None          # Secrets Manager environment name; children get only the name
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def spawn(self, label: str, args: list[str], kind: str = "task", run_id: str | None = None) -> Job:
        job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        log_path = log_dir() / f"{kind}-{job_id}.log"
        cmd = [sys.executable, "-m", "loadsim.cli", "--config", self.config_path, *args]
        repo_root = str(Path(__file__).resolve().parent.parent)
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
               "PYTHONPATH": os.pathsep.join(p for p in (repo_root, os.environ.get("PYTHONPATH")) if p)}
        env.pop("LOADSIM_ENV", None)
        shown = list(args)
        if self.env:
            env["LOADSIM_ENV"] = self.env
            shown = ["--env", self.env, *args]
        with open(log_path, "wb") as out:
            out.write(f"$ loadsim {' '.join(shown)}\n".encode())
            out.flush()
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        job = Job(job_id, label, kind, args, log_path, proc, run_id=run_id)
        with self._lock:
            self.jobs[job_id] = job
        return job

    def list(self, kind: str | None = None) -> list[Job]:
        with self._lock:
            jobs = list(self.jobs.values())
        jobs = [j for j in jobs if kind is None or j.kind == kind]
        return sorted(jobs, key=lambda j: j.started_at, reverse=True)

    def running(self, kind: str | None = None) -> list[Job]:
        return [j for j in self.list(kind) if j.running]

    def for_run(self, run_id: str) -> Job | None:
        return next((j for j in self.list() if j.run_id == run_id), None)

    def terminate_later(self, job: Job, after_s: float) -> None:
        """Hard-stop a job that ignored the graceful stop request."""
        def kill():
            if job.running:
                job.proc.terminate()
        threading.Timer(after_s, kill).start()
