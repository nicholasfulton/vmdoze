"""VM operations shared by the MCP tools and the idle watcher.

All blocking libvirt calls run in a worker thread. Each VM has an asyncio lock, held for
every state-changing operation (including the wait-for-ready loop), so a manual sleep, a
wake and a watcher hibernate can never interleave on the same VM.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from vmdoze.clock import Clock
from vmdoze.config import Config, Perm, VmConfig
from vmdoze.guard import Guard
from vmdoze.holds import Holds
from vmdoze.hypervisor import DomainInfo, DomainSample, DomainState, Hypervisor

log = logging.getLogger(__name__)

T = TypeVar("T")

AGENT_PING_TIMEOUT_S = 3
READY_POLL_INTERVAL_S = 2.0
ACTIVE_STATES = {DomainState.RUNNING, DomainState.PAUSED}


class OperationRefused(RuntimeError):
    """The operation is valid but not allowed right now (e.g. a human hold)."""


@dataclass
class VmRuntime:
    """What we know about a VM between watcher ticks. Times are monotonic seconds."""

    running: bool | None = None  # None until first observed
    running_since: float | None = None  # last not-running -> running transition (hard cap)
    grace_until: float | None = None  # no idle hibernation before this
    idle_seconds: float = 0.0  # length of the current consecutive idle streak
    prev_sample: DomainSample | None = None
    prev_sample_at: float | None = None

    def reset_activity(self) -> None:
        self.idle_seconds = 0.0
        self.prev_sample = None
        self.prev_sample_at = None


class VmService:
    def __init__(self, config: Config, hypervisor: Hypervisor, holds: Holds, clock: Clock) -> None:
        self.config = config
        self.guard = Guard(config.vms)
        self.holds = holds
        self.clock = clock
        self._hv = hypervisor
        self._locks = {name: asyncio.Lock() for name in config.vms}
        self.runtime = {name: VmRuntime() for name in config.vms}

    # -- helpers --------------------------------------------------------------------------------

    async def _run(self, fn: Callable[..., T], *args: Any) -> T:
        return await asyncio.to_thread(fn, *args)

    def lock(self, name: str) -> asyncio.Lock:
        return self._locks[name]

    async def info(self, name: str) -> DomainInfo:
        return await self._run(self._hv.info, name)

    async def sample(self, names: list[str]) -> dict[str, DomainSample]:
        return await self._run(self._hv.sample, names)

    async def is_alive(self) -> bool:
        return await self._run(self._hv.is_alive)

    def observe(self, vm: VmConfig, running: bool) -> None:
        """Record an observed state. A not-running -> running transition starts grace and
        the hard cap, whoever started the VM (this server, the Unraid UI, anything else)."""
        rt = self.runtime[vm.name]
        now = self.clock.monotonic()
        if running and rt.running is not True:
            first = rt.running is None
            rt.running_since = now
            rt.grace_until = now + vm.watch.grace_minutes * 60
            rt.reset_activity()
            log.info(
                "%s: %s running; grace %g min",
                vm.name,
                "found" if first else "detected start,",
                vm.watch.grace_minutes,
            )
        elif not running:
            rt.running_since = None
            rt.grace_until = None
            rt.reset_activity()
        rt.running = running

    def _watch_dict(self, vm: VmConfig) -> dict[str, Any]:
        rt = self.runtime[vm.name]
        now = self.clock.monotonic()
        enabled = self.config.watcher_enabled and vm.watch.enabled
        out: dict[str, Any] = {"enabled": enabled}
        if enabled and rt.running and rt.running_since is not None:
            grace_left = max(0.0, (rt.grace_until or now) - now)
            cap_left = max(0.0, rt.running_since + vm.watch.max_minutes * 60 - now)
            out |= {
                "grace_remaining_seconds": round(grace_left),
                "idle_streak_seconds": round(rt.idle_seconds),
                "idle_hibernate_after_seconds": round(vm.watch.idle_minutes * 60),
                "hard_cap_remaining_seconds": round(cap_left),
            }
        return out

    # -- operations -----------------------------------------------------------------------------

    async def list_vms(self) -> list[dict[str, Any]]:
        out = []
        for name in self.guard.names:
            vm = self.config.vms[name]
            entry: dict[str, Any] = {
                "vm": name,
                "permissions": sorted(p.value for p in vm.perms),
            }
            if Perm.STATUS in vm.perms:
                try:
                    entry["state"] = (await self.info(name)).state.value
                except Exception as exc:
                    entry["state"] = f"unknown ({exc})"
            out.append(entry)
        return out

    async def status(self, name: object) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.STATUS)
        info = await self.info(vm.name)
        self.observe(vm, info.state in ACTIVE_STATES)
        rt = self.runtime[vm.name]
        uptime = (
            round(self.clock.monotonic() - rt.running_since)
            if rt.running and rt.running_since is not None
            else None
        )
        return {
            "vm": vm.name,
            "state": info.state.value,
            "managed_save_image": info.has_managed_save,
            "seconds_since_wake": uptime,
            "hold": self.holds.status(vm.name).as_dict(),
            "watcher": self._watch_dict(vm),
        }

    async def wake(self, name: object, wait_for_ready: bool) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.WAKE)
        started = self.clock.monotonic()
        async with self._locks[vm.name]:
            before = await self.info(vm.name)
            if before.state is DomainState.PAUSED:
                action = "resumed"
                await self._run(self._hv.resume, vm.name)
            elif before.state is DomainState.RUNNING:
                action = "already running"
            elif before.state in {DomainState.SHUT_OFF, DomainState.CRASHED}:
                action = "restored from managed save" if before.has_managed_save else "started"
                await self._run(self._hv.start, vm.name)
            else:
                raise OperationRefused(
                    f"VM {vm.name!r} is '{before.state.value}' and cannot be woken right now; "
                    "check vm_status again in a minute"
                )
            log.info("%s: wake requested -> %s", vm.name, action)

            self.observe(vm, True)
            # Every wake request restarts the grace period, even for an already running VM.
            rt = self.runtime[vm.name]
            rt.grace_until = self.clock.monotonic() + vm.watch.grace_minutes * 60
            rt.idle_seconds = 0.0

            result: dict[str, Any] = {"vm": vm.name, "action": action}
            if wait_for_ready:
                ready = await self._wait_for_agent(vm.name)
            else:
                ready = await self._run(self._hv.agent_ping, vm.name, AGENT_PING_TIMEOUT_S)
            clock_synced = False
            if ready and action != "already running":
                clock_synced = await self._sync_clock(vm.name)

            state = (await self.info(vm.name)).state
        elapsed = round(self.clock.monotonic() - started, 1)
        result |= {
            "state": state.value,
            "guest_ready": ready,
            "clock_synced": clock_synced,
            "elapsed_seconds": elapsed,
        }
        if not ready:
            result["note"] = (
                f"Guest agent did not answer within {self.config.ready_timeout:g}s. The VM is "
                "running but may still be booting; call vm_status or vm_wake again shortly."
                if wait_for_ready
                else "Guest agent not answering yet (wait_for_ready was false)."
            )
        return result

    async def _wait_for_agent(self, name: str) -> bool:
        deadline = self.clock.monotonic() + self.config.ready_timeout
        while True:
            if await self._run(self._hv.agent_ping, name, AGENT_PING_TIMEOUT_S):
                return True
            if self.clock.monotonic() + READY_POLL_INTERVAL_S > deadline:
                return False
            await self.clock.sleep(READY_POLL_INTERVAL_S)

    async def _sync_clock(self, name: str) -> bool:
        # Pass the host's time explicitly: a bare guest-set-time would copy the guest RTC,
        # which is just as stale after a managed-save restore.
        try:
            await self._run(self._hv.set_guest_time, name, self.clock.wall())
            return True
        except Exception as exc:
            log.warning("%s: guest clock sync failed: %s", name, exc)
            return False

    def _refuse_if_file_hold(self, vm: VmConfig, verb: str) -> None:
        hold = self.holds.status(vm.name)
        if hold.file_hold:
            raise OperationRefused(
                f"VM {vm.name!r} has a hold placed on the host (hold file); a person is "
                f"probably using it. Not going to {verb} it. Leave it running."
            )
        if self.holds.clear_tool_hold(vm.name):
            log.info("%s: tool hold cleared by %s", vm.name, verb)

    async def sleep(self, name: object) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.SLEEP)
        self._refuse_if_file_hold(vm, "hibernate")
        async with self._locks[vm.name]:
            return await self._hibernate_locked(vm, reason="requested via vm_sleep")

    async def _hibernate_locked(self, vm: VmConfig, reason: str) -> dict[str, Any]:
        info = await self.info(vm.name)
        if info.state not in ACTIVE_STATES:
            self.observe(vm, False)
            return {
                "vm": vm.name,
                "action": "none",
                "state": info.state.value,
                "managed_save_image": info.has_managed_save,
                "message": f"VM is '{info.state.value}', nothing to hibernate.",
            }
        started = self.clock.monotonic()
        await self._run(self._hv.managed_save, vm.name)
        self.observe(vm, False)
        elapsed = round(self.clock.monotonic() - started, 1)
        log.info("%s: hibernated (managedsave) in %.1fs: %s", vm.name, elapsed, reason)
        after = await self.info(vm.name)
        return {
            "vm": vm.name,
            "action": "hibernated",
            "state": after.state.value,
            "managed_save_image": after.has_managed_save,
            "elapsed_seconds": elapsed,
        }

    async def hibernate_from_watcher(self, vm: VmConfig, reason: str) -> bool:
        """Hibernate unless something changed since the decision. Never waits on the lock:
        if a tool call holds it, the watcher simply tries again next tick."""
        lock = self._locks[vm.name]
        if lock.locked():
            log.info("%s: skip watcher hibernate, another operation is in progress", vm.name)
            return False
        async with lock:
            rt = self.runtime[vm.name]
            if self.holds.status(vm.name).active:
                return False
            if reason == "idle" and rt.grace_until and rt.grace_until > self.clock.monotonic():
                return False  # woken again between the decision and now
            result = await self._hibernate_locked(vm, reason=f"watcher: {reason}")
            return bool(result["action"] == "hibernated")

    async def shutdown(self, name: object) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.SHUTDOWN)
        self._refuse_if_file_hold(vm, "shut down")
        async with self._locks[vm.name]:
            info = await self.info(vm.name)
            if info.state is not DomainState.RUNNING:
                return {
                    "vm": vm.name,
                    "action": "none",
                    "state": info.state.value,
                    "message": f"VM is '{info.state.value}'; ACPI shutdown needs a running VM.",
                }
            await self._run(self._hv.shutdown, vm.name)
            log.info("%s: ACPI shutdown requested", vm.name)
            return {
                "vm": vm.name,
                "action": "acpi shutdown sent",
                "message": "The guest OS decides when to power off; check vm_status.",
            }

    async def hold(self, name: object, minutes: float) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.HOLD)
        limit = self.config.max_hold_minutes
        if not (0 < minutes <= limit):
            raise ValueError(f"minutes must be greater than 0 and at most {limit:g}")
        self.holds.set_tool_hold(vm.name, minutes)
        log.info("%s: tool hold set for %g min", vm.name, minutes)
        return {"vm": vm.name, "hold": self.holds.status(vm.name).as_dict()}

    async def release(self, name: object) -> dict[str, Any]:
        vm = self.guard.resolve(name, Perm.HOLD)
        cleared = self.holds.clear_tool_hold(vm.name)
        if cleared:
            log.info("%s: tool hold released", vm.name)
        status = self.holds.status(vm.name)
        out: dict[str, Any] = {"vm": vm.name, "released": cleared, "hold": status.as_dict()}
        if status.file_hold:
            out["note"] = "A hold file on the host is still present; only a person can remove it."
        return out
