"""Configuration: env vars plus an optional JSON file, validated once at startup.

Everything here is pure (takes a mapping, returns frozen dataclasses) so it is easy to test.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised for any invalid configuration. The message is meant for humans."""


class Perm(StrEnum):
    STATUS = "status"
    WAKE = "wake"
    SLEEP = "sleep"
    SHUTDOWN = "shutdown"
    HOLD = "hold"


DEFAULT_PERMS: frozenset[Perm] = frozenset({Perm.STATUS, Perm.WAKE, Perm.SLEEP})


class AuthMode(StrEnum):
    BEARER = "bearer"
    CLOUDFLARE = "cloudflare"
    NONE = "none"


MIN_TOKEN_LENGTH = 32
DEFAULT_CONFIG_FILE = "/config/vmdoze.json"
MAX_VM_NAME_LENGTH = 200
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_TEAM_DOMAIN = re.compile(r"^[a-z0-9-]+\.cloudflareaccess\.com$")


@dataclass(frozen=True)
class WatchSettings:
    """Idle-watcher thresholds. Global defaults come from env; each VM may override."""

    enabled: bool = True
    grace_minutes: float = 15
    idle_minutes: float = 15
    max_minutes: float = 120
    cpu_idle_pct: float = 5
    net_idle_kb: float = 200  # KiB per minute, rx+tx summed over all interfaces


@dataclass(frozen=True)
class VmConfig:
    name: str
    perms: frozenset[Perm]
    watch: WatchSettings


@dataclass(frozen=True)
class AuthConfig:
    mode: AuthMode
    tokens: tuple[str, ...] = ()
    cf_team_domain: str = ""
    cf_aud: str = ""

    def __repr__(self) -> str:  # never print secrets
        return f"AuthConfig(mode={self.mode.value}, tokens={len(self.tokens)})"


@dataclass(frozen=True)
class Config:
    vms: Mapping[str, VmConfig]
    auth: AuthConfig
    watcher_enabled: bool = True
    sample_seconds: float = 60
    ready_timeout: float = 120
    max_hold_minutes: float = 480
    hold_dir: Path = Path("/data/hold")
    port: int = 8000
    log_level: str = "INFO"
    libvirt_uri: str = "qemu:///system"
    allowed_hosts: tuple[str, ...] = ()
    defaults: WatchSettings = field(default_factory=WatchSettings)


# --------------------------------------------------------------------------- parsing helpers


def _parse_bool(key: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} must be true or false, got {raw!r}")


def _parse_number(key: str, raw: object, *, minimum: float, maximum: float) -> float:
    if isinstance(raw, bool):
        raise ConfigError(f"{key} must be a number, got {raw!r}")
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ConfigError(f"{key} must be a number, got {raw!r}") from None
    if not (minimum <= value <= maximum):
        raise ConfigError(f"{key} must be between {minimum:g} and {maximum:g}, got {value:g}")
    return value


def _env_number(
    env: Mapping[str, str], key: str, default: float, *, minimum: float, maximum: float
) -> float:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    return _parse_number(key, raw, minimum=minimum, maximum=maximum)


def validate_vm_name(name: object, source: str) -> str:
    """VM names must be safe to use as a file name in the hold directory and unambiguous."""
    if not isinstance(name, str) or not name:
        raise ConfigError(f"{source}: VM name must be a non-empty string")
    if name != name.strip():
        raise ConfigError(f"{source}: VM name {name!r} has leading/trailing whitespace")
    if len(name) > MAX_VM_NAME_LENGTH:
        raise ConfigError(f"{source}: VM name is longer than {MAX_VM_NAME_LENGTH} characters")
    if _CONTROL_CHARS.search(name) or "/" in name or name in {".", ".."}:
        raise ConfigError(f"{source}: VM name {name!r} contains forbidden characters")
    return name


