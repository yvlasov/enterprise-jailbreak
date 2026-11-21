# Field Notes

Ad-hoc measurements, operator observations, and diagnostic narratives that
don't belong in the release history.

## v0.9.7 — health "flaps" were CONGESTION, not reconnects

Over five seconds, 36 samples across both DNS resolvers (UDP + TCP/53) and
snx-tun rx counters showed that probe misses land exactly on rx bursts
(100 KB–3.4 MB per 5 s) while the tunnel receives, the interface index
never changes and the daemon logs nothing. The snx-rs userspace tunnel is
one queue: under load, UDP DNS waits behind bulk data and blows the probe
timeout. The controller is NOT reconnecting.

The measurement was taken with `scripts/gateway-measure.sh` (manual) plus
`/proc/net/sn6` counters sampled via a short loop. Differential sampling
between the two resolvers confirmed that both UDP paths were affected
simultaneously — ruling out a resolver-specific issue and pointing at the
shared tunnel queue.

## Gateway etiquette after a wedge (operator, 2026-11)

After a daemon wedge, the FIRST dial commonly authenticates fully and then
stalls at ~90 % of finalisation — snx-rs stops answering (`ERROR: [ipc]`),
while the session appears to be provisioning asynchronously on the gateway
(or the previous half-session has not been released yet). ONE retry with a
fresh code then succeeds. `GATEWAY_IPC_COOLDOWN` (flat 30 s) is tuned for
exactly this: it is the gap the gateway needs, not a punishment.

## Priming-dial pattern (operator, 2026-11-19)

Measured 2026-11-19: UDP/DNS through a just-(re)established tunnel blips in
bursts — ~5 misses out of 18 at 5 s spacing after a primed dial, clustered,
gone within minutes. A single dropped UDP query on a healthy tunnel is normal
under load. This is why `dns-probe.sh` runs multiple rounds and why the
health policy stops proxies on the second consecutive miss, not the first.

## Throttled gateway signatures

Some gateways refuse the tunnel with `unexpected EOF` roughly 21.5s after
`Authentication OK`, or time out a post-tunnel request. These reproduce
identically from a manual shell, so they are not the automation. The delay
is constant across builds and hours apart — a fixed interval you cannot
find in your own code is a remote timeout. Authentication keeps working
every time; only session establishment fails.
