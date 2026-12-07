"""Allowlist and permission enforcement: the only path from an agent-supplied name to a VM."""

from __future__ import annotations

from collections.abc import Mapping

from vmdoze.config import Perm, VmConfig


class AccessDenied(PermissionError):
    """The request is not allowed. The message is safe to show to the agent."""


def _describe(value: object) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


class Guard:
    def __init__(self, vms: Mapping[str, VmConfig]) -> None:
        self._vms = dict(vms)

    @property
    def names(self) -> list[str]:
        return sorted(self._vms)

    def resolve(self, name: object, perm: Perm) -> VmConfig:
        """Return the VM config if `name` is exactly an allowlisted name holding `perm`.

        Matching is exact string equality: no case folding, trimming, Unicode normalisation,
        UUID or ID lookup. Anything else is reported the same way as a name that does not
        exist, so the agent cannot use errors to find out about non-allowlisted VMs.
        """
        vm = self._vms.get(name) if isinstance(name, str) else None
        if vm is None:
            raise AccessDenied(
                f"Unknown VM {_describe(name)}. Available VMs: {', '.join(self.names)}"
            )
        if perm not in vm.perms:
            granted = ", ".join(sorted(p.value for p in vm.perms))
            raise AccessDenied(
                f"Permission '{perm.value}' is not granted for VM {vm.name!r} (granted: {granted})"
            )
        return vm
