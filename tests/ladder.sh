#!/usr/bin/env bash
# The CheckPoint disconnect/connect ladder (docs/state-machine.md §3-4),
# tested against STUB binaries that log every invocation — no real snx-rs,
# no network, no credentials.
#
#   tests/ladder.sh
#   BUILD=1 tests/ladder.sh
#
# Requires Docker. Exits 0 if every check passes.
set -uo pipefail

IMAGE="${IMAGE:-yvlasov/enterprise-jailbreak}"
NAME="${NAME:-ej-ladder}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

pass=0; fail=0
check()   { if eval "$2"; then echo "  PASS  $1"; pass=$((pass+1)); else echo "  FAIL  $1"; fail=$((fail+1)); fi; }
section() { echo; echo "== $1 =="; }

[ "${BUILD:-0}" = 1 ] && docker build --platform ${PLATFORM:-linux/arm64} -t "$IMAGE" "$REPO"

STUB="$(mktemp -d)"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$STUB"; }
trap cleanup EXIT

# snxctl: MODE picks the daemon's behaviour.
#   ok    responsive daemon        hang  never answers        ipc  dead IPC
#   confirm  connect confirms at once after the password
#   slow     connect never confirms (the 3s window must fire)
cat >"$STUB/snxctl" <<'EOF'
#!/bin/bash
echo "snxctl $*" >> /tmp/calls
if [ "$1" = connect ]; then
  echo "OTP from your Indeed app: "; read -r _
  echo "Domain Password: "; read -r _
  case "$MODE" in
    confirm) echo "Connected since: now" ;;
    *)       sleep 30 ;;
  esac
  exit 0
fi
case "$MODE" in
  hang) sleep 30 ;;
  ipc)  echo "Error: Cannot read reply from the service" >&2; exit 1 ;;
  *)    echo "Disconnected" ;;
esac
EOF

# snx-rs: DAEMON=dead makes it exit at once (restart must then fail).
cat >"$STUB/snx-rs" <<'EOF'
#!/bin/bash
echo "snx-rs $*" >> /tmp/calls
[ "${DAEMON:-}" = dead ] && exit 1
# No exec: the cmdline must keep "snx-rs --mode command" for pgrep, as the
# real daemon's does.
sleep 3600 &
wait
EOF

docker rm -f "$NAME" >/dev/null 2>&1
docker run -d --name "$NAME" --platform ${PLATFORM:-linux/arm64} --entrypoint sleep \
    "$IMAGE" 3600 >/dev/null || { echo "failed to start container"; exit 1; }
docker cp "$STUB/snxctl" "$NAME":/usr/local/bin/snxctl
docker cp "$STUB/snx-rs" "$NAME":/usr/local/bin/snx-rs
docker exec "$NAME" chmod +x /usr/local/bin/snxctl /usr/local/bin/snx-rs

# $1 = MODE, rest = reset args. Prints output, then "ELAPSED=<s> RC=<rc>".
# The call log is per-scenario: everything the ladder touched, in order.
run_reset() {
    local mode=$1; shift
    docker exec -e MODE="$mode" -e DAEMON="${DAEMON:-}" "$NAME" bash -c \
        'rm -f /tmp/calls; s=$(date +%s); /opt/vpn/vpn-reset-checkpoint.sh "$@"; rc=$?; echo "ELAPSED=$(( $(date +%s) - s )) RC=$rc"' \
        _ "$@" 2>&1
}
calls()  { docker exec "$NAME" cat /tmp/calls 2>/dev/null; }
daemon() { docker exec "$NAME" /opt/vpn/snx-daemon.sh "$1" 2>&1; }
field()  { echo "$OUT" | sed -n "s/.*$1=\([0-9-]*\).*/\1/p" | tail -1; }
show()   { echo "$OUT" | sed 's/^/    /'; }

daemon start >/dev/null

section "responsive daemon: one disconnect, daemon kept, no sleeps"
OUT=$(run_reset ok); show
check "snxctl disconnect was called"        'calls | grep -q "^snxctl disconnect"'
check "exactly one snxctl call"             '[ "$(calls | grep -c "^snxctl")" -eq 1 ]'
check "daemon was NOT restarted"            '! calls | grep -q "^snx-rs"'
check "disconnect acknowledged"             'echo "$OUT" | grep -q "disconnect acknowledged"'
check "finished within 2s (no fixed sleeps)" '[ "$(field ELAPSED)" -le 2 ]'
check "rc 0, link clean"                    '[ "$(field RC)" = 0 ] && echo "$OUT" | grep -q "link clean"'

