# Changes

Image tags are the unit of release; dev compose tracks `:latest` (`make build`
stamps `$(VERSION)` alongside `:latest`).

## v0.11.1 — daemon start check, multi-arch images (2026-12-11)

- `snx-daemon.sh` reported a daemon that died right after launch as
  started (`started (pid )`, rc 0): the first poll could catch the dying
  process or its `sh -c` wrapper. A pid must still match after a 0.5 s
  settle. Found by running `ladder.sh` on amd64 under emulation.
- `make publish` builds `linux/amd64` and `linux/arm64` into one manifest
  (`PUBLISH_PLATFORMS`). Earlier releases were arm64-only. `make build`
  stays single-arch (`PLATFORM`) for local use.
- Verified on both architectures: ladder 28/28, e2e-checkpoint 6/6; e2e
  28/28 on amd64.

## v0.11.0 — simplified CheckPoint control and state machine (2026-12-11)

Breaking: `/status` drops `gateway` and gains `last_error`; refusals are
HTTP 409 (was 429); `GATEWAY_*` env vars and the `./state` volume are no
longer used.

The gateway dial budget was more machinery than the facts justified: every
dial needs a human with a fresh OTP, so the human is the pacing. The state
model is now written down as a matrix in `docs/state-machine.md`.

- **Removed the gateway budget**: dial spacing, class-driven and escalating
  cooldowns, jitter, `daemon_suspect`, the persisted `state.json` (and the
  `./state` compose volume), all `GATEWAY_*` env vars, rc 75 and HTTP 429.
  `/status` no longer carries `gateway`.
- **Kept the OTP-reuse guard**, now in memory only: `OTP_REUSE_WINDOW`
  (entrypoint default 90 s for CheckPoint). A reused code → rc 76 → HTTP 409.
- **Disconnect ladder** (`checkpoint-session-clear.sh`): `snxctl disconnect`
  gets 3 s; on timeout or "Cannot read reply" the daemon is SIGKILLed, its
  lock removed, and it is relaunched and verified alive. No fixed sleeps,
  no TERM grace. Exit 1 when the daemon cannot be started.
  `snx-daemon.sh` polls for up/down instead of sleeping.
- **Pre-dial reset `--if-dirty`**: no-op when the daemon is alive and no
  `snx-tun` exists.
- **Dial script**: 3 s window after the password for `Connected since:` (a
  session that works comes up immediately); any failure disconnects before
  exiting. Prompt timeouts 15 s; the 2 s human-pace pause is kept.
- **States**: 2 health misses → `DEGRADED` (proxies down; `proxies_down`
  is now derived from it); recovery → `RUNNING`; 3rd miss or client exit →
  teardown → `FAILED`. Start is refused while `DEGRADED`. New `last_error`
  on `/status` and in the UI for every failure path; a concurrent stop
  always wins over a failure.

## v0.10.0 — backlog audit: lifecycle races, config surface, hardening, docs (2026-11-22)

Backlog audit fixes (committed and git-tagged; image build pending):

- Lifecycle guards: `/start` during STOPPING is a no-op (BUG-05); a
  FAILED-but-serving proxy is never re-spawned over the escaped daemon
  (BUG-17); one unified teardown path — a failed dial now tears down too
  (BUG-10); stop scripts delegate to the reset scripts.
- Hygiene: `scripts/gateway-measure.sh` → `tools/gateway-measure.sh` (host-side
  tool, not shipped into the image); README documents all three diagnostics
  (gateway-check.sh, gateway-measure.sh, tunnel-diagnose.sh); Dockerfile
  `COPY procwatch/*.py`; `.dockerignore` added local-only paths; redundant
  `mkdir`/`chmod` deduped; dead code pruned; README prose consolidated.
- Shutdown & starts: `shutdown()` cancels tasks and kills the client within
  Docker's stop grace (BUG-24); proxy-run.sh answers TERM in milliseconds
  (BUG-18); `arg_required` enforced in the API, not just the UI (CFG-07).
- Config surface: compose uses `env_file` + anchor with per-service
  `VPN_TYPE`; `.env.example` is the complete reference; `extra="forbid"`
  rejects typo'd YAML keys; dead config keys removed; `PLATFORM` variable.
- Docs: docker-run flags, cooldown/degrade/gateway-contact truth (DOC-01..04,
  DOC-06..15); site-specific identifiers scrubbed — the health target is now
  required with a clear error (DOC-05).
