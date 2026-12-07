# vmdoze

A small, least-privilege [MCP](https://modelcontextprotocol.io) server that lets an AI agent
**wake, hibernate and check a short allowlist of libvirt VMs** — plus a built-in **idle
watcher** that hibernates them when they go quiet. Shipped as a Docker container for Unraid
(works on any libvirt/QEMU host).

**Why:** I wanted a VM that sleeps (libvirt `managedsave`) almost all of the time and is woken
by Claude scheduled tasks to do browser automation. Existing Unraid MCP servers expose the
whole server — array, shares, containers, every VM — which is far too much to put on the
internet. vmdoze can only ever do four things to the VMs you name, and nothing else is visible.

## Security — read this first

* **Mounting the libvirt socket is effectively root on the host.** Anything that can talk
  to that socket can define a VM that mounts your disks. vmdoze never exposes such
  operations, but the container itself holds that power.
* **The allowlist and authentication are the real security boundary.** VMs not on the
  allowlist are never listed, looked up or touched; names are matched exactly (no case
  folding, trimming, Unicode normalisation, UUIDs or IDs), and the libvirt layer enforces the
  allowlist a second time.
* The code-level interface to libvirt (`hypervisor.py`) contains only: state query, start,
  resume, managedsave, ACPI shutdown, stats, guest-agent ping and set-time. There is no
  force-stop, reset, define/undefine, XML or disk access to misuse.
* **Never publish the port.** Reach it only through Cloudflare Tunnel or a reverse proxy on
  a shared Docker network. The container refuses to start without auth unless you explicitly
  set `AUTH_MODE=none` *and* `ALLOW_NO_AUTH=true` (and then logs a loud warning).
* The container runs as uid 99 / gid 100 (`nobody:users`), read-only root FS, all
  capabilities dropped. That works because Unraid's `libvirt-sock` is `root:users 0770`.
  If your host differs, check `ls -ln /var/run/libvirt/` and set `--user` / `--group-add`
  to a group that can use the socket (as a last resort, root).
* Errors shown to the agent only mention allowlisted VMs; unexpected internal errors are
  masked by the MCP SDK.

## Tools

| Tool | Permission | What it does |
|---|---|---|
| `vm_list()` | – | Allowlisted VMs, their permissions and (if `status` granted) state |
| `vm_status(vm)` | `status` | State, managed-save image present, seconds since wake, hold, watcher countdowns |
| `vm_wake(vm, wait_for_ready=true)` | `wake` | Resume if paused, else start (restores managed save). Waits for `guest-ping`, then syncs the guest clock to the host's time. Returns `guest_ready`, `clock_synced`, `elapsed_seconds`. Restarts the grace period. |
| `vm_sleep(vm)` | `sleep` | `managedsave` (hibernate). No-op if not running. Refuses if a host hold file exists. |
| `vm_shutdown(vm)` | `shutdown` | Graceful ACPI power-button shutdown |
| `vm_hold(vm, minutes)` / `vm_release(vm)` | `hold` | Temporarily stop the watcher hibernating the VM (≤ `MAX_HOLD_MINUTES`) |

Default permissions are `status,wake,sleep`; `shutdown` and `hold` must be granted
explicitly. Tool descriptions tell the agent the intended order: status → wake → work →
sleep as the last step.

## Idle watcher

Every `SAMPLE_SECONDS` (60) it reads libvirt domain stats for each watched VM:

* **CPU %** = Δ cpu time / (interval × vCPUs) × 100, **network** = Δ(rx+tx bytes over all
  interfaces) in KiB/min.
* A sample is **idle** when CPU < `CPU_IDLE_PCT` **and** network < `NET_IDLE_KB`.
* Any not-running → running transition — via vmdoze, the Unraid UI, anything — starts a
  **grace period** (`GRACE_MINUTES`) and the **hard cap** clock. A VM found already running
  when vmdoze starts is treated the same way.
* After `IDLE_MINUTES` of consecutive idle samples, once grace is over → `managedsave`.
* `MAX_MINUTES` after the start → `managedsave` regardless of activity.
* **Holds** block both: a file `/data/hold/<vm name>` (or `/data/hold/_all`) on the mounted
  volume, or an agent's `vm_hold`. File holds also make `vm_sleep`/`vm_shutdown` refuse,
  so a scheduled task can't hibernate a VM you're using.
* `vm_wake` on an already-running VM restarts the grace period and idle streak, but not the
  hard cap.
* Paused VMs are left alone. The watcher never waits on a VM that a tool call is busy with;
  it retries next tick.

One log line per running VM per minute:

```
Executor: cpu=1.2% net=34KB/m idle=7/15m up=22/120m
```

## Setup

### 1. Prepare the guest VM

1. Install and enable the guest agent inside the VM:
   `sudo apt install qemu-guest-agent && sudo systemctl enable --now qemu-guest-agent`
2. Make sure the VM's XML has the agent channel (Unraid adds it for most templates — check
   with *Edit → XML view*):
   ```xml
   <channel type='unix'>
     <target type='virtio' name='org.qemu.guest_agent.0'/>
   </channel>
   ```
3. **Disable sleep/suspend/screen-lock inside the guest OS** (e.g.
   `sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`
   and turn off automatic suspend in the desktop settings). Hibernation is vmdoze's job; a
   guest that suspends itself looks "paused/pmsuspended" and won't wake via the agent.
4. Test from the Unraid terminal:
   `virsh qemu-agent-command "<VM name>" '{"execute":"guest-ping"}'` should print `{"return":{}}`,
   and `virsh managedsave "<VM name>"` followed by `virsh start "<VM name>"` should restore it.

### 2. Storage

Hibernation writes the guest's RAM to disk and wake reads it back, so put both on fast storage:

