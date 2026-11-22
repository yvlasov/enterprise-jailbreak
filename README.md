
# enterprise-jailbreak

ARM64 Docker image by default; set `PLATFORM=linux/amd64` for x86. Supports FortiClient and CheckPoint VPN, dnsmasq, and two
proxies whose lifetime is bound to the tunnel.

| Port | Service | Notes |
|---|---|---|
| 8080 | ProcWatch UI/API + `proxy.pac` | always up |
| 1080 | Dante SOCKS5 | only while the VPN is `RUNNING` |
| 8888 | tinyproxy HTTP `CONNECT` | only while the VPN is `RUNNING` |

## Requirements the container must be given

VPN clients need more than `NET_ADMIN`. Missing any of these produces a failure
that looks like a network or gateway fault rather than a container permission:

| Requirement | Why | Symptom when missing |
|---|---|---|
| `security_opt: ["systempaths=unconfined"]` | Docker mounts `/proc/sys` read-only; the client sets per-interface sysctls on its tunnel device | Auth succeeds, tunnel connects, device is created — then `Tunnel error: IO Error: Read-only file system (os error 30)` and everything is torn down |
| `devices: [/dev/net/tun]` (CheckPoint) | snx-rs creates `snx-tun` | Tunnel cannot be created after auth |
| `devices: [/dev/ppp]` (FortiClient) | openfortivpn drives pppd | pppd fails to start |
| `cap_add: [NET_ADMIN]` | address and route configuration | Device created but unconfigurable |

The entrypoint checks `/proc/sys` at startup and prints a warning naming the
fix, so this fails loudly at boot instead of thirty seconds into a connect.

`systempaths=unconfined` is much narrower than `privileged: true` — it removes
Docker's default masked and read-only `/proc` paths and nothing else.

## Gateway rate limits

Every `POST /start` is a real authentication against production corporate
infrastructure. Two independent limits sit in front of it, and both punish
retries rather than mistakes.

**Network layer — the VPN gateway.** Gateways count connection attempts per
source IP as DDoS protection and will temporarily block an IP that exceeds the
threshold. A block does not announce itself: it surfaces as
`tcp connect error: deadline has elapsed`, or as authentication succeeding and
then the tunnel dying with `unexpected EOF` a few seconds later. Both are
indistinguishable from a broken client, which makes it very easy to "debug" a
problem that is only the block, generating more attempts and extending it.
Recovery is time-based — typically minutes to an hour. Nothing you change on
this side speeds it up.

**Identity layer — AD / MFA.** Failed OTP or password attempts count toward
account lockout policy. A locked account also looks like a broken VPN client,
and clears on the policy's timer or a helpdesk call. Never test with made-up
OTPs: a wrong code is a failed authentication against your real account, not a
harmless dry run.

Consequences for how this image behaves:

- **Nothing retries automatically.** `auto_restart` is off in both templates. A
  dropped tunnel tears down locally and waits for a human.
- **Dial attempts are paced as enforced state.** ProcWatch's gateway budget
  keeps at least `GATEWAY_MIN_DIAL_INTERVAL` (default 15s — the observed 4
  dials/min ceiling) between dials and escalates a cooldown after failed ones.
  The state is persisted to a bind-mounted volume, so the `docker compose
  restart` used to clear a stuck daemon cannot wipe a running cooldown.
  `POST /start` inside the cooldown is refused with HTTP 429 and the UI shows
  a countdown.
- **A single OTP answers a single challenge.** Resubmitting the same code
  inside its validity window is refused locally (HTTP 429, manager rc 76) before it
  can become a failed authentication against the account.
- **No automatic pre-flight probes.** No reachability check runs before
  a dial; the only gateway contact is the single connection you asked for
  (plus a disconnect if the daemon is already live — exact cost unmeasured).
  Host-side measurement uses `tools/gateway-measure.sh`.
- **Health checks target the internal network** (`*_VPN_HEALTH_IP`), not the
  gateway, so a healthy tunnel is verified without touching the front door.

When debugging a connection that will not come up:

1. Change one variable per attempt — each attempt costs an OTP and an entry in
   someone's rate-limit counter.
