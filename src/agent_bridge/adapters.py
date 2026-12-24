from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_bridge.config import BackendProfile
from agent_bridge.worktree import find_repo_root


@dataclass
class CommandSpec:
    argv: list[str]
    cwd: Path
    last_message_file: Path | None = None


@dataclass
class ParsedOutput:
    session_id: str
    summary: str


def build_command(
    profile: BackendProfile,
    prompt: str,
    cwd: Path,
    *,
    session_id: str = "",
    last_message_file: Path | None = None,
) -> CommandSpec:
    harness = profile.harness

    if harness == "codex":
        if session_id:
            argv = ["codex", "exec", "resume", "--json"]
            if profile.model:
                argv.extend(["-m", profile.model])
            argv.extend(profile.extra_args)
            argv.extend([session_id, prompt])
            return CommandSpec(argv=argv, cwd=cwd)

        argv = ["codex", "exec", "--json", "-C", str(cwd)]
        if profile.model:
            argv.extend(["-m", profile.model])
        if profile.sandbox:
            argv.extend(["-s", profile.sandbox])
        if last_message_file is not None:
            argv.extend(["-o", str(last_message_file)])
        if find_repo_root(cwd) is None:
            argv.append("--skip-git-repo-check")
        argv.extend(profile.extra_args)
        argv.append(prompt)
        return CommandSpec(argv=argv, cwd=cwd, last_message_file=last_message_file)

    if harness == "opencode":
        argv = ["opencode", "run", "--format", "json"]
        if session_id:
            argv.extend(["--session", session_id])
        if profile.model:
            argv.extend(["--model", profile.model])
        if profile.auto_approve:
            argv.append("--auto")
        argv.extend(profile.extra_args)
        argv.append(prompt)
        return CommandSpec(argv=argv, cwd=cwd)

    if harness == "agy":
        argv = ["agy", "--output-format", "json"]
        if session_id:
            argv.extend(["--conversation", session_id])
        if profile.model:
            argv.extend(["--model", profile.model])
        if profile.effort:
            argv.extend(["--effort", profile.effort])
        if profile.mode:
            argv.extend(["--mode", profile.mode])
        argv.extend(profile.extra_args)
        argv.extend(["--print", prompt])
        return CommandSpec(argv=argv, cwd=cwd)

    if harness == "shell":
        if not profile.command:
            raise ValueError(f"Shell backend '{profile.name}' requires `command = [...]`")
        argv = [
            part.replace("{prompt}", prompt).replace("{session_id}", session_id)
            for part in profile.command
        ]
        if not any("{prompt}" in part for part in profile.command):
            argv.append(prompt)
        return CommandSpec(argv=argv, cwd=cwd)

    raise ValueError(f"Unsupported harness: {harness}")


def _parse_json_objects(raw: str) -> list[dict[str, Any]]:
    raw = raw.strip()
    if not raw:
        return []
    # Try whole payload as a single JSON object first.
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except json.JSONDecodeError:
        pass

    # Fall back to JSONL (one JSON object per line).
    objects: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            objects.append(obj)
    return objects


def _extract_session_id(objects: list[dict[str, Any]]) -> str:
    keys = ("thread_id", "session_id", "sessionID", "conversation_id", "conversationId")
    for obj in objects:
        for key in keys:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for nested_key in ("session", "thread", "conversation", "data", "part"):
            nested = obj.get(nested_key)
            if isinstance(nested, dict):
                for key in (*keys, "id"):
                    val = nested.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    return ""


def _extract_text_from_objects(objects: list[dict[str, Any]]) -> str:
    # Prefer explicit final-result fields if present.
    for obj in reversed(objects):
        for key in ("result", "response", "final_message", "output_text"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    # Otherwise gather assistant text chunks from structured events.
    chunks: list[str] = []
    for obj in objects:
        item = obj.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type", ""))
            if item_type in ("agent_message", "assistant_message", "message", "text"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    chunks.append(text.strip())
                    continue

        part = obj.get("part")
        if isinstance(part, dict):
            if part.get("type") in (None, "text", "output_text"):
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    chunks.append(text.strip())
                    continue

        if obj.get("type") in ("text", "message", "assistant", "result"):
            for key in ("text", "message", "content"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    chunks.append(val.strip())
                    break

    if chunks:
        return "\n".join(chunks).strip()
    return ""


def parse_output(
    harness: str,
    stdout: str,
    *,
    existing_session_id: str = "",
    last_message_file: Path | None = None,
) -> ParsedOutput:
    objects = _parse_json_objects(stdout)
    session_id = _extract_session_id(objects) or existing_session_id

    summary = ""
    if last_message_file is not None and last_message_file.is_file():
        file_text = last_message_file.read_text(encoding="utf-8", errors="replace").strip()
        if file_text:
            summary = file_text

    if not summary and objects:
        summary = _extract_text_from_objects(objects)

    if not summary:
        summary = stdout.strip()

    # Keep summary bounded so orchestrator context stays clean.
    max_summary_chars = 16000
    if len(summary) > max_summary_chars:
        summary = summary[:max_summary_chars] + "\n... [summary truncated; see stdout_log]"

    return ParsedOutput(session_id=session_id, summary=summary)
