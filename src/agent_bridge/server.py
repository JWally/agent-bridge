from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

from agent_bridge import __version__
from agent_bridge.config import set_backend_enabled_in_file
from agent_bridge.runner import JobRunner
from agent_bridge.usage import get_all_usage
from agent_bridge.worktree import get_worktree_diff, remove_worktree

mcp = _MCPServer(
    "agent-bridge",
    instructions=(
        "Symmetric orchestration bridge to delegate work to other local coding harnesses "
        "(Antigravity, Codex, OpenCode). "
        "IMPORTANT DELEGATION RULES: "
        "1. Handle trivial, quick, or single-step questions directly yourself — do NOT spawn a worker for simple math, basic Q&A, or tiny one-line edits. "
        "2. Only call spawn_worker when a task benefits from parallel execution, a different provider/model strength, or isolated worktree experimentation. "
        "3. Call list_backends() or get_usage() first and pick the lightest tier sufficient for the task (fast < standard < heavy). Reserve 'heavy' tiers for genuinely hard debugging, architecture, or deep multi-file refactors. "
        "4. ALWAYS prefer 'subscription' backends (agy, codex) over 'pay_per_token' backends (opencode/deepseek). NEVER pass allow_paid=True unless the user explicitly asked for a paid provider or subscription quotas are exhausted. "
        "5. If a backend is 'cooling_down' (circuit breaker open after quota/rate-limit/auth failure), skip it and pick another healthy backend. "
        "6. Use use_worktree=True whenever running multiple workers concurrently in the same git repository so they do not overwrite each other's files."
    ),
)

_runner = JobRunner()


def _tail_file(path_str: str, max_chars: int = 4000) -> str:
    if not path_str:
        return ""
    path = Path(path_str)
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > max_chars:
        return "... [truncated]\n" + text[-max_chars:]
    return text


@mcp.tool()
def list_backends(
    include_disabled: bool = False,
    tier: str | None = None,
    harness: str | None = None,
    include_usage: bool = False,
) -> dict[str, Any]:
    """List available worker backends configured in backends.toml with live circuit-breaker health.

    Use this before delegating to see which harnesses, models, tiers (fast, standard, heavy),
    and billing modes (subscription vs pay_per_token) are currently available.
    Set include_usage=True to also attach live Antigravity and Codex quota remaining.
    """
    config = _runner.get_config()
    profiles = config.list_backends(
        include_disabled=include_disabled,
        tier=tier,
        harness=harness,
    )
    health_map = _runner.health.snapshot()
    backends_out = []
    for p in profiles:
        entry = p.to_public_dict()
        entry["health"] = health_map.get(
            p.name, {"backend": p.name, "status": "healthy", "cooldown_remaining_seconds": 0}
        )
        backends_out.append(entry)

    result: dict[str, Any] = {
        "config_path": str(config.config_path),
        "current_depth": _runner.current_depth(),
        "max_depth": config.max_depth,
        "backends": backends_out,
    }
    if include_usage:
        result["usage"] = get_all_usage(config, use_cache=True)
    return result


@mcp.tool()
def get_usage(refresh: bool = False) -> dict[str, Any]:
    """Check remaining subscription quotas for Antigravity and Codex, plus pay-per-token backend status and circuit-breaker health.

    - Antigravity: live 5-hour and weekly remaining % from `agy usage --json` (zero tokens spent).
    - Codex: latest 5-hour/weekly `rate_limits` and credit balance from `~/.codex/sessions/`.
    - OpenCode / pay-per-token: pinned models and explicit-opt-in guardrail status.
    - Circuit breaker: any backends currently cooling down after quota/auth/repeated errors.
    """
    config = _runner.get_config()
    usage = get_all_usage(config, use_cache=not refresh)
    usage["circuit_breakers"] = _runner.health.snapshot()
    return usage


@mcp.tool()
def reset_backend_health(backend: str) -> dict[str, Any]:
    """Clear a backend's circuit-breaker cooldown immediately (e.g. after quota refreshes or credentials are fixed)."""
    config = _runner.get_config()
    config.get_backend(backend)  # validate exists
    _runner.health.reset(backend)
    return {"backend": backend, "status": "healthy"}


@mcp.tool()
def spawn_worker(
    backend: str,
    prompt: str,
    cwd: str,
    use_worktree: bool = False,
    wait: bool = False,
    timeout_seconds: int = 600,
    allow_paid: bool = False,
    ignore_cooldown: bool = False,
) -> dict[str, Any]:
    """Delegate a focused task to another local agent harness/model.

    Do NOT use this for trivial tasks you can answer directly.
    Choose the lightest tier ('fast' < 'standard' < 'heavy') that fits the task.
    Prefer 'subscription' backends; only set allow_paid=True for 'pay_per_token'
    backends when the user explicitly asked for it or subscription quotas are exhausted.
    Set use_worktree=True when running parallel workers on the same git repo.
    Set wait=True to block until the worker finishes, or wait=False to fan out
    multiple workers and then call wait_for_jobs([...]).
    """
    job = _runner.spawn(
        backend=backend,
        prompt=prompt,
        cwd=cwd,
        use_worktree=use_worktree,
        wait=wait,
        timeout_seconds=timeout_seconds,
        allow_paid=allow_paid,
        ignore_cooldown=ignore_cooldown,
    )
    return job.to_dict()