2. Wait between attempts. If two in a row fail at the network layer, stop and
   wait before concluding anything; measurements taken while blocked are
   worthless and actively misleading.
3. Check reachability by hand rather than in a loop:
   `docker exec <container> /opt/vpn/gateway-check.sh`
4. Read `/run/snx-daemon.log` — a failure that reaches `Authentication OK,
   session id: …` proves your credentials, login type, and gateway are fine,
   and narrows the problem to the tunnel phase.

### Recognising a throttled or session-exhausted gateway

These signatures mean the gateway took your credentials and then refused the
session. They are not client faults, and retrying makes them worse:

```
Authentication OK, session id: …
… ~21.5s later …
Challenge code error: unexpected EOF
```

```
Tunnel connected
Created tun device: …
… ~10s later …
Tunnel error: error sending request for url (https://<gateway>/clients/)
Cleaning up SSL tunnel
```

Two details make these recognisable rather than mysterious:

- **The delay is constant.** Repeated occurrences land within milliseconds of
  each other across different builds and hours apart. Nothing in this project
  has a timeout of that length — a fixed interval you cannot find in your own
  code is a remote timeout.
- **Authentication keeps working.** TCP, TLS, the OTP and the password all
  succeed every time; only session establishment fails. Plain connection
  throttling would refuse TCP instead, so this looks more like a cap on
  concurrent sessions per user than on connection rate.

The fix is to stop, not to change something. Wait at least 30 minutes, then
make a single attempt. If it succeeds, keep subsequent attempts spaced.

### Stuck daemons and the session-clear ladder

A failed dial can leave the snx-rs daemon wedged: `snxctl` then answers
"Cannot read reply from the service", and a daemon stuck inside a connect
retry keeps contacting the gateway minutes after every client script gave
up. Restarting the container clears it, but at full cost: runtime state,
the cooldown, everything. The image has a narrower tool now — every session
teardown (reset before a dial, stop, degrade) runs one ladder:

1. best-effort `snxctl disconnect` (10s) — releases the gateway session
   properly when the daemon is responsive;
2. no reply ⇒ `/opt/vpn/snx-daemon.sh restart` — kills and relaunches the
   daemon locally. Zero gateway contact, and it cuts off the background
   retry flood.

The gateway budget treats an IPC failure as what it is — a LOCAL problem.
A flat pacing cooldown (`GATEWAY_IPC_COOLDOWN`, default 30 s) is charged —
no escalation, no fail_count — and `daemon_suspect` is set,
surfaced in `/status` and the UI, so the next Start is understood to include
a daemon bounce. The dial scripts also fail in classes — `ERROR: [ipc]`,
`[auth]`, `[noanswer]`, `[link]`, `[client]` — and the class decides the cooldown: auth gets a
flat penalty (account lockout risk), gateway silence, link and client get
exponential backoff (looks like a block), IPC gets a flat cooldown (no
escalation, no fail_count).

**Observed gateway etiquette (operator, 2026-11):** after a wedge, the
FIRST dial commonly authenticates fully and then stalls at ~90 % of
finalisation — snx-rs stops answering (`ERROR: [ipc]`), while the session
appears to be provisioning asynchronously on the gateway (or the previous
half-session has not been released yet). ONE retry with a fresh code then
succeeds. `GATEWAY_IPC_COOLDOWN` (flat 30 s) is tuned for exactly this: it
is the gap the gateway needs, not a punishment. Do not read the first `[ipc]`
failure as corruption — wait for the countdown, dial once more, stop there.

Measure what the gateway actually sees per verb — before changing any
budget number — with `tools/gateway-measure.sh` (manual, host side):
`start`, `mark` around operations you perform by hand, `report`.

## Tunnel-gated proxies

Dante and tinyproxy are supervised by ProcWatch, not started by the entrypoint.
They exist only in the `RUNNING` state:

```
   /start(otp)      reset done       ready_match      probes pass
STOPPED ──► RESETTING ──► STARTING ──► LINKING ──► RUNNING
   ▲            ▲                          │            │
   │            │                          │ timeout    │ 2 misses → proxies stop
   │  /stop     │                          │            │ (state stays RUNNING)
   │            │                          │            │ 3 misses
   │            │                          ▼            ▼
   └────────────┴──────────────────────  FAILED   DEGRADED
                                              │
                                              │ on_degraded (stop/reset)
                                              ▼
                                          proxies DOWN
```

