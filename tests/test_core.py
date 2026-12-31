from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_bridge.adapters import build_command, parse_output
from agent_bridge.config import (
    BackendProfile,
    load_config,
    set_backend_enabled_in_file,
)
from agent_bridge.health import HealthRegistry, classify_failure
from agent_bridge.runner import (
    BackendCooldownError,
    JobRunner,
    PaidBackendBlockedError,
    RecursionLimitError,
)
from agent_bridge.store import JobStore
from agent_bridge.usage import get_codex_usage
from agent_bridge.worktree import create_worktree, get_worktree_diff, remove_worktree


def _write_test_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "backends.toml"
    py = sys.executable
    # Small python one-liner that prints JSON with session_id and echoes prompt + depth
    script = (
        "import json, os, sys; "
        "prompt = sys.argv[1]; "
        "sid = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else 'sess-123'; "
        "print(json.dumps({'session_id': sid, 'result': f'echo:{prompt}:depth={os.environ.get(\"AGENT_BRIDGE_DEPTH\")}'}))"
    )
    cfg.write_text(
        f"""
[settings]
max_depth = 1
default_timeout_seconds = 30

[backends.mock-fast]
harness = "shell"
tier = "fast"
enabled = true
best_for = "Quick mock task"
command = ["{py}", "-c", {json.dumps(script)}, "{{prompt}}", "{{session_id}}"]

[backends.mock-disabled]
harness = "shell"
tier = "heavy"
enabled = false
best_for = "Disabled backend"
command = ["{py}", "-c", "print('nope')"]

[backends.mock-paid]
harness = "shell"
tier = "fast"
billing = "pay_per_token"
require_explicit = true
enabled = true
model = "deepseek/deepseek-flash"
best_for = "Paid backend"
command = ["{py}", "-c", {json.dumps(script)}, "{{prompt}}", "{{session_id}}"]

[backends.mock-quota-fail]
harness = "shell"
tier = "standard"
billing = "subscription"
enabled = true
best_for = "Simulates quota error"
command = ["{py}", "-c", "import sys; sys.stderr.write('insufficient_quota: credit balance is too low\\n'); sys.exit(1)"]
""",
        encoding="utf-8",
    )
    return cfg


def test_config_load_filter_and_toggle(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = load_config(cfg_path)
    assert cfg.max_depth == 1
    assert "mock-fast" in [b.name for b in cfg.list_backends()]
    assert "mock-disabled" not in [b.name for b in cfg.list_backends()]
    assert cfg.get_backend("mock-paid").billing == "pay_per_token"
    assert cfg.get_backend("mock-paid").require_explicit is True

    set_backend_enabled_in_file(cfg_path, "mock-disabled", True)
    cfg2 = load_config(cfg_path)
    assert cfg2.get_backend("mock-disabled").enabled is True
    assert [b.name for b in cfg2.list_backends(tier="heavy")] == ["mock-disabled"]


def test_adapter_command_construction(tmp_path: Path) -> None:
    codex_prof = BackendProfile(
        name="codex-fast",
        harness="codex",
        tier="fast",
        model="gpt-5-codex",
        sandbox="workspace-write",
    )
    last_file = tmp_path / "last.txt"
    start_spec = build_command(
        codex_prof, "fix bug", tmp_path, last_message_file=last_file
    )
    assert start_spec.argv[:3] == ["codex", "exec", "--json"]
    assert "-m" in start_spec.argv and "gpt-5-codex" in start_spec.argv
    assert "--skip-git-repo-check" in start_spec.argv
    assert start_spec.argv[-1] == "fix bug"

    resume_spec = build_command(
        codex_prof, "follow up", tmp_path, session_id="thr-99"
    )
    assert resume_spec.argv[:4] == ["codex", "exec", "resume", "--json"]
    assert resume_spec.argv[-2:] == ["thr-99", "follow up"]

    opencode_prof = BackendProfile(
        name="oc", harness="opencode", model="anthropic/claude-sonnet-4", auto_approve=True
    )
    oc_spec = build_command(opencode_prof, "hello", tmp_path, session_id="ses_1")
    assert oc_spec.argv[:4] == ["opencode", "run", "--format", "json"]
    assert "--session" in oc_spec.argv and "ses_1" in oc_spec.argv
    assert "--auto" in oc_spec.argv

    agy_prof = BackendProfile(
        name="agy-s", harness="agy", model="gemini-4-neon-medium", mode="auto"
    )
    agy_spec = build_command(agy_prof, "review", tmp_path, session_id="conv-7")
    assert agy_spec.argv[:3] == ["agy", "--output-format", "json"]
    assert agy_spec.argv[-2:] == ["--print", "review"]
    assert "--conversation" in agy_spec.argv and "conv-7" in agy_spec.argv
    assert "--model" in agy_spec.argv and "gemini-4-neon-medium" in agy_spec.argv


def test_parse_output_variants(tmp_path: Path) -> None:
    codex_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "thr-abc"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "All tests pass."},
                }
            ),
        ]
    )
    parsed = parse_output("codex", codex_jsonl)
    assert parsed.session_id == "thr-abc"
    assert parsed.summary == "All tests pass."

    # Prefer -o last_message_file when present
    last_file = tmp_path / "last.txt"
    last_file.write_text("Final summary from file", encoding="utf-8")
    parsed_file = parse_output("codex", codex_jsonl, last_message_file=last_file)
    assert parsed_file.summary == "Final summary from file"

    agy_json = json.dumps({"conversation_id": "conv-42", "result": "Looks good"})
    parsed_agy = parse_output("agy", agy_json)
    assert parsed_agy.session_id == "conv-42"
    assert parsed_agy.summary == "Looks good"