@mcp.tool()
def get_job(job_id: str, include_logs: bool = False) -> dict[str, Any]:
    """Inspect a delegated job's current status, summary, session_id, and optional log tails."""
    job = _runner.store.get_job(job_id)
    if job is None:
        return {"error": f"Job '{job_id}' not found"}
    data = job.to_dict()
    if include_logs:
        data["stdout_tail"] = _tail_file(job.stdout_log)
        data["stderr_tail"] = _tail_file(job.stderr_log)
    return data


@mcp.tool()
def wait_for_jobs(job_ids: list[str], timeout_seconds: int = 300) -> dict[str, Any]:
    """Block until all specified job_ids finish (completed, failed, or timed_out) or timeout expires."""
    results = _runner.wait_for_jobs(job_ids, timeout_seconds=timeout_seconds)
    return {
        "jobs": {
            jid: (rec.to_dict() if rec is not None else {"error": "not found"})
            for jid, rec in results.items()
        }
    }


@mcp.tool()
def list_jobs(status: str | None = None, limit: int = 20) -> dict[str, Any]:
    """List recent jobs from the shared SQLite state store (persists across orchestrator switches)."""
    jobs = _runner.store.list_jobs(status=status, limit=limit)
    return {
        "count": len(jobs),
        "jobs": [
            {
                "job_id": j.job_id,
                "backend": j.backend,
                "harness": j.harness,
                "tier": j.tier,
                "status": j.status,
                "cwd": j.cwd,
                "branch": j.branch,
                "session_id": j.session_id,
                "turns": j.turns,
                "updated_at": j.updated_at,
                "summary_preview": (j.summary[:240] + "...") if len(j.summary) > 240 else j.summary,
            }
            for j in jobs
        ],
    }


@mcp.tool()
def resume_worker(
    job_id: str,
    prompt: str,
    wait: bool = False,
    timeout_seconds: int = 600,
    ignore_cooldown: bool = False,
) -> dict[str, Any]:
    """Send a follow-up instruction or answer a blocker on an existing worker's session."""
    job = _runner.resume(
        job_id=job_id,
        prompt=prompt,
        wait=wait,
        timeout_seconds=timeout_seconds,
        ignore_cooldown=ignore_cooldown,
    )
    return job.to_dict()


@mcp.tool()
def get_job_diff(job_id: str) -> dict[str, Any]:
    """Inspect git status, recent commits, and git diff for a job's working directory or worktree."""
    job = _runner.store.get_job(job_id)
    if job is None:
        return {"error": f"Job '{job_id}' not found"}
    target = Path(job.worktree_path or job.cwd)
    info = get_worktree_diff(target)
    info["job_id"] = job.job_id
    info["branch"] = job.branch
    info["cwd"] = str(target)
    return info


@mcp.tool()
def cleanup_worktree(job_id: str, delete_branch: bool = False) -> dict[str, Any]:
    """Remove a job's isolated git worktree after you have reviewed/merged its branch."""
    job = _runner.store.get_job(job_id)
    if job is None:
        return {"error": f"Job '{job_id}' not found"}
    if not job.worktree_path or not job.repo_root:
        return {"error": f"Job '{job_id}' does not have an isolated worktree."}
    message = remove_worktree(
        repo_root=Path(job.repo_root),
        worktree_path=Path(job.worktree_path),
        branch=job.branch,
        delete_branch=delete_branch,
    )
    return {"job_id": job_id, "result": message}


@mcp.tool()
def set_backend_enabled(backend: str, enabled: bool) -> dict[str, Any]:
    """Enable or disable a backend profile in backends.toml (e.g. when a subscription hits quota)."""
    config = _runner.get_config()
    config.get_backend(backend)  # validate exists
    set_backend_enabled_in_file(config.config_path, backend, enabled)
    return {
        "backend": backend,
        "enabled": enabled,
        "config_path": str(config.config_path),
    }


def _run_check(config_path: str | None = None) -> int:
    runner = JobRunner(config_path=config_path) if config_path else _runner
    config = runner.get_config()
    harness_bins = {
        h: shutil.which(h)
        for h in sorted({b.harness for b in config.backends.values() if b.harness != "shell"})
    }
    payload = {
        "version": __version__,
        "config_path": str(config.config_path),
        "db_path": str(runner.store.db_path),
        "max_depth": config.max_depth,
        "default_timeout_seconds": config.default_timeout_seconds,
        "harnesses_on_path": harness_bins,
        "backends": [b.to_public_dict() for b in config.list_backends(include_disabled=True)],
    }
    print(json.dumps(payload, indent=2))
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agent-bridge",
        description="Symmetric local MCP server for orchestrating coding agent CLIs.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate backends.toml, inspect detected harness CLIs, and exit.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to backends.toml (overrides AGENT_BRIDGE_CONFIG).",
    )
    args = parser.parse_args(argv)

    if args.check:
        try:
            sys.exit(_run_check(args.config))
        except Exception as exc:
            print(f"agent-bridge check failed: {exc}", file=sys.stderr)
            sys.exit(1)

    if args.config:
        _runner.config_path = Path(args.config)

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
