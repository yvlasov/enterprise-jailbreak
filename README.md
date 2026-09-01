
# enterprise-jailbreak

ARM64 Docker image with FortiClient and CheckPoint VPN support, dnsmasq, and two
proxies whose lifetime is bound to the tunnel.

| Port | Service | Notes |
|---|---|---|
| 8080 | ProcWatch UI/API + `proxy.pac` | always up |
| 1080 | Dante SOCKS5 | only while the VPN is `RUNNING` |
| 8888 | tinyproxy HTTP `CONNECT` | only while the VPN is `RUNNING` |

## Tunnel-gated proxies

Dante and tinyproxy are supervised by ProcWatch, not started by the entrypoint.
They exist only in the `RUNNING` state:

```
   /start(otp)      reset done       ready_match      probes pass
STOPPED ──► RESETTING ──► STARTING ──► LINKING ──► RUNNING
   ▲            ▲                          │            │
   │            │                          │ timeout    │ N health fails
   │  /stop     │                          ▼            ▼
   └────────────┴──────────────────────  FAILED  ◄─ DEGRADED
                        proxies DOWN + reset run automatically
```

- **RESETTING** — `vpn-reset-<type>.sh` runs before *every* start: kills leftover
  clients, removes the tunnel device, flushes its routes, restores
  `/etc/resolv.conf`, clears the DNS overlay and stale pid files. Idempotent.
- **LINKING** — the tunnel device existing is not the same as the tunnel working.
  Proxies wait until every `ready_probes` entry passes: device, routes, ping,
  and (if `*_VPN_DNS_PROBE` is set) internal DNS resolution.
- **RUNNING → DEGRADED** — after `consecutive_failures` health failures the
  proxies are stopped immediately, then `on_degraded` runs (`reset` by default).
  Proxies are always started fresh, never resumed: Dante binds its external
  interface once at startup, so a redial that recreates the device needs a
  restart.

Unattended re-dial needs a credential no human has to type. FortiClient can't
have one (the MFA push must be approved on a phone). CheckPoint can, if you hold
the TOTP seed — see `CHECKPOINT_VPN_TOTP_SECRET` below.

