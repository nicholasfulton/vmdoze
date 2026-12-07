"""In-memory stand-ins for libvirt and time. No test touches a real hypervisor."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from vmdoze.config import (
    AuthConfig,
    AuthMode,
    Config,
    Perm,
    VmConfig,
    WatchSettings,
)
from vmdoze.holds import Holds
from vmdoze.hypervisor import DomainInfo, DomainNotFound, DomainSample, DomainState
from vmdoze.service import VmService


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.wall_offset = 1_700_000_000.0

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.wall_offset + self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class FakeDomain:
    state: DomainState = DomainState.SHUT_OFF
    has_managed_save: bool = False
    cpu_time_ns: int = 0
    net_bytes: int = 0
    vcpus: int = 2
    agent_ready_after: int = 0  # number of failed pings before the agent answers
    pings: int = 0
    guest_time: float | None = None


@dataclass
class FakeHypervisor:
    domains: dict[str, FakeDomain] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    alive: bool = True
    fail_set_time: bool = False

    def _dom(self, name: str) -> FakeDomain:
        if name not in self.domains:
            raise DomainNotFound(f"VM {name!r} is allowlisted but not defined on the host")
        return self.domains[name]

    def touched(self) -> set[str]:
        return {name for _op, name in self.calls}

    def is_alive(self) -> bool:
        return self.alive

    def info(self, name: str) -> DomainInfo:
        self.calls.append(("info", name))
        d = self._dom(name)
        return DomainInfo(state=d.state, has_managed_save=d.has_managed_save)

    def start(self, name: str) -> None:
        self.calls.append(("start", name))
        d = self._dom(name)
        assert d.state is DomainState.SHUT_OFF
        d.state = DomainState.RUNNING
        d.has_managed_save = False
        d.pings = 0
        d.cpu_time_ns = 0
        d.net_bytes = 0

    def resume(self, name: str) -> None:
        self.calls.append(("resume", name))
        d = self._dom(name)
        assert d.state is DomainState.PAUSED
        d.state = DomainState.RUNNING

    def managed_save(self, name: str) -> None:
        self.calls.append(("managed_save", name))
        d = self._dom(name)
        assert d.state in {DomainState.RUNNING, DomainState.PAUSED}
        d.state = DomainState.SHUT_OFF
        d.has_managed_save = True

    def shutdown(self, name: str) -> None:
        self.calls.append(("shutdown", name))
        self._dom(name).state = DomainState.SHUTTING_DOWN

    def sample(self, names: Iterable[str]) -> dict[str, DomainSample]:
        out = {}
        for name in names:
            self.calls.append(("sample", name))
            d = self.domains.get(name)
            if d is not None and d.state is DomainState.RUNNING:
                out[name] = DomainSample(d.cpu_time_ns, d.net_bytes, d.vcpus)
        return out

    def agent_ping(self, name: str, timeout_s: int) -> bool:
        self.calls.append(("agent_ping", name))
        d = self._dom(name)
        if d.state is not DomainState.RUNNING:
            return False
        d.pings += 1
        return d.pings > d.agent_ready_after

    def set_guest_time(self, name: str, epoch_seconds: float) -> None:
        self.calls.append(("set_guest_time", name))
        if self.fail_set_time:
            from vmdoze.hypervisor import HypervisorError

            raise HypervisorError("guest-set-time failed")
        self._dom(name).guest_time = epoch_seconds


ALL_PERMS = frozenset(Perm)


def make_config(
    tmp_path: Path,
    vms: dict[str, frozenset[Perm]] | None = None,
    watch: WatchSettings | None = None,
    **overrides: object,
) -> Config:
    watch = watch or WatchSettings()
    vms = vms if vms is not None else {"executor": ALL_PERMS}
    kwargs: dict[str, object] = {
        "vms": {n: VmConfig(name=n, perms=p, watch=watch) for n, p in vms.items()},
        "auth": AuthConfig(mode=AuthMode.NONE),
        "hold_dir": tmp_path / "hold",
        "ready_timeout": 20,
    }
    kwargs.update(overrides)
    return Config(**kwargs)  # type: ignore[arg-type]


def make_service(
    tmp_path: Path,
    hv: FakeHypervisor | None = None,
    clock: FakeClock | None = None,
    **config_kwargs: object,
) -> tuple[VmService, FakeHypervisor, FakeClock]:
    config = make_config(tmp_path, **config_kwargs)  # type: ignore[arg-type]
    if hv is None:
        hv = FakeHypervisor(
            domains={
                **{name: FakeDomain() for name in config.vms},
                # Exists on the "host" but is not allowlisted: must never be touched.
                "secret-vm": FakeDomain(state=DomainState.RUNNING),
            }
        )
    clock = clock or FakeClock()
    (tmp_path / "hold").mkdir(exist_ok=True)
    service = VmService(config, hv, Holds(config.hold_dir, clock), clock)
    return service, hv, clock
