# Tests

Four suites, deliberately layered: `smoke.py` checks the state machine in
isolation and runs in seconds; `gateway.py` exercises the budget state math;
`e2e.sh` checks the same behaviour against the real image with a stubbed tunnel;
`ladder.sh` tests the reset ladder against stub binaries. Neither needs VPN
credentials or access to a corporate network — the tunnel is stubbed both times.

| | `smoke.py` | `gateway.py` | `e2e.sh` | `ladder.sh` |
|---|---|---|---|---|
| Needs Docker | no | no | yes | yes |
| Needs root / `NET_ADMIN` | no | no | yes (container only) | yes (container only) |
| Runtime | ~30s | <1s | ~2min | ~30s |
| Stub VPN | a shell command | injected clock | dummy network interface | stub `snxctl`/`snx-rs` |
| Stub proxy | `python -m http.server` | N/A (budget only) | real danted and tinyproxy | N/A |

## smoke.py — state machine

```bash
python3 -m venv .venv
.venv/bin/pip install -r procwatch/requirements.txt
.venv/bin/python tests/smoke.py
```

Run it from the repo root; it adds `procwatch/` to `sys.path` itself. Port
`18099` must be free — override with `SMOKE_PROXY_PORT`.

Covers:

- **happy path** — reset runs before the dial, link probes gate the proxies,
  proxies come up and actually listen
- **stop** — proxies are torn down with the tunnel
- **degrade** — health failures stop the proxies *first*, then run `on_degraded`
- **link gate** — probes that never pass mean `FAILED` with the proxies still
  down, never a half-up tunnel with live proxies
- **link probe tristate** — not-run probes are `ok=None`, distinct from `False` (ran, failed)
- **link probe timeout** — `link.probe_timeout` caps each probe, not a hardcoded 10s
- **TOTP** — the OTP is derived from a seed, and unattended re-dial is refused
  when no seed is available
- **pipe drain** — a long-running client that writes more than 64K after its
  ready match is not blocked by an undrained pipe
- **auto-restart** — degrade → backoff → re-dial → RUNNING without a human
- **redaction** — secrets never reach captured output
- **gateway budget** — cooldown blocks dials, state survives process restarts,
  ipc pacing, OTP reuse guard
- **dns_prelink** — `on_healthy` hook runs before the link gate (wiring before validating)
- **proxy double-start** — start over a running daemon is a no-op, stop really stops
- **degrade stop uptime** — on_degraded stop clears uptime in DEGRADED
- **link failure log** — start log rc matches FAILED, not the dial's rc 0
- **session TTL** — TTL expiry runs the stop task, reference cleared after
- **failure_match no hang** — long-running client with failure_match fails fast
- **live buffer bounded** — proxy output doesn't grow the start live buffer
- **start during stop** — /start during STOPPING is a no-op (rc 0)
- **escaped proxy** — FAILED-but-serving proxy is not re-spawned over escaped daemon
- **failed dial teardown** — stop command runs on failed dial
- **link failure logs** — teardown stop command IS logged in action_logs
- **teardown consistency** — logs and counters per path (stop zeroes, degrade preserves)
- **shutdown** — cancels tasks, stops proxies, kills client, idempotent
- **arg_required** — enforced in start() — no dial without arg or TOTP seed
- **extra=forbid** — unknown config keys rejected with readable SystemExit
- **on_degraded=none** — degrade stops proxies but runs NO stop/reset command,
  keeps DEGRADED state, auto_restart still scheduled
- **health recovery** — one miss then OK: consecutive_failures resets,
  proxies_down False, on_healthy hook re-runs, proxies restarted
- **start from DEGRADED** — start() proceeds (not in the guard tuple) → RUNNING
- **start from FAILED** — start() proceeds (not in the guard tuple) → RUNNING
- **stop during start** — stop() mid-STARTING documents the pre-fix race
  (start completes past STOPPING check; abort at phase boundary is a future fix)
