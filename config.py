"""Central configuration for MemoryBridge.

Everything a self-hosting user might tune lives here, loaded from (in order of
precedence): environment variables → an optional per-install config file in the
data dir → built-in generic defaults. A fresh install works with ZERO config;
the config file only exists to override defaults (e.g. define routing domains).

Config file: ``$MEMORYBRIDGE_DATA/memorybridge.yaml`` (or ``.yml`` / ``.json``).
YAML needs PyYAML; JSON always works. See ``memorybridge.example.yaml``.

This module is import-side-effect-free (no store, no network) so any component
— server, ingestion, UI, CLI — can import it cheaply.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Profile identity — the ONE place the fallback name lives.
# --------------------------------------------------------------------------- #
# Consumers (the MCP server, the CLI, and any external integration) must resolve
# the active profile through profile() rather than hardcoding this literal. A
# hardcoded profile silently hides every other profile from that consumer, with
# no error and no log line — learned the hard way when a Hermes-side integration
# pinned itself to "default" and could not see five other profiles. See #197.
DEFAULT_PROFILE = "default"

# --------------------------------------------------------------------------- #
# Built-in defaults — a generic, single-profile setup with routing OFF.
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG: dict[str, Any] = {
    # Active memory profile. Override with MEMORYBRIDGE_PROFILE or config
    # `profile`. Read via profile() — never as a literal.
    "profile": DEFAULT_PROFILE,

    # Hard ceiling on total tokens the store will serve/hold before pruning
    # pressure. Override with MEMORYBRIDGE_MAX_TOKENS or config `max_total_tokens`.
    "max_total_tokens": 50000,

    # Domain auto-routing. Empty `domains` => routing is OFF and every fact goes
    # to the run's profile ("default" unless --profile says otherwise). Users who
    # want their memory split by area define domains + keywords here.
    "routing": {
        "domains": {},           # {"work": ["deadline", "sprint", ...], ...}
        "default_keywords": [],  # facts matching these are forced to "default"
        "anchors": {},           # {"work": ["acme"]} — pull a default-signal fact into a domain
        "custom_router": None,   # optional path to a .py exporting route_profile(fact, base_profile)
    },

    # Ingestion noise filter: extra regex patterns (case-insensitive) whose
    # matching lines are dropped at extraction as ephemeral ops telemetry. The
    # built-in generic set is always applied; this only ADDS to it.
    "noise_patterns": [],

    # Project-name aliases: collapse variant spellings to one canonical id in
    # `project:` tags. Shape: {"variant spelling": "canonical"} (keys are matched
    # case-insensitively). Empty by default (unknown ids pass through unchanged).
    "project_aliases": {},

    # Entity-name aliases: collapse variant spellings to one canonical id in
    # `entity:` tags. Shape: {"variant": "canonical"} or {"canonical": ["var1", "var2"]}.
    "entity_aliases": {},

    # Profile-to-token bindings: map bearer tokens or capability tokens to dedicated profiles.
    # Shape: {"<token>": "<profile_name>"} or env MEMORYBRIDGE_TOKEN_PROFILES='{"token1": "profile1"}'
    "token_profiles": {},

    # Sandboxed root for the ws_* workspace tools (F1). Empty allowlist below
    # means no writes permitted anywhere under it — deny by default; F1 ships
    # read tools live, writes stay locked until a prefix is configured here.
    "workspace_write_allowed": [],   # e.g. ["notes/", "scratch/"]

    # One-keeper sync contract (docs/ONE_KEEPER.md): which store is
    # canonical per profile, so MemoryBridge beside another memory system
    # is a declared relationship, not a second source of truth. Shape:
    # {"default": "memorybridge", "work": "external:MEMORY.md"}.
    # Empty = undeclared; `mb check` warns until it is set.
    "canonical": {},

    # Restating surfaces `mb check` greps for superseded phrasings:
    # export files (Memory Passport / model formats) and synced copies.
    # Paths may be files or directories (searched recursively for text
    # files). History/daily-note surfaces do not belong here; they may
    # keep the old words. Empty = data_dir/exports if it exists.
    "export_surfaces": [],
}


def data_dir() -> Path:
    """The mutable data directory (db, logs, inbox, config). Never the code dir."""
    return Path(os.environ.get("MEMORYBRIDGE_DATA", Path.home() / "memorybridge")).expanduser()


def workspace_root() -> Path:
    """Sandboxed root for the ws_* workspace tools (F1). Never the code dir."""
    return Path(os.environ.get(
        "MEMORYBRIDGE_WORKSPACE_ROOT",
        Path.home() / "memorybridge" / "workspace",
    )).expanduser()


def _find_config_file() -> Path | None:
    d = data_dir()
    for name in ("memorybridge.yaml", "memorybridge.yml", "memorybridge.json"):
        p = d / name
        if p.exists():
            return p
    return None


def _read_config_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text) or {}
    try:
        import yaml  # PyYAML
    except ImportError as e:  # pragma: no cover - depends on install
        raise RuntimeError(
            f"{path.name} is a YAML file but PyYAML is not installed. "
            f"Install it (`pip install pyyaml`) or use memorybridge.json instead."
        ) from e
    return yaml.safe_load(text) or {}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@lru_cache(maxsize=1)
def load() -> dict:
    """Return the merged config (defaults <- file <- env). Cached per process."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy of defaults
    path = _find_config_file()
    if path is not None:
        cfg = _deep_merge(cfg, _read_config_file(path))

    # Environment overrides for the handful of scalar knobs.
    env_tokens = os.environ.get("MEMORYBRIDGE_MAX_TOKENS")
    if env_tokens:
        try:
            cfg["max_total_tokens"] = int(env_tokens)
        except ValueError:
            pass
    env_profile = os.environ.get("MEMORYBRIDGE_PROFILE")
    if env_profile and env_profile.strip():
        cfg["profile"] = env_profile.strip()
    return cfg


