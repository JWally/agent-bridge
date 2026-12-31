# agent-bridge

A symmetric local **MCP server** that lets whichever coding agent harness you are currently using (**Antigravity**, **Codex CLI**, **OpenCode**, or any custom CLI via `shell`) act as the orchestrator and delegate work to the others.

```
  Any MCP Host (Antigravity / Codex / OpenCode / Claude Code)
                          │ stdio (MCP)
                          ▼
                    agent-bridge
          ┌───────────────┼───────────────┐
          ▼               ▼               ▼
   SQLite State    Circuit Breaker   Git Worktrees
   (jobs + logs)   & Quota Checks    (isolated runs)
          │
          ├──▶ codex exec ...
          ├──▶ agy --print ...
          ├──▶ opencode run ...
          └──▶ custom shell CLI ...
```

## Features

- **Symmetric orchestration** — Register the exact same MCP server in every harness. Whichever CLI you open becomes the orchestrator for that session.
- **Shared SQLite state** — Jobs, transcripts, and session IDs persist in `~/.local/share/agent-bridge/state.db`. Hit a rate limit mid-project? Switch harnesses and call `list_jobs()` to pick right back up.
- **Tiered & budget-aware routing** — Backends in `backends.toml` carry `tier` (`fast` / `standard` / `heavy`) and `billing` (`subscription` / `pay_per_token`). Pay-per-token backends are blocked unless the caller explicitly passes `allow_paid=True`.
- **Live quota & circuit-breaker health** — `get_usage()` inspects live Antigravity quota (`agy usage --json`) and Codex session `rate_limits`. Hard quota/auth failures immediately open a SQLite-persisted cooldown breaker; transient 429/5xx errors trip after 3 consecutive failures with escalating backoff (`1m → 5m → 30m`).
- **Git worktree isolation** — Pass `use_worktree=True` to run parallel workers on the same repository in isolated `.agent-bridge-worktrees/<job_id>` checkouts (automatically self-ignored so your parent `git status` stays clean).
- **Multi-turn session resume** — Send follow-up instructions to a finished worker via `resume_worker(job_id, prompt)` using its captured `session_id`.
- **Recursion guard** — Spawned workers inherit `AGENT_BRIDGE_DEPTH` (checked against `settings.max_depth`), preventing runaway delegation loops.

## Requirements

- Python `>= 3.11`
- At least one local coding agent CLI on your `PATH` (e.g., `codex`, `agy`, `opencode`, or any CLI configured with `harness = "shell"`)
- `git` (optional, required for `use_worktree=True` and `get_job_diff`)

## Installation

```bash
git clone https://github.com/JWally/agent-bridge.git
cd agent-bridge
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Verify your configuration and detected CLIs:

```bash
.venv/bin/agent-bridge --check
```

## Configuration (`backends.toml`)

`agent-bridge` looks for `backends.toml` in the following order:

1. `--config <path>` CLI flag
2. `AGENT_BRIDGE_CONFIG` environment variable
3. `./backends.toml` (current working directory)
4. `<repo-root>/backends.toml`
5. `~/.config/agent-bridge/backends.toml`

Start from [`backends.example.toml`](backends.example.toml) (or edit the bundled [`backends.toml`](backends.toml)) to set models, reasoning effort, billing mode, or custom `shell` commands:

```toml
[settings]
max_depth = 1
default_timeout_seconds = 600

[backends.codex-default]
harness = "codex"
tier = "standard"
billing = "subscription"
enabled = true
model = ""
sandbox = "workspace-write"
best_for = "General coding, refactoring, and test-driven implementation."

[backends.claude-code]
harness = "shell"
tier = "standard"
billing = "subscription"
enabled = true
command = ["claude", "-p", "{prompt}", "--output-format", "json"]
best_for = "Custom shell backend wrapping Claude Code CLI."
```

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `AGENT_BRIDGE_CONFIG` | Path to `backends.toml` | See search order above |
| `AGENT_BRIDGE_DATA_DIR` | Directory for `state.db` and worker logs | `~/.local/share/agent-bridge` |
| `AGENT_BRIDGE_DB` | Explicit SQLite database file path | `$AGENT_BRIDGE_DATA_DIR/state.db` |
| `CODEX_HOME` | Codex home directory scanned for `rate_limits` | `~/.codex` |

## Registering in Each Harness

Point each harness at the venv entrypoint so it works from any working directory (replace `/path/to/agent-bridge` with your clone path):

### Antigravity (`agy`)

```bash
agy mcp add agent-bridge /path/to/agent-bridge/.venv/bin/agent-bridge
```

### Codex CLI (`codex`)

```bash
codex mcp add agent-bridge -- /path/to/agent-bridge/.venv/bin/agent-bridge
```

Or in `~/.codex/config.toml`:

```toml
[mcp_servers.agent-bridge]
command = "/path/to/agent-bridge/.venv/bin/agent-bridge"
```

### OpenCode (`opencode`)

Add to `~/.config/opencode/opencode.json` (or a project-local `opencode.json`):

```json
{
  "mcp": {
    "agent-bridge": {
      "type": "local",
      "command": ["/path/to/agent-bridge/.venv/bin/agent-bridge"],
      "enabled": true
    }
  }
}
```

### Other MCP Hosts (Claude Code, Cursor, etc.)

Any stdio MCP client can launch the binary directly:

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "/path/to/agent-bridge/.venv/bin/agent-bridge",
      "env": {
        "AGENT_BRIDGE_CONFIG": "/path/to/backends.toml"
      }
    }
  }
}
```

## MCP Tools

| Tool | Description |
|---|---|
| `list_backends(include_disabled, tier, harness, include_usage)` | List configured backends with tiers, billing modes, and circuit-breaker health |
| `get_usage(refresh)` | Check live Antigravity quota, latest Codex `rate_limits`, pay-per-token backends, and circuit breakers |
| `reset_backend_health(backend)` | Clear a backend's circuit-breaker cooldown immediately |
| `spawn_worker(backend, prompt, cwd, use_worktree, wait, timeout_seconds, allow_paid, ignore_cooldown)` | Launch a worker job (blocks `pay_per_token` unless `allow_paid=True`) |
| `wait_for_jobs(job_ids, timeout_seconds)` | Block until parallel jobs finish or timeout expires |
| `get_job(job_id, include_logs)` | Inspect job status, summary, `session_id`, and optional log tails |
| `list_jobs(status, limit)` | View jobs across orchestrator sessions |
| `resume_worker(job_id, prompt, wait, timeout_seconds, ignore_cooldown)` | Send a follow-up prompt to an existing worker session |
| `get_job_diff(job_id)` | Inspect `git status`, recent commits, and diff for a job's directory/worktree |
| `cleanup_worktree(job_id, delete_branch)` | Remove an isolated worker git worktree (and optionally its branch) |
| `set_backend_enabled(backend, enabled)` | Toggle `enabled = true \| false` for a backend in `backends.toml` |

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check src tests
.venv/bin/pytest -v
```

## License

[MIT](LICENSE)
