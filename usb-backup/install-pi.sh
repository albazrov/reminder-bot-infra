#!/bin/bash
# Install only. No timer start, crontab change, host-key discovery or secrets import.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
[[ $EUID == 0 && $# == 1 && $1 =~ ^[a-fA-F0-9-]+$ ]]
cd -- "$(dirname -- "$0")"
uuid=$1
[[ $(findmnt -rn -M /mnt/external_data -o UUID) == "$uuid" ]]
for tool in useradd runuser age tar gzip ssh ssh-keygen sftp sync systemctl systemd-analyze; do command -v "$tool" >/dev/null; done
python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'
user=reminderbot-backup
if ! id "$user" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
fi
[[ $(id -u "$user") != 0 && $(id -Gn "$user") == "$user" ]]
[[ $(getent passwd "$user" | cut -d: -f6-7) == /nonexistent:/usr/sbin/nologin ]]
result=0
policy=$(LC_ALL=C sudo -n -l -U "$user" 2>&1) || result=$?
denial="^User $user is not allowed to run sudo on [a-zA-Z0-9._-]+[.]$"
[[ ($result == 0 || $result == 1) && $policy =~ $denial ]] || {
    echo "Не подтверждено отсутствие sudo у $user" >&2
    exit 1
}
config=/etc/reminderbot-usb
bin=/usr/local/libexec/reminderbot-usb
units=/etc/systemd/system
install -d -o root -g root -m 0755 "$bin" "$config"
if [[ -e "$config/uuid" ]]; then
    [[ $(cat "$config/uuid") == "$uuid" ]]
fi
install -o root -g root -m 0644 backup.py "$bin"
python3 -I "$bin/backup.py" initialize "$uuid"
printf '%s\n' "$uuid" > "$config/uuid"
chmod 0644 "$config/uuid"
for unit in reminderbot-usb@.service reminderbot-usb@.timer reminderbot-usb-export.socket reminderbot-usb-export@.service; do
    install -o root -g root -m 0644 "$unit" "$units"
done
for source in debian pi; do
    dir="$units/reminderbot-usb@$source.service.d"
    install -d -m 0755 "$dir"
    install -o root -g root -m 0644 "$source.conf" "$dir/10-source.conf"
done
systemctl daemon-reload
systemd-analyze verify "$units/reminderbot-usb@.service" "$units/reminderbot-usb@.timer" \
    "$units/reminderbot-usb-export.socket" "$units/reminderbot-usb-export@.service"
