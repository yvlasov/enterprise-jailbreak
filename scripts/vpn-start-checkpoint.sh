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
    # End the local snxctl too — its socket to the daemon is useless now.
    # What the daemon does AFTER that is exactly why the gateway budget and
    # the session-clear ladder exist: a stuck daemon can keep retrying the
    # connect against the gateway long after this script is gone, and the
    # next start kills it locally before it can feed the anti-DDoS counter.
    catch {close}
    catch {wait}
    puts stderr "ERROR: $msg"
    # The daemon log is not echoed here: it is long, mostly tracing, and the UI
    # is not the place for it. Read it directly when needed:
    #   docker exec <container> cat /run/snx-daemon.log
    if {$debug} {
        puts stderr "debug: byte-level transcript in /run/vpn-session.log"
    }
    exit 1
}

if {![info exists env(CHECKPOINT_VPN_OTP)] || $env(CHECKPOINT_VPN_OTP) eq ""} {
    puts stderr "ERROR: no OTP supplied — set CHECKPOINT_VPN_OTP"
    exit 1
}
if {![info exists env(CHECKPOINT_VPN_PASSWORD)] || $env(CHECKPOINT_VPN_PASSWORD) eq ""} {
    puts stderr "ERROR: CHECKPOINT_VPN_PASSWORD is not set"
    exit 1
}

set otp      $env(CHECKPOINT_VPN_OTP)
set password $env(CHECKPOINT_VPN_PASSWORD)

# Phased timeouts, not one 150s umbrella. The Indeed OTP is valid for
# roughly 30-60s: sitting until 150s waiting for a prompt that never comes
# burns the code, and the same code on the next click becomes an
# AUTHENTICATION FAILURE — which trips account lockout, worse than the
# rate limit. 45s of gateway silence is treated as a block, not as patience.
set timeout  45

# One connect per /start, plus a disconnect if the daemon is already live
# (exact cost unmeasured). No pre-flight probe, no retry: the gateway's
# DDoS protection counts connection attempts
# (~4 dials/min observed ceiling), and automated probing is what gets a
# source IP blocked. Pacing — minimum dial spacing, escalating cooldown
# after failures, the OTP reuse guard — is enforced by ProcWatch's gateway
# budget BEFORE this script ever runs. /opt/vpn/gateway-check.sh and
# /opt/vpn/gateway-measure.sh exist for manual use only.
puts "connecting to CheckPoint gateway..."
if {$debug} { puts "debug: snx-rs log level [expr {[info exists env(CHECKPOINT_VPN_LOG_LEVEL)] ? $env(CHECKPOINT_VPN_LOG_LEVEL) : "warning"}]" }
spawn snxctl connect

# The gateway asks for the OTP first ("Additional authentication required"),
# then the AD password. Anything printed before a prompt is just scanned past.
expect {
    -re "OTP from your Indeed app:" {}
    -re "(?i)otp.*:\[ \]*$"        {}
    -re "Cannot read reply from the service" {
        die "\[ipc\] the daemon is not answering snxctl — it is wedged mid-attempt; the next start restarts it locally"
    }
    timeout { die "\[noanswer\] gateway sent nothing for 45s — it is silent or rate-limiting us" }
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

    # Fail fast on a rejection instead of sitting until the timeout.
    set timeout 30
    expect {
        "Connected since:"            {}
        -re "Cannot read reply from the service" {
            die "\[ipc\] the daemon stopped answering during finalisation — it will be restarted locally"
        }
        -re "(?i)(authentication|login) failed" { die "\[auth\] gateway rejected the credentials" }
        -re "(?i)access denied"       { die "\[auth\] gateway denied access" }
        -re "(?i)^error"              { die "\[client\] snxctl reported an error" }
        timeout { die "\[noanswer\] timed out waiting for connection confirmation — the gateway never finalised the session" }
        eof     { die "\[client\] snxctl exited without confirming the connection" }
    }
    # ready_match — the only line ProcWatch looks for.
    puts "Connected since: gateway accepted the session"
}

# DNS is not applied here. ProcWatch reloads dnsmasq when the health check
# turns OK, so the resolvers follow the tunnel's actual state rather than the
# moment this script happened to finish.

exit 0
