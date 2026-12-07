from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes import FakeDomain, FakeHypervisor, make_service
from vmdoze.config import WatchSettings
from vmdoze.hypervisor import DomainSample, DomainState
from vmdoze.service import VmRuntime, VmService
from vmdoze.watcher import IdleWatcher, Metrics, compute_metrics, decide

MIN = 60.0
WATCH = WatchSettings(grace_minutes=15, idle_minutes=15, max_minutes=120)


# --------------------------------------------------------------------------- pure functions


def test_compute_metrics() -> None:
    prev = DomainSample(cpu_time_ns=0, net_bytes=0, vcpus=4)
    # 4 vCPUs for 60s = 240e9 ns of capacity; 12e9 ns used = 5%.
    cur = DomainSample(cpu_time_ns=12_000_000_000, net_bytes=300 * 1024, vcpus=4)
    m = compute_metrics(prev, 0, cur, 60)
    assert m is not None
    assert m.cpu_pct == pytest.approx(5.0)
    assert m.net_kb_per_min == pytest.approx(300)


def test_compute_metrics_scales_with_interval_and_handles_resets() -> None:
    prev = DomainSample(0, 0, 1)
    m = compute_metrics(prev, 0, DomainSample(6_000_000_000, 400 * 1024, 1), 120)
    assert m is not None
    assert m.cpu_pct == pytest.approx(5.0)
    assert m.net_kb_per_min == pytest.approx(200)
    assert compute_metrics(DomainSample(10, 10, 1), 0, DomainSample(5, 20, 1), 60) is None


def quiet() -> Metrics:
    return Metrics(cpu_pct=1, net_kb_per_min=10, interval_s=MIN)


def busy_cpu() -> Metrics:
    return Metrics(cpu_pct=50, net_kb_per_min=10, interval_s=MIN)


def busy_net() -> Metrics:
    return Metrics(cpu_pct=1, net_kb_per_min=5000, interval_s=MIN)


def rt_started_at(t: float) -> VmRuntime:
    return VmRuntime(running=True, running_since=t, grace_until=t + WATCH.grace_minutes * MIN)


def test_idle_after_streak_once_grace_passed() -> None:
    rt = rt_started_at(0)
    for minute in range(1, 15):
        assert not decide(rt, quiet(), minute * MIN, WATCH, held=False).hibernate
    d = decide(rt, quiet(), 15 * MIN, WATCH, held=False)
    assert d.hibernate and d.reason == "idle"


def test_grace_blocks_idle_hibernate() -> None:
    watch = WatchSettings(grace_minutes=30, idle_minutes=5, max_minutes=120)
    rt = VmRuntime(running=True, running_since=0, grace_until=30 * MIN)
    for minute in range(1, 30):
        d = decide(rt, quiet(), minute * MIN, watch, held=False)
        assert not d.hibernate
        if minute >= 5:
            assert d.reason == "grace"
    assert decide(rt, quiet(), 30 * MIN, watch, held=False).hibernate


@pytest.mark.parametrize("busy", [busy_cpu, busy_net])
def test_activity_resets_streak(busy: object) -> None:
    rt = rt_started_at(0)
    t = 0.0
    for _ in range(14):
        t += MIN
        decide(rt, quiet(), t, WATCH, held=False)
    t += MIN
    assert not decide(rt, busy(), t, WATCH, held=False).hibernate  # type: ignore[operator]
    assert rt.idle_seconds == 0
    for _ in range(14):
        t += MIN
        assert not decide(rt, quiet(), t, WATCH, held=False).hibernate
    t += MIN
    assert decide(rt, quiet(), t, WATCH, held=False).hibernate


def test_thresholds_are_strict() -> None:
    rt = rt_started_at(-100 * MIN)
    rt.grace_until = 0
    exactly = Metrics(cpu_pct=5.0, net_kb_per_min=10, interval_s=MIN)
    decide(rt, exactly, MIN, WATCH, held=False)
    assert rt.idle_seconds == 0


def test_hard_cap_regardless_of_activity() -> None:
    rt = rt_started_at(0)
    assert not decide(rt, busy_cpu(), 119 * MIN, WATCH, held=False).hibernate
    d = decide(rt, busy_cpu(), 120 * MIN, WATCH, held=False)
    assert d.hibernate and d.reason == "max_minutes"


def test_hold_blocks_everything() -> None:
    rt = rt_started_at(0)
    rt.idle_seconds = 10_000
    d = decide(rt, quiet(), 500 * MIN, WATCH, held=True)
    assert not d.hibernate and d.reason == "hold"


def test_missing_metrics_do_not_change_streak() -> None:
    rt = rt_started_at(0)
    rt.idle_seconds = 120
    decide(rt, None, 5 * MIN, WATCH, held=False)
    assert rt.idle_seconds == 120


# --------------------------------------------------------------------------- integration


