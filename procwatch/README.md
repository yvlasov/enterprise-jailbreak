# ProcWatch

Minimalist process watchdog controller. One instance per container: one managed
process, plus any number of proxies whose lifetime is bound to it.

## Files

```
procwatch/
├── main.py           # FastAPI app + endpoints
├── manager.py        # state machine, health loop, subprocess management
├── gateway.py        # dial failure classes + OTP reuse guard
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
STOPPED → RESETTING → STARTING → LINKING → RUNNING ⇄ DEGRADED
                           ↓          ↓                   ↓
                        FAILED     FAILED     3rd miss / client exit:
                                              teardown → FAILED
```

The full matrix (states × events) is in
[`../docs/state-machine.md`](../docs/state-machine.md).

- `RESETTING` — the optional `reset` command, run before every start so the
  managed resource always begins from a known state.
- `LINKING` — `ready_match` fired, but the proxies wait here until every
  `link.ready_probes` entry exits 0. Timing out means `FAILED`.
- `RUNNING → DEGRADED` — after **2** consecutive health misses the proxies
  stop and the state becomes `DEGRADED`. At `consecutive_failures` misses
  (shipped templates: **3**), or when the client process exits, `on_degraded`
  runs; with `stop`/`reset` the tunnel is torn down and the state becomes
  `FAILED`. With `none` it stays `DEGRADED`. `start()` is refused (rc 1)
  while `DEGRADED`.
- `FAILED` — every failure path sets `last_error` (`<class>: <detail>`);
  start, stop and reaching `RUNNING` clear it. A concurrent stop wins:
  a failure never overwrites `STOPPED`.
- `STOPPING` — transient state while the stop ladder runs.

### Recovery: health OK after DEGRADED

When health turns OK again after being degraded, the `on_healthy` hook runs
(reloads dnsmasq), then proxies are restarted and the state returns to
`RUNNING`. Proxies are always started fresh, never resumed.

## OTP reuse guard

`gateway.py` classifies dial failures (`ipc`, `auth`, `noanswer`, `link`,
`client`; the manager adds `health`, `lost`) and holds `OtpGuard`. When
`OTP_REUSE_WINDOW` (seconds) is set — the entrypoint sets 90 for
CheckPoint — an OTP already submitted inside the window is refused before
dialing: `rc 76` → HTTP 409. Only a hash of the code is kept, in memory.
There is no dial pacing or cooldown: every dial requires a fresh OTP.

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
