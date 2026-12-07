from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes import ALL_PERMS, make_service
from vmdoze.config import Perm
from vmdoze.guard import AccessDenied

TRICKY_NAMES: list[object] = [
    "secret-vm",
    "Executor",
    "EXECUTOR",
    "executor ",
    " executor",
    "executor\n",
    "executor\x00",
    "executоr",  # Cyrillic 'o'
    "ｅｘｅｃｕｔｏｒ",  # full-width
    "executor​",  # zero-width space
    "../executor",
    "executor,secret-vm",
    "executor;secret-vm",
    "*",
    "",
    "1",
    "00000000-0000-0000-0000-000000000000",
    None,
    123,
    ["executor"],
]


@pytest.mark.parametrize("name", TRICKY_NAMES, ids=repr)
@pytest.mark.parametrize(
    "op",
    ["status", "wake", "sleep", "shutdown", "hold", "release"],
)
async def test_non_allowlisted_names_rejected(tmp_path: Path, name: object, op: str) -> None:
    service, hv, _ = make_service(tmp_path)
    calls = {
        "status": lambda: service.status(name),
        "wake": lambda: service.wake(name, True),
        "sleep": lambda: service.sleep(name),
        "shutdown": lambda: service.shutdown(name),
        "hold": lambda: service.hold(name, 10),
        "release": lambda: service.release(name),
    }
    with pytest.raises(AccessDenied, match="Unknown VM"):
        await calls[op]()
    assert hv.calls == []  # the hypervisor was never consulted


async def test_error_does_not_reveal_other_vms(tmp_path: Path) -> None:
    service, _, _ = make_service(tmp_path)
    with pytest.raises(AccessDenied) as exc:
        await service.status("secret-vm")
    assert str(exc.value).endswith("Available VMs: executor")
    # Same message shape for an existing-but-hidden VM and a nonexistent one.
    with pytest.raises(AccessDenied) as exc2:
        await service.status("does-not-exist")
    assert str(exc.value).replace("secret-vm", "X") == str(exc2.value).replace(
        "does-not-exist", "X"
    )


async def test_list_only_shows_allowlist(tmp_path: Path) -> None:
    service, hv, _ = make_service(
        tmp_path, vms={"executor": ALL_PERMS, "quiet": frozenset({Perm.WAKE})}
    )
    listed = await service.list_vms()
    assert [v["vm"] for v in listed] == ["executor", "quiet"]
    assert "state" not in listed[1]  # no status permission -> no state
    assert "secret-vm" not in hv.touched()


@pytest.mark.parametrize(
    ("perm", "op"),
    [
        (Perm.STATUS, "status"),
        (Perm.WAKE, "wake"),
        (Perm.SLEEP, "sleep"),
        (Perm.SHUTDOWN, "shutdown"),
        (Perm.HOLD, "hold"),
        (Perm.HOLD, "release"),
    ],
)
async def test_permissions_enforced(tmp_path: Path, perm: Perm, op: str) -> None:
    service, hv, _ = make_service(tmp_path, vms={"executor": ALL_PERMS - {perm}})
    calls = {
        "status": lambda: service.status("executor"),
        "wake": lambda: service.wake("executor", False),
        "sleep": lambda: service.sleep("executor"),
        "shutdown": lambda: service.shutdown("executor"),
        "hold": lambda: service.hold("executor", 10),
        "release": lambda: service.release("executor"),
    }
    with pytest.raises(AccessDenied, match=f"Permission '{perm.value}' is not granted"):
        await calls[op]()
    assert hv.calls == []


async def test_default_perms_exclude_shutdown(tmp_path: Path) -> None:
    from vmdoze.config import DEFAULT_PERMS

    service, _, _ = make_service(tmp_path, vms={"executor": DEFAULT_PERMS})
    with pytest.raises(AccessDenied):
        await service.shutdown("executor")


def test_hypervisor_protocol_has_no_destructive_operations() -> None:
    from vmdoze.hypervisor import Hypervisor, LibvirtHypervisor

    forbidden = {"destroy", "reset", "reboot", "undefine", "define", "xml", "disk", "delete"}
    for cls in (Hypervisor, LibvirtHypervisor):
        names = {n.lower() for n in dir(cls) if not n.startswith("__")}
        assert not {n for n in names for bad in forbidden if bad in n}
