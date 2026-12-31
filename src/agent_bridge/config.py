from __future__ import annotations

import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_HARNESSES = {"codex", "opencode", "agy", "shell"}
VALID_TIERS = {"fast", "standard", "heavy"}
VALID_BILLING = {"subscription", "pay_per_token"}
TIER_ORDER = {"fast": 0, "standard": 1, "heavy": 2}


@dataclass
class BackendProfile:
    name: str
    harness: str
    tier: str = "standard"
    enabled: bool = True
    billing: str = "subscription"
    require_explicit: bool = False
    model: str = ""
    best_for: str = ""
    sandbox: str = "workspace-write"
    mode: str = "auto"
    effort: str = ""
    auto_approve: bool = True
    extra_args: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "harness": self.harness,
            "tier": self.tier,
            "enabled": self.enabled,
            "billing": self.billing,
            "require_explicit": self.require_explicit,
            "model": self.model or "(harness default)",
            "best_for": self.best_for,
        }


@dataclass
class BridgeConfig:
    config_path: Path
    max_depth: int = 1
    default_timeout_seconds: int = 600
    backends: dict[str, BackendProfile] = field(default_factory=dict)

    def get_backend(self, name: str) -> BackendProfile:
        if name not in self.backends:
            available = ", ".join(sorted(self.backends)) or "(none)"
            raise KeyError(f"Unknown backend '{name}'. Available: {available}")
        return self.backends[name]

    def list_backends(
        self,
        *,
        include_disabled: bool = False,
        tier: str | None = None,
        harness: str | None = None,
    ) -> list[BackendProfile]:
        result: list[BackendProfile] = []
        for profile in self.backends.values():
            if not include_disabled and not profile.enabled:
                continue
            if tier and profile.tier != tier:
                continue
            if harness and profile.harness != harness:
                continue
            result.append(profile)
        result.sort(key=lambda p: (TIER_ORDER.get(p.tier, 99), p.harness, p.name))
        return result


def _config_candidates(explicit_path: str | Path | None = None) -> list[Path]:
    if explicit_path:
        return [Path(explicit_path).expanduser()]

    candidates: list[Path] = []
    env_path = os.environ.get("AGENT_BRIDGE_CONFIG")
    if env_path:
        candidates.append(Path(env_path).expanduser())
    # Repo root relative to this file (src/agent_bridge/config.py -> repo root)
    repo_root = Path(__file__).resolve().parents[2]
    candidates.append(Path.cwd() / "backends.toml")
    candidates.append(repo_root / "backends.toml")
    candidates.append(Path.home() / ".config" / "agent-bridge" / "backends.toml")
    # Preserve order while deduplicating identical paths.
    seen: set[Path] = set()
    unique: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            unique.append(candidate)
    return unique


def resolve_config_path(explicit_path: str | Path | None = None) -> Path:
    candidates = _config_candidates(explicit_path)
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def load_config(explicit_path: str | Path | None = None) -> BridgeConfig:
    candidates = _config_candidates(explicit_path)
    path = next((p for p in candidates if p.is_file()), None)
    if path is None:
        checked = ", ".join(str(p) for p in candidates)
        raise FileNotFoundError(
            f"Could not find backends.toml (checked: {checked}). "
            "Set AGENT_BRIDGE_CONFIG or copy backends.example.toml to backends.toml."
        )

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    settings = raw.get("settings", {})
    max_depth = int(settings.get("max_depth", 1))
    if max_depth < 0:
        raise ValueError(f"settings.max_depth must be >= 0 (got {max_depth})")
    default_timeout = int(settings.get("default_timeout_seconds", 600))
    if default_timeout <= 0:
        raise ValueError(
            f"settings.default_timeout_seconds must be > 0 (got {default_timeout})"
        )

    backends: dict[str, BackendProfile] = {}
    for name, entry in raw.get("backends", {}).items():
        harness = str(entry.get("harness", "")).strip().lower()
        if harness not in VALID_HARNESSES:
            raise ValueError(
                f"Backend '{name}' has invalid harness '{harness}'. "
                f"Expected one of: {sorted(VALID_HARNESSES)}"
            )
        tier = str(entry.get("tier", "standard")).strip().lower()
        if tier not in VALID_TIERS:
            raise ValueError(
                f"Backend '{name}' has invalid tier '{tier}'. "
                f"Expected one of: {sorted(VALID_TIERS)}"
            )
        billing = str(entry.get("billing", "subscription")).strip().lower()
        if billing not in VALID_BILLING:
            raise ValueError(
                f"Backend '{name}' has invalid billing '{billing}'. "
                f"Expected one of: {sorted(VALID_BILLING)}"
            )
        require_explicit = bool(
            entry.get("require_explicit", billing == "pay_per_token")
        )
        backends[name] = BackendProfile(
            name=name,
            harness=harness,
            tier=tier,
            enabled=bool(entry.get("enabled", True)),
            billing=billing,
            require_explicit=require_explicit,
            model=str(entry.get("model", "")),
            best_for=str(entry.get("best_for", "")),
            sandbox=str(entry.get("sandbox", "workspace-write")),
            mode=str(entry.get("mode", "auto")),
            effort=str(entry.get("effort", "")),
            auto_approve=bool(entry.get("auto_approve", True)),
            extra_args=[str(x) for x in entry.get("extra_args", [])],
            command=[str(x) for x in entry.get("command", [])],
        )

    return BridgeConfig(
        config_path=path,
        max_depth=max_depth,
        default_timeout_seconds=default_timeout,
        backends=backends,
    )


def set_backend_enabled_in_file(
    config_path: Path, backend_name: str, enabled: bool
) -> bool:
    """Update `enabled = true|false` for a backend section in backends.toml."""
    text = config_path.read_text(encoding="utf-8")
    header_re = re.compile(
        rf"^(\[backends\.{re.escape(backend_name)}\][^\n]*)$", re.MULTILINE
    )
    match = header_re.search(text)
    if not match:
        raise KeyError(f"Section [backends.{backend_name}] not found in {config_path}")

    section_start = match.end()
    next_section = re.search(r"^\[", text[section_start:], re.MULTILINE)
    section_end = section_start + next_section.start() if next_section else len(text)
    section_body = text[section_start:section_end]

    bool_str = "true" if enabled else "false"
    enabled_re = re.compile(
        r"^(\s*enabled\s*=\s*)(true|false)([ \t]*(?:#[^\n]*)?)$", re.MULTILINE
    )
    if enabled_re.search(section_body):
        new_body = enabled_re.sub(rf"\g<1>{bool_str}\g<3>", section_body, count=1)
    else:
        new_body = f"\nenabled = {bool_str}" + section_body

    updated = text[:section_start] + new_body + text[section_end:]
    fd, tmp_name = tempfile.mkstemp(
        dir=str(config_path.parent),
        prefix=f".{config_path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated)
        os.replace(tmp_name, config_path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return enabled
