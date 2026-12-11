#!/usr/bin/env bash
# End-to-end test against the real image: real danted, real tinyproxy, real
# dnsmasq, real reset scripts — with a stub tunnel (a dummy interface) standing
# in for the VPN so no credentials or corporate network are needed.
#
#   tests/e2e.sh              # uses the already-built image
#   BUILD=1 tests/e2e.sh      # build it first
#   FIXTURE=<path> tests/e2e.sh  # use a different fixture YAML
#
# Requires Docker with NET_ADMIN. Exits 0 if every check passes.
set -uo pipefail

IMAGE="${IMAGE:-yvlasov/enterprise-jailbreak}"
NAME="${NAME:-ej-e2e}"
API_PORT="${API_PORT:-18080}"
FIXTURE="${FIXTURE:-tests/fixtures/procwatch-stub.yaml}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FIXTURE_PATH="$REPO/$FIXTURE"

pass=0; fail=0
check() { if [ "$2" = 1 ]; then echo "  PASS  $1"; pass=$((pass+1)); else echo "  FAIL  $1"; fail=$((fail+1)); fi; }
section() { echo; echo "== $1 =="; }
api() { curl -s --max-time 10 "http://localhost:${API_PORT}$1"; }
state() { api /status | python3 -c 'import json,sys;print(json.load(sys.stdin)["state"])' 2>/dev/null; }
# Host ports are answered by Docker's forwarder even with nothing behind them,
# so listening sockets are only meaningful from inside the container.
listening() { docker exec "$NAME" ss -ltn 2>/dev/null | grep -qE ":$1\b"; }
wait_state() {
    for _ in $(seq 1 "${2:-30}"); do [ "$(state)" = "$1" ] && return 0; sleep 1; done
    return 1
}

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1; }
trap cleanup EXIT

[ "${BUILD:-0}" = 1 ] && docker build --platform ${PLATFORM:-linux/arm64} -t "$IMAGE" "$REPO"

cleanup
docker run -d --name "$NAME" --platform ${PLATFORM:-linux/arm64} --cap-add NET_ADMIN --init \
    -p "${API_PORT}:8080" \
    -e VPN_TYPE=forticlient \
    -e FORTI_VPN_HOST=stub.example.com \
    -e FORTI_VPN_USER='DOMAIN\stub' \
    -e FORTI_VPN_PASSWORD=stubpass \
    -e FORTI_VPN_HEALTH_IP=127.0.0.1 \
    -e FORTI_VPN_DNS_PROBE=example.com \
    -e PROXY_ALLOW_CIDR='127.0.0.1/32' \
    -v "$FIXTURE_PATH:/config/procwatch-forticlient.yaml:ro" \
    "$IMAGE" >/dev/null || { echo "failed to start container"; exit 1; }

section "container boot"
for _ in $(seq 1 30); do api /alive >/dev/null 2>&1 && break; sleep 1; done
check "ProcWatch is serving /alive" "$(api /alive | grep -c '"status":"ok"')"
check "state is STOPPED before /start" "$([ "$(state)" = STOPPED ] && echo 1 || echo 0)"
check "dante is not listening yet" "$(listening 1080 && echo 0 || echo 1)"
check "tinyproxy is not listening yet" "$(listening 8888 && echo 0 || echo 1)"
check "dnsmasq answers on 127.0.0.1" \
    "$(docker exec "$NAME" dig +time=2 +tries=1 @127.0.0.1 example.com >/dev/null 2>&1 && echo 1 || echo 0)"
check "resolv.conf points at dnsmasq" \
    "$(docker exec "$NAME" grep -qc '^nameserver 127.0.0.1' /etc/resolv.conf && echo 1 || echo 0)"
check "ACL rendered into danted.conf" \
    "$(docker exec "$NAME" grep -qc 'from: 127.0.0.1/32' /run/danted.conf && echo 1 || echo 0)"