- **RESETTING** — `vpn-reset-<type>.sh` runs before *every* start: FortiClient
  kills leftover daemons (`pkill` on `openfortivpn`/`pppd`), removes the tunnel
  device, flushes its routes, restores `/etc/resolv.conf`, clears the DNS
  overlay and stale pid files. CheckPoint runs a session-clear ladder — best
  effort `snxctl disconnect` (10 s), and when the daemon does not answer a
  local bounce (`snx-daemon.sh restart`) — then removes the tunnel device,
  flushes routes, restores `/etc/resolv.conf`, clears the DNS overlay and
  stale pid files. Idempotent.
- **LINKING** — the tunnel device existing is not the same as the tunnel working.
  Proxies wait until every `ready_probes` entry passes: device, routes, ping,
  and (FortiClient only, when `FORTI_VPN_DNS_PROBE` is set) internal DNS resolution.
- **RUNNING → DEGRADED** — after **2** consecutive health misses the proxies
  stop (state stays `RUNNING`). After `consecutive_failures` misses (shipped
  templates: **3**) the state becomes `DEGRADED` and `on_degraded` runs
  (templates ship `stop`, which tears down the tunnel). Proxies are always
  started fresh, never resumed: Dante binds its external interface once at
  startup, so a redial that recreates the device needs a restart.

## Diagnostics

Three tools for troubleshooting — all manual, none called automatically.

| Tool | Where | What | Usage |
|---|---|---|---|
| `gateway-check.sh` | in-image (`/opt/vpn/`) | TCP reachability to the VPN gateway | `docker exec <container> /opt/vpn/gateway-check.sh` |
| `gateway-measure.sh` | host-side (`tools/`) | SYN counting to the gateway through a container | `NAME=<container> tools/gateway-measure.sh start [secs]` then `mark <label>` / `report` |
| `tunnel-diagnose.sh` | in-image (`/opt/vpn/`) | Tunnel health sampling (RTT, DNS, retrans, cwnd) | `docker exec <container> /opt/vpn/tunnel-diagnose.sh run [seconds] [outdir]` then `summary <outdir>` |

### Exit codes

| Script | 0 | 1 | 2 |
|---|---|---|---|
| `dns-overlay.sh` | apply/clear succeeded | — | missing/invalid args |
| `dns-probe.sh` | DNS answering (or TCP connect in lenient mode) | DNS probe failed (no answer, no TCP connect) | missing name/resolver |
| `gateway-check.sh` | gateway accepting TCP | gateway not accepting TCP | no server configured |
| `proxy-run.sh` | graceful stop (TERM/INT) | — | — |

`gateway-check.sh` reports whether the gateway is accepting TCP. It is
manual only — nothing in the image calls it, deliberately.

