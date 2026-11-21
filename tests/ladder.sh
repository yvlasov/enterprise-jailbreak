#!/usr/bin/env bash
# The gateway contact ladder, tested against STUB binaries that log every
# invocation — no real snx-rs, no network, no credentials. This is the budget
# regression test: what a start costs at the gateway, and what happens when
# the daemon is stuck.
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

cat >"$STUB/snxctl" <<'EOF'
#!/bin/bash
echo "snxctl $*" >> /tmp/calls
case "$MODE" in
  hang) sleep 30 ;;                                   # never answers
  ipc)  echo "Error: Cannot read reply from the service" >&2; exit 1 ;;  # dead IPC
  *)    echo "Disconnected" ;;                        # responsive daemon
esac
EOF

cat >"$STUB/snx-rs" <<'EOF'
#!/bin/bash
echo "snx-rs $*" >> /tmp/calls
sleep 30 &
wait
EOF

docker rm -f "$NAME" >/dev/null 2>&1
docker run -d --name "$NAME" --platform ${PLATFORM:-linux/arm64} --entrypoint sleep \
    "$IMAGE" 3600 >/dev/null || { echo "failed to start container"; exit 1; }
docker cp "$STUB/snxctl" "$NAME":/usr/local/bin/snxctl
docker cp "$STUB/snx-rs" "$NAME":/usr/local/bin/snx-rs
docker exec "$NAME" chmod +x /usr/local/bin/snxctl /usr/local/bin/snx-rs

# $1 = MODE; runs the full pre-dial reset and returns its output. The call
# log is per-scenario: everything reset touched, in order.
run_reset() {
    docker exec -e MODE="$1" -e QUIET_SESSION_RELEASE=1 "$NAME" \
        bash -c 'rm -f /tmp/calls; /opt/vpn/vpn-reset-checkpoint.sh' 2>&1
}
calls() { docker exec "$NAME" cat /tmp/calls 2>/dev/null; }

section "responsive daemon: the ladder costs exactly one disconnect, no bounce"
OUT=$(run_reset ok)
echo "$OUT" | sed 's/^/    /'
check "snxctl disconnect was called"        'calls | grep -q "^snxctl disconnect"'
check "no status call (the old design cost 2)" '! calls | grep -q "snxctl status"'
check "gateway calls in total: exactly 1"   '[ "$(calls | grep -c "^snxctl")" -eq 1 ]'
check "daemon was NOT restarted"            '! calls | grep -q "^snx-rs"'
check "disconnect acknowledged"             'echo "$OUT" | grep -q "disconnect acknowledged"'
check "reset finished clean"                'echo "$OUT" | grep -q "link clean"'

section "stuck daemon (IPC hangs): timeout at the ladder → LOCAL daemon bounce"
OUT=$(run_reset hang)                        # costs the 10s disconnect timeout
echo "$OUT" | sed 's/^/    /'
check "daemon was restarted locally"        'calls | grep -q "^snx-rs"'
check "output says it is restarting locally" 'echo "$OUT" | grep -q "restarting it locally"'
check "reset finished clean anyway"         'echo "$OUT" | grep -q "link clean"'

section "stuck daemon (IPC answers the error): same ladder rung, no extra call"
OUT=$(run_reset ipc)
echo "$OUT" | sed 's/^/    /'
check "daemon was restarted locally"        'calls | grep -q "^snx-rs"'
check "gateway calls in total: exactly 1"   '[ "$(calls | grep -c "^snxctl")" -eq 1 ]'
check "reset finished clean"                'echo "$OUT" | grep -q "link clean"'

echo
echo "$pass/$((pass+fail)) checks passed$([ "$fail" -gt 0 ] && echo " — $fail FAILED")"
[ "$fail" -eq 0 ] || { echo; echo "container logs:"; docker logs "$NAME" 2>&1 | tail -20; }
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
