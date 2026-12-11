#!/bin/bash
# End whatever CheckPoint session the daemon may hold, and leave a daemon that
# is ready for the next connect. One ladder, all callers (docs/state-machine.md §3):
#
#   1. graceful: `snxctl disconnect`, 3s. The daemon answers (success, or
#      "nothing connected") → it is responsive; keep it.
#   2. force: no answer within 3s, or the IPC error "Cannot read reply from
#      the service" → the daemon is wedged. SIGKILL it and start a fresh one.
#
# No fixed sleeps. Exit 0 when a daemon is alive afterwards, 1 when the
# restart failed (the caller ends in FAILED).
set +e

DISCONNECT_TIMEOUT=3

OUT=$(timeout "$DISCONNECT_TIMEOUT" snxctl disconnect 2>&1)
RC=$?
case "$OUT" in
    *"Cannot read reply"*) RC=124 ;;   # same class as a timeout: daemon wedged
esac

if [ "$RC" -eq 124 ]; then
    echo "[clear] daemon did not answer the disconnect within ${DISCONNECT_TIMEOUT}s — killing and restarting it"
    /opt/vpn/snx-daemon.sh restart
    exit $?
fi

if [ "$RC" -eq 0 ]; then
    echo "[clear] disconnect acknowledged by the daemon"
else
    # Daemon answered, just not with success — most likely "nothing connected".
    echo "[clear] daemon answered (rc=$RC): $(printf '%s' "$OUT" | head -3 | tr '\n' ' ')"
fi
# A responsive daemon can still be gone a moment later; make sure one runs.
/opt/vpn/snx-daemon.sh start
