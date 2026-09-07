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
    catch {exec touch /run/vpn-session.log}
    catch {exec chmod 600 /run/vpn-session.log}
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
    puts stderr "ERROR: $msg"
    catch {exec tail -n 40 /run/snx-daemon.log} daemon
    if {[info exists daemon] && [string trim $daemon] ne ""} {
        puts stderr "--- snx-rs daemon log (last 40 lines) ---"
        puts stderr $daemon
        puts stderr "-----------------------------------------"
    }
    if {$debug} {
        puts stderr "debug: byte-level transcript in /run/vpn-session.log"
    }
    exit 1
}

if {![info exists env(CHECKPOINT_VPN_OTP)] || $env(CHECKPOINT_VPN_OTP) eq ""} {
    puts stderr "ERROR: no OTP supplied — POST /start {\"arg\": \"123456\"} or set CHECKPOINT_VPN_TOTP_SECRET"
    exit 1
}
if {![info exists env(CHECKPOINT_VPN_PASSWORD)] || $env(CHECKPOINT_VPN_PASSWORD) eq ""} {
    puts stderr "ERROR: CHECKPOINT_VPN_PASSWORD is not set"
    exit 1
}

set otp      $env(CHECKPOINT_VPN_OTP)
set password $env(CHECKPOINT_VPN_PASSWORD)
set timeout  150

# One connect per /start, and nothing else touches the gateway. No pre-flight
# probe, no retry: the gateway's DDoS protection counts connection attempts,
# and automated probing is what gets a source IP blocked.
# /opt/vpn/gateway-check.sh exists for manual use only.
puts "connecting to CheckPoint gateway..."
if {$debug} { puts "debug: snx-rs log level [expr {[info exists env(CHECKPOINT_VPN_LOG_LEVEL)] ? $env(CHECKPOINT_VPN_LOG_LEVEL) : "warning"}]" }
spawn snxctl connect

# The gateway asks for the OTP first ("Additional authentication required"),
# then the AD password. Anything printed before a prompt is just scanned past.
expect {
    -re "OTP from your Indeed app:" {}
    -re "(?i)otp.*:\[ \]*$"        {}
    timeout { die "timed out waiting for the OTP prompt" }
    eof     { die "snxctl exited before the OTP prompt" }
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
    timeout { die "timed out waiting for the password prompt" }
    eof     { die "snxctl exited before the password prompt — the OTP may have been rejected" }
}

if {![info exists skip_password]} {
    sleep 2
    log_user 0
    send -- "$password\r"
    log_user 1
    puts "password sent"

    # Fail fast on a rejection instead of sitting until the timeout.
    expect {
        "Connected since:"            {}
        -re "(?i)(authentication|login) failed" { die "gateway rejected the credentials" }
        -re "(?i)access denied"       { die "gateway denied access" }
        -re "(?i)^error"              { die "snxctl reported an error" }
        timeout { die "timed out waiting for connection confirmation — snxctl status may say 'Connecting in progress'; run 'snxctl disconnect' before retrying" }
        eof     { die "snxctl exited without confirming the connection" }
    }
    # ready_match — the only line ProcWatch looks for.
    puts "Connected since: gateway accepted the session"
}

catch {exec /opt/vpn/dns-overlay.sh apply} dnsout
if {$dnsout ne ""} { puts $dnsout }

exit 0