- P3 API/UI shape:
  - FEA-01: `proxies_down` field on `/status` — true when the 2-miss proxy
    stop fired and proxies haven't recovered; surfaced in the UI as a
    badge note on the RUNNING state.
  - FEA-02: ONE refusal channel — rc 75 (cooldown) and rc 76 (OTP reuse)
    both map to HTTP 429 via a shared helper; UI handles 429 once; README
    documents the rc constants.
  - FEA-04: TypedDicts for internal status payloads
    (`ActionLogDict`, `ProxyStatusDict`, `LinkProbeDict`,
    `GatewaySnapshotDict`); `asyncio.subprocess.Process` annotated on
    `_wait_ready`/`_watch_exit`.
  - FEA-06: `BudgetConfig.from_env` validates numeric ranges — non-numeric
    garbage keeps the default; out-of-range values raise `ValueError`
    naming the var and valid range.
  - FEA-11: UI renders `link_probes` (command + ok tri-state),
    `consecutive_failures` metric, `proxies_down` badge note, and a
    compact gateway detail line (fail_count, last_class, daemon_suspect,
    min_dial_interval); dead CSS vars removed.
- FEA-12: smoke test gap coverage — 8 genuinely untested scenarios locked
  down: `on_degraded=none` (no teardown, DEGRADED kept), health recovery
  (counters reset, proxies restarted), start from DEGRADED/FAILED (proceeds),
  stop-during-start (race FOUND and FIXED — phase-boundary abort guards let
  a concurrent stop win; strict test fails with the guards disabled),
  proxy crash + restart (FAILED state), `_run_command` timeout (rc=-1),
  `_gateway_block` refusal (rc=75), `_save` failure tolerance (in-memory
  budget). `_parse_arg` stays e2e-covered (FastAPI-coupled, documented gap).
- FEA-15: async/IO hardening — mtime-aware cache for `/proxy.pac` and `/`
  (bind-mount reload), `_save()` trade-off comment (sync on dial path),
  lock discipline comment (state transitions vs lock-free snapshots).
- Harness leak fix: `ProcManager._instances` WeakSet registry; smoke.py
  `main()` finally-block shuts down live instances before removing flag,
  preventing port 18099 leaks after crashes.
- Tooling & probes (FEA-07/08/10/14): ruff + `make lint` (E/F/W, line-length
  100); script exit-code contract documented + contract tests;
  `DNS_PROBE_REQUIRE_ANSWER=1` opt-in strict DNS mode (lenient default kept);
  supervised e2e fixture variant (`proxy-run.sh`, `on_degraded: stop`) +
  `FIXTURE=` support + orphan-process assertion + `make test-e2e` target.
- Forti parity (CFG-05/08): stop timeout 10→30 (stop delegates to the reset
  ladder — must cover its ~22s worst case); timeout rationale comments;
  `FORTI_VPN_DEBUG=1` → openfortivpn `-v`; 8.8.8.8 health default documented
  as full-tunnel-only; env-naming convention note in `.env.example`.
- Live-try hotfixes (found on the first production boot of v0.10.0):
  checkpoint entrypoint crash-loop fixed (`VPN_DNS_PROBE` unbound under
  `set -u` after CFG-04 removed the CheckPoint assignment — the shared
  renderer still expects it); `/status` now actually carries `proxies_down`
  (FEA-01 was wired in the manager but dropped by the API response model).
  New `tests/e2e-checkpoint.sh` + `make test-e2e-checkpoint`: checkpoint-
  profile boot regression on a throwaway container (the main e2e suite only
  exercises forticlient — the gap that let both bugs through).

## v0.9.7 — health "flaps" were CONGESTION, not reconnects: tolerate both

- `dns-probe.sh` fallback chain: UDP rounds → DNS-over-TCP query →
  bare TCP connect. A congested UDP path no longer reads as a dead
  tunnel; a dead path still fails every rung.
- Health policy: proxies are stopped on the SECOND consecutive miss
  (was: first), 3/3 unchanged — still degrade + full teardown. One
  unlucky probe can no longer black out the proxies for 30 s.

## v0.9.6 — DNS health probe: 3 rounds until first OK

- `scripts/dns-probe.sh`: the `*_VPN_HEALTH_DNS` probe now runs up to
  `DNS_PROBE_ROUNDS` (default 3) rounds of `nslookup -timeout=3 -retry=1`,
  stopping at first success — ~6 queries spread over ~20 s must fail before
  the probe reports failure. Rationale measured live: UDP/DNS through a
  just-(re)established tunnel blips in clusters for minutes after the
  priming dial (5/18 misses at 5 s spacing; later a single-query drop even
  on a green path), and the first-miss-stops-proxies policy turned every
  blip into a 30 s proxy blackout. Worst case stays inside the health
  loop's 29 s timeout; real failures still degrade normally.
