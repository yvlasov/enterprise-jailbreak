#!/bin/bash
set +e
snxctl disconnect
/opt/vpn/dns-overlay.sh clear
exit 0
