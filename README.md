# agent-bridge

A symmetric local **MCP server** that lets whichever coding harness you are currently using (**Antigravity**, **Codex CLI**, or **OpenCode**) act as the orchestrator and delegate work to the others.

## Why this instead of a Slack-like chat room?
- **Tool-call semantics**: Agents are great at calling tools and reading structured return values, and poor at passively polling a chat stream.
- **Symmetric**: Register the same MCP server in all three harnesses. Whichever one you open is the orchestrator for that session.
- **Shared SQLite state**: Jobs persist in `~/.local/share/agent-bridge/state.db`. If you hit quota mid-project, switch harnesses and call `list_jobs()` to pick up where you left off.
- **Tiered & budget-aware**: Backends in `backends.toml` carry `tier = "fast" | "standard" | "heavy"` and `enabled = true | false`, with tool instructions telling the orchestrator not to delegate trivial tasks.
- **Git worktree isolation**: Set `use_worktree=True` when running parallel workers in the same repo so they don't overwrite each other's files.
- **Recursion guard**: Spawned workers inherit `AGENT_BRIDGE_DEPTH=1` (default `max_depth = 1`), preventing infinite delegation loops.

## Setup

```bash
cd /home/justin/Dev/scripts/agent-bridge
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Edit `backends.toml` to tune model names, reasoning effort, or toggle `enabled = false` when a plan hits quota.

## Registering in Each Harness

Use the venv entrypoint directly so it works from any working directory:
- **Command**: `/home/justin/Dev/scripts/agent-bridge/.venv/bin/agent-bridge`
- **Env** (optional): `AGENT_BRIDGE_CONFIG=/home/justin/Dev/scripts/agent-bridge/backends.toml`

### Antigravity (`agy`)
```bash
agy mcp add agent-bridge /home/justin/Dev/scripts/agent-bridge/.venv/bin/agent-bridge
```

### Codex CLI (`codex`)
```bash
codex mcp add agent-bridge -- /home/justin/Dev/scripts/agent-bridge/.venv/bin/agent-bridge
```
Or in `~/.codex/config.toml`:
```toml
[mcp_servers.agent-bridge]
command = "/home/justin/Dev/scripts/agent-bridge/.venv/bin/agent-bridge"
```

### OpenCode (`opencode`)
Add to your `opencode.json` (global `~/.config/opencode/opencode.json` or project-local):
```json
{
  "mcp": {
    "agent-bridge": {
      "type": "local",
      "command": ["/home/justin/Dev/scripts/agent-bridge/.venv/bin/agent-bridge"],
      "enabled": true
    }
  }
}
```

## MCP Tools Exposed
- `list_backends(include_disabled, tier, harness, include_usage)` — inspect available backends, tiers, billing modes, and circuit-breaker health
- `get_usage(refresh)` — live Antigravity quota (`agy usage --json`), latest Codex `rate_limits` from `~/.codex/sessions/`, pay-per-token backend status, and circuit breakers
- `reset_backend_health(backend)` — clear a backend's circuit-breaker cooldown immediately
- `spawn_worker(backend, prompt, cwd, use_worktree, wait, timeout_seconds, allow_paid, ignore_cooldown)` — launch a worker (blocks `pay_per_token` unless `allow_paid=True`)
- `wait_for_jobs(job_ids, timeout_seconds)` — wait for parallel workers to finish
- `get_job(job_id, include_logs)` — inspect status, summary, `session_id`, and log tails
- `list_jobs(status, limit)` — view jobs across orchestrator sessions
- `resume_worker(job_id, prompt, wait, timeout_seconds)` — send a follow-up to an existing worker session
- `get_job_diff(job_id)` — inspect git status, recent commits, and diff
- `cleanup_worktree(job_id, delete_branch)` — remove a finished worker's worktree
- `set_backend_enabled(backend, enabled)` — toggle a backend on/off in `backends.toml`

## Running Tests

```bash
.venv/bin/pytest
```
