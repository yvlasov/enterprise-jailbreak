#!/bin/bash
# MANUAL USE ONLY — like gateway-check.sh. This measures what the gateway
# actually sees per operation, so the budget in ProcWatch is calibrated on
# facts instead of on the scripts' comments.
#
# It counts TCP SYNs from the container to the VPN gateway between marks.
# Run it around REAL operations you choose yourself (it never dials):
#
#   scripts/gateway-measure.sh start 300                  # 5 min capture
#   scripts/gateway-measure.sh mark idle                  # baseline window
#   docker exec <container> snxctl status                 # probe the verb
#   scripts/gateway-measure.sh mark status-call
#   docker exec <container> snxctl disconnect             # idle daemon
#   scripts/gateway-measure.sh mark disconnect-call
#   # …dial once from the UI with a fresh OTP, wait for its outcome…
#   scripts/gateway-measure.sh mark dial
#   scripts/gateway-measure.sh report                     # per-phase SYN counts
#
# The report answers the open questions:
#   * are `status`/`disconnect` gateway round-trips, or local IPC?
#   * how many SYNs does ONE dial actually make? (the daemon log showed ~6
#     TLS handshakes during a successful connect — one "dial" is not one
#     connection from the anti-DDoS counter's point of view)
#   * after a FAILED dial, does the SYN flow continue while the container
#     sits idle? (the stuck-daemon retry flood — nothing should keep
#     contacting the gateway; the session-clear ladder kills it on the
#     next start, but the measurement proves the phenomenon)
#
# Save the output to sandbox/gateway-contact-map.md and reconcile
# GATEWAY_MIN_DIAL_INTERVAL against the observed ceiling (~4 dials/min).
set -eu

NAME="${NAME:?usage: NAME=<container> gateway-measure.sh start [secs] | mark <label> | report}"
CAP="/tmp/gw-measure.txt"
MARKS="/tmp/gw-measure.marks"

GW="$(docker exec "$NAME" printenv CHECKPOINT_VPN_SERVER)"
IP="$(docker exec "$NAME" sh -c "getent hosts ${GW} 2>/dev/null | awk '{print \$1; exit}'")"
[ -n "$IP" ] || { echo "cannot resolve $GW inside the container" >&2; exit 1; }

syns() { docker exec "$NAME" sh -c "grep -c ': S ' $CAP 2>/dev/null || echo 0"; }

case "${1:-}" in
  start)
    docker exec "$NAME" sh -c "pkill tcpdump 2>/dev/null; rm -f $CAP $MARKS; true"
    docker exec -d "$NAME" sh -c \
        "timeout ${2:-300} tcpdump -i eth0 -nn -l 'tcp and dst port 443' > $CAP 2>/dev/null"
    sleep 2
    echo "[measure] capturing SYNs to $GW ($IP) for ${2:-300}s — mark phases as you go"
    ;;
  mark)
    label="${2:?mark needs a label}"
    # settle: count what accumulated BEFORE this label was raised
    sleep 2
    n=$(syns)
    docker exec "$NAME" sh -c "echo '$label $n' >> $MARKS"
    echo "[measure] $label: $n SYNs total so far"
    ;;
  report)
    docker exec "$NAME" sh -c "pkill tcpdump 2>/dev/null; true"
    echo "[measure] gateway: $GW ($IP)   totals: $(syns) SYNs"
    docker exec "$NAME" awk '
      { n = $NF }
      NR==1 { prev = n; prevl = $1; next }
      { printf "  %-18s %+d SYNs since %s\n", $1, n - prev, prevl; prev = n; prevl = $1 }
    ' "$MARKS" 2>/dev/null || echo "[measure] no marks recorded"
    echo "[measure] idle check: mark 'idle-after' now, wait 120s, mark again —"
    echo "          a delta > 0 with nothing running means the stuck-daemon flood is real."
    ;;
  *)
    echo "usage: NAME=<container> gateway-measure.sh {start [secs] | mark <label> | report}" >&2
    exit 2
    ;;
esac
