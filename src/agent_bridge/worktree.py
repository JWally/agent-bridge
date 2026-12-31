from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class WorktreeInfo:
    repo_root: Path
    worktree_path: Path
    branch: str


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def find_repo_root(cwd: Path) -> Path | None:
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd)
    if proc.returncode != 0:
        return None
    return Path(proc.stdout.strip())


def create_worktree(cwd: Path, job_id: str) -> WorktreeInfo:
    repo_root = find_repo_root(cwd)
    if repo_root is None:
        raise RuntimeError(f"Directory is not inside a git repository: {cwd}")

    worktrees_base = repo_root / ".agent-bridge-worktrees"
    worktrees_base.mkdir(parents=True, exist_ok=True)
    ignore_file = worktrees_base / ".gitignore"
    if not ignore_file.exists():
        ignore_file.write_text("*\n", encoding="utf-8")
    worktree_path = worktrees_base / job_id
    branch = f"agent-bridge/{job_id}"

    proc = _run_git(
        ["worktree", "add", "-b", branch, str(worktree_path), "HEAD"],
        repo_root,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to create git worktree at {worktree_path}: {proc.stderr.strip()}"
        )

    return WorktreeInfo(
        repo_root=repo_root,
        worktree_path=worktree_path,
        branch=branch,
    )


def get_worktree_diff(target_dir: Path, max_chars: int = 24000) -> dict[str, str]:
    repo_root = find_repo_root(target_dir)
    if repo_root is None:
        return {"status": "", "diff": "", "error": f"Not a git repository: {target_dir}"}

    status_proc = _run_git(["status", "--short"], target_dir)
    diff_proc = _run_git(["diff", "HEAD"], target_dir)
    log_proc = _run_git(["log", "-n", "5", "--oneline"], target_dir)

    diff_text = diff_proc.stdout
    truncated = False
    if len(diff_text) > max_chars:
        diff_text = diff_text[:max_chars] + "\n... [diff truncated]"
        truncated = True

    return {
        "status": status_proc.stdout.strip(),
        "recent_commits": log_proc.stdout.strip(),
        "diff": diff_text,
        "truncated": "true" if truncated else "false",
    }


def remove_worktree(
    repo_root: Path, worktree_path: Path, branch: str = "", delete_branch: bool = False
) -> str:
    messages: list[str] = []
    if worktree_path.exists():
        proc = _run_git(
            ["worktree", "remove", "--force", str(worktree_path)],
            repo_root,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to remove worktree {worktree_path}: {proc.stderr.strip()}"
            )
        messages.append(f"Removed worktree {worktree_path}")
    else:
        messages.append(f"Worktree path already absent: {worktree_path}")

    if delete_branch and branch:
        proc = _run_git(["branch", "-D", branch], repo_root)
        if proc.returncode != 0:
            messages.append(f"Could not delete branch {branch}: {proc.stderr.strip()}")
        else:
            messages.append(f"Deleted branch {branch}")

    return "; ".join(messages)