check "ACL rendered into tinyproxy.conf" \
    "$(docker exec "$NAME" grep -qc '^Allow 127.0.0.1/32' /run/tinyproxy.conf && echo 1 || echo 0)"

section "start: reset → link probes → proxies up"
api_out=$(curl -s -X POST "http://localhost:${API_PORT}/start")
check "POST /start succeeded" "$(echo "$api_out" | grep -c '"ok":true')"
check "reached RUNNING" "$(wait_state RUNNING 20 && echo 1 || echo 0)"
check "every link probe passed" \
    "$(api /status | python3 -c 'import json,sys;print(int(all(p["ok"] for p in json.load(sys.stdin)["link_probes"])))')"
check "reset ran before the dial" "$(api /status | grep -c '"reset"')"
check "dante is listening" "$(listening 1080 && echo 1 || echo 0)"
check "tinyproxy is listening" "$(listening 8888 && echo 1 || echo 0)"
check "/health reports ready" \
    "$([ "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:${API_PORT}/health")" = 200 ] && echo 1 || echo 0)"
check "tinyproxy proxies a real request" \
    "$(docker exec "$NAME" curl -s -o /dev/null -w '%{http_code}' --max-time 15 \
        --proxy http://127.0.0.1:8888 https://example.com/ 2>/dev/null | grep -c 200)"

section "stop: proxies must actually die, not just be marked stopped"
curl -s -X POST "http://localhost:${API_PORT}/stop" >/dev/null
sleep 2
check "state STOPPED" "$([ "$(state)" = STOPPED ] && echo 1 || echo 0)"
check "dante socket gone" "$(listening 1080 && echo 0 || echo 1)"
check "tinyproxy socket gone" "$(listening 8888 && echo 0 || echo 1)"
check "no proxy processes left" \
    "$([ "$(docker exec "$NAME" sh -c "ps -eo args | grep -E '^(danted|tinyproxy)' | wc -l")" -eq 0 ] && echo 1 || echo 0)"

section "degrade: losing the tunnel takes the proxies with it"
curl -s -X POST "http://localhost:${API_PORT}/start" >/dev/null
wait_state RUNNING 20 >/dev/null
docker exec "$NAME" pkill -f "sleep 3600" >/dev/null 2>&1
check "went FAILED (tunnel lost → disconnect)" "$(wait_state FAILED 40 && echo 1 || echo 0)"
check "/status last_error names the loss" \
    "$(curl -s "http://localhost:${API_PORT}/status" | python3 -c 'import json,sys; print(1 if (json.load(sys.stdin).get("last_error") or "").startswith("lost") else 0)' 2>/dev/null || echo 0)"
check "dante socket gone" "$(listening 1080 && echo 0 || echo 1)"
check "tinyproxy socket gone" "$(listening 8888 && echo 0 || echo 1)"
check "/health reports not ready" \
    "$([ "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:${API_PORT}/health")" = 503 ] && echo 1 || echo 0)"
check "/alive still 200 (container is healthy, just not ready)" \
    "$([ "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:${API_PORT}/alive")" = 200 ] && echo 1 || echo 0)"
# After on_degraded:stop teardown, proxy processes must be gone (not just
# sockets — the daemons themselves must have been killed).
check "no orphan proxy processes after degrade" \
    "$([ "$(docker exec "$NAME" sh -c "pgrep -x danted || true; pgrep -x tinyproxy || true" | wc -l)" -eq 0 ] && echo 1 || echo 0)"
sleep 15   # the reset waits for the interface to disappear
check "reset removed the stub tunnel interface" \
    "$(docker exec "$NAME" ip link show ppp0 >/dev/null 2>&1 && echo 0 || echo 1)"

echo
echo "$pass/$((pass+fail)) checks passed$([ "$fail" -gt 0 ] && echo " — $fail FAILED")"
[ "$fail" -eq 0 ] || { echo; echo "container logs:"; docker logs "$NAME" 2>&1 | tail -30; }
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
