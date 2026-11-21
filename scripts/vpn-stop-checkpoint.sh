#!/bin/bash
# Stop = end the session, then local DNS teardown. The session-clear ladder
# releases the gateway session when the daemon can answer, and restarts the
# daemon locally when it cannot (a stuck daemon may be hammering the gateway
# with connect retries; only killing it stops the flood).
set +e
/opt/vpn/checkpoint-session-clear.sh
/opt/vpn/dns-overlay.sh clear
exit 0
