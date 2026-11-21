#!/bin/bash
# Stop performs a full local reset (idempotent). The 5s TERM ladder is a
# subset of the reset path; delegating avoids divergence.
set +e
exec /opt/vpn/vpn-reset-forticlient.sh