def test_runner_spawn_resume_and_recursion_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_test_config(tmp_path)
    store = JobStore(tmp_path / "state.db")
    runner = JobRunner(store=store, config_path=cfg_path)

    job = runner.spawn(
        backend="mock-fast",
        prompt="hello",
        cwd=str(tmp_path),
        wait=True,
    )
    assert job.status == "completed"
    assert job.exit_code == 0
    assert job.session_id == "sess-123"
    assert job.summary == "echo:hello:depth=1"

    resumed = runner.resume(job_id=job.job_id, prompt="second turn", wait=True)
    assert resumed.status == "completed"
    assert resumed.turns == 2
    assert resumed.summary == "echo:second turn:depth=1"

    # Disabled backend is rejected
    with pytest.raises(RuntimeError, match="disabled"):
        runner.spawn(backend="mock-disabled", prompt="hi", cwd=str(tmp_path))

    # Recursion guard blocks spawned workers from spawning more workers
    monkeypatch.setenv("AGENT_BRIDGE_DEPTH", "1")
    with pytest.raises(RecursionLimitError):
        runner.spawn(backend="mock-fast", prompt="nested", cwd=str(tmp_path))


def test_git_worktree_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "hello.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    wt = create_worktree(repo, "job-test1")
    assert wt.worktree_path.is_dir()
    assert wt.branch == "agent-bridge/job-test1"

    (wt.worktree_path / "hello.txt").write_text("v2\n", encoding="utf-8")
    diff_info = get_worktree_diff(wt.worktree_path)
    assert "hello.txt" in diff_info["status"]
    assert "+v2" in diff_info["diff"]

    msg = remove_worktree(wt.repo_root, wt.worktree_path, wt.branch, delete_branch=True)
    assert "Removed worktree" in msg
    assert not wt.worktree_path.exists()