class Sim:
    """Drives the watcher minute by minute against the fake hypervisor."""

    def __init__(self, service: VmService, hv: FakeHypervisor) -> None:
        self.service, self.hv = service, hv
        self.watcher = IdleWatcher(service)

    def dom(self, name: str = "executor") -> FakeDomain:
        return self.hv.domains[name]

    async def minute(self, cpu_pct: float = 1, net_kb: float = 0, name: str = "executor") -> None:
        d = self.hv.domains.get(name)
        if d is not None and d.state is DomainState.RUNNING:
            d.cpu_time_ns += int(cpu_pct / 100 * 60e9 * d.vcpus)
            d.net_bytes += int(net_kb * 1024)
        self.service.clock.advance(60)  # type: ignore[attr-defined]
        await self.watcher.tick()

    async def run_until_hibernated(self, limit: int, cpu_pct: float = 1) -> int | None:
        for minute in range(1, limit + 1):
            await self.minute(cpu_pct=cpu_pct)
            if self.dom().state is DomainState.SHUT_OFF:
                return minute
        return None


def sim(tmp_path: Path, **kw: object) -> Sim:
    service, hv, _ = make_service(tmp_path, **kw)  # type: ignore[arg-type]
    return Sim(service, hv)


async def test_externally_started_vm_gets_grace_then_hibernates(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.watcher.tick()  # shut off
    s.dom().state = DomainState.RUNNING  # started from the Unraid UI
    # First tick sees the transition; idle streak needs 15 samples after the baseline.
    minute = await s.run_until_hibernated(40)
    assert minute == 16
    assert s.dom().has_managed_save
    assert ("managed_save", "executor") in s.hv.calls


async def test_vm_already_running_at_startup_counts_as_wake(tmp_path: Path) -> None:
    s = sim(tmp_path, watch=WatchSettings(grace_minutes=30, idle_minutes=5))
    s.dom().state = DomainState.RUNNING
    minute = await s.run_until_hibernated(60)
    assert minute == 31  # first seen at minute 1, so 30 min grace ends at 31


async def test_busy_vm_stays_up_until_hard_cap(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.service.wake("executor", False)
    minute = await s.run_until_hibernated(200, cpu_pct=80)
    assert minute == 120


async def test_file_hold_prevents_hibernation_even_past_cap(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.service.wake("executor", False)
    (tmp_path / "hold" / "executor").touch()
    assert await s.run_until_hibernated(200) is None
    (tmp_path / "hold" / "executor").unlink()
    assert await s.run_until_hibernated(2) == 1  # cap already exceeded


async def test_tool_hold_expires(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.service.wake("executor", False)
    await s.service.hold("executor", 60)
    minute = await s.run_until_hibernated(200)
    assert minute == 60  # streak counted during the hold; acts as soon as it expires


async def test_wake_resets_grace_during_run(tmp_path: Path) -> None:
    s = sim(tmp_path, watch=WatchSettings(grace_minutes=10, idle_minutes=10))
    await s.service.wake("executor", False)
    for _ in range(9):
        await s.minute()
    await s.service.wake("executor", True)  # agent signals it's still working
    minute = await s.run_until_hibernated(40)
    assert minute == 10  # wake reset streak and grace; both need 10 more minutes


async def test_restart_between_samples_is_treated_as_new_wake(tmp_path: Path) -> None:
    s = sim(tmp_path)
    s.dom().state = DomainState.RUNNING
    await s.minute()
    s.dom().state = DomainState.SHUT_OFF  # hibernated by someone else
    await s.minute()
    assert s.service.runtime["executor"].running is False
    s.dom().state = DomainState.RUNNING
    await s.minute()
    rt = s.service.runtime["executor"]
    assert rt.running is True and rt.idle_seconds == 0
    assert rt.grace_until == s.service.clock.monotonic() + 15 * 60


async def test_paused_vm_is_left_alone(tmp_path: Path) -> None:
    s = sim(tmp_path)
    s.dom().state = DomainState.PAUSED
    for _ in range(200):
        await s.minute()
    assert s.dom().state is DomainState.PAUSED
    assert ("sample", "executor") not in s.hv.calls


async def test_watch_disabled_vm_and_secret_vm_untouched(tmp_path: Path) -> None:
    from vmdoze.config import Perm

    s = sim(tmp_path, vms={"executor": frozenset(Perm), "other": frozenset(Perm)})
    service = s.service
    # Disable watching for "other" by replacing its config.
    from dataclasses import replace

    other = service.config.vms["other"]
    service.config.vms["other"] = replace(  # type: ignore[index]
        other, watch=replace(other.watch, enabled=False)
    )
    s.dom("other").state = DomainState.RUNNING
    s.dom().state = DomainState.RUNNING
    for _ in range(130):
        await s.minute()
    assert s.dom().state is DomainState.SHUT_OFF
    assert s.dom("other").state is DomainState.RUNNING
    assert "secret-vm" not in s.hv.touched()
    assert "other" not in s.hv.touched()


async def test_watcher_skips_when_tool_holds_lock(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.service.wake("executor", False)
    s.service.runtime["executor"].running_since = -10_000  # well past the cap
    async with s.service.lock("executor"):
        await s.minute()
        await s.minute()
        assert s.dom().state is DomainState.RUNNING
    await s.minute()
    assert s.dom().state is DomainState.SHUT_OFF


async def test_watcher_survives_hypervisor_errors(tmp_path: Path) -> None:
    s = sim(tmp_path)
    await s.service.wake("executor", False)
    del s.hv.domains["executor"]  # VM undefined behind our back
    await s.minute()  # must not raise
