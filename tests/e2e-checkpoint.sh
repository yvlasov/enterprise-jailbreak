#!/bin/bash
# Checkpoint-profile boot regression. The main e2e suite runs the FORTICLIENT
# profile only; this boots the CHECKPOINT entrypoint path in a throwaway
# container (stub env/fixture/secret — no dial, no real gateway) and asserts
# ProcWatch comes up serving with an honest /status.
#
# Added after the first live v0.10.0 try crash-looped on an unbound variable
# in the checkpoint branch (VPN_DNS_PROBE) that no host test exercised, and
# /status dropped the proxies_down field the UI reads.
#
#   tests/e2e-checkpoint.sh            # uses the already-built image
#   BUILD=1 tests/e2e-checkpoint.sh    # build it first
#
# Requires Docker with NET_ADMIN + /dev/net/tun. Exits 0 iff every check passes.
set -uo pipefail

IMAGE="${IMAGE:-yvlasov/enterprise-jailbreak}"
NAME="${NAME:-ej-e2e-checkpoint}"
API_PORT="${API_PORT:-18082}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

pass=0; fail=0
check() { if [ "$2" = 1 ]; then echo "  PASS  $1"; pass=$((pass+1)); else echo "  FAIL  $1"; fail=$((fail+1)); fi; }
STUBPASS=""
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1; [ -n "$STUBPASS" ] && rm -f "$STUBPASS"; }
trap cleanup EXIT

[ "${BUILD:-0}" = 1 ] && docker build --platform ${PLATFORM:-linux/arm64} -t "$IMAGE" "$REPO"

# PID-unique stub secret file (macOS mktemp semantics vary; keep it simple).
STUBPASS="${TMPDIR:-/tmp}/ej-stubpass.$$"
printf 'stubpass' > "$STUBPASS"
# Remove only a stale container here — NOT the stub file (cleanup() would
# delete it, and Docker would then auto-create the bind source as a directory).
docker rm -f "$NAME" >/dev/null 2>&1
docker run -d --name "$NAME" --platform ${PLATFORM:-linux/arm64} --cap-add NET_ADMIN --init \
    --security-opt systempaths=unconfined --device /dev/net/tun \
    -p "${API_PORT}:8080" \
    -e VPN_TYPE=checkpoint \
    -e CHECKPOINT_VPN_SERVER=stub.example.com \
    -e CHECKPOINT_VPN_USER=stub \
    -e CHECKPOINT_VPN_HEALTH_IP=127.0.0.1 \
    -e CHECKPOINT_VPN_HEALTH_DNS=example.com \
    -v "$REPO/tests/fixtures/procwatch-stub.yaml:/config/procwatch-checkpoint.yaml:ro" \
    -v "$STUBPASS:/run/secrets/checkpoint_vpn_password:ro" \
    "$IMAGE" >/dev/null || { echo "failed to start container"; exit 1; }

ok=0
for _ in $(seq 1 30); do
    curl -s --max-time 2 "http://localhost:${API_PORT}/alive" 2>/dev/null | grep -q '"status":"ok"' && { ok=1; break; }
    sleep 1
done
check "checkpoint entrypoint boots ProcWatch (/alive ok)" "$ok"
check "password secret mounted as a file" \
    "$(docker exec "$NAME" test -f /run/secrets/checkpoint_vpn_password >/dev/null 2>&1 && echo 1 || echo 0)"
check "no unbound-variable/traceback in boot log" \
    "$([ "$(docker logs "$NAME" 2>&1 | grep -c 'unbound variable\|Traceback')" -eq 0 ] && echo 1 || echo 0)"
check "/status carries proxies_down + last_error (API wiring)" \
    "$(curl -s --max-time 5 "http://localhost:${API_PORT}/status" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(1 if "proxies_down" in d and "last_error" in d and "gateway" not in d else 0)' 2>/dev/null || echo 0)"
check "OTP reuse guard enabled for checkpoint" \
    "$(docker exec "$NAME" sh -c 'tr "\0" "\n" < /proc/$(pgrep -f "python main.py" | head -1)/environ | grep -q "^OTP_REUSE_WINDOW=90$"' >/dev/null 2>&1 && echo 1 || echo 0)"
check "state STOPPED — no dial happened" \
    "$([ "$(curl -s --max-time 5 "http://localhost:${API_PORT}/status" | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])' 2>/dev/null)" = "STOPPED" ] && echo 1 || echo 0)"

echo
echo "$pass/$((pass+fail)) checks passed"
[ "$fail" -eq 0 ]