def test_failure_classification_and_circuit_breaker(tmp_path: Path) -> None:
    assert classify_failure("insufficient_quota", "", 1)[0] == "hard"
    assert classify_failure("RESOURCE_EXHAUSTED", "", 1)[0] == "hard"
    assert classify_failure("status 401: invalid api key", "", 1)[0] == "hard"
    assert classify_failure("RESOURCE_EXHAUSTED: TPM quota exceeded", "", 1)[0] == "soft"
    assert classify_failure("status 429: rate limit exceeded", "", 1)[0] == "soft"
    assert classify_failure("AssertionError: expected 2 got 3", "", 1)[0] == "none"

    reg = HealthRegistry(tmp_path / "state.db")
    # Soft failures need 3 in a row to trip
    tripped, _ = reg.record_failure("b1", "429 rate limit", hard=False, now=1000.0)
    assert not tripped and not reg.is_open("b1", now=1001.0)
    tripped, _ = reg.record_failure("b1", "429 rate limit", hard=False, now=1002.0)
    assert not tripped
    tripped, st = reg.record_failure("b1", "429 rate limit", hard=False, now=1003.0)
    assert tripped and st.trips == 1 and reg.is_open("b1", now=1010.0)
    assert not reg.is_open("b1", now=1070.0)  # 60s first cooldown expired

    # Hard failure trips immediately and persists across HealthRegistry instances
    tripped, st2 = reg.record_failure("b2", "quota exhausted", hard=True, now=2000.0)
    assert tripped and st2.trips == 1
    reg2 = HealthRegistry(tmp_path / "state.db")
    assert reg2.is_open("b2", now=2010.0)
    reg2.record_success("b2")
    assert not reg2.is_open("b2", now=2010.0)