def reset_cache() -> None:
    """Clear the cached config — used by tests and after `mb init`."""
    load.cache_clear()


def max_total_tokens() -> int:
    return int(load().get("max_total_tokens", DEFAULT_CONFIG["max_total_tokens"]))


def profile() -> str:
    """The active memory profile.

    Precedence: ``MEMORYBRIDGE_PROFILE`` env -> config ``profile`` ->
    ``DEFAULT_PROFILE``. Blank/whitespace-only values at any level are ignored
    rather than accepted, so an empty env var can't silently blank the profile.

    Every consumer should call this instead of hardcoding ``"default"``.
    """
    value = load().get("profile", DEFAULT_PROFILE)
    text = str(value).strip() if value is not None else ""
    return text or DEFAULT_PROFILE


def routing() -> dict:
    return load().get("routing", DEFAULT_CONFIG["routing"])


def noise_patterns() -> list[str]:
    return list(load().get("noise_patterns", []))


def project_aliases() -> dict:
    """{variant_lower: canonical} project-name aliases from config."""
    raw = load().get("project_aliases", {}) or {}
    return {str(k).strip().lower(): v for k, v in raw.items()}


def entity_aliases() -> dict[str, str]:
    """Return entity aliases normalized to lowercase.
    Supports either {"variant": "canonical"} or {"canonical": ["var1", "var2"]}.
    Returns a dict mapping lowercase variant -> lowercase canonical.
    """
    raw = load().get("entity_aliases", {}) or {}
    mapping: dict[str, str] = {}
    for k, v in raw.items():
        k_str = str(k).strip().lower().removeprefix("entity:")
        if isinstance(v, str):
            v_str = v.strip().lower().removeprefix("entity:")
            mapping[k_str] = v_str
        elif isinstance(v, (list, tuple, set)):
            for item in v:
                v_item = str(item).strip().lower().removeprefix("entity:")
                mapping[v_item] = k_str
    return mapping


def get_entity_alias_group(entity: str) -> set[str]:
    """Return the set of all aliases (including canonical and input forms) for an entity."""
    if not entity:
        return set()
    raw = entity.strip().lower().removeprefix("entity:")
    aliases = entity_aliases()
    canonical = aliases.get(raw, raw)
    group = {raw, canonical, f"entity:{raw}", f"entity:{canonical}"}
    for k, v in aliases.items():
        if v == canonical or k == canonical:
            group.update({k, f"entity:{k}", v, f"entity:{v}"})
    return group


def token_profiles() -> dict[str, str]:
    """Map of bearer/capability token to profile name from config or env."""
    env_val = os.environ.get("MEMORYBRIDGE_TOKEN_PROFILES", "").strip()
    if env_val:
        try:
            parsed = json.loads(env_val)
            if isinstance(parsed, dict):
                return {str(k).strip(): str(v).strip() for k, v in parsed.items()}
        except Exception:
            pass
    raw = load().get("token_profiles", {}) or {}
    return {str(k).strip(): str(v).strip() for k, v in raw.items()}


# Alias kept for the ws_* tools (workspace.py) — same cached merged config as
# load(), just named for what callers there are reading it for.
load_config = load



def canonical() -> dict:
    """Declared canonical store per profile (one-keeper contract)."""
    raw = load().get("canonical", {}) or {}
    return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(v).strip()}


def export_surfaces() -> list[Path]:
    """Restating surfaces for the propagation check.

    Config `export_surfaces` wins; default is data_dir/exports when it
    exists. Explicit paths are returned even if missing so `mb check`
    can report them rather than silently checking nothing.
    """
    raw = load().get("export_surfaces", []) or []
    if raw:
        return [Path(str(p)).expanduser() for p in raw]
    default = data_dir() / "exports"
    return [default] if default.exists() else []
