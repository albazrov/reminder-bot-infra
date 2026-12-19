#!/bin/bash
# Called by the existing forced SSH command as reminderbot-prod, never as root.
set -euo pipefail
export PATH=/usr/bin:/bin
[[ $# == 0 && $(id -un) == reminderbot-prod ]]
umask 027
unit=reminderbot-prod.service
original=/usr/local/libexec/reminderbot/prepare-prod-export.original
status() {
    systemctl show "$unit" -p LoadState -p ActiveState -p SubState -p MainPID -p InvocationID
}
before=$(status)
grep -qx 'LoadState=loaded' <<<"$before"
if grep -qx 'ActiveState=inactive' <<<"$before" && grep -qx 'MainPID=0' <<<"$before"; then
    echo INACTIVE
    exit 0
fi
grep -qx 'ActiveState=active' <<<"$before"
grep -qx 'SubState=running' <<<"$before"
grep -Eq '^MainPID=[1-9][0-9]*$' <<<"$before"
grep -Eq '^InvocationID=[a-f0-9]{32}$' <<<"$before"
id=$("$original")
[[ $id =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{40}-[[:alnum:]]{8}$ ]]
after=$(status)
[[ $after == "$before" ]]
cd "/srv/reminderbot-export/sets/$id"
# The set's setgid directory gives the read-only SFTP group access to this file.
printf '%s\n' "$id" > .ACTIVE
chmod 0640 .ACTIVE
[[ $(stat -c %g .ACTIVE) == "$(stat -c %g .)" ]]
mv -T .ACTIVE ACTIVE
printf '%s\n' "$id"