def test_paid_guardrail_and_cooldown_enforcement(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    store = JobStore(tmp_path / "state.db")
    runner = JobRunner(store=store, config_path=cfg_path)

    # Pay-per-token backend blocked by default
    with pytest.raises(PaidBackendBlockedError):
        runner.spawn(backend="mock-paid", prompt="hi", cwd=str(tmp_path), wait=True)

    # Succeeds with explicit allow_paid=True
    paid_job = runner.spawn(
        backend="mock-paid", prompt="hi", cwd=str(tmp_path), wait=True, allow_paid=True
    )
    assert paid_job.status == "completed"

    # Hard quota failure opens circuit breaker for subsequent spawns
    failed_job = runner.spawn(
        backend="mock-quota-fail", prompt="try", cwd=str(tmp_path), wait=True
    )
    assert failed_job.status == "failed"
    assert runner.health.is_open("mock-quota-fail")

    with pytest.raises(BackendCooldownError):
        runner.spawn(backend="mock-quota-fail", prompt="retry", cwd=str(tmp_path))

    # Reset clears cooldown
    runner.health.reset("mock-quota-fail")
    assert not runner.health.is_open("mock-quota-fail")


def test_codex_usage_parsing(tmp_path: Path) -> None:
    sess_dir = tmp_path / "sessions" / "2026" / "12" / "24"
    sess_dir.mkdir(parents=True)
    rollout = sess_dir / "rollout-test.jsonl"
    rollout.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-24T11:28:07Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "limit_id": "codex",
                        "plan_type": "prolite",
                        "primary": {
                            "used_percent": 35.0,
                            "window_minutes": 10080,
                            "resets_at": 1798323333,
                        },
                        "secondary": None,
                        "credits": {"has_credits": True, "unlimited": False, "balance": "100.0"},
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    usage = get_codex_usage(codex_home=tmp_path)
    assert usage["available"] is True
    assert usage["plan_type"] == "prolite"
    assert usage["windows"][0]["window"] == "weekly"
    assert usage["windows"][0]["remaining_pct"] == 65.0


def test_store_rejects_unknown_update_columns(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state.db")
    cfg_path = _write_test_config(tmp_path)
    runner = JobRunner(store=store, config_path=cfg_path)
    job = runner.spawn(backend="mock-fast", prompt="ok", cwd=str(tmp_path), wait=True)

    with pytest.raises(ValueError, match="Unsupported job column"):
        store.update_job(job.job_id, nonexistent_col="boom")


def test_timeout_preserves_partial_output(tmp_path: Path) -> None:
    cfg = tmp_path / "backends.toml"
    py = sys.executable
    script = (
        "import sys, time; "
        "sys.stdout.write('partial stdout before hang\\n'); sys.stdout.flush(); "
        "sys.stderr.write('partial stderr before hang\\n'); sys.stderr.flush(); "
        "time.sleep(10)"
    )
    cfg.write_text(
        f"""
[settings]
max_depth = 1
default_timeout_seconds = 5

[backends.mock-slow]
harness = "shell"
tier = "fast"
enabled = true
command = ["{py}", "-c", {json.dumps(script)}]
""",
        encoding="utf-8",
    )
    store = JobStore(tmp_path / "state.db")
    runner = JobRunner(store=store, config_path=cfg)
    job = runner.spawn(
        backend="mock-slow",
        prompt="hang",
        cwd=str(tmp_path),
        wait=True,
        timeout_seconds=1,
    )
    assert job.status == "timed_out"
    assert "partial stdout before hang" in Path(job.stdout_log).read_text(encoding="utf-8")
    assert "partial stderr before hang" in Path(job.stderr_log).read_text(encoding="utf-8")


def test_resume_honors_cooldown_and_empty_prompt_rejected(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    store = JobStore(tmp_path / "state.db")
    runner = JobRunner(store=store, config_path=cfg_path)

    with pytest.raises(ValueError, match="non-empty"):
        runner.spawn(backend="mock-fast", prompt="   ", cwd=str(tmp_path))

    job = runner.spawn(backend="mock-fast", prompt="first", cwd=str(tmp_path), wait=True)
    runner.health.record_failure("mock-fast", "quota exhausted", hard=True)

    with pytest.raises(BackendCooldownError):
        runner.resume(job_id=job.job_id, prompt="second", wait=True)

    resumed = runner.resume(
        job_id=job.job_id, prompt="second", wait=True, ignore_cooldown=True
    )
    assert resumed.status == "completed"
    assert not runner.health.is_open("mock-fast")


def test_toggle_backend_with_inline_comments_and_missing_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "backends.toml"
    cfg_path.write_text(
        """
[settings]
max_depth = 1

[backends.alpha] # inline header comment
harness = "shell"
enabled = true # inline value comment
command = ["echo"]
""",
        encoding="utf-8",
    )
    set_backend_enabled_in_file(cfg_path, "alpha", False)
    loaded = load_config(cfg_path)
    assert loaded.get_backend("alpha").enabled is False
    assert "# inline value comment" in cfg_path.read_text(encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="backends.example.toml"):
        load_config(tmp_path / "does-not-exist.toml")


def test_worktree_keeps_parent_repo_git_status_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    wt = create_worktree(repo, "job-clean")
    status = subprocess.run(
        ["git", "status", "--short"], cwd=repo, check=True, capture_output=True, text=True
    )
    assert status.stdout.strip() == ""
    remove_worktree(wt.repo_root, wt.worktree_path, wt.branch, delete_branch=True)


def test_cli_version_and_check(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    ver = subprocess.run(
        [sys.executable, "-m", "agent_bridge.server", "--version"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "agent-bridge" in ver.stdout

    chk = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_bridge.server",
            "--check",
            "--config",
            str(cfg_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(chk.stdout)
    assert data["config_path"] == str(cfg_path)
    assert any(b["name"] == "mock-fast" for b in data["backends"])



def test_worker_does_not_inherit_bridge_stdin(tmp_path: Path) -> None:
    """The bridge's stdin is the MCP JSON-RPC channel; a worker must never read it."""
    cfg = tmp_path / "backends.toml"
    py = sys.executable
    worker = "import sys; print('worker-read:' + repr(sys.stdin.read()))"
    cfg.write_text(
        f"""
[settings]
max_depth = 1
default_timeout_seconds = 10

[backends.mock-stdin]
harness = "shell"
tier = "fast"
enabled = true
command = ["{py}", "-c", {json.dumps(worker)}]
""",
        encoding="utf-8",
    )
    # Run the runner in its own process so its stdin can stand in for the MCP pipe.
    driver = (
        "import json, sys\n"
        "from agent_bridge.runner import JobRunner\n"
        "from agent_bridge.store import JobStore\n"
        "db, cfg, cwd = sys.argv[1:4]\n"
        "runner = JobRunner(store=JobStore(db), config_path=cfg)\n"
        "job = runner.spawn(backend='mock-stdin', prompt='go', cwd=cwd, wait=True, timeout_seconds=10)\n"
        "print(json.dumps({'status': job.status, 'summary': job.summary}))\n"
    )
    proc = subprocess.run(
        [py, "-c", driver, str(tmp_path / "state.db"), str(cfg), str(tmp_path)],
        input='{"jsonrpc":"2.0","id":1,"method":"tools/call"}\n',
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["status"] == "completed"
    assert "jsonrpc" not in result["summary"]
    assert result["summary"] == "worker-read:''"
