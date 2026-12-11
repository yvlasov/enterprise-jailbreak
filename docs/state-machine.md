# CheckPoint VPN control — state machine (DRAFT for review, 2026-12-11)

Design premise: every connect needs a fresh human 2FA code, so nothing ever
re-dials on its own. Without automatic retries there is no retry storm to
throttle, and the gateway dial budget (spacing, escalating cooldowns,
persisted state) has nothing to protect. What still needs control:
(1) a fast and certain disconnect, (2) a daemon that is always ready for the
next human connect, (3) states that describe what is really true.

## 1. Facts each state asserts

| State | snx-rs daemon | Gateway session | Tunnel iface | Proxies | Accepts |
|---|---|---|---|---|---|
| DISCONNECTED  | running, idle | none | absent | down | Connect |
| CONNECTING    | running | authenticating (OTP → password → confirm) | absent | down | Disconnect (abort) |
| LINKING       | running | accepted | appearing / probing | down | Disconnect |
| CONNECTED     | running | up | up, health OK | **up** | Disconnect |
| DEGRADED      | running | up (believed) | present, health failing | **down** | Disconnect |
| DISCONNECTING | being released / killed + restarted | being torn down | being removed | down | — (busy) |
| FAILED        | running, idle (restarted) | none | absent | down | Connect (retry by human) |

FAILED is DISCONNECTED plus a `last_error` (class + message) the UI shows.
Both states are clean and ready for the next connect.
`proxies_down` goes away: DEGRADED is that condition, shown as its own state.

## 2. Transition matrix (state × event → next state / action)

Events: `connect(otp)` and `disconnect` come from the user; `ok` / `fail(class)`
come from the connect script; `link_ok` / `link_timeout` come from the
readiness gate; `health_ok` / `health_miss` come from the health loop; `lost`
means the tunnel iface vanished or the daemon died.

| From \ Event | connect(otp) | disconnect | ok | fail(c) | link_ok | link_timeout | health_ok | health_miss | lost |
|---|---|---|---|---|---|---|---|---|---|
| DISCONNECTED  | → CONNECTING | no-op | – | – | – | – | – | – | – |
| CONNECTING    | reject (busy) | → DISCONNECTING (abort script) | → LINKING | → DISCONNECTING → FAILED(c) | – | – | – | – | → DISCONNECTING → FAILED(lost) |
| LINKING       | reject (busy) | → DISCONNECTING | – | – | → CONNECTED (dns apply, proxies up) | → DISCONNECTING → FAILED(link) | – | – | → DISCONNECTING → FAILED(lost) |
| CONNECTED     | no-op ("already connected") | → DISCONNECTING | – | – | – | – | stay (misses = 0) | miss 1: stay · miss 2: → DEGRADED (proxies down) | → DISCONNECTING → FAILED(lost) |
| DEGRADED      | reject (disconnect first) | → DISCONNECTING | – | – | – | – | → CONNECTED (dns apply, proxies up) | miss N(=3): → DISCONNECTING → FAILED(health) | → DISCONNECTING → FAILED(lost) |
| DISCONNECTING | reject (busy) | no-op | – | – | – | – | – | – | – |
| FAILED        | → CONNECTING | no-op | – | – | – | – | – | – | – |

A user disconnect ends in DISCONNECTED. Every failure ends in FAILED. No
transition starts a dial by itself.

## 3. The disconnect procedure (one path for every caller)

Callers: user disconnect, connect failure, link timeout, health loss, lost
tunnel, container shutdown, and pre-connect cleanup when the link is not
clean.

1. Stop the proxies.
2. Run `timeout 3 snxctl disconnect`:
   - it exits 0, or the daemon answers that nothing is connected → the daemon is responsive; keep it running;
   - it times out, or prints `Cannot read reply from the service` → the daemon is wedged; **SIGKILL it immediately** (no TERM grace) and remove `/run/snx-rs.lock`.
3. Clean up locally: delete the `snx-tun` iface, flush its routes, run `dns-overlay clear`, restore `resolv.conf`.
4. If step 2 killed the daemon, restart it. Verify the process is alive; if it is not, end in FAILED(daemon).
5. → DISCONNECTED, or → FAILED(reason) when a failure triggered the disconnect.

Worst case ≈ 3 s + kill + restart ≈ 5 s. No fixed sleeps. Stop timeout drops
from 40 s to 15 s.

## 4. The connect procedure

Guards, checked before any state change:
- an OTP is present (else `400`);
- the OTP has not been used yet (else `409`; protects against account lockout);
- the state is DISCONNECTED or FAILED.

1. Pre-check (local only): the daemon is alive and `snx-tun` is absent. If not, run the disconnect procedure first.
2. CONNECTING: `snxctl connect`.
   - Wait ≤ 15 s for the OTP prompt, pause 2 s (human pace), send the OTP.
   - Wait ≤ 15 s for the password prompt, pause 2 s, send the password.
   - **Wait ≤ 3 s for `Connected since:`.** A session that does not confirm in 3 s will not confirm at all (field experience), so fail fast.
3. On success → LINKING: wait ≤ `link.timeout` for the iface, routes and DNS probe → CONNECTED.
4. On any failure → disconnect procedure → FAILED(class), where class is one of `auth`, `noanswer`, `ipc`, `client`, `link`.

## 5. What gets removed

- `gateway.py` budget: minimum dial spacing, per-class and escalating cooldowns, jitter, `daemon_suspect`, persisted `state.json`, `GATEWAY_*` env vars, the HTTP 429 cooldown channel, and `rc 75`. Only the OTP-reuse guard is kept, unless decided otherwise.
- `checkpoint-session-clear.sh` fixed sleeps (`sleep 4`, `sleep 3`), the 10 s disconnect wait, and the TERM → 5 s grace.
- Reset before every start: replaced by the conditional pre-check in step 1, because DISCONNECTED and FAILED are clean by construction.
- CheckPoint `auto_restart` and the TOTP-seed unattended redial.
- `proxies_down` flag: replaced by the DEGRADED state.

## 6. Kept on purpose (field evidence)

- The 2 s human-pace pause before the OTP and before the password. Instant
  answers authenticated in ~1.3 s, and then the tunnel died with
  "unexpected EOF".
- DNS-probe rounds and the 1-miss tolerance. Under load (v0.9.7), probe misses
  are congestion, not a lost tunnel.
- The link gate. "Connected since" means the client says it is connected; it
  does not mean the tunnel is usable.
