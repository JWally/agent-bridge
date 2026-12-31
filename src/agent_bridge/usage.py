from __future__ import annotations

import glob
import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_bridge.config import BridgeConfig

_AGY_CACHE_TTL_SECONDS = 30.0
_agy_cache_lock = threading.Lock()
_agy_cache: tuple[float, dict[str, Any]] | None = None


def _epoch_to_iso(ts: int | float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).isoformat(
            timespec="seconds"
        )
    except (ValueError, OSError, OverflowError):
        return ""


def _format_window_minutes(minutes: int | float | None) -> str:
    if not minutes:
        return "unknown"
    mins = int(minutes)
    if mins % (60 * 24) == 0:
        days = mins // (60 * 24)
        return "weekly" if days == 7 else f"{days}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def get_agy_usage(*, use_cache: bool = True, timeout_seconds: int = 10) -> dict[str, Any]:
    global _agy_cache
    now = time.monotonic()
    with _agy_cache_lock:
        if use_cache and _agy_cache is not None:
            cached_at, cached_data = _agy_cache
            if now - cached_at < _AGY_CACHE_TTL_SECONDS:
                return cached_data

    try:
        proc = subprocess.run(
            ["agy", "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        return {"available": False, "error": "agy CLI not found on PATH"}
    except subprocess.TimeoutExpired:
        return {"available": False, "error": f"agy usage timed out after {timeout_seconds}s"}

    if proc.returncode != 0:
        return {
            "available": False,
            "error": (proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}")[:400],
        }

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"available": False, "error": f"Failed to parse agy usage JSON: {exc}"}

    raw_groups = payload.get("command", {}).get("data", {}).get("groups", [])
    groups: list[dict[str, Any]] = []
    for grp in raw_groups:
        buckets: list[dict[str, Any]] = []
        for b in grp.get("buckets", []):
            frac = b.get("remaining_fraction")
            remaining_pct = round(float(frac) * 100.0, 1) if isinstance(frac, (int, float)) else None
            buckets.append(
                {
                    "id": b.get("id", ""),
                    "window": b.get("window", ""),
                    "name": b.get("name", ""),
                    "remaining_pct": remaining_pct,
                    "reset_time": b.get("reset_time", ""),
                    "description": b.get("description", ""),
                }
            )
        groups.append(
            {
                "name": grp.get("name", ""),
                "description": grp.get("description", ""),
                "buckets": buckets,
            }
        )

    result = {
        "available": True,
        "source": "agy usage --json",
        "captured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "groups": groups,
    }
    with _agy_cache_lock:
        _agy_cache = (time.monotonic(), result)
    return result


def parse_codex_rate_limits(
    rl: dict[str, Any], *, captured_at: str = "", source_file: str = ""
) -> dict[str, Any]:
    windows: list[dict[str, Any]] = []
    for label in ("primary", "secondary"):
        win = rl.get(label)
        if not isinstance(win, dict):
            continue
        used = win.get("used_percent")
        used_pct = round(float(used), 1) if isinstance(used, (int, float)) else None
        remaining_pct = round(max(0.0, 100.0 - used_pct), 1) if used_pct is not None else None
        windows.append(
            {
                "slot": label,
                "window": _format_window_minutes(win.get("window_minutes")),
                "window_minutes": win.get("window_minutes"),
                "used_pct": used_pct,
                "remaining_pct": remaining_pct,
                "reset_time": _epoch_to_iso(win.get("resets_at")),
            }
        )

    return {
        "available": True,
        "source": source_file or "codex sessions",
        "captured_at": captured_at,
        "plan_type": rl.get("plan_type"),
        "limit_id": rl.get("limit_id"),
        "rate_limit_reached_type": rl.get("rate_limit_reached_type"),
        "windows": windows,
        "credits": rl.get("credits"),
    }


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def get_codex_usage(codex_home: str | Path | None = None, max_files: int = 20) -> dict[str, Any]:
    base = (
        Path(codex_home).expanduser()
        if codex_home is not None
        else Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    )
    sessions_glob = str(base / "sessions" / "*" / "*" / "*" / "*.jsonl")
    files = sorted(glob.glob(sessions_glob), key=_safe_mtime, reverse=True)
    if not files:
        return {
            "available": False,
            "error": f"No Codex session files found under {base / 'sessions'}",
        }

    for filepath in files[:max_files]:
        try:
            with open(filepath, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue

        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            rl = payload.get("rate_limits")
            if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary") or rl.get("credits")):
                return parse_codex_rate_limits(
                    rl,
                    captured_at=str(obj.get("timestamp", "")),
                    source_file=os.path.basename(filepath),
                )

    return {
        "available": False,
        "error": f"No rate_limits telemetry found in the latest {min(len(files), max_files)} Codex sessions",
    }


def get_all_usage(config: BridgeConfig, *, use_cache: bool = True) -> dict[str, Any]:
    paid_backends = [
        {
            "name": p.name,
            "harness": p.harness,
            "model": p.model or "(unpinned!)",
            "tier": p.tier,
            "enabled": p.enabled,
            "require_explicit": p.require_explicit,
        }
        for p in config.backends.values()
        if p.billing == "pay_per_token"
    ]
    return {
        "agy": get_agy_usage(use_cache=use_cache),
        "codex": get_codex_usage(),
        "pay_per_token_backends": paid_backends,
    }
