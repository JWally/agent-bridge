from __future__ import annotations

import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

from agent_bridge.adapters import build_command, parse_output
from agent_bridge.config import BackendProfile, BridgeConfig, load_config
from agent_bridge.health import HealthRegistry, classify_failure
from agent_bridge.store import JobRecord, JobStore
from agent_bridge.worktree import create_worktree, find_repo_root

TERMINAL_STATUSES = {"completed", "failed", "timed_out"}
_MAX_CACHED_EVENTS = 256


def _coerce_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


class RecursionLimitError(RuntimeError):
    """Raised when a spawned worker tries to delegate past max_depth."""


class PaidBackendBlockedError(RuntimeError):
    """Raised when a pay-per-token / require_explicit backend is called without allow_paid=True."""


class BackendCooldownError(RuntimeError):
    """Raised when a backend's circuit breaker is open (cooling down after quota/auth/repeated errors)."""


class JobRunner:
    def __init__(
        self,
        store: JobStore | None = None,
        config_path: str | Path | None = None,
        health: HealthRegistry | None = None,
    ) -> None:
        self.store = store or JobStore()
        self.config_path = Path(config_path) if config_path else None
        self.health = health or HealthRegistry(self.store.db_path)
        self._lock = threading.Lock()
        self._events: dict[str, threading.Event] = {}

    def get_config(self) -> BridgeConfig:
        return load_config(self.config_path)

    @staticmethod
    def current_depth() -> int:
        raw = os.environ.get("AGENT_BRIDGE_DEPTH", "0").strip()
        try:
            return int(raw)
        except ValueError:
            return 0

    def _check_depth(self, config: BridgeConfig) -> None:
        depth = self.current_depth()
        if depth >= config.max_depth:
            raise RecursionLimitError(
                f"Delegation blocked: current AGENT_BRIDGE_DEPTH={depth} reached "
                f"max_depth={config.max_depth}. Execute the task directly instead of spawning another worker."
            )

    def spawn(
        self,
        *,
        backend: str,
        prompt: str,
        cwd: str,
        use_worktree: bool = False,
        wait: bool = False,
        timeout_seconds: int | None = None,
        allow_paid: bool = False,
        ignore_cooldown: bool = False,
    ) -> JobRecord:
        config = self.get_config()
        self._check_depth(config)

        if not prompt or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")

        profile = config.get_backend(backend)
        if not profile.enabled:
            raise RuntimeError(
                f"Backend '{backend}' is currently disabled in {config.config_path}. "
                "Pick another backend from list_backends() or re-enable it."
            )
        if (profile.require_explicit or profile.billing == "pay_per_token") and not allow_paid:
            raise PaidBackendBlockedError(
                f"Backend '{backend}' ({profile.billing}, model={profile.model or 'default'}) "
                "requires explicit opt-in. Prefer subscription backends first; only pass "
                "allow_paid=True if the user explicitly requested it or subscription quotas are exhausted."
            )
        if not ignore_cooldown and self.health.is_open(backend):
            st = self.health.get(backend).to_public_dict()
            raise BackendCooldownError(
                f"Backend '{backend}' is cooling down for {st['cooldown_remaining_seconds']}s "
                f"(until {st['open_until']}) due to: {st['last_error']}. "
                "Pick another backend, or call reset_backend_health() / pass ignore_cooldown=True to probe now."
            )

        target_cwd = Path(cwd).expanduser().resolve()
        if not target_cwd.is_dir():
            raise FileNotFoundError(f"Working directory does not exist: {target_cwd}")

        job_id = f"job-{uuid.uuid4().hex[:10]}"
        repo_root_str = ""
        worktree_path_str = ""
        branch_str = ""
        exec_cwd = target_cwd

        if use_worktree:
            wt = create_worktree(target_cwd, job_id)
            repo_root_str = str(wt.repo_root)
            worktree_path_str = str(wt.worktree_path)
            branch_str = wt.branch
            exec_cwd = wt.worktree_path
        else:
            repo_root = find_repo_root(target_cwd)
            if repo_root is not None:
                repo_root_str = str(repo_root)

        stdout_log = str(self.store.logs_dir / f"{job_id}.out.log")
        stderr_log = str(self.store.logs_dir / f"{job_id}.err.log")

        job = JobRecord(
            job_id=job_id,
            backend=profile.name,
            harness=profile.harness,
            tier=profile.tier,
            model=profile.model,
            prompt=prompt,
            cwd=str(exec_cwd),
            repo_root=repo_root_str,
            worktree_path=worktree_path_str,
            branch=branch_str,
            status="running",
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            turns=1,
        )
        self.store.create_job(job)

        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None and timeout_seconds > 0
            else config.default_timeout_seconds
        )
        self._launch_thread(
            job_id=job_id,
            profile=profile,
            prompt=prompt,
            cwd=exec_cwd,
            session_id="",
            timeout_seconds=effective_timeout,
        )

        if wait:
            self.wait_for_jobs([job_id], timeout_seconds=effective_timeout + 5)
            updated = self.store.get_job(job_id)
            if updated is None:
                raise RuntimeError(f"Job '{job_id}' disappeared while waiting")
            return updated

        return job

    def resume(
        self,
        *,
        job_id: str,
        prompt: str,
        wait: bool = False,
        timeout_seconds: int | None = None,
        ignore_cooldown: bool = False,
    ) -> JobRecord:
        config = self.get_config()
        self._check_depth(config)

        if not prompt or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")

        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found")
        if job.status == "running":
            raise RuntimeError(f"Job '{job_id}' is currently running; wait for it first.")
        if not job.session_id and job.harness != "shell":
            raise RuntimeError(
                f"Job '{job_id}' has no captured session_id to resume. "
                "Spawn a new worker pointing at the same cwd/worktree instead."
            )

        profile = config.get_backend(job.backend)
        if not profile.enabled:
            raise RuntimeError(f"Backend '{job.backend}' is currently disabled.")
        if not ignore_cooldown and self.health.is_open(job.backend):
            st = self.health.get(job.backend).to_public_dict()
            raise BackendCooldownError(
                f"Backend '{job.backend}' is cooling down for {st['cooldown_remaining_seconds']}s "
                f"(until {st['open_until']}) due to: {st['last_error']}. "
                "Call reset_backend_health() or pass ignore_cooldown=True to probe now."
            )

        exec_cwd = Path(job.cwd)
        if not exec_cwd.is_dir():
            raise FileNotFoundError(f"Job working directory no longer exists: {exec_cwd}")

        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None and timeout_seconds > 0
            else config.default_timeout_seconds
        )
        self.store.update_job(
            job_id,
            status="running",
            error="",
            turns=job.turns + 1,
        )
        self._launch_thread(
            job_id=job_id,
            profile=profile,
            prompt=prompt,
            cwd=exec_cwd,
            session_id=job.session_id,
            timeout_seconds=effective_timeout,
        )

        if wait:
            self.wait_for_jobs([job_id], timeout_seconds=effective_timeout + 5)
        updated = self.store.get_job(job_id)
        if updated is None:
            raise RuntimeError(f"Job '{job_id}' disappeared after resume")
        return updated

    def _launch_thread(
        self,
        *,
        job_id: str,
        profile: BackendProfile,
        prompt: str,
        cwd: Path,
        session_id: str,
        timeout_seconds: int,
    ) -> None:
        done_event = threading.Event()
        with self._lock:
            self._events[job_id] = done_event

        thread = threading.Thread(
            target=self._run_worker,
            kwargs={
                "job_id": job_id,
                "profile": profile,
                "prompt": prompt,
                "cwd": cwd,
                "session_id": session_id,
                "timeout_seconds": timeout_seconds,
                "done_event": done_event,
            },
            daemon=True,
        )
        thread.start()

    def _run_worker(
        self,
        *,
        job_id: str,
        profile: BackendProfile,
        prompt: str,
        cwd: Path,
        session_id: str,
        timeout_seconds: int,
        done_event: threading.Event,
    ) -> None:
        last_msg_file = self.store.logs_dir / f"{job_id}.last.txt"
        if last_msg_file.exists():
            last_msg_file.unlink(missing_ok=True)

        env = os.environ.copy()
        env["AGENT_BRIDGE_DEPTH"] = str(self.current_depth() + 1)
        env["AGENT_BRIDGE_WORKER"] = "1"
        env["AGENT_BRIDGE_JOB_ID"] = job_id

        try:
            spec = build_command(
                profile=profile,
                prompt=prompt,
                cwd=cwd,
                session_id=session_id,
                last_message_file=last_msg_file if profile.harness == "codex" else None,
            )
            proc = subprocess.run(
                spec.argv,
                cwd=str(spec.cwd),
                env=env,
                # The bridge's own stdin is the MCP JSON-RPC pipe: never hand it to a worker.
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )

            job = self.store.get_job(job_id)
            if job is None:
                raise RuntimeError(f"Job '{job_id}' missing from store")
            Path(job.stdout_log).write_text(proc.stdout, encoding="utf-8")
            Path(job.stderr_log).write_text(proc.stderr, encoding="utf-8")

            parsed = parse_output(
                profile.harness,
                proc.stdout,
                existing_session_id=session_id,
                last_message_file=spec.last_message_file,
            )

            status = "completed" if proc.returncode == 0 else "failed"
            error_msg = ""
            if proc.returncode == 0:
                self.health.record_success(profile.name)
            else:
                stderr_tail = proc.stderr.strip()[-1000:]
                error_msg = stderr_tail or f"Process exited with code {proc.returncode}"
                severity, reason = classify_failure(
                    proc.stderr, proc.stdout, proc.returncode
                )
                if severity in ("hard", "soft"):
                    self.health.record_failure(
                        profile.name,
                        f"{reason}: {error_msg[:240]}",
                        hard=(severity == "hard"),
                    )

            self.store.update_job(
                job_id,
                status=status,
                exit_code=proc.returncode,
                session_id=parsed.session_id,
                summary=parsed.summary,
                error=error_msg,
            )
        except subprocess.TimeoutExpired as exc:
            stdout_text = _coerce_text(exc.stdout)
            stderr_text = _coerce_text(exc.stderr)
            job = self.store.get_job(job_id)
            if job is not None:
                Path(job.stdout_log).write_text(stdout_text, encoding="utf-8")
                Path(job.stderr_log).write_text(stderr_text, encoding="utf-8")
            self.store.update_job(
                job_id,
                status="timed_out",
                error=f"Worker timed out after {timeout_seconds}s",
            )
        except Exception as exc:
            self.store.update_job(
                job_id,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            last_msg_file.unlink(missing_ok=True)
            done_event.set()
            with self._lock:
                if len(self._events) > _MAX_CACHED_EVENTS:
                    finished = [
                        jid
                        for jid, ev in self._events.items()
                        if ev.is_set() and jid != job_id
                    ]
                    for jid in finished[: len(self._events) - _MAX_CACHED_EVENTS]:
                        self._events.pop(jid, None)

    def wait_for_jobs(
        self, job_ids: list[str], timeout_seconds: int = 300
    ) -> dict[str, JobRecord | None]:
        deadline = time.monotonic() + max(1, timeout_seconds)
        while True:
            all_done = True
            results: dict[str, JobRecord | None] = {}
            for jid in job_ids:
                rec = self.store.get_job(jid)
                results[jid] = rec
                if rec is not None and rec.status not in TERMINAL_STATUSES:
                    all_done = False

            if all_done or time.monotonic() >= deadline:
                return results

            # Wait briefly on any local event, or sleep briefly if watching cross-process jobs.
            remaining = max(0.05, min(0.5, deadline - time.monotonic()))
            waited = False
            with self._lock:
                local_events = [
                    self._events[jid]
                    for jid in job_ids
                    if jid in self._events and not self._events[jid].is_set()
                ]
            if local_events:
                local_events[0].wait(timeout=remaining)
                waited = True
            if not waited:
                time.sleep(remaining)