* Keep the **vdisk on SSD/NVMe** (a cache pool share), not the parity array.
* The managed-save image goes to `/var/lib/libvirt/qemu/save/`, which on Unraid lives in
  the libvirt storage on the **`system` share — make sure that share is on the cache pool**.
  Check free space with `df -h /var/lib/libvirt/qemu/save` on the host: it must hold roughly
  the VM's RAM size. The default `libvirt.img` is small; enlarge it under
  *Settings → VM Manager* (with the VM service stopped) if needed.

### 3. Install the container

**Unraid:** add `unraid/vmdoze.xml` as a template (or install from Community Applications),
pick the Docker network your cloudflared / reverse proxy uses, and set:

* `AUTH_MODE` and the matching secret (see below),
* the allowlist: put `vmdoze.json` in `/mnt/user/appdata/vmdoze/config/`:
  ```json
  { "vms": { "Executor": { "permissions": ["status", "wake", "sleep", "hold"] } } }
  ```
  Per-VM overrides: `grace_minutes`, `idle_minutes`, `max_minutes`, `cpu_idle_pct`,
  `net_idle_kb`, `watch` (true/false). Or use the `VMS` env var instead:
  `VMS="Executor:status,wake,sleep,hold; Other VM"`.

**docker compose:** see `docker-compose.yml`, `.env.example`, `vmdoze.example.json`.

### 4. Authentication

claude.ai custom connectors support OAuth, a static API key sent as a header, or no auth.
vmdoze supports:

* **`AUTH_MODE=bearer`** (default) — `AUTH_TOKENS` holds one or more ≥32-char tokens
  (`openssl rand -hex 32`); clients send `Authorization: Bearer <token>`. Works on every
  Claude plan, never expires (good for unattended scheduled tasks). Rotate by adding a
  second token, updating the connector, then removing the old one.
* **`AUTH_MODE=cloudflare`** — put the hostname behind a Cloudflare Access self-hosted
  application (with *Managed OAuth* so claude.ai can sign in) and set
  `CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD`. vmdoze verifies the `Cf-Access-Jwt-Assertion`
  header on every request (RS256, issuer, audience, expiry), so anything reaching the
  container without going through Access — e.g. another container on the network — is
  rejected. Cloudflare recommends this validation whenever Managed OAuth is used.
* **`AUTH_MODE=none` + `ALLOW_NO_AUTH=true`** — only if something in front authenticates
  every request *and* nothing untrusted can reach the container's network.

Defence in depth: claude.ai's requests come from `160.79.104.0/21`; a Cloudflare WAF rule
allowing only that range (plus your own IP while testing) on the hostname is cheap.
Set `ALLOWED_HOSTS=vm.example.com` to also reject requests with an unexpected `Host` header.

### 5. Tune the idle thresholds

Run the VM through a typical task and a typical idle period with `LOG_LEVEL=INFO` and watch
`docker logs -f vmdoze`. Set `CPU_IDLE_PCT` / `NET_IDLE_KB` comfortably above the idle
readings (background updaters, browser tabs) and below the busy readings. If a desktop
session idles at 3–4 % CPU, `CPU_IDLE_PCT=5` is too tight; try 8.

## Example: Claude scheduled task

```
You have the vmdoze connector and Claude in Chrome.
1. Call vm_status("Executor").
2. Call vm_wake("Executor"). If guest_ready is false, call vm_wake again once; if it is still
   false, report the problem, call vm_sleep("Executor") and stop.
3. Wait until the Executor VM's Chrome browser appears in Claude in Chrome (check every
   ~15 s for up to 3 minutes).
4. Do the task: <...>.
5. Always finish with vm_sleep("Executor"), even if a step failed.
```

If the task never calls `vm_sleep`, the idle watcher hibernates the VM after
`IDLE_MINUTES` of quiet, or at the `MAX_MINUTES` hard cap.

## Configuration reference

| Variable | Default | Meaning |
|---|---|---|
| `CONFIG_FILE` | `/config/vmdoze.json` (if present) | JSON allowlist; mutually exclusive with `VMS` |
| `VMS` | – | `Name:perm,perm; Other` (perms: status, wake, sleep, shutdown, hold) |
| `AUTH_MODE` | `bearer` | `bearer`, `cloudflare` or `none` |
| `AUTH_TOKENS` | – | comma-separated bearer tokens, ≥32 chars each |
| `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` | – | for `AUTH_MODE=cloudflare` |
| `ALLOW_NO_AUTH` | `false` | required for `AUTH_MODE=none` |
| `ALLOWED_HOSTS` | – | enable Host header checks for these hostnames |
| `READY_TIMEOUT` | `120` | seconds `vm_wake` waits for the guest agent |
| `WATCHER_ENABLED` | `true` | |
| `GRACE_MINUTES` / `IDLE_MINUTES` / `MAX_MINUTES` | `15` / `15` / `120` | |
| `CPU_IDLE_PCT` / `NET_IDLE_KB` | `5` / `200` | idle thresholds (KiB per minute) |
| `SAMPLE_SECONDS` | `60` | watcher interval |
| `MAX_HOLD_MINUTES` | `480` | upper bound for `vm_hold` |
| `HOLD_DIR` | `/data/hold` | hold files |
| `PORT` | `8000` | MCP at `/mcp`, health at `/healthz` (unauthenticated, no VM details) |
| `LOG_LEVEL` | `INFO` | |
| `LIBVIRT_URI` | `qemu:///system` | |

Invalid values stop the container at startup with a message saying what's wrong.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Tests use an in-memory fake hypervisor and clock; nothing touches a real hypervisor.
`libvirt-python` is only installed in the image (`pip install vmdoze[libvirt]`).

## License

MIT