- Used for both the link gate's health probe and the periodic health check
  (same rendered command).

## v0.9.5 — document and surface the priming-dial pattern

- Operator-observed: the first dial after a wedge authenticates, stalls at
  ~90 % finalisation (`ERROR: [ipc]`), and ONE retry with a fresh code
  succeeds — session provisioning/release is asynchronous server-side.
  `GATEWAY_IPC_COOLDOWN` (30 s, from v0.9.4) is the pacing that pattern
  needs; this release only makes the pattern visible: the UI suspect-note
  now says it, and the README documents it so the first `[ipc]` failure is
  not misread as corruption.

## v0.9.4 — orphaned proxies served traffic under a STOPPED label

- Field finding: after `health recovered` raced a pill restart,
  `ProxyRunner.start()` re-spawned over a live daemon — the second
  `_spawn` overwrote `_proc`/`_pgid`, generation A was orphaned, and its
  ports kept serving client traffic for an hour while the UI truthfully
  reported nothing of the sort (state STOPPED, port LISTEN).
- `ProxyRunner.start()` is now a no-op when its group is alive.
- `_kill()` gained a final rung: if the port still serves after the group
  SIGKILL (re-parented daemon), sweep by process name — precise in this
  single-purpose container — and if even that fails, `stop()` marks the
  runner FAILED with the port in the message instead of lying.
- `proxy-run.sh` now forwards TERM/INT to the daemon it supervises.
  A supervisor that exits on its own trap previously orphaned the daemon
  child — the root of the survived-every-kill state. UI "kill to restart"
  semantics unchanged.
- Gateway budget: `ipc` failures now impose a flat
  `GATEWAY_IPC_COOLDOWN` (default 30s, no escalation, no jitter) before
  the next dial. Rationale: the local daemon bounce leaks the
  gateway-side tunnel session until Check Point expires it, and a full
  per-user session pool looks exactly like the observed "auth OK,
  tunnel dies at finalisation" wedge. Pacing the redial lets expiry run.
- Tests: `tests/gateway.py::test_ipc_pacing`,
  `tests/smoke.py::test_proxy_double_start`.

## v0.9.3 — stop.timeout truncated the bounce path

- Field logs (2026-11-19): tunnel flapped (internal resolver silent) →
  3 health failures → DEGRADED → stop ladder correctly detected the stuck
  daemon and bounced it — but the script hit `stop.timeout: 25` before
  finishing local DNS teardown, leaving stale zone-forwarders in dnsmasq
  and an alarming `rc=-1` in the UI. Bounce path worst case:
  disconnect 10s + SIGTERM grace 5s + SIGKILL + settle 4s + cleanup ≈ 28s.
  `stop.timeout` 25→40, aligned with `reset.timeout`.
- No behavior changes beyond the timeout; proxy pills going red on health
  failure is BY DESIGN (proxies never serve through a tunnel that may not
  be carrying corporate traffic).

## v0.9.2 — link gate could never pass (DNS wiring deadlock)

- **Root cause of a dial that worked and was still torn down**: the
  CheckPoint link gate ended with `getent hosts <internal>` THROUGH dnsmasq,
  while dnsmasq only learns the corporate zone from the `on_healthy` hook,
  which ran only AFTER the gate passed. The probe was unsatisfiable by
  construction: auth OK, tunnel carrying, three probes green, gate fails at
  60s, healthy tunnel killed. v0.9.0 did not hit this because its start
  script applied DNS inline.
- The hook now runs before the gate (`manager._start_sequence`), and the
  `getent` probe is removed from the CheckPoint gate: the sufficient DNS
  proof is `*_VPN_HEALTH_DNS`/`*_VPN_HEALTH_CMD` answering an internal name
  DIRECTLY against the corporate resolver over the tunnel. dnsmasq wiring
  stays local config, not a gate condition.
- `reset.timeout` 30→40: the first dial's ladder hit the 30s ceiling with a
  cold daemon (disconnect 10s + bounce with SIGTERM grace + settle + local
  cleanup can legitimately approach 30s).
