# Tests

Two suites, deliberately layered: `smoke.py` checks the state machine in
isolation and runs in seconds; `e2e.sh` checks the same behaviour against the
real image with the real daemons. Neither needs VPN credentials or access to a
corporate network — the tunnel is stubbed both times.

| | `smoke.py` | `e2e.sh` |
|---|---|---|
| Needs Docker | no | yes |
| Needs root / `NET_ADMIN` | no | yes (container only) |
| Runtime | ~30s | ~2min |
| Stub VPN | a shell command | a dummy network interface |
| Stub proxy | `python -m http.server` | the real danted and tinyproxy |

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
- **TOTP** — the OTP is derived from a seed, and unattended re-dial is refused
  when no seed is available
- **pipe drain** — a long-running client that writes more than 64K after its
  ready match is not blocked by an undrained pipe (this one was a real bug: the
  tunnel froze silently once the buffer filled)
- **auto-restart** — degrade → backoff → re-dial → RUNNING without a human
- **redaction** — secrets never reach captured output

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
