#!/bin/bash
# snx-rs daemon lifecycle — the automated replacement for "restart the whole
# container" when the daemon is stuck. Everything here is LOCAL: it never
# contacts the gateway, so it never feeds the anti-DDoS counter.
#
# A stuck daemon is worse than dead: it can sit in a connect-retry loop and
# keep knocking on the gateway minutes after every client script gave up.
# SIGTERM may not be processed while it blocks on the network, so escalate to
# SIGKILL and clear the stale lock. Any tunnel debris (interface, routes) is
# the reset script's job, not this one's.
set +e

PATTERN='snx-rs --mode command'
CONF=/root/.config/snx-rs/snx-rs.conf
LOG=/run/snx-daemon.log
LOCK=/run/snx-rs.lock

daemon_pids() { pgrep -f "$PATTERN"; }
daemon_pid() { daemon_pids | head -1; }

launch() {
    [ -f "$LOG" ] || { : > "$LOG" 2>/dev/null; chmod 600 "$LOG" 2>/dev/null; }
    # No `tee`: same reasoning as entrypoint.sh — keep the pipeline child-free.
    setsid sh -c "exec snx-rs --mode command --config-file $CONF >> $LOG 2>&1" \
        </dev/null >/dev/null 2>&1 &
    sleep 1
}

stop() {
    local pid pids i
    pids=$(daemon_pids)
    [ -n "$pids" ] || { echo "[daemon] not running"; return 0; }
    # Signal every match: a launch wrapper or a stray second daemon would
    # otherwise survive the first pid and keep the lock.
    for pid in $pids; do
        echo "[daemon] stopping pid $pid"
        kill "$pid" 2>/dev/null
        for i in $(seq 1 10); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.5
        done
        if kill -0 "$pid" 2>/dev/null; then
            echo "[daemon] ignored SIGTERM for 5s (blocked on the network?) — SIGKILL"
            kill -9 "$pid" 2>/dev/null
            sleep 0.5
        fi
    done
    rm -f "$LOCK"
}

case "$1" in
    start)
        pid=$(daemon_pid)
        if [ -n "$pid" ]; then
            echo "[daemon] already running (pid $pid)"
        else
            launch
            echo "[daemon] started (pid $(daemon_pid))"
        fi
        ;;
    stop)    stop ;;
    restart) stop; launch; echo "[daemon] restarted (pid $(daemon_pid))" ;;
    status)
        pid=$(daemon_pid)
        [ -n "$pid" ] && echo "[daemon] running (pid $pid)" || echo "[daemon] not running"
        ;;
    *)
        echo "usage: snx-daemon.sh {start|stop|restart|status}" >&2
        exit 2
        ;;
esac
exit 0
