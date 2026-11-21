#!/bin/bash
# Keep a proxy running: launch it, and if it exits for any reason, wait and
# launch it again. When the tunnel drops, ProcWatch stops the whole group;
# when the UI restarts a proxy, ProcWatch kills and re-spawns it (the loop
# only handles unexpected daemon crashes, not explicit stop/restart).
#
#   proxy-run.sh <name> <command> [args...]
#
# Exit codes: 0 = graceful stop (on TERM/INT); the loop never exits normally.
#
# Deliberately a foreground loop rather than a detached screen session:
# ProcWatch owns this process, so it captures the proxy's output for the web UI
# and the action log, and can stop the whole thing by process group when the
# tunnel drops. A screen session would take the output out of the UI and out of
# ProcWatch's reach. Set PROXY_RETRY_DELAY to change the interval.
set +e

NAME="${1:?proxy name required}"
shift
DELAY="${PROXY_RETRY_DELAY:-5}"

# Forward TERM/INT to the daemon before exiting. bash runs the command as a
# CHILD: a supervisor that exits on its own trap would ORPHAN the daemon —
# dante and tinyproxy both survive their parent, so the group kill would
# later chase a pgid whose daemon half had moved on. Run the daemon as a
# tracked child and take it down with us; ProcWatch's SIGKILL sweep remains
# the hard backstop.
CPID=""
fwd() {
    [ -n "$CPID" ] && { kill -TERM "$CPID" 2>/dev/null; wait "$CPID" 2>/dev/null; }
    echo "[$NAME] supervisor stopping"
    exit 0
}
trap fwd TERM INT

attempt=0
while true; do
    attempt=$((attempt + 1))
    [ "$attempt" -gt 1 ] && echo "[$NAME] start #$attempt"
    "$@" &
    CPID=$!
    wait "$CPID"
    rc=$?
    CPID=""
    echo "[$NAME] exited rc=$rc — restarting in ${DELAY}s"
    sleep "$DELAY" & wait $!
done