def parse_perms(raw: object, source: str) -> frozenset[Perm]:
    items: list[object]
    if isinstance(raw, str):
        items = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ConfigError(f"{source}: permissions must be a list of strings")
    perms: set[Perm] = set()
    for item in items:
        try:
            perms.add(Perm(str(item).strip().lower()))
        except ValueError:
            allowed = ", ".join(p.value for p in Perm)
            raise ConfigError(
                f"{source}: unknown permission {item!r} (allowed: {allowed})"
            ) from None
    if not perms:
        raise ConfigError(f"{source}: permission list is empty")
    return frozenset(perms)


_WATCH_KEYS: dict[str, tuple[float, float]] = {
    "grace_minutes": (0, 24 * 60),
    "idle_minutes": (1, 24 * 60),
    "max_minutes": (1, 7 * 24 * 60),
    "cpu_idle_pct": (0, 100),
    "net_idle_kb": (0, 10_000_000),
}


def _parse_vms_env(raw: str, defaults: WatchSettings) -> dict[str, VmConfig]:
    """``VMS="Executor VM:status,wake,sleep; win11"`` (perms optional)."""
    vms: dict[str, VmConfig] = {}
    for idx, entry in enumerate(raw.split(";")):
        entry = entry.strip()
        if not entry:
            continue
        source = f"VMS entry {idx + 1}"
        name_part, sep, perm_part = entry.partition(":")
        name = validate_vm_name(name_part.strip(), source)
        if ":" in perm_part:
            raise ConfigError(f"{source}: VM names containing ':' must use the JSON config file")
        perms = parse_perms(perm_part, source) if sep else DEFAULT_PERMS
        if name in vms:
            raise ConfigError(f"{source}: duplicate VM name {name!r}")
        vms[name] = VmConfig(name=name, perms=perms, watch=defaults)
    return vms


def _parse_vms_file(path: Path, defaults: WatchSettings) -> dict[str, VmConfig]:
    """JSON: {"vms": {"<name>": {"permissions": [...], "idle_minutes": 20, ...}}}."""
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON at line {exc.lineno}: {exc.msg}") from None
    if not isinstance(data, dict) or set(data) - {"vms"}:
        raise ConfigError(f'{path}: top level must be an object with only a "vms" key')
    raw_vms = data.get("vms")
    if not isinstance(raw_vms, dict):
        raise ConfigError(f'{path}: "vms" must be an object mapping VM name -> settings')

    vms: dict[str, VmConfig] = {}
    for name, settings in raw_vms.items():
        source = f"{path}: vms[{name!r}]"
        validate_vm_name(name, source)
        if settings is None:
            settings = {}
        if not isinstance(settings, dict):
            raise ConfigError(f"{source} must be an object")
        unknown = set(settings) - {"permissions", "watch", *_WATCH_KEYS}
        if unknown:
            raise ConfigError(f"{source}: unknown keys {sorted(unknown)}")
        perms = (
            parse_perms(settings["permissions"], source)
            if "permissions" in settings
            else DEFAULT_PERMS
        )
        overrides: dict[str, Any] = {}
        for key, (lo, hi) in _WATCH_KEYS.items():
            if key in settings:
                overrides[key] = _parse_number(
                    f"{source}.{key}", settings[key], minimum=lo, maximum=hi
                )
        if "watch" in settings:
            if not isinstance(settings["watch"], bool):
                raise ConfigError(f"{source}.watch must be true or false")
            overrides["enabled"] = settings["watch"]
        watch = WatchSettings(**{**defaults.__dict__, **overrides})
        vms[name] = VmConfig(name=name, perms=perms, watch=watch)
    return vms