- Regression: `tests/smoke.py::test_dns_prelink` — a synthetic link probe
  on a file only the hook creates; the gate must see it (RUNNING), proving
  wiring-before-validating ordering.

## v0.9.1 — gateway pacing and stuck-daemon recovery

- **Gateway contact budget** (`procwatch/gateway.py`): dial attempts are
  paced as enforced state — `GATEWAY_MIN_DIAL_INTERVAL` (default 15s, the
  observed 4 dials/min ceiling), exponential cooldown after failed dials
  (60s → ×2 → 900s, with jitter), class-driven: `ipc` failures are local
  and cost no gateway cooldown, `auth` gets a flat penalty (account
  lockout), `noanswer` escalates (the look of a rate-limit block).
  Persisted under `/var/lib/procwatch` (bind-mounted `./state`) so a
  container restart cannot wipe a running cooldown. `POST /start|/restart`
  in cooldown → HTTP 429 + `retry_after`; `/status` gained `gateway`;
  the UI disables Start/Restart with a live countdown.
- **OTP reuse guard**: the same human-supplied code inside
  `GATEWAY_OTP_REUSE_WINDOW` (default 90s) is refused before it can become
  a failed authentication at the gateway. Only its hash is persisted.
- **Session-clear ladder** (reset/stop/degrade): best-effort
  `snxctl disconnect` (10s), and when the daemon does not answer,
  `snx-daemon.sh restart` — a LOCAL daemon kill/relaunch that also cuts
  off the connect-retry flood a stuck daemon can aim at the gateway.
  This replaces both the status-first design and the manual
  "restart the container" recovery.
- **Dial script hardening**: phased prompt timeouts (45s, not 150s — an
  Indeed code does not live that long), the hung `snxctl` is killed on
  failure, and every failure is emitted as `ERROR: [class]` for the
  budget. Missing-arg/usage errors are exempt from cooldowns.
- `scripts/gateway-measure.sh` (manual): per-verb gateway SYN counting to
  calibrate the budget from measurements instead of comments.
- `make build`/`make publish` now stamp `$(VERSION)` (v0.9.1) alongside the
  `latest` alias.
- Timeouts realigned: `start.timeout` 180→150, `stop.timeout` 10→25.
- New env: `GATEWAY_*` (documented in `.env.example`). The governor is
  enabled by the checkpoint entrypoint and disabled when
  `GATEWAY_STATE_FILE` is empty.

## v0.7–v0.9.0 (unrecorded)

These features landed without CHANGES entries. Each was verified present in
the live codebase:

