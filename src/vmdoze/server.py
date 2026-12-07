"""MCP tool definitions and the HTTP app."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from vmdoze import __version__
from vmdoze.auth import AuthMiddleware
from vmdoze.guard import AccessDenied
from vmdoze.hypervisor import HypervisorError
from vmdoze.service import OperationRefused, VmService

INSTRUCTIONS = """\
vmdoze controls a small allowlist of virtual machines that are hibernated most of the time.
Typical task workflow:
  1. vm_status(vm) to see the current state.
  2. vm_wake(vm) - starts or restores the VM and, by default, waits until the guest agent
     answers (can take a minute or two). Proceed when guest_ready is true.
  3. Do your work on the VM (e.g. wait for its browser to show up, then use it).
  4. vm_sleep(vm) as the very last step, even if the work failed.
If a task will run longer than the idle limit with little CPU/network activity, call
vm_hold(vm, minutes) first (if permitted) so the idle watcher does not hibernate it.
Never sleep or shut down a VM when vm_status reports a file hold: a person is using it.
"""

_EXPECTED = (AccessDenied, OperationRefused, HypervisorError, ValueError)


async def _tool_call[T](fn: Callable[[], Awaitable[T]]) -> T:
    try:
        return await fn()
    except _EXPECTED as exc:
        raise ToolError(str(exc)) from exc


def build_mcp(service: VmService) -> MCPServer:
    mcp: MCPServer = MCPServer(
        name="vmdoze",
        title="vmdoze",
        description="Wake, hibernate and check a small allowlist of VMs.",
        instructions=INSTRUCTIONS,
        version=__version__,
        log_level=service.config.log_level,  # type: ignore[arg-type]
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    idempotent = ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )

    @mcp.tool(annotations=read_only)
    async def vm_list() -> dict[str, Any]:
        """List the VMs you may manage, with the permissions granted for each and, where
        status is permitted, their current state. Use the exact names returned here."""
        return {"vms": await _tool_call(service.list_vms)}

    @mcp.tool(annotations=read_only)
    async def vm_status(vm: str) -> dict[str, Any]:
        """Get a VM's state ("running", "paused", "shut off", ...), whether a hibernation
        (managed-save) image exists, seconds since it was last woken, any active hold, and
        how long until the idle watcher would hibernate it. Call this first in a task."""
        return await _tool_call(lambda: service.status(vm))

    @mcp.tool(annotations=idempotent)
    async def vm_wake(vm: str, wait_for_ready: bool = True) -> dict[str, Any]:
        """Wake a VM: resume it if paused, otherwise start it (restoring from hibernation if a
        managed-save image exists). With wait_for_ready=true (recommended) this blocks until
        the QEMU guest agent answers or the server's ready timeout passes, then syncs the
        guest clock. Proceed with your work only when guest_ready is true. Calling it on an
        already running VM is safe and restarts the idle grace period.
        When your work is finished, always call vm_sleep as the last step."""
        return await _tool_call(lambda: service.wake(vm, wait_for_ready))

    @mcp.tool(annotations=idempotent)
    async def vm_sleep(vm: str) -> dict[str, Any]:
        """Hibernate a VM (libvirt managedsave): its memory is saved to disk and it stops
        using CPU/RAM; vm_wake restores it exactly where it was. Call this as the LAST step of
        every task, also after failures. Does nothing if the VM is not running. Refuses if a
        person placed a hold on the host. Clears any hold you set with vm_hold."""
        return await _tool_call(lambda: service.sleep(vm))

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, open_world_hint=False))
    async def vm_shutdown(vm: str) -> dict[str, Any]:
        """Ask the guest OS to power off via an ACPI power-button event (graceful). Prefer
        vm_sleep for normal use; only use this when explicitly asked to shut the VM down.
        Only available if the 'shutdown' permission was granted for this VM."""
        return await _tool_call(lambda: service.shutdown(vm))

    @mcp.tool(annotations=idempotent)
    async def vm_hold(vm: str, minutes: float) -> dict[str, Any]:
        """Keep the idle watcher from hibernating a VM for the given number of minutes (also
        suspends the max-runtime cap). Use before long, quiet work. vm_sleep and vm_release
        clear it. Only available if the 'hold' permission was granted for this VM."""
        return await _tool_call(lambda: service.hold(vm, minutes))

    @mcp.tool(annotations=idempotent)
    async def vm_release(vm: str) -> dict[str, Any]:
        """Remove a hold you set with vm_hold, letting the idle watcher work normally again."""
        return await _tool_call(lambda: service.release(vm))

    @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)  # type: ignore[untyped-decorator]
    async def healthz(_request: Request) -> Response:
        alive = await service.is_alive()
        return JSONResponse(
            {"status": "ok" if alive else "degraded", "libvirt": alive},
            status_code=200 if alive else 503,
        )

    return mcp


def build_app(service: VmService) -> AuthMiddleware:
    mcp = build_mcp(service)
    hosts = service.config.allowed_hosts
    security = (
        TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(hosts),
            allowed_origins=[f"https://{h}" for h in hosts],
        )
        if hosts
        else TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host="0.0.0.0",  # noqa: S104 - container listens on all interfaces
    )
    return AuthMiddleware(inner, service.config.auth)
