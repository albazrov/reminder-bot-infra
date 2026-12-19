#!/bin/bash
# Run only on Pi. Read the old, dedicated pull identities as pi, never as root.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
[[ $EUID == 0 && $# == 2 && $1 =~ ^SHA256:[a-zA-Z0-9+/]{43}$ && $2 =~ ^[0-9a-f]{64}$ ]]
config=/etc/reminderbot-usb
[[ -d $config && ! -L $config && $(stat -c '%u:%a' "$config") == 0:755 ]]
for name in prepare read known_hosts host recipients; do
    [[ ! -e $config/$name && ! -L $config/$name ]]
done
stage=$(mktemp -d "$config/.import.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
orig=/home/pi/.local/lib/reminderbot-backup
for name in prepare read; do
    key=/home/pi/.ssh/prod-backup-$name
    runuser -u pi -- test -f "$key"
    runuser -u pi -- test ! -L "$key"
    [[ $(runuser -u pi -- stat -c '%U:%a' "$key") =~ ^pi:(400|600)$ ]]
    runuser -u pi -- cat "$key" > "$stage/$name"
    ssh-keygen -y -P '' -f "$stage/$name" > "$stage/$name.pub"
done
! cmp -s "$stage/prepare.pub" "$stage/read.pub" || exit 1
# Do not run ssh -F with an untrusted config as root (Match exec / ProxyCommand).
host=$(runuser -u pi -- awk 'tolower($1)=="hostname" {print $2}' "$orig/ssh-config")
[[ $host =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]
printf '%s\n' "$host" > "$stage/host"
runuser -u pi -- cat "$orig/known_hosts" > "$stage/old_hosts"
ssh-keygen -F "$host" -f "$stage/old_hosts" | grep -v '^#' > "$stage/known_hosts"
[[ $(wc -l < "$stage/known_hosts") == 1 ]]
fingerprint=$(ssh-keygen -E sha256 -lf "$stage/known_hosts" | awk '{print $2}')
[[ $fingerprint == "$1" ]]
install -m 0644 /root/usb-input/recipients "$stage/recipients"
printf '%s  %s\n' "$2" "$stage/recipients" | sha256sum --status -c -
age -R "$stage/recipients" </dev/null >/dev/null
for name in prepare read known_hosts host recipients; do
    mv -T -- "$stage/$name" "$config/$name"
done