- `on_healthy` hook — runs before the link gate on dial and on health recovery;
  reloads dnsmasq so the resolvers follow the tunnel. (First documented in
  v0.9.2's ordering fix, but the feature itself predates that entry.)
- `arg_required` — config key + UI refusal of empty start args (manager-side
  enforcement came later; see Unreleased).
- `POST /proxies/{name}/restart` — kill + restart one proxy by name.
- `GET /output/stream` — live SSE output stream.
- `STOPPING` state — transient while the stop ladder runs.
- `proxy-run.sh` — supervisor loop with TERM/INT forwarding (v0.9.4
  documented the forwarding fix; the script itself predates that entry).
- `CHECKPOINT_VPN_PASSWORD_IN_CONFIG` — write base64 password to
  `snx-rs.conf` (single-factor login types only).
- `tunnel-diagnose.sh` — tunnel diagnostics script.

## v0.6.1

- dnsmasq upstream is rendered from `UPSTREAM_DNS` (default `8.8.8.8`) instead of
  being hardcoded, and `no-resolv` is set — without it dnsmasq would read
  `/etc/resolv.conf`, which now points at dnsmasq itself, and loop.
- Corporate zones stay scoped to `VPN_DNS_ZONES`; everything else goes to the
  default upstream.

## v0.6.0

- dnsmasq is the container's only resolver: `/etc/resolv.conf` points at it and
  VPN zone servers are written to a `servers-file`, which dnsmasq re-reads on
  SIGHUP — zone changes never need a restart or a reconnect.

## v0.5.4

- Reset makes at most two gateway calls: `status`, and `disconnect` only when a
  session actually exists. The previous polling loop could make eight, and took
  that path whenever the gateway was already failing to answer.
- `snxctl` stderr is captured, so a failed disconnect is no longer read as an
  empty result.

## v0.5.3

- MSS clamping collapsed to one variable: `VPN_MSS_VALUE` unset clamps to PMTU,
  a number pins that MSS, `0` disables.

## v0.5.2

- MSS clamping on the tunnel interface, on by default. Tunnel MTU is below the
  container's and many corporate networks filter the ICMP messages path MTU
  discovery needs, so large transfers can stall while handshakes succeed. The
  rule is installed before the interface exists and matches once it appears.

## v0.5.1

- Proxies that fork and detach are supervised by process group instead of by
  probing their listening port. The port probe ran every two seconds and starved
  Dante's negotiation children, so real clients never reached it.

## v0.5.0

- Reset decides from the daemon's own status rather than from the presence of a
  tunnel device — the daemon can sit mid-connect with no interface at all.
- Three outcomes, not two: an unanswerable status means local cleanup only.
  Treating it as "probably connected" made every start disconnect and poll while
  the gateway was down.

## v0.4.x

- Reset no longer runs `snxctl disconnect` before every dial. The gateway was
  still releasing the session when the next one was requested, and the new
  tunnel died with `unexpected EOF` about 21.5s later.
- Health probes are selectable: `*_VPN_HEALTH_DNS` resolves a name against the
  corporate resolver, `*_VPN_HEALTH_PORT` does a TCP connect, otherwise ICMP.
  ICMP-only was wrong on networks that filter it — a healthy tunnel would be
  torn down 90 seconds after connecting.
- `security_opt: ["systempaths=unconfined"]` — Docker mounts `/proc/sys`
  read-only, so the VPN client authenticated, built the tunnel, created the
  device, then failed to set its per-interface sysctls and tore it all down.
  The entrypoint now checks this at startup and names the fix.
- `/dev/net/tun` added to compose; `NET_ADMIN` alone does not provide it.
- snx-rs pinned via `SNX_RS_VERSION` build arg — the apt repo only ever carries
  the newest release, so the VPN client changed silently between rebuilds.
- The password is no longer written into `snx-rs.conf`. With a multi-factor
  login type it was consumed as the answer to the first challenge, so the client
  answered the OTP prompt with the AD password.
- Full session output reaches the web UI, ANSI stripped; command timeouts keep
  what was captured instead of reporting only `[timeout after Ns]`.
- `/start` accepts a bare token, form-encoded, or JSON, so `curl -d` works
  without an explicit `Content-Type`.

## v0.3.x

- No automatic reconnects and no automatic gateway probing. Gateways count
  connection attempts per source IP, and a reconnect loop is what gets an IP
  temporarily blocked — which then looks exactly like a broken client.
  `gateway-check.sh` exists for manual use and is never called.
- Zombie-aware process checks; `pkill` matches the executable name rather than
  the command line, which previously matched unrelated shells.

## v0.2.0

Dante and tinyproxy became children of ProcWatch instead of the entrypoint.

- Proxies exist only while the VPN is `RUNNING`, and are started fresh on every
  connect. Dante resolves its external interface once at startup, so a redial
  that recreates the device requires a restart, not a reconnect.
- New `RESETTING` and `LINKING` states. Readiness is gated on probes — device,
  routes, reachability, internal DNS — not on the interface merely existing.
- tinyproxy is actually started and its port published; previously it was
  installed, configured and exposed but never run.
- The long-running VPN client's output is drained after the ready match. At 64K
  the pipe filled, the client blocked on write, and the tunnel froze silently.
- Proxy ACLs generated from `PROXY_ALLOW_CIDR` for both proxies; they previously
  shipped allowing every RFC1918 range.
- `/health` means the tunnel is up *and* both proxies are listening; `/alive` is
  container liveness and is what the Docker healthcheck uses.
- `docker-compose.yml` secrets were indented under `services:` and failed
  validation — both profiles were unusable.
- `forti-cookie` receives the password through a mounted file rather than `-e`,
  which exposed it in `docker inspect` and `ps aux`.
- `expect` runs with `log_user 0` around credential sends and captured output is
  redacted, so the OTP does not reach the unauthenticated API.
- Tests added: `tests/smoke.py` (state machine, no Docker) and `tests/e2e.sh`
  (real image, stub tunnel).

## Known issues

- Some gateways refuse the tunnel with `unexpected EOF` roughly 21.5s after
  `Authentication OK`, or time out a post-tunnel request. This reproduces
  identically from a manual shell, so it is not the automation — see
  "Recognising a throttled or session-exhausted gateway" in the README.
- Dante binds its external address to the tunnel interface, so a destination
  that routes off-tunnel hangs rather than failing fast. `external.rotation:
  route` would let Dante pick the source per destination.
