# Changes

Image tags are the unit of release; `docker-compose.yml` pins one.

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