Related projects:
- [yvlasov/forti-cookie](https://github.com/yvlasov/forti-cookie) — Playwright/Chromium container that extracts the FortiGate SVPNCOOKIE

## Project structure

```
enterprise-jailbreak/
├── Dockerfile
├── Makefile
├── docker-compose.yml
├── .env.example
├── entrypoint.sh
├── procwatch/                       # ProcWatch — VPN process watchdog (API + web UI)
├── tests/                           # smoke.py (no Docker) + e2e.sh (real image) — see tests/README.md
├── scripts/
│   ├── vpn-start-checkpoint.sh
│   ├── vpn-stop-checkpoint.sh
│   ├── vpn-reset-checkpoint.sh      # idempotent teardown, runs before every start
│   ├── vpn-start-forticlient.sh     # runs forti-cookie via host Docker, then openfortivpn
│   ├── vpn-stop-forticlient.sh
│   ├── vpn-reset-forticlient.sh
│   ├── reset-common.sh              # resolv.conf + pid file cleanup shared by both
│   └── dns-overlay.sh               # per-VPN dnsmasq servers, re-read on SIGHUP
└── config/                          # static templates — safe to mount :ro
    ├── dnsmasq.conf
    ├── danted.conf
    ├── procwatch-checkpoint.yaml
    ├── procwatch-forticlient.yaml
    └── proxy.pac                    # optional — served at http://localhost:8080/proxy.pac
```

At startup `entrypoint.sh` renders the relevant templates into `/run/` (substituting env vars)
and points daemons at the rendered copies. Files under `/config/` are never modified.

## Build

```bash
make help    # list available targets
make build
```

## Test

```bash
make test        # state machine, seconds, no Docker
make test-e2e    # real image with a stubbed tunnel, ~2 min
```

Neither needs VPN credentials or corporate network access. See
[`tests/README.md`](tests/README.md).

For FortiClient, also build the `forti-cookie` image on the host:

```bash
cd ../forti-cookie && docker build --platform linux/arm64 -t forti-cookie .
```

## Docker Compose (recommended)

```bash
cp .env.example .env   # fill in server/user values
mkdir secrets
echo -n 'your-ad-password' > secrets/checkpoint_vpn_password.txt
echo -n 'your-password'    > secrets/forti_vpn_password.txt

make run-checkpoint
# or
make run-forticlient
```

## docker run (quick test)

### CheckPoint VPN

Requires `NET_ADMIN` only.

```bash
docker run \
  --cap-add NET_ADMIN \
  -p 8080:8080 -p 1080:1080 -p 8888:8888 \
  -e VPN_TYPE=checkpoint \
  -e CHECKPOINT_VPN_SERVER=your.checkpoint.server \
  -e CHECKPOINT_VPN_USER=your_username \
  -e CHECKPOINT_VPN_PASSWORD=your_password \
  -e PROXY_ALLOW_CIDR=10.8.0.0/24 \
  yvlasov/enterprise-jailbreak
```

| Env var | Default | Description |
|---|---|---|
| `CHECKPOINT_VPN_SERVER` | — | CheckPoint server hostname/IP |
| `CHECKPOINT_VPN_USER` | — | Username |
| `CHECKPOINT_VPN_PASSWORD` | — | AD domain password (plain text; base64-encoded automatically) |
| `CHECKPOINT_VPN_LOGIN_TYPE` | `vpn_Indeed` | snx-rs login type |
| `CHECKPOINT_VPN_TUNNEL_TYPE` | `ssl` | Tunnel type |
| `CHECKPOINT_VPN_IGNORE_CERT` | `true` | Ignore server cert |
| `CHECKPOINT_VPN_HEALTH_IP` | `10.226.0.5` | IP to ping for health check |
| `CHECKPOINT_VPN_IFACE` | `snx-tun` | VPN tunnel interface |
| `CHECKPOINT_VPN_DNS_PROBE` | — | Internal hostname that must resolve before proxies start |
| `CHECKPOINT_VPN_TOTP_SECRET` | — | Indeed TOTP seed. Set it and ProcWatch generates the OTP itself, which is what makes unattended re-dial possible |

### FortiClient VPN

Requires `NET_ADMIN` and the host Docker socket mount. The `yvlasov/forti-cookie` image is accessed
directly from the host daemon — no image loading step needed.

The host must have the `ppp` kernel module loaded and `/dev/ppp` device available.
For OrbStack on macOS, run once in the OrbStack VM:

```bash
orb sudo modprobe ppp
```

```bash
docker run \
  --cap-add NET_ADMIN \
  --device /dev/ppp \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -p 8080:8080 -p 1080:1080 -p 8888:8888 \
  -e VPN_TYPE=forticlient \
  -e FORTI_VPN_HOST=your.fortigate.host \
  -e FORTI_VPN_USER='domain\username' \
  -e FORTI_VPN_PASSWORD=your_password \
  yvlasov/enterprise-jailbreak
```

| Env var | Default | Description |
|---|---|---|
| `FORTI_VPN_HOST` | — | FortiGate hostname |
| `FORTI_VPN_USER` | — | Username |
| `FORTI_VPN_PASSWORD` | — | Password |
| `FORTI_VPN_PORT` | `443` | FortiGate port |
| `FORTI_VPN_TRUSTED_CERT` | — | Trusted cert hash (optional) |
| `FORTI_VPN_HEALTH_IP` | `8.8.8.8` | IP to ping for health check |
| `FORTI_VPN_IFACE` | `ppp0` | VPN tunnel interface |
| `FORTI_VPN_DNS_PROBE` | — | Internal hostname that must resolve before proxies start |
| `FORTI_SECRET_XFER_DIR` | `/run/ej-secrets` | Directory mounted at the same path on host and container, used to hand the password to forti-cookie as a file rather than `-e` |
| `FORTI_VPN_DNS_ARGS` | `--set-dns=0 --pppd-no-peerdns` | Stops openfortivpn rewriting `/etc/resolv.conf`; override if your build lacks these flags |

The docker socket mount is mandatory: `forti-cookie` drives the MFA browser login
and must run on the host daemon.

## ProcWatch config

Templates live in `/config/procwatch-checkpoint.yaml` and
`/config/procwatch-forticlient.yaml`. At startup the active template is rendered
to `/run/procwatch.yaml` with `__VPN_HEALTH_IP__` and `__VPN_IFACE__`
substituted; the `getent hosts __VPN_DNS_PROBE__` probe is either filled in from
`*_VPN_DNS_PROBE` or dropped when that variable is unset.

```yaml
proc:
  name: checkpoint-vpn
  reset:                                  # runs before every start
    command: "/opt/vpn/vpn-reset-checkpoint.sh"
    timeout: 30
  start:
    command: "/opt/vpn/vpn-start-checkpoint.sh"
    arg_env: "CHECKPOINT_VPN_OTP"         # ProcWatch injects the /start arg here
    totp_secret_env: "CHECKPOINT_VPN_TOTP_SECRET"
    timeout: 120
    ready_match: "Connected since"
    failure_match: "ERROR:"
  stop:
    command: "/opt/vpn/vpn-stop-checkpoint.sh"
    timeout: 10
  link:                                   # gate before proxies may start
    iface: "snx-tun"
    timeout: 60
    probe_interval: 2
    ready_probes:
      - "ip -o link show snx-tun"
      - "ip route show dev snx-tun | grep -q ."
      - "ping -c 1 -W 2 10.226.0.5"
      - "getent hosts intranet.corp.example.com"
  health:
    command: "ping -c 1 -W 2 10.226.0.5"
    interval: 30
    consecutive_failures: 3
    session_ttl: 0
    on_degraded: reset                    # reset | stop | none
    auto_restart: true                    # acts only when a TOTP seed is present
    auto_restart_backoff: 60
    max_auto_restarts: 0                  # 0 = unlimited

proxies:                                  # started only while state is RUNNING
  - name: dante
    command: "danted -f /run/danted.conf"
    listen: 1080                          # TCP port probed for readiness
    ready_timeout: 10
  - name: tinyproxy
    command: "tinyproxy -d -c /run/tinyproxy.conf"
    listen: 8888
    ready_timeout: 10

host: "0.0.0.0"
port: 8080
log_level: "info"
```

Mount a custom template to override:
```bash
-v /path/to/my-procwatch.yaml:/config/procwatch-checkpoint.yaml:ro
```

Set `START_PROXIES=0` to run the VPN without any proxies.

## ProcWatch API

Web UI and API at `http://localhost:8080`.

```bash
# CheckPoint: OTP from Indeed app is passed as arg
curl -X POST http://localhost:8080/start -d '{"arg": "123456"}'

# CheckPoint with CHECKPOINT_VPN_TOTP_SECRET set — no arg needed
curl -X POST http://localhost:8080/start

curl -X POST http://localhost:8080/stop
curl http://localhost:8080/status         # includes proxies[] and link_probes[]
curl http://localhost:8080/proxies        # proxy state, restarts, last error
curl http://localhost:8080/health         # 200 = VPN up AND both proxies listening
curl http://localhost:8080/alive          # 200 whenever ProcWatch is serving
curl http://localhost:8080/output/tail    # recent VPN client output
```

The Docker `HEALTHCHECK` uses `/alive`, not `/health` — a container waiting for
you to authenticate is healthy, just not ready.

**Note on the OTP:** `vpn-start-checkpoint.sh` runs `expect` with `log_user 0`,
and ProcWatch redacts known secrets from all captured output, so the code you
POST does not surface in `/status` or `/output/stream`. The API itself is still
unauthenticated — keep 8080 off untrusted networks.

### Proxy Auto-Config (PAC)

If `/config/proxy.pac` exists, ProcWatch serves it at `http://localhost:8080/proxy.pac`
with the correct `application/x-ns-proxy-autoconfig` content type.
Returns 404 if the file is absent.

```bash
# mount your PAC file
-v /path/to/proxy.pac:/config/proxy.pac:ro
```

Point browsers or OS network settings to `http://<container-ip>:8080/proxy.pac`.

`CHECKPOINT_VPN_PASSWORD` is the AD domain password — provided in plain text,
base64-encoded automatically by the entrypoint before writing `snx-rs.conf`.
The OTP is supplied per-call via the `arg` field and injected as `CHECKPOINT_VPN_OTP`.

Set `START_DANTE=0` to skip starting Dante automatically.

## DNS

`/etc/resolv.conf` points at a local dnsmasq, so everything inside the container
— Dante, tinyproxy, `curl` — resolves through one place. dnsmasq's upstream is
the resolver Docker originally provided, snapshotted to `/run/resolv.conf.orig`
before the takeover.

Tunnel resolvers are supplied through `VPN_DNS_SERVERS` / `VPN_DNS_ZONES` and
written by `dns-overlay.sh` to `/run/dnsmasq-servers.conf` — dnsmasq re-reads
that file on `SIGHUP`, unlike its main config. The overlay is applied when the
VPN starts and cleared on reset.

```bash
VPN_DNS_SERVERS=10.0.0.10,10.0.0.11
VPN_DNS_ZONES=corp.example.com,intra.example.net   # empty = default upstream
```

Both VPN clients are configured *not* to touch `/etc/resolv.conf` themselves
(`no-dns=true` for snx-rs, `--set-dns=0 --pppd-no-peerdns` for openfortivpn).

## Proxy exposure

`PROXY_ALLOW_CIDR` (comma-separated, default `127.0.0.1/32`) generates the ACLs
for *both* proxies — Dante's `client pass`/`socks pass` rules and tinyproxy's
`Allow` lines. Neither proxy authenticates, and both have a route into the
corporate network, so scope this to the smallest client set that works:

```bash
PROXY_ALLOW_CIDR=10.8.0.0/24            # e.g. a WireGuard client subnet
```

## Config overrides

All files under `/config/` are templates — never modified at runtime, safe to mount `:ro`.
Rendered copies used by daemons are written to `/run/` on each startup.

```bash
-v /path/to/dnsmasq.conf:/config/dnsmasq.conf:ro
-v /path/to/danted.conf:/config/danted.conf:ro
-v /path/to/tinyproxy.conf:/config/tinyproxy.conf:ro
-v /path/to/my-procwatch.yaml:/config/procwatch-checkpoint.yaml:ro
```

`danted.conf` and `tinyproxy.conf` must keep the `__PROXY_ACL__` marker line —
that is where the `PROXY_ALLOW_CIDR` rules are injected.

## Using the proxies

Both start once the VPN reaches `RUNNING` and stop the moment it leaves that
state, so a connection refused means the tunnel is down — not that traffic is
quietly going somewhere else.

```bash
# SOCKS5 — browsers via proxy.pac, git+ssh, curl
curl --proxy socks5h://localhost:1080 https://internal.example.com

# HTTP CONNECT — tools that only take an http:// proxy URL
curl --proxy http://localhost:8888 https://internal.example.com
export HTTPS_PROXY=http://<host>:8888
```

`CONNECT` proxying does not terminate TLS: tinyproxy opens a raw socket and
pipes bytes, so the handshake happens directly between the client and the
destination. Certificate validation stays entirely client-side.

Chrome extension for browser routing: [Proxy SwitchyOmega](https://chromewebstore.google.com/detail/proxy-switchyomega-v3/hihblcmlaaademjlakdpicchbjnnnkbo)