- **proxy crash + restart** — daemon exits after ready, _watch_exit sets FAILED
  (max_restarts=0), restarts counter documented
- **_run_command timeout** — stub sleeps past timeout → rc=-1 (RC_TIMEOUT),
  process killed/reaped, partial output kept
- **_gateway_block refusal** — cooldown in memory → start() returns rc=75
  without dialing
- **_save failure tolerance** — unwritable GATEWAY_STATE_FILE path:
  note_failure/_save don't raise; in-memory budget still functions
- **_parse_arg gap** — tightly coupled to FastAPI Request; not extractable
  for host-side unit testing (tested indirectly via e2e)

## gateway.py — budget unit tests

```bash
.venv/bin/python tests/gateway.py
```

Covers: failure classification (`ipc`, `auth`, `noanswer`, `link`, `client`),
dial spacing, failure-driven backoff (exponential, class-aware), IPC flat
pacing, state persistence across process restart, OTP reuse window, env
enablement toggle.

## e2e.sh — the real image

```bash
tests/e2e.sh              # against the current image
BUILD=1 tests/e2e.sh      # build it first
```

Starts the container with `tests/fixtures/procwatch-stub.yaml` mounted over the
FortiClient template. The stub `start` command creates a dummy `ppp0` with an
address and a route and prints `Tunnel is up`, so everything downstream — link
probes, `danted -f /run/danted.conf` binding `external: ppp0`, the reset script
deleting the device — runs exactly as it would with a real tunnel.

Covers the same lifecycle plus what only the real image can show: dnsmasq
answering on `127.0.0.1`, `/etc/resolv.conf` pointing at it, `PROXY_ALLOW_CIDR`
rendered into both proxy configs, tinyproxy proxying a genuine HTTPS request,
and `/health` vs `/alive` diverging when the tunnel drops.

The "no proxy processes left" check is the one that matters most: danted and
tinyproxy fork worker children and re-parent away from the process that launched
them, so marking a proxy stopped is not the same as it being gone. That check
failed until proxies were given their own session and torn down by process
group.

Overrides: `IMAGE`, `NAME`, `API_PORT` (default `18080`).

### Reading the results

Check listening sockets **inside** the container, not on the host. With
`-p 11080:1080` the host port answers TCP whether or not anything is listening
in the container, because Docker's forwarder accepts first and connects second —
`nc -z` on the host will happily report a dead proxy as open. `e2e.sh` uses
`docker exec … ss -ltn` for this reason.

## ladder.sh — reset ladder

```bash
tests/ladder.sh              # against the current image
BUILD=1 tests/ladder.sh      # build it first
```

Tests the reset ladder against stub `snxctl`/`snx-rs` binaries inside a running
container: responsive daemon (one `snxctl disconnect`, no bounce), stuck daemon
hanging (timeout → local daemon restart), stuck daemon answering error
(timeout → local daemon restart). Verifies the ladder costs exactly one
gateway call when the daemon is responsive, and falls back to local bounce
when it is not.

Overrides: `IMAGE`, `NAME`.

## make test

```bash
make test        # smoke.py + gateway.py (no Docker)
make test-e2e    # e2e.sh (builds image first)
make test-ladder # ladder.sh (builds image first)
```

Host suite timings (macOS, 2026-11-21):

| Suite | Real time |
|---|---|
| `make test` | ~55 s |
| `make test-e2e` | ~2 min |
| `make test-ladder` | ~30 s |

## Stub-fixture divergence

The e2e fixture uses a bare daemon (dummy interface + `sleep 3600`) rather than
the real VPN client. This means `e2e.sh` doesn't exercise `proxy-run.sh`'s
supervisor loop or the expect-based credential injection. This is tracked as
CFG-05 / FEA-08 — the e2e tests the ProcWatch state machine and proxy lifecycle,
not the VPN clients themselves.
