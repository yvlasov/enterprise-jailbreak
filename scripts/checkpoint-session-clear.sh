#!/bin/bash
# End whatever CheckPoint session the daemon may hold. One ladder, all callers:
#
#   1. best-effort `snxctl disconnect` (10s) — frees the session slot on the
#      gateway when the daemon is responsive;
#   2. no reply, or the snxctl IPC error "Cannot read reply from the service"
#      — the daemon is stuck. Restart it locally instead of arguing with it:
#      SIGKILL also ends the background connect-retry flood that a stuck
#      daemon can aim at the gateway's anti-DDoS counter.
#
# A disconnect may contact the gateway when the daemon is live (exact cost
# unmeasured); if the daemon is stuck, zero gateway contact. Always exits 0 — this is a
# teardown path, and its callers are already the failure paths.
set +e

DISCONNECT_TIMEOUT=10

OUT=$(timeout "$DISCONNECT_TIMEOUT" snxctl disconnect 2>&1)
RC=$?
case "$OUT" in
    *"Cannot read reply"*) RC=124 ;;   # same class as a timeout: daemon absent
esac

if [ "$RC" -eq 124 ]; then
    echo "[clear] daemon did not answer the disconnect within ${DISCONNECT_TIMEOUT}s — restarting it locally (no gateway contact)"
    /opt/vpn/snx-daemon.sh restart
    # Let gateway TCP state age a little before anything redials.
    sleep 4
elif [ "$RC" -eq 0 ]; then
    echo "[clear] disconnect acknowledged by the daemon"
    [ "$QUIET_SESSION_RELEASE" = 1 ] || sleep 3   # let it finish releasing
else
    # Daemon answered, just not with success — most likely "nothing connected".
    echo "[clear] daemon answered (rc=$RC): $(printf '%s' "$OUT" | head -3 | tr '\n' ' ')"
fi

exit 0
