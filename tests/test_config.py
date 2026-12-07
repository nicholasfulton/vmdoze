from __future__ import annotations

import json
from pathlib import Path

import pytest

from vmdoze.config import DEFAULT_PERMS, AuthMode, ConfigError, Perm, load_config

TOKEN = "x" * 40
CF_TEAM = "t.cloudflareaccess.com"


def env(**kw: str) -> dict[str, str]:
    base = {"AUTH_TOKENS": TOKEN, "CONFIG_FILE": ""}
    base.update(kw)
    return base


def test_vms_env_with_and_without_perms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config(env(VMS="Executor VM:status,wake,sleep,hold; win11"))
    assert set(cfg.vms) == {"Executor VM", "win11"}
    assert cfg.vms["Executor VM"].perms == {Perm.STATUS, Perm.WAKE, Perm.SLEEP, Perm.HOLD}
    assert cfg.vms["win11"].perms == DEFAULT_PERMS
    assert cfg.defaults.idle_minutes == 15
    assert cfg.auth.mode is AuthMode.BEARER


def test_defaults(tmp_path: Path) -> None:
    cfg = load_config(env(VMS="a"))
    assert (cfg.ready_timeout, cfg.port, cfg.watcher_enabled) == (120, 8000, True)
    w = cfg.vms["a"].watch
    assert (w.grace_minutes, w.idle_minutes, w.max_minutes) == (15, 15, 120)
    assert (w.cpu_idle_pct, w.net_idle_kb) == (5, 200)


def test_env_thresholds_apply(tmp_path: Path) -> None:
    cfg = load_config(env(VMS="a", IDLE_MINUTES="30", CPU_IDLE_PCT="2.5", WATCHER_ENABLED="no"))
    assert cfg.vms["a"].watch.idle_minutes == 30
    assert cfg.vms["a"].watch.cpu_idle_pct == 2.5
    assert cfg.watcher_enabled is False


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"VMS": ""}, "no VMs configured"),
        ({"VMS": " ; ; "}, "allowlist is empty"),
        ({"VMS": "a:status,teleport"}, "unknown permission 'teleport'"),
        ({"VMS": "a:"}, "permission list is empty"),
        ({"VMS": "a; a"}, "duplicate VM name"),
        ({"VMS": "a/../b"}, "forbidden characters"),
        ({"VMS": "a:b:c"}, "JSON config file"),
        ({"VMS": "a", "IDLE_MINUTES": "soon"}, "IDLE_MINUTES must be a number"),
        ({"VMS": "a", "IDLE_MINUTES": "0"}, "between 1 and"),
        ({"VMS": "a", "WATCHER_ENABLED": "maybe"}, "true or false"),
        ({"VMS": "a", "AUTH_TOKENS": ""}, "AUTH_TOKENS is not set"),
        ({"VMS": "a", "AUTH_TOKENS": "short"}, "shorter than 32"),
        ({"VMS": "a", "AUTH_MODE": "magic"}, "AUTH_MODE must be one of"),
        ({"VMS": "a", "AUTH_MODE": "none"}, "requires ALLOW_NO_AUTH=true"),
        ({"VMS": "a", "AUTH_MODE": "cloudflare"}, "CF_ACCESS_TEAM_DOMAIN"),
        (
            {"VMS": "a", "AUTH_MODE": "cloudflare", "CF_ACCESS_TEAM_DOMAIN": CF_TEAM},
            "CF_ACCESS_AUD",
        ),
        ({"VMS": "a", "LOG_LEVEL": "LOUD"}, "LOG_LEVEL"),
    ],
)
def test_invalid_config_fails_fast(extra: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(env(**extra))


def test_no_auth_requires_explicit_opt_in() -> None:
    cfg = load_config(env(VMS="a", AUTH_MODE="none", ALLOW_NO_AUTH="true", AUTH_TOKENS=""))
    assert cfg.auth.mode is AuthMode.NONE


def test_cloudflare_mode() -> None:
    cfg = load_config(
        env(
            VMS="a",
            AUTH_MODE="cloudflare",
            CF_ACCESS_TEAM_DOMAIN="https://MyTeam.cloudflareaccess.com/",
            CF_ACCESS_AUD="abc123",
        )
    )
    assert cfg.auth.cf_team_domain == "myteam.cloudflareaccess.com"


def test_tokens_not_in_repr() -> None:
    cfg = load_config(env(VMS="a"))
    assert TOKEN not in repr(cfg)


def test_json_file(tmp_path: Path) -> None:
    path = tmp_path / "vmdoze.json"
    path.write_text(
        json.dumps(
            {
                "vms": {
                    "Executor: Ubuntu": {
                        "permissions": ["status", "wake", "sleep", "hold"],
                        "idle_minutes": 20,
                    },
                    "win11": {"permissions": ["status"], "watch": False},
                    "plain": {},
                }
            }
        )
    )
    cfg = load_config(env(CONFIG_FILE=str(path), IDLE_MINUTES="10"))
    assert cfg.vms["Executor: Ubuntu"].watch.idle_minutes == 20
    assert cfg.vms["Executor: Ubuntu"].watch.grace_minutes == 15
    assert cfg.vms["plain"].watch.idle_minutes == 10
    assert cfg.vms["plain"].perms == DEFAULT_PERMS
    assert cfg.vms["win11"].watch.enabled is False


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "invalid JSON"),
        ('{"vms": [], "extra": 1}', 'only a "vms" key'),
        ('{"vms": []}', "must be an object"),
        ('{"vms": {"a": {"permisions": ["status"]}}}', "unknown keys"),
        ('{"vms": {"a": {"idle_minutes": true}}}', "must be a number"),
        ('{"vms": {" a": {}}}', "whitespace"),
        ('{"vms": {}}', "allowlist is empty"),
    ],
)
def test_invalid_json_file(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "vmdoze.json"
    path.write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_config(env(CONFIG_FILE=str(path)))


def test_missing_explicit_config_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(env(CONFIG_FILE=str(tmp_path / "nope.json")))


def test_vms_and_file_together_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "vmdoze.json"
    path.write_text('{"vms": {"a": {}}}')
    with pytest.raises(ConfigError, match="use exactly one"):
        load_config(env(CONFIG_FILE=str(path), VMS="a"))
