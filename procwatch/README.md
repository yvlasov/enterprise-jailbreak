# ProcWatch

Minimalist process watchdog controller. One instance per container: one managed
process, plus any number of proxies whose lifetime is bound to it.

## Files

```
procwatch/
├── main.py           # FastAPI app + endpoints
├── manager.py        # state machine, health loop, subprocess management
├── gateway.py        # dial-contact budget (CheckPoint corporate gateways)
├── config.py         # Pydantic config model + loader
├── templates/
│   └── index.html    # dark web UI (vanilla JS, no build step)
└── requirements.txt
```

## API

The canonical API reference is in the project [README](../README.md#procwatch-api).
Key endpoints:

| Method | Path | Description |
|---|---|---|
| POST | `/start` | Start process; arg injected as env var |
| POST | `/stop` | Stop process (teardown: proxies → stop cmd → kill) |
| POST | `/restart` | Stop then start |
| GET | `/status` | Full state JSON |
| GET | `/health` | 200 if RUNNING + both proxies listening; 503 otherwise |
| GET | `/alive` | 200 whenever ProcWatch is serving |
| GET | `/proxies` | Proxy state, restarts, last error |
| POST | `/proxies/{name}/restart` | Kill + restart one proxy |
| GET | `/output/tail` | Recent output from a long-running proc |
| GET | `/output/stream` | Live SSE output stream |

`/health` is readiness — 200 only when the process is `RUNNING` *and* every proxy
is accepting connections. `/alive` is liveness, for the container healthcheck.

## States

```
STOPPED → RESETTING → STARTING → LINKING → RUNNING → DEGRADED
                           ↓          ↓                   ↓
                        FAILED     FAILED         proxies stopped,
                                                  on_degraded runs
```

- `RESETTING` — the optional `reset` command, run before every start so the
  managed resource always begins from a known state.
- `LINKING` — `ready_match` fired, but the proxies wait here until every
  `link.ready_probes` entry exits 0. Timing out means `FAILED`.
- `RUNNING → DEGRADED` — after **2** consecutive health misses the proxies
  stop (state stays `RUNNING`). After `consecutive_failures` misses (shipped
  templates: **3**) the state becomes `DEGRADED` and `on_degraded` runs
  (templates ship `stop`, which tears down the tunnel).
- `STOPPING` — transient state while the stop ladder runs.

### Recovery: health OK after DEGRADED

When health turns OK again after being degraded, the `on_healthy` hook runs
(reloads dnsmasq), then proxies are restarted. They are always started fresh,
never resumed.

## Gateway budget (CheckPoint)

When `GATEWAY_STATE_FILE` is set, dial attempts are paced as enforced state,
persisted to a bind-mounted volume so a `docker compose restart` cannot wipe
a running cooldown. Class-driven:

| Class | Behavior | Default |
|---|---|---|
| `ipc` | Local daemon bounce — flat cooldown, no escalation | 30 s |
| `auth` | Account lockout risk — flat double-base | 120 s |
| `noanswer` | Rate-limit block appearance — exponential | 60 s → ×2 → 900 s |
| `link` | Tunnel death — exponential | 60 s → ×2 → 900 s |
| `client` | Unknown failure — exponential | 60 s → ×2 → 900 s |

`POST /start|/restart` inside cooldown → HTTP 429 + `retry_after`; `/status`
gains `gateway` with the budget snapshot; the UI disables Start/Restart with
a live countdown. OTP reuse inside `GATEWAY_OTP_REUSE_WINDOW` (default 90 s)
is refused with `rc 76`.

## Config reference

```yaml
proc:
  name: my-proc

  reset:
    command: "/path/to/reset.sh"   # idempotent; runs before every start
    timeout: 30

  start:
    command: "/path/to/start.sh"
    arg_env: "MY_ARG"        # env var name for user-supplied arg (TOTP etc.)
    arg_required: false      # UI + start() refuse to dial without arg or totp_secret_env
    totp_secret_env: "MY_SEED"  # generate arg from this TOTP seed when none given
    timeout: 30              # seconds; -1 if process is long-running and match-based
    ready_match: "ready"     # stdout/stderr substring → RUNNING (omit = rely on exit code)
    failure_match: "error"   # stdout/stderr substring → FAILED

  stop:
    command: "/path/to/stop.sh"
    timeout: 10

  health:
    command: "ping -c 1 -W 2 10.0.0.1"
    interval: 30
    success_exit_code: 0
    success_string: ""       # optional: must appear in output
    failure_string: ""       # optional: presence → failure
    consecutive_failures: 3
    session_ttl: 7200        # 0 = disabled
    on_degraded: reset       # reset | stop | none
    on_healthy: "/path/to/hook.sh"  # runs before link gate on dial, on recovery
    auto_restart: false      # unattended re-dial (needs no arg, or a TOTP seed)
    auto_restart_backoff: 60
    max_auto_restarts: 0     # 0 = unlimited

  link:
    timeout: 60              # seconds for all probes to pass
    probe_interval: 2
    probe_timeout: 10        # per-probe cap; probes exceeding this are killed
    ready_probes:            # all must exit 0 before proxies may start
      - "ping -c1 -W2 10.0.0.1"

proxies:                     # started only while state is RUNNING
  - name: my-proxy
    command: "some-daemon -f /run/some.conf"   # must stay in the foreground
    listen: 1080             # TCP port probed for readiness
    listen_host: "127.0.0.1"
    ready_timeout: 10
    max_restarts: 3          # crash-restarts while the process stays healthy
    restart_backoff: 2

host: "0.0.0.0"
port: 8080
log_level: "info"
```