Related projects:
- [yvlasov/forti-cookie](https://github.com/yvlasov/forti-cookie) — Playwright/Chromium container that extracts the FortiGate SVPNCOOKIE

Release history and the problems each version fixed: [`CHANGES.md`](CHANGES.md).

## Project structure

```
enterprise-jailbreak/
├── Dockerfile
├── Makefile
├── docker-compose.yml
├── .env.example
├── entrypoint.sh
├── CHANGES.md                       # release history
├── procwatch/                       # ProcWatch — VPN process watchdog (API + web UI)
│   ├── main.py                      # FastAPI app + endpoints
│   ├── manager.py                   # state machine, health loop, subprocess mgmt
│   ├── gateway.py                   # dial-contact budget (CheckPoint)
│   ├── config.py                    # Pydantic config model + loader
│   └── templates/
│       └── index.html               # dark web UI
├── tests/                           # see tests/README.md
│   ├── smoke.py                     # state machine, no Docker
│   ├── gateway.py                   # budget unit tests, no Docker
│   ├── e2e.sh                       # real image, stub tunnel
│   ├── ladder.sh                    # reset ladder, needs Docker
│   ├── fixtures/
│   │   └── procwatch-stub.yaml      # stub tunnel config for e2e
│   └── __pycache__/
├── scripts/
│   ├── vpn-start-checkpoint.sh      # expect-based, interactive OTP/password
│   ├── vpn-stop-checkpoint.sh
│   ├── vpn-reset-checkpoint.sh      # idempotent teardown, runs before every start
│   ├── vpn-start-forticlient.sh     # runs forti-cookie via host Docker, then openfortivpn
│   ├── vpn-stop-forticlient.sh
│   ├── vpn-reset-forticlient.sh
│   ├── reset-common.sh              # resolv.conf + pid file cleanup shared by both
│   ├── dns-overlay.sh               # per-VPN dnsmasq servers, re-read on SIGHUP
│   ├── dns-probe.sh                 # multi-round DNS health probe
│   ├── gateway-check.sh             # in-image: manual TCP reachability check
│   ├── snx-daemon.sh                # snx-rs daemon lifecycle wrapper
│   ├── checkpoint-session-clear.sh  # quiet session release
│   ├── tunnel-diagnose.sh           # in-container: tunnel diagnostics (run/summary)
│   └── proxy-run.sh                 # proxy supervisor loop (TERM/INT forwarding)
└── tools/
    └── gateway-measure.sh           # host-side: gateway SYN counting (NAME=<container>)
└── config/                          # static templates — safe to mount :ro
    ├── dnsmasq.conf
    ├── danted.conf
    ├── tinyproxy.conf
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
cd ../forti-cookie && docker build --platform ${PLATFORM:-linux/arm64} -t forti-cookie .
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

`.env` is passed to both services via `env_file`. Each profile's entrypoint
reads only the vars it needs — the other profile's section can be left
commented.

### Required variables per profile

**CheckPoint** (`VPN_TYPE=checkpoint`):

| Variable | Required |
|---|---|
| `CHECKPOINT_VPN_SERVER` | yes |
| `CHECKPOINT_VPN_USER` | yes |
| `CHECKPOINT_VPN_HEALTH_IP` | yes (no default) |

All other variables are optional — see `.env.example` for the complete list
with defaults.

**FortiClient** (`VPN_TYPE=forticlient`):

| Variable | Required |
|---|---|
| `FORTI_VPN_HOST` | yes |
| `FORTI_VPN_USER` | yes |
| `FORTI_VPN_PASSWORD` | yes |

All other variables are optional — see `.env.example` for the complete list
with defaults.

## Health probe ladder

The entrypoint selects a health probe command in this order of preference:

1. **`*_VPN_HEALTH_CMD`** — full override, any shell command
2. **`*_VPN_HEALTH_DNS`** — resolve a name against `*_VPN_HEALTH_IP` (best: proves
   the corporate resolver answers over the tunnel, not just that a port is open)
3. **`*_VPN_HEALTH_PORT`** — TCP connect to `*_VPN_HEALTH_IP:port`
4. **fallback** — ICMP ping to `*_VPN_HEALTH_IP`

`*_VPN_HEALTH_IP` is the resolver address in DNS mode, the TCP target in PORT
mode, and the ping target in ICMP mode. If the chosen mode requires it (all
except CMD), `*_VPN_HEALTH_IP` must be set — the entrypoint fails fast with a
clear error.

Many corporate networks filter ICMP entirely — a tunnel can carry traffic
perfectly while every ping is dropped — so ping is the last resort, not the
default.

## docker run (quick test)

### CheckPoint VPN

```bash
docker run \
  --cap-add NET_ADMIN \
  --device /dev/net/tun \
  --security-opt systempaths=unconfined \
  --init \
  -p 8080:8080 -p 1080:1080 -p 8888:8888 \
  -e VPN_TYPE=checkpoint \
  -e CHECKPOINT_VPN_SERVER=your.checkpoint.server \
  -e CHECKPOINT_VPN_USER=your_username \
  -e CHECKPOINT_VPN_PASSWORD=your_password \
  -e PROXY_ALLOW_CIDR=10.8.0.0/24 \
  yvlasov/enterprise-jailbreak
```

### FortiClient VPN

Requires `NET_ADMIN` and the host Docker socket mount. The `yvlasov/forti-cookie` image is accessed
directly from the host daemon — no image loading step needed.

> **Health-target caveat:** the Forti default health probe pings `8.8.8.8`, which
> only proves the tunnel carries traffic for a **full-tunnel** VPN. For split-tunnel
> setups set `FORTI_VPN_HEALTH_DNS` to an internal name (or `FORTI_VPN_HEALTH_IP`
> to an internal host) — see the health-probe ladder above. `FORTI_VPN_DEBUG=1`
> enables openfortivpn verbose logging.

The host must have the `ppp` kernel module loaded and `/dev/ppp` device available.
For OrbStack on macOS, run once in the OrbStack VM:

```bash
orb sudo modprobe ppp
```

```bash
docker run \
  --cap-add NET_ADMIN \
  --device /dev/ppp \
  --security-opt systempaths=unconfined \
  --init \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -p 8080:8080 -p 1080:1080 -p 8888:8888 \
  -e VPN_TYPE=forticlient \
  -e FORTI_VPN_HOST=your.fortigate.host \
  -e FORTI_VPN_USER='domain\username' \
  -e FORTI_VPN_PASSWORD=your_password \
  yvlasov/enterprise-jailbreak
```

The docker socket mount is mandatory: `forti-cookie` drives the MFA browser login
and must run on the host daemon.

## ProcWatch config

Templates live in `/config/procwatch-checkpoint.yaml` and
`/config/procwatch-forticlient.yaml`. At startup the active template is rendered
to `/run/procwatch.yaml` with the following tokens substituted:

| Token | Substituted from | Profiles |
|---|---|---|
| `__ARG_REQUIRED__` | `ARG_REQUIRED` env var | CheckPoint (default `true`) |
| `__VPN_HEALTH_IP__` | `*_VPN_HEALTH_IP` | both |
| `__VPN_IFACE__` | `*_VPN_IFACE` | both |
| `__VPN_HEALTH_CMD__` | resolved health probe command | both |
| `__VPN_DNS_PROBE__` | `FORTI_VPN_DNS_PROBE` (dropped if unset) | FortiClient only |

Keys omitted from the templates take their schema defaults from
`procwatch/config.py` — only deviations are listed. The schema rejects
unknown keys at load time, so typo'd YAML keys fail loudly.

Mount a custom template to override:
```bash
-v /path/to/my-procwatch.yaml:/config/procwatch-checkpoint.yaml:ro
```

Set `START_PROXIES=0` to run the VPN without any proxies.

## ProcWatch API

Web UI and API at `http://localhost:8080`.

| Method | Path | Success | Error codes | Notes |
|---|---|---|---|---|
| POST | `/start` | `200 ok` | `400` (bad JSON), `429` (gateway_refused — rc 75 cooldown / rc 76 OTP reuse) | Accepts bare token, form-urlencoded, or JSON `{"arg": "..."}` |
| POST | `/stop` | `200 ok` | — | Stops proxies, runs stop command, kills client |
| POST | `/restart` | `200 ok` | `429` (gateway_refused — rc 75 / rc 76) | Stop then start |
| GET | `/status` | `200` JSON | — | Fields: `state`, `uptime`, `ttl_remaining`, `last_health_check_ago`, `last_health_ok`, `consecutive_failures`, `proxies_down`, `action_logs`, `proxies[]`, `link_probes[]`, `auto_restarts`, `arg_required`, `gateway` |
| GET | `/health` | `200` JSON | `503` | Readiness: RUNNING + both proxies listening |
| GET | `/alive` | `200` JSON | — | Liveness: ProcWatch is serving |
| GET | `/proxies` | `200` JSON | — | Proxy state, restarts, last error |
| POST | `/proxies/{name}/restart` | `200` JSON | `404` (unknown proxy), `409` (not RUNNING), `500` (failed to come back) | Kill + restart one proxy |
| GET | `/output/tail` | `200` JSON | — | Recent VPN client output (post-ready-match) |
| GET | `/output/stream` | `200` SSE | — | Live output stream (SSE, terminates with `[DONE]`) |
| GET | `/proxy.pac` | `200` PAC | `404` | Proxy Auto Config (file must exist) |
| GET | `/` | `200` HTML | — | Web UI |

```bash
# CheckPoint: OTP from Indeed app is passed as arg.
# curl's -d defaults to form-urlencoded, so the JSON form needs the header —
# though /start accepts a bare token too, which is easier to type.
curl -X POST http://localhost:8080/start -d '123456'
curl -X POST http://localhost:8080/start \
     -H 'Content-Type: application/json' -d '{"arg": "123456"}'

# CheckPoint with CHECKPOINT_VPN_TOTP_SECRET set — no arg needed
curl -X POST http://localhost:8080/start

curl -X POST http://localhost:8080/stop
curl http://localhost:8080/status         # includes proxies[] and link_probes[]
curl http://localhost:8080/proxies        # proxy state, restarts, last error
curl http://localhost:8080/health         # 200 = VPN up AND both proxies listening
curl http://localhost:8080/alive          # 200 whenever ProcWatch is serving
curl http://localhost:8080/output/tail    # recent VPN client output
curl http://localhost:8080/output/stream  # live SSE output
```

The Docker `HEALTHCHECK` uses `/alive`, not `/health` — a container waiting for
you to authenticate is healthy, just not ready.

**Note on the OTP:** `vpn-start-checkpoint.sh` runs `expect` with `log_user 0`,
and ProcWatch redacts known secrets from all captured output, so the code you
POST does not surface in `/status` or `/output/stream`. The API itself is still
unauthenticated — keep 8080 off untrusted networks.

> **SEC-01:** `CHECKPOINT_VPN_IGNORE_CERT` defaults to `true` because the
> target gateway uses a self-signed cert. This disables TLS verification on the
> control channel → MITM risk. Set `false` if your gateway has a trusted cert.

### Proxy Auto-Config (PAC)

If `/config/proxy.pac` exists, ProcWatch serves it at `http://localhost:8080/proxy.pac`
with the correct `application/x-ns-proxy-autoconfig` content type.
Returns 404 if the file is absent.

The bundled `config/proxy.pac` is a neutral catch-all (everything except loopback
goes through the SOCKS5 proxy). If you need direct-access corporate zones, mount
your own PAC file — keep the real one private.

> **SEC-03:** corporate-zone PACs must be SOCKS-only (no `DIRECT` fallback) so
> lookups never leak to the public path when proxies are down.

```bash
# mount your PAC file
-v /path/to/proxy.pac:/config/proxy.pac:ro
```

Point browsers or OS network settings to `http://<container-ip>:8080/proxy.pac`.

`CHECKPOINT_VPN_PASSWORD` is the AD domain password — supplied interactively
at the `Domain Password:` prompt by the expect-based start script. Set
`CHECKPOINT_VPN_PASSWORD_IN_CONFIG=true` (single-factor login types only) to
write a base64-encoded copy into `snx-rs.conf` instead. The OTP is supplied
per-call via the `arg` field and injected as `CHECKPOINT_VPN_OTP`.

## DNS

`/etc/resolv.conf` points at a local dnsmasq, so everything inside the container
— Dante, tinyproxy, `curl` — resolves through one place. dnsmasq's upstream is
the resolver Docker originally provided, snapshotted to `/run/resolv.conf.orig`
before the takeover.

Tunnel resolvers are supplied through `VPN_DNS_SERVERS` / `VPN_DNS_ZONES` and
written by `dns-overlay.sh` to `/run/dnsmasq-servers.conf` — dnsmasq re-reads
that file on `SIGHUP`, unlike its main config. The overlay is applied
**before the link gate** (via the `on_healthy` hook in `manager._start_sequence`)
and again on health recovery — so dnsmasq always knows the zone before any
probe that resolves through it runs. Cleared on reset.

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

> **SEC-04:** HTTP `CONNECT` is restricted to ports 443 and 563 (HTTPS /
> SSM). The HTTP proxy refuses other ports; SOCKS5 has no such limit.

Chrome extension for browser routing: [Proxy SwitchyOmega](https://chromewebstore.google.com/detail/proxy-switchyomega-v3/hihblcmlaaademjlakdpicchbjnnnkbo)