def _parse_auth(env: Mapping[str, str]) -> AuthConfig:
    raw_mode = env.get("AUTH_MODE", "bearer").strip().lower() or "bearer"
    try:
        mode = AuthMode(raw_mode)
    except ValueError:
        raise ConfigError(
            f"AUTH_MODE must be one of {', '.join(m.value for m in AuthMode)}, got {raw_mode!r}"
        ) from None
    allow_no_auth = _parse_bool("ALLOW_NO_AUTH", env.get("ALLOW_NO_AUTH", "false"))

    if mode is AuthMode.NONE:
        if not allow_no_auth:
            raise ConfigError(
                "AUTH_MODE=none requires ALLOW_NO_AUTH=true. Only do this when something in front "
                "(e.g. Cloudflare Access) authenticates every request and nothing else can reach "
                "this container."
            )
        return AuthConfig(mode=mode)

    if mode is AuthMode.CLOUDFLARE:
        team = env.get("CF_ACCESS_TEAM_DOMAIN", "").strip().lower()
        team = team.removeprefix("https://").rstrip("/")
        aud = env.get("CF_ACCESS_AUD", "").strip()
        if not _TEAM_DOMAIN.match(team):
            raise ConfigError(
                "AUTH_MODE=cloudflare requires CF_ACCESS_TEAM_DOMAIN like "
                "'yourteam.cloudflareaccess.com'"
            )
        if not aud:
            raise ConfigError(
                "AUTH_MODE=cloudflare requires CF_ACCESS_AUD (the Access application's AUD tag)"
            )
        return AuthConfig(mode=mode, cf_team_domain=team, cf_aud=aud)

    tokens = tuple(t.strip() for t in env.get("AUTH_TOKENS", "").split(",") if t.strip())
    if not tokens:
        raise ConfigError(
            "AUTH_TOKENS is not set. Generate one with `openssl rand -hex 32` "
            "(comma-separate several to rotate), or see AUTH_MODE for alternatives."
        )
    for i, token in enumerate(tokens, start=1):
        if len(token) < MIN_TOKEN_LENGTH:
            raise ConfigError(
                f"AUTH_TOKENS entry {i} is shorter than {MIN_TOKEN_LENGTH} characters"
            )
    return AuthConfig(mode=mode, tokens=tokens)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    defaults = WatchSettings(
        enabled=True,
        grace_minutes=_env_number(env, "GRACE_MINUTES", 15, minimum=0, maximum=24 * 60),
        idle_minutes=_env_number(env, "IDLE_MINUTES", 15, minimum=1, maximum=24 * 60),
        max_minutes=_env_number(env, "MAX_MINUTES", 120, minimum=1, maximum=7 * 24 * 60),
        cpu_idle_pct=_env_number(env, "CPU_IDLE_PCT", 5, minimum=0, maximum=100),
        net_idle_kb=_env_number(env, "NET_IDLE_KB", 200, minimum=0, maximum=10_000_000),
    )

    vms_env = env.get("VMS", "").strip()
    file_env = env.get("CONFIG_FILE", "").strip()
    config_path = Path(file_env or DEFAULT_CONFIG_FILE)
    use_file = bool(file_env) or config_path.is_file()

    if vms_env and use_file:
        raise ConfigError(
            f"both VMS and a config file ({config_path}) are present; use exactly one"
        )
    if use_file:
        vms = _parse_vms_file(config_path, defaults)
    elif vms_env:
        vms = _parse_vms_env(vms_env, defaults)
    else:
        raise ConfigError(
            f"no VMs configured: set VMS='name:status,wake,sleep' or mount {DEFAULT_CONFIG_FILE}"
        )
    if not vms:
        raise ConfigError("the VM allowlist is empty")

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError(f"LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {log_level!r}")

    allowed_hosts = tuple(h.strip() for h in env.get("ALLOWED_HOSTS", "").split(",") if h.strip())

    return Config(
        vms=vms,
        auth=_parse_auth(env),
        watcher_enabled=_parse_bool("WATCHER_ENABLED", env.get("WATCHER_ENABLED", "true")),
        sample_seconds=_env_number(env, "SAMPLE_SECONDS", 60, minimum=5, maximum=600),
        ready_timeout=_env_number(env, "READY_TIMEOUT", 120, minimum=1, maximum=1800),
        max_hold_minutes=_env_number(env, "MAX_HOLD_MINUTES", 480, minimum=1, maximum=7 * 24 * 60),
        hold_dir=Path(env.get("HOLD_DIR", "/data/hold").strip() or "/data/hold"),
        port=int(_env_number(env, "PORT", 8000, minimum=1, maximum=65535)),
        log_level=log_level,
        libvirt_uri=env.get("LIBVIRT_URI", "qemu:///system").strip() or "qemu:///system",
        allowed_hosts=allowed_hosts,
        defaults=defaults,
    )
