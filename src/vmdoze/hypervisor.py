"""The narrow hypervisor interface vmdoze is allowed to use.

This Protocol is the least-privilege boundary in code: it has no force-stop, reset,
define/undefine, XML or disk operations, so nothing above this layer can reach them.
`LibvirtHypervisor` is the only place that imports libvirt, and it additionally refuses
any domain name not in the allowlist it was constructed with (defence in depth).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

log = logging.getLogger(__name__)


class HypervisorError(RuntimeError):
    """A libvirt operation failed. The message is safe to show to the agent."""


class DomainNotFound(HypervisorError):
    """An allowlisted name does not exist on the host."""


class DomainState(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    SHUTTING_DOWN = "shutting down"
    SHUT_OFF = "shut off"
    CRASHED = "crashed"
    PM_SUSPENDED = "pmsuspended"
    OTHER = "other"


@dataclass(frozen=True)
class DomainInfo:
    state: DomainState
    has_managed_save: bool


@dataclass(frozen=True)
class DomainSample:
    cpu_time_ns: int
    net_bytes: int  # rx + tx summed over every interface
    vcpus: int


class Hypervisor(Protocol):
    def is_alive(self) -> bool: ...
    def info(self, name: str) -> DomainInfo: ...
    def start(self, name: str) -> None: ...
    def resume(self, name: str) -> None: ...
    def managed_save(self, name: str) -> None: ...
    def shutdown(self, name: str) -> None: ...
    def sample(self, names: Iterable[str]) -> dict[str, DomainSample]: ...
    def agent_ping(self, name: str, timeout_s: int) -> bool: ...
    def set_guest_time(self, name: str, epoch_seconds: float) -> None: ...


# --------------------------------------------------------------------------- libvirt


def _state_from_libvirt(code: int) -> DomainState:
    import libvirt

    return {
        libvirt.VIR_DOMAIN_RUNNING: DomainState.RUNNING,
        libvirt.VIR_DOMAIN_BLOCKED: DomainState.RUNNING,
        libvirt.VIR_DOMAIN_PAUSED: DomainState.PAUSED,
        libvirt.VIR_DOMAIN_SHUTDOWN: DomainState.SHUTTING_DOWN,
        libvirt.VIR_DOMAIN_SHUTOFF: DomainState.SHUT_OFF,
        libvirt.VIR_DOMAIN_CRASHED: DomainState.CRASHED,
        libvirt.VIR_DOMAIN_PMSUSPENDED: DomainState.PM_SUSPENDED,
    }.get(code, DomainState.OTHER)


def sum_net_bytes(stats: dict[str, Any]) -> int:
    total = 0
    for i in range(int(stats.get("net.count", 0))):
        total += int(stats.get(f"net.{i}.rx.bytes", 0)) + int(stats.get(f"net.{i}.tx.bytes", 0))
    return total


class LibvirtHypervisor:
    """Thread-safe wrapper over one libvirt connection, reconnecting on failure."""

    def __init__(self, uri: str, allowlist: Collection[str]) -> None:
        try:
            import libvirt
        except ImportError as exc:  # pragma: no cover - depends on image contents
            raise HypervisorError(
                "libvirt-python is not installed (install vmdoze[libvirt])"
            ) from exc
        self._libvirt: Any = libvirt
        # libvirt prints every error to stderr by default; we log them ourselves.
        libvirt.registerErrorHandler(lambda _ctx, _err: None, None)
        self._uri = uri
        self._allow = frozenset(allowlist)
        self._conn: Any = None
        self._lock = threading.RLock()

    # -- connection ---------------------------------------------------------------------------

    def _connection(self) -> Any:
        with self._lock:
            if self._conn is not None:
                try:
                    if self._conn.isAlive():
                        return self._conn
                except self._libvirt.libvirtError:
                    pass
                log.warning("libvirt connection lost; reconnecting")
                self._conn = None
            try:
                self._conn = self._libvirt.open(self._uri)
            except self._libvirt.libvirtError as exc:
                raise HypervisorError(f"cannot connect to libvirt at {self._uri}: {exc}") from exc
            return self._conn

    def is_alive(self) -> bool:
        try:
            self._connection().getLibVersion()
            return True
        except Exception:
            return False

    def _domain(self, name: str) -> Any:
        if name not in self._allow:  # second, independent allowlist check
            raise DomainNotFound(f"VM {name!r} is not allowlisted")
        try:
            return self._connection().lookupByName(name)
        except self._libvirt.libvirtError as exc:
            if exc.get_error_code() == self._libvirt.VIR_ERR_NO_DOMAIN:
                raise DomainNotFound(
                    f"VM {name!r} is allowlisted but not defined on the host"
                ) from None
            raise HypervisorError(f"libvirt lookup failed for {name!r}: {exc}") from exc

    def _call(self, name: str, what: str, fn: Any, *args: Any) -> Any:
        try:
            return fn(*args)
        except self._libvirt.libvirtError as exc:
            raise HypervisorError(f"{what} failed for {name!r}: {exc.get_error_message()}") from exc

    # -- operations ---------------------------------------------------------------------------

    def info(self, name: str) -> DomainInfo:
        dom = self._domain(name)
        state, _reason = self._call(name, "state query", dom.state)
        has_save = bool(self._call(name, "managed-save query", dom.hasManagedSaveImage, 0))
        return DomainInfo(state=_state_from_libvirt(state), has_managed_save=has_save)

    def start(self, name: str) -> None:
        dom = self._domain(name)
        self._call(name, "start", dom.create)  # restores the managed-save image if present

    def resume(self, name: str) -> None:
        dom = self._domain(name)
        self._call(name, "resume", dom.resume)

    def managed_save(self, name: str) -> None:
        dom = self._domain(name)
        self._call(name, "managedsave", dom.managedSave, 0)

    def shutdown(self, name: str) -> None:
        dom = self._domain(name)
        flag = self._libvirt.VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN
        self._call(name, "ACPI shutdown", dom.shutdownFlags, flag)

    def sample(self, names: Iterable[str]) -> dict[str, DomainSample]:
        lv = self._libvirt
        doms = []
        for name in names:
            try:
                doms.append(self._domain(name))
            except DomainNotFound:
                continue
        if not doms:
            return {}
        want = (
            lv.VIR_DOMAIN_STATS_CPU_TOTAL | lv.VIR_DOMAIN_STATS_INTERFACE | lv.VIR_DOMAIN_STATS_VCPU
        )
        try:
            records = self._connection().domainListGetStats(
                doms, want, lv.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE
            )
        except lv.libvirtError as exc:
            raise HypervisorError(f"domain stats failed: {exc.get_error_message()}") from exc
        out: dict[str, DomainSample] = {}
        for dom, stats in records:
            out[dom.name()] = DomainSample(
                cpu_time_ns=int(stats.get("cpu.time", 0)),
                net_bytes=sum_net_bytes(stats),
                vcpus=max(1, int(stats.get("vcpu.current", 1))),
            )
        return out

    def agent_ping(self, name: str, timeout_s: int) -> bool:
        import libvirt_qemu

        dom = self._domain(name)
        try:
            reply = libvirt_qemu.qemuAgentCommand(
                dom, json.dumps({"execute": "guest-ping"}), timeout_s, 0
            )
        except self._libvirt.libvirtError as exc:
            log.debug("guest-ping %s: %s", name, exc.get_error_message())
            return False
        return isinstance(reply, str) and '"return"' in reply

    def set_guest_time(self, name: str, epoch_seconds: float) -> None:
        dom = self._domain(name)
        seconds = int(epoch_seconds)
        nseconds = int((epoch_seconds - seconds) * 1e9)
        when = {"seconds": seconds, "nseconds": nseconds}
        self._call(name, "guest-set-time", dom.setTime, when, 0)
