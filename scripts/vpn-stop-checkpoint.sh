#!/bin/bash
# Stop performs a full local reset (idempotent). Session-clear + dns-overlay
# is a subset of the reset ladder; delegating avoids divergence.
set +e
exec /opt/vpn/vpn-reset-checkpoint.sh
