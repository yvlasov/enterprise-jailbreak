#!/bin/bash
# snx-rs daemon lifecycle. Everything here is LOCAL — it never contacts the
# gateway. The daemon is only ever stopped because it is wedged (it did not
# answer a disconnect within 3s), and a wedged daemon may not process SIGTERM
# while blocked on the network, so stop is SIGKILL straight away.
# Tunnel debris (interface, routes) is the reset script's job, not this one's.
#
# Exit status: 0 when the requested end state holds (restart/start: a daemon
# is alive; stop: none is), 1 otherwise — callers turn that into FAILED(daemon).
set +e

PATTERN='snx-rs --mode command'
CONF=/root/.config/snx-rs/snx-rs.conf
LOG=/run/snx-daemon.log
LOCK=/run/snx-rs.lock

daemon_pids() { pgrep -f "$PATTERN"; }
daemon_pid() { daemon_pids | head -1; }

# Poll instead of a fixed sleep: up to 2s, done as soon as the state holds.
wait_for() {
    local want=$1 _
    for _ in $(seq 1 20); do
        if [ "$want" = up ]; then [ -n "$(daemon_pid)" ] && return 0
        else [ -z "$(daemon_pid)" ] && return 0; fi
        sleep 0.1
    done
    return 1
}

launch() {
    [ -f "$LOG" ] || { : > "$LOG" 2>/dev/null; chmod 600 "$LOG" 2>/dev/null; }
    # No `tee`: same reasoning as entrypoint.sh — keep the pipeline child-free.
    setsid sh -c "exec snx-rs --mode command --config-file $CONF >> $LOG 2>&1" \
        </dev/null >/dev/null 2>&1 &
    local pid
    # The first poll can catch a daemon that is about to die on startup (bad
    # config, no tun) — or its `sh -c` wrapper, whose cmdline also matches.
    # Only a pid still matching after a short settle counts as started.
    if wait_for up; then
        sleep 0.5
        pid=$(daemon_pid)
        if [ -n "$pid" ]; then
            echo "[daemon] started (pid $pid)"
            return 0
        fi
    fi
    echo "[daemon] FAILED to start — see $LOG"
    return 1
}

stop() {
    local pids
    pids=$(daemon_pids)
    [ -n "$pids" ] || { echo "[daemon] not running"; rm -f "$LOCK"; return 0; }
    # Every match: a launch wrapper or a stray second daemon would otherwise
    # survive and keep the lock.
    echo "[daemon] killing pid(s) ${pids//$'\n'/ }"
    # shellcheck disable=SC2086  # word-split on purpose: one arg per pid
    kill -9 $pids 2>/dev/null
    rm -f "$LOCK"
    wait_for down || { echo "[daemon] still alive after SIGKILL"; return 1; }
}

case "$1" in
    start)
        pid=$(daemon_pid)
        if [ -n "$pid" ]; then echo "[daemon] already running (pid $pid)"; exit 0; fi
        launch; exit $?
        ;;
    stop)    stop; exit $? ;;
    restart) stop; launch; exit $? ;;
    status)
        pid=$(daemon_pid)
        if [ -n "$pid" ]; then echo "[daemon] running (pid $pid)"; exit 0; fi
        echo "[daemon] not running"; exit 1
        ;;
    *)
        echo "usage: snx-daemon.sh {start|stop|restart|status}" >&2
        exit 2
        ;;
esac
