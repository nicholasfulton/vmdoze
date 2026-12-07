from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tests.fakes import make_service
from vmdoze.hypervisor import DomainState
from vmdoze.service import OperationRefused


async def test_wake_from_managed_save_waits_for_agent_and_syncs_clock(tmp_path: Path) -> None:
    service, hv, clock = make_service(tmp_path)
    dom = hv.domains["executor"]
    dom.has_managed_save = True
    dom.agent_ready_after = 5  # agent answers on the 6th ping

    result = await service.wake("executor", wait_for_ready=True)

    assert result["action"] == "restored from managed save"
    assert result["state"] == "running"
    assert result["guest_ready"] is True
    assert result["clock_synced"] is True
    assert dom.guest_time == pytest.approx(clock.wall())
    assert result["elapsed_seconds"] == pytest.approx(10, abs=0.5)  # 5 polls x 2s
    assert ("start", "executor") in hv.calls


async def test_wake_timeout(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path, ready_timeout=10)
    hv.domains["executor"].agent_ready_after = 10_000

    result = await service.wake("executor", wait_for_ready=True)

    assert result["state"] == "running"
    assert result["guest_ready"] is False
    assert result["clock_synced"] is False
    assert "did not answer within 10s" in result["note"]
    assert result["elapsed_seconds"] <= 10
    assert ("set_guest_time", "executor") not in hv.calls


async def test_wake_without_waiting_pings_once(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.domains["executor"].agent_ready_after = 3
    result = await service.wake("executor", wait_for_ready=False)
    assert result["guest_ready"] is False
    assert hv.calls.count(("agent_ping", "executor")) == 1


async def test_wake_resumes_paused(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.domains["executor"].state = DomainState.PAUSED
    result = await service.wake("executor", wait_for_ready=True)
    assert result["action"] == "resumed"
    assert ("resume", "executor") in hv.calls
    assert ("start", "executor") not in hv.calls


async def test_wake_already_running_resets_grace_not_cap(tmp_path: Path) -> None:
    service, _, clock = make_service(tmp_path)
    await service.wake("executor", wait_for_ready=False)
    rt = service.runtime["executor"]
    first_start = rt.running_since
    clock.advance(600)
    rt.idle_seconds = 500
    result = await service.wake("executor", wait_for_ready=True)
    assert result["action"] == "already running"
    assert result["clock_synced"] is False  # no restore, no need to sync
    assert rt.running_since == first_start
    assert rt.grace_until == clock.now + 15 * 60
    assert rt.idle_seconds == 0


async def test_wake_refused_in_transitional_state(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.domains["executor"].state = DomainState.SHUTTING_DOWN
    with pytest.raises(OperationRefused, match="cannot be woken"):
        await service.wake("executor", True)


async def test_clock_sync_failure_is_reported_not_fatal(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.fail_set_time = True
    result = await service.wake("executor", True)
    assert result["guest_ready"] is True
    assert result["clock_synced"] is False


async def test_sleep_and_noop(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    noop = await service.sleep("executor")
    assert noop["action"] == "none"
    assert "nothing to hibernate" in noop["message"]

    await service.wake("executor", False)
    result = await service.sleep("executor")
    assert result["action"] == "hibernated"
    assert result["managed_save_image"] is True
    assert hv.domains["executor"].state is DomainState.SHUT_OFF
    assert service.runtime["executor"].running is False


async def test_sleep_refused_with_file_hold_but_clears_tool_hold(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    await service.wake("executor", False)

    await service.hold("executor", 30)
    await service.sleep("executor")  # agent's own hold is cleared
    assert service.holds.status("executor").active is False

    await service.wake("executor", False)
    (tmp_path / "hold" / "executor").touch()
    with pytest.raises(OperationRefused, match="hold placed on the host"):
        await service.sleep("executor")
    with pytest.raises(OperationRefused):
        await service.shutdown("executor")
    assert hv.domains["executor"].state is DomainState.RUNNING


async def test_global_hold_file(tmp_path: Path) -> None:
    service, _, _ = make_service(tmp_path)
    (tmp_path / "hold" / "_all").touch()
    assert service.holds.status("executor").file_hold is True


async def test_shutdown(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    assert (await service.shutdown("executor"))["action"] == "none"
    await service.wake("executor", False)
    assert (await service.shutdown("executor"))["action"] == "acpi shutdown sent"
    assert ("shutdown", "executor") in hv.calls


async def test_hold_limits_and_expiry(tmp_path: Path) -> None:
    service, _, clock = make_service(tmp_path, max_hold_minutes=60)
    with pytest.raises(ValueError, match="at most 60"):
        await service.hold("executor", 61)
    with pytest.raises(ValueError):
        await service.hold("executor", 0)
    result = await service.hold("executor", 10)
    assert result["hold"]["tool_hold_remaining_seconds"] == 600
    clock.advance(601)
    assert service.holds.status("executor").active is False


async def test_release_reports_file_hold(tmp_path: Path) -> None:
    service, _, _ = make_service(tmp_path)
    (tmp_path / "hold" / "executor").touch()
    result = await service.release("executor")
    assert result["released"] is False
    assert "only a person" in result["note"]


async def test_status(tmp_path: Path) -> None:
    service, _, clock = make_service(tmp_path)
    status = await service.status("executor")
    assert status["state"] == "shut off"
    assert status["seconds_since_wake"] is None
    await service.wake("executor", False)
    clock.advance(90)
    status = await service.status("executor")
    assert status["seconds_since_wake"] == 90
    assert status["watcher"]["grace_remaining_seconds"] == 15 * 60 - 90
    assert status["watcher"]["hard_cap_remaining_seconds"] == 120 * 60 - 90


async def test_operations_on_same_vm_are_serialised(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.domains["executor"].agent_ready_after = 3
    wake = asyncio.create_task(service.wake("executor", True))
    await asyncio.sleep(0)
    assert service.lock("executor").locked()
    sleep = asyncio.create_task(service.sleep("executor"))
    woke = await wake
    slept = await sleep
    assert woke["guest_ready"] is True
    assert slept["action"] == "hibernated"
    ops = [op for op, _ in hv.calls if op in {"start", "managed_save", "set_guest_time"}]
    assert ops == ["start", "set_guest_time", "managed_save"]


async def test_allowlisted_but_undefined_vm(tmp_path: Path) -> None:
    from vmdoze.hypervisor import DomainNotFound

    service, hv, _ = make_service(tmp_path)
    del hv.domains["executor"]
    with pytest.raises(DomainNotFound, match="not defined on the host"):
        await service.status("executor")
