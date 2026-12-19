#!/bin/bash
set -euo pipefail

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
/usr/bin/sudo -v
/usr/bin/python3 -c 'from scripts.setup_single_nic_pilot import pilot_user, require_qemu; require_qemu(pilot_user())'

# Keep the device code in the interactive terminal.
exec /usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x \
    -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config \
    -o ControlMaster=no -o ControlPath=none -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o ConnectTimeout=6 lima-reminder-pilot-base \
    sudo -n -H -u reminder-pilot /usr/local/bin/codex login --device-auth
