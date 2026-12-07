"""Entry point: validate config, then run the MCP server and the idle watcher together."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys

import uvicorn

from vmdoze import __version__
from vmdoze.clock import SystemClock
from vmdoze.config import AuthMode, Config, ConfigError, load_config
from vmdoze.holds import Holds
from vmdoze.hypervisor import HypervisorError, LibvirtHypervisor
from vmdoze.server import build_app
from vmdoze.service import VmService
from vmdoze.watcher import IdleWatcher

log = logging.getLogger("vmdoze")

NO_AUTH_BANNER = """
**********************************************************************
*  WARNING: AUTHENTICATION IS DISABLED (AUTH_MODE=none).             *
*  Anyone who can reach this port can wake and hibernate your VMs.   *
*  Only run like this behind Cloudflare Access or a similar gate,    *
*  with no published port and no untrusted containers on its network.*
**********************************************************************"""


def _describe(config: Config) -> None:
    log.info("vmdoze %s starting on port %d", __version__, config.port)
    for vm in config.vms.values():
        w = vm.watch
        log.info(
            "allowlisted %r perms=%s watch=%s grace=%gm idle=%gm cap=%gm cpu<%g%% net<%gKB/m",
            vm.name,
            ",".join(sorted(p.value for p in vm.perms)),
            "on" if config.watcher_enabled and w.enabled else "off",
            w.grace_minutes,
            w.idle_minutes,
            w.max_minutes,
            w.cpu_idle_pct,
            w.net_idle_kb,
        )
    log.info("auth mode: %s", config.auth.mode.value)
    if config.auth.mode is AuthMode.NONE:
        for line in NO_AUTH_BANNER.strip("\n").splitlines():
            log.warning(line)


async def _serve(config: Config) -> None:
    clock = SystemClock()
    hypervisor = LibvirtHypervisor(config.libvirt_uri, config.vms.keys())
    service = VmService(config, hypervisor, Holds(config.hold_dir, clock), clock)
    if not await service.is_alive():
        log.warning("libvirt at %s is not reachable yet; will keep retrying", config.libvirt_uri)

    server = uvicorn.Server(
        uvicorn.Config(
            build_app(service),
            host="0.0.0.0",  # noqa: S104
            port=config.port,
            log_level=config.log_level.lower(),
            access_log=config.log_level == "DEBUG",
            proxy_headers=False,
        )
    )
    watcher_task = None
    if config.watcher_enabled:
        watcher_task = asyncio.create_task(IdleWatcher(service).run(), name="idle-watcher")
    else:
        log.info("idle watcher disabled (WATCHER_ENABLED=false)")
    try:
        await server.serve()
    finally:
        if watcher_task is not None:
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task


def main() -> None:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"vmdoze: configuration error: {exc}", file=sys.stderr)
        sys.exit(2)
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    _describe(config)
    try:
        asyncio.run(_serve(config))
    except HypervisorError as exc:
        log.error("%s", exc)
        sys.exit(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