section "wedged daemon (disconnect hangs): 3s, then SIGKILL + fresh daemon"
PID_BEFORE=$(docker exec "$NAME" pgrep -f 'snx-rs --mode command' | head -1)
OUT=$(run_reset hang); show
PID_AFTER=$(docker exec "$NAME" pgrep -f 'snx-rs --mode command' | head -1)
check "gave up after the 3s disconnect window" 'echo "$OUT" | grep -q "within 3s"'
check "daemon killed"                       'echo "$OUT" | grep -q "killing pid"'
check "fresh daemon launched"               'calls | grep -q "^snx-rs"'
check "new daemon pid is alive and different" '[ -n "$PID_AFTER" ] && [ "$PID_AFTER" != "$PID_BEFORE" ]'
check "whole ladder within 6s"              '[ "$(field ELAPSED)" -le 6 ]'
check "rc 0, link clean"                    '[ "$(field RC)" = 0 ] && echo "$OUT" | grep -q "link clean"'

section "wedged daemon (IPC error): same rung, no extra call"
OUT=$(run_reset ipc); show
check "daemon restarted"                    'calls | grep -q "^snx-rs"'
check "exactly one snxctl call"             '[ "$(calls | grep -c "^snxctl")" -eq 1 ]'
check "rc 0"                                '[ "$(field RC)" = 0 ]'

section "pre-connect check: daemon alive, no tunnel → nothing to do"
OUT=$(run_reset ok --if-dirty); show
check "no snxctl call at all"               '! calls | grep -q "^snxctl"'
check "says nothing to clear"               'echo "$OUT" | grep -q "nothing to clear"'

section "pre-connect check: daemon dead → full procedure starts one"
daemon stop >/dev/null
OUT=$(run_reset ok --if-dirty); show
check "ran the disconnect"                  'calls | grep -q "^snxctl disconnect"'
check "daemon started"                      'daemon status | grep -q running'

section "daemon cannot be restarted → rc 1 (caller ends in FAILED)"
OUT=$(DAEMON=dead run_reset hang); show
check "rc 1"                                '[ "$(field RC)" = 1 ]'
check "says the daemon is not running"      'echo "$OUT" | grep -q "NOT running"'
daemon start >/dev/null

# Connect script: $1 = MODE. Prints output, then "ELAPSED=<s> RC=<rc>".
run_connect() {
    docker exec -e MODE="$1" -e CHECKPOINT_VPN_OTP=123456 -e CHECKPOINT_VPN_PASSWORD=pw \
        "$NAME" bash -c \
        'rm -f /tmp/calls; s=$(date +%s); /opt/vpn/vpn-start-checkpoint.sh; rc=$?; echo "ELAPSED=$(( $(date +%s) - s )) RC=$rc"' 2>&1
}

section "connect confirmed right after the password"
OUT=$(run_connect confirm); show
check "rc 0"                                '[ "$(field RC)" = 0 ]'
check "ready_match line printed"            'echo "$OUT" | grep -q "Connected since"'
check "no disconnect"                       '! calls | grep -q "^snxctl disconnect"'

section "no confirmation within 3s of the password → fail + disconnect"
OUT=$(run_connect slow); show
check "rc 1"                                '[ "$(field RC)" = 1 ]'
check "classified noanswer, names the 3s window" 'echo "$OUT" | grep -q "\[noanswer\].*3s"'
check "disconnect ran after the failure"    'calls | grep -q "^snxctl disconnect"'
check "done in ≤ 2+2+3 s + slack (≤ 10s)"   '[ "$(field ELAPSED)" -le 10 ]'

echo
echo "$pass/$((pass+fail)) checks passed$([ "$fail" -gt 0 ] && echo " — $fail FAILED")"
[ "$fail" -eq 0 ] || { echo; echo "container logs:"; docker logs "$NAME" 2>&1 | tail -20; }
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
