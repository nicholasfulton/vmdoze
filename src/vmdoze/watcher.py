"""Idle watcher: samples allowlisted VMs and hibernates them when they go quiet.

Rules (per VM, evaluated every SAMPLE_SECONDS):
* A not-running -> running transition, by anyone, starts the grace period and the hard cap.
* A sample is idle when CPU% < cpu_idle_pct AND network KiB/min < net_idle_kb.
* Idle streak >= idle_minutes and grace over  -> hibernate.
* Running >= max_minutes since the last start  -> hibernate regardless of activity.
* Any active hold (file or tool) prevents hibernation entirely.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from vmdoze.config import VmConfig, WatchSettings
from vmdoze.hypervisor import DomainSample, DomainState
from vmdoze.service import ACTIVE_STATES, VmRuntime, VmService

log = logging.getLogger("vmdoze.watcher")


@dataclass(frozen=True)
class Metrics:
    cpu_pct: float
    net_kb_per_min: float
    interval_s: float


def compute_metrics(
    prev: DomainSample, prev_at: float, cur: DomainSample, now: float
) -> Metrics | None:
    interval = now - prev_at
    if interval <= 0:
        return None
    cpu_delta = cur.cpu_time_ns - prev.cpu_time_ns
    net_delta = cur.net_bytes - prev.net_bytes
    if cpu_delta < 0 or net_delta < 0:  # counters reset (VM restarted between samples)
        return None
    cpu_pct = cpu_delta / (interval * 1e9 * max(1, cur.vcpus)) * 100
    net_kb_per_min = net_delta / 1024 / (interval / 60)
    return Metrics(cpu_pct=cpu_pct, net_kb_per_min=net_kb_per_min, interval_s=interval)


@dataclass(frozen=True)
class Decision:
    hibernate: bool
    reason: str  # "idle", "max_minutes", or why not
    idle: bool | None


def decide(
    rt: VmRuntime, metrics: Metrics | None, now: float, watch: WatchSettings, held: bool
) -> Decision:
    """Update the idle streak in `rt` from `metrics` and say whether to hibernate."""
    idle: bool | None = None
    if metrics is not None:
        idle = metrics.cpu_pct < watch.cpu_idle_pct and metrics.net_kb_per_min < watch.net_idle_kb
        rt.idle_seconds = rt.idle_seconds + metrics.interval_s if idle else 0.0

    if held:
        return Decision(False, "hold", idle)
    if rt.running_since is not None and now - rt.running_since >= watch.max_minutes * 60:
        return Decision(True, "max_minutes", idle)
    in_grace = rt.grace_until is not None and now < rt.grace_until
    # Small tolerance so 15 samples of ~60s satisfy a 15-minute threshold despite jitter.
    if not in_grace and rt.idle_seconds >= watch.idle_minutes * 60 - 1:
        return Decision(True, "idle", idle)
    return Decision(False, "grace" if in_grace else "active", idle)


class IdleWatcher:
    def __init__(self, service: VmService) -> None:
        self.service = service
        self.config = service.config

    @property
    def watched(self) -> list[VmConfig]:
        return [vm for vm in self.config.vms.values() if vm.watch.enabled]

    async def run(self) -> None:
        log.info(
            "idle watcher started for %s (every %gs)",
            ", ".join(vm.name for vm in self.watched) or "no VMs",
            self.config.sample_seconds,
        )
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watcher tick failed")
            await self.service.clock.sleep(self.config.sample_seconds)

    async def tick(self) -> None:
        running: list[VmConfig] = []
        for vm in self.watched:
            try:
                info = await self.service.info(vm.name)
            except Exception as exc:
                log.warning("%s: state check failed: %s", vm.name, exc)
                continue
            # Paused VMs are left alone: someone paused them on purpose and they use no CPU.
            is_running = info.state in ACTIVE_STATES
            self.service.observe(vm, is_running)
            if info.state is DomainState.RUNNING:
                running.append(vm)
        if not running:
            return

        samples = await self.service.sample([vm.name for vm in running])
        now = self.service.clock.monotonic()
        for vm in running:
            cur = samples.get(vm.name)
            if cur is None:
                continue
            await self._evaluate(vm, cur, now)

    async def _evaluate(self, vm: VmConfig, cur: DomainSample, now: float) -> None:
        rt = self.service.runtime[vm.name]
        metrics = None
        if rt.prev_sample is not None and rt.prev_sample_at is not None:
            metrics = compute_metrics(rt.prev_sample, rt.prev_sample_at, cur, now)
        rt.prev_sample, rt.prev_sample_at = cur, now

        hold = self.service.holds.status(vm.name)
        decision = decide(rt, metrics, now, vm.watch, held=hold.active)

        since = (now - rt.running_since) / 60 if rt.running_since is not None else 0.0
        if metrics is None:
            log.info("%s: up=%.0fm (first sample)", vm.name, since)
        else:
            log.info(
                "%s: cpu=%.1f%% net=%.0fKB/m idle=%.0f/%gm up=%.0f/%gm%s%s",
                vm.name,
                metrics.cpu_pct,
                metrics.net_kb_per_min,
                rt.idle_seconds / 60,
                vm.watch.idle_minutes,
                since,
                vm.watch.max_minutes,
                " grace" if decision.reason == "grace" else "",
                " HOLD" if hold.active else "",
            )

        if decision.hibernate:
            log.info("%s: hibernating (%s)", vm.name, decision.reason)
            try:
                await self.service.hibernate_from_watcher(vm, decision.reason)
            except Exception as exc:
                log.error("%s: hibernate failed: %s", vm.name, exc)
