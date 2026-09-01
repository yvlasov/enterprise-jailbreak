#!/usr/bin/expect -f

# log_user 0: the pty echoes what we send, and ProcWatch publishes command
# output over HTTP. Nothing typed here should ever reach /status.
log_user 0

proc die {msg} {
    puts stderr "ERROR: $msg"
    exit 1
}

if {![info exists env(CHECKPOINT_VPN_OTP)] || $env(CHECKPOINT_VPN_OTP) eq ""} {
    die "no OTP supplied — POST /start {\"arg\": \"123456\"} or set CHECKPOINT_VPN_TOTP_SECRET"
}
if {![info exists env(CHECKPOINT_VPN_PASSWORD)] || $env(CHECKPOINT_VPN_PASSWORD) eq ""} {
    die "CHECKPOINT_VPN_PASSWORD is not set"
}

set otp      $env(CHECKPOINT_VPN_OTP)
set password $env(CHECKPOINT_VPN_PASSWORD)
set timeout  120

puts "connecting to CheckPoint gateway..."
spawn snxctl connect

expect {
    "OTP from your Indeed app:" {}
    timeout { die "timed out waiting for OTP prompt" }
    eof     { die "snxctl exited before OTP prompt" }
}
send -- "$otp\r"
puts "OTP sent"

expect {
    "Domain Password:" {}
    timeout { die "timed out waiting for password prompt" }
    eof     { die "snxctl exited before password prompt" }
}
send -- "$password\r"
puts "password sent"

expect {
    "Connected since:" {}
    timeout { die "timed out waiting for connection confirmation" }
    eof     { die "snxctl exited without confirming connection" }
}

# ready_match — the only line ProcWatch looks for.
puts "Connected since: gateway accepted the session"

catch {exec /opt/vpn/dns-overlay.sh apply} dnsout
if {$dnsout ne ""} { puts $dnsout }

exit 0
