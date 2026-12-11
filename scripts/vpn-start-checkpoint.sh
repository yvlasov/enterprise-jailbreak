#!/usr/bin/expect -f

# Everything snxctl and snx-rs print goes straight to ProcWatch's live output,
# so the web UI shows the whole session as it happens. Credentials are kept out
# two ways: log_user is switched off around each send so the pty echo is not
# published, and ProcWatch redacts the OTP and password from captured output as
# a backstop.
log_user 1

# CHECKPOINT_VPN_DEBUG=1 records the complete session — every byte sent and
# received, plus expect's pattern-matching internals — to files inside the
# container. This includes the OTP and the AD password in cleartext, which is
# why it stays off the HTTP API and off by default. Read them with:
#     docker exec <container> cat /run/vpn-session.log
set debug 0
if {[info exists env(CHECKPOINT_VPN_DEBUG)] && $env(CHECKPOINT_VPN_DEBUG) eq "1"} {
    set debug 1
    catch {exec sh -c {umask 077; touch /run/vpn-session.log}}
    # exp_internal records every byte sent and received. log_file is not used:
    # it honours log_user 0 and would silently produce an empty file.
    exp_internal -f /run/vpn-session.log 0
    puts "debug: full transcript -> /run/vpn-session.log (contains credentials)"
}

proc snx_output {} {
    global expect_out
    if {[info exists expect_out(buffer)]} { return $expect_out(buffer) }
    return ""
}

proc die {msg} {
    global debug
    # End the local snxctl, then end whatever the daemon is still holding or
    # still trying: a half-open session left behind is what makes the next
    # attempt fail. The ladder disconnects in 3s or kills and restarts the
    # daemon, so the next human connect starts against a ready daemon.
    catch {close}
    catch {wait}
    puts stderr "ERROR: $msg"
    puts "disconnecting after the failed attempt..."
    catch {exec sh -c {/opt/vpn/checkpoint-session-clear.sh 2>&1 || true}} clear_out
    puts $clear_out
    # The daemon log is not echoed here: it is long, mostly tracing, and the UI
    # is not the place for it. Read it directly when needed:
    #   docker exec <container> cat /run/snx-daemon.log
    if {$debug} {
        puts stderr "debug: byte-level transcript in /run/vpn-session.log"
    }
    exit 1
}

if {![info exists env(CHECKPOINT_VPN_OTP)] || $env(CHECKPOINT_VPN_OTP) eq ""} {
    puts stderr "ERROR: [usage] no OTP supplied — set CHECKPOINT_VPN_OTP"
    exit 1
}
if {![info exists env(CHECKPOINT_VPN_PASSWORD)] || $env(CHECKPOINT_VPN_PASSWORD) eq ""} {
    puts stderr "ERROR: [usage] CHECKPOINT_VPN_PASSWORD is not set"
    exit 1
}

set otp      $env(CHECKPOINT_VPN_OTP)
set password $env(CHECKPOINT_VPN_PASSWORD)

# Phased timeouts (docs/state-machine.md §4). A prompt that has not come
# within 15s is not coming, and the OTP is only valid for ~30-60s anyway.
# One connect per /start, no retry: every attempt needs a fresh 2FA code.
set timeout  15

puts "connecting to CheckPoint gateway..."
if {$debug} { puts "debug: snx-rs log level [expr {[info exists env(CHECKPOINT_VPN_LOG_LEVEL)] ? $env(CHECKPOINT_VPN_LOG_LEVEL) : "info"}]" }
spawn snxctl connect

# The gateway asks for the OTP first ("Additional authentication required"),
# then the AD password. Anything printed before a prompt is just scanned past.
expect {
    -re "OTP from your Indeed app:" {}
    -re "(?i)otp.*:\[ \]*$"        {}
    -re "Cannot read reply from the service" {
        die "\[ipc\] the daemon is not answering snxctl — it is wedged; restarting it"
    }
    timeout { die "\[noanswer\] no OTP prompt within 15s — the gateway did not answer" }
    eof     { die "\[client\] snxctl exited before the OTP prompt" }
}
# Answer at human pace. Replying to the multi-factor challenges instantly makes
# authentication complete in ~1.3s instead of the ~23s a person takes, and the
# tunnel that follows then dies with "unexpected EOF" — the gateway's MFA
# backend appears to still be provisioning the session. The same daemon in the
# same container connects reliably when a human types the answers.
sleep 2
log_user 0
send -- "$otp\r"
log_user 1
puts "OTP sent"

expect {
    -re "Domain Password:"          {}
    -re "(?i)password:\[ \]*$"      {}
    -re "Connected since:"          { puts "Connected since: gateway accepted the session (no password prompt)" ; set skip_password 1 }
    timeout { die "\[noanswer\] timed out waiting for the password prompt — the OTP may have expired; use a fresh code" }
    eof     { die "\[auth\] snxctl exited before the password prompt — the OTP was rejected or already consumed" }
}

if {![info exists skip_password]} {
    sleep 2
    log_user 0
    send -- "$password\r"
    log_user 1
    puts "password sent"

    # A working session confirms right away; one that has not confirmed in
    # 3s does not confirm at all (field experience). Fail fast and disconnect.
    set timeout 3
    expect {
        "Connected since:"            {}
        -re "Cannot read reply from the service" {
            die "\[ipc\] the daemon stopped answering during finalisation — restarting it"
        }
        -re "(?i)(authentication|login) failed" { die "\[auth\] gateway rejected the credentials" }
        -re "(?i)access denied"       { die "\[auth\] gateway denied access" }
        -re "(?i)^error"              { die "\[client\] snxctl reported an error" }
        timeout { die "\[noanswer\] no connection confirmation within 3s of the password — the session will not come up" }
        eof     { die "\[client\] snxctl exited without confirming the connection" }
    }
    # ready_match — the only line ProcWatch looks for.
    puts "Connected since: gateway accepted the session"
}

# DNS is not applied here. ProcWatch reloads dnsmasq when the health check
# turns OK, so the resolvers follow the tunnel's actual state rather than the
# moment this script happened to finish.

exit 0
