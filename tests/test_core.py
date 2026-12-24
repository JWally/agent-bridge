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
from agent_bridge.runner import JobRunner, RecursionLimitError
from agent_bridge.store import JobStore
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
""",
        encoding="utf-8",
    )
    return cfg


def test_config_load_filter_and_toggle(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = load_config(cfg_path)
    assert cfg.max_depth == 1
    assert [b.name for b in cfg.list_backends()] == ["mock-fast"]
    assert len(cfg.list_backends(include_disabled=True)) == 2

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
    assert agy_spec.argv[:4] == ["agy", "--print", "--output-format", "json"]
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
