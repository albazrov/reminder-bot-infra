#!/bin/bash
set -euo pipefail

identity="$HOME/.ssh/reminder-pilot-controller"
test -r "$identity"
test -r "$identity.known_hosts"
IFS= read -r login < "$identity.login"
[[ $login =~ ^[a-z_][a-z0-9_-]*$ ]]

exec /usr/bin/ssh -F /dev/null -T -a -x -p 61920 \
    -i "$identity" -o IdentitiesOnly=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$identity.known_hosts" \
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=6 \
    -o ServerAliveInterval=10 -o ServerAliveCountMax=2 "$login@127.0.0.1" "$@"
