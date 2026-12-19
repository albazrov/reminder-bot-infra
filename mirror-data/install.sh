#!/bin/bash
# Run only from a reviewed root-owned directory. Does not enable polling or timers.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
umask 077
cd -- "$(dirname -- "$0")"
if (( EUID != 0 )); then
    sudo -v
    exec sudo -- /bin/bash "$PWD/install.sh" "$@"
fi
[[ $(uname -s) == Linux && $# -ge 2 && $2 =~ ^(test|prod)$ ]]
side=$1
env=$2
other=test
[[ $env != test ]] || other=prod
bin=/usr/local/libexec/reminderbot-data
etc=/etc/reminderbot-data
user=mirror-read-$env
safe() {
    [[ ! -L $1 && $(stat -c %u "$1") == 0 ]]
    (( (8#$(stat -c %a "$1") & 0022) == 0 ))
}
for file in . mirror.py install.sh reminderbot-data@.service reminderbot-data@.timer; do safe "$file"; done
python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))'
install -d -o root -g root -m 0755 "$bin" "$etc"
exec 9>"$etc/.install.lock"
flock -n 9
same_or_new() {
    if [[ -e $2 || -L $2 ]]; then
        safe "$2"
        cmp -s -- "$1" "$2" || { echo "Проверьте отличающийся файл $2" >&2; exit 1; }
    else
        install -o root -g root -m "$3" -- "$1" "$2"
    fi
}
same_or_new mirror.py "$bin/mirror.py" 0644
case $side in
    pi)
        [[ $# == 4 && $3 =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]
        base=/srv/reminderbot-mirrors/$env
        ctl=/usr/local/lib/reminderbot-mirrors-v1/scripts/raspberry_mirror.py
        safe "$ctl"
        grep -q 'data-staging' "$ctl"
        safe "$base"
        exec 8<"$base/control.lock"
        flock -n 8
        [[ ! -e $base/data-frozen && ! -e $base/data-staging ]]
        service=reminderbot-mirror@$env.service
        [[ $(systemctl show "$service" -p MainPID --value) == 0 ]]
        [[ $(systemctl show "$service" -p ActiveState --value) =~ ^(inactive|failed)$ ]]
        [[ $(systemctl show "$service" -p LoadState --value) == loaded ]]
        conf=$etc/$env
        install -d -o root -g root -m 0700 "$conf" "$base/mirror-data"
        same_or_new <(printf '%s\n' "$3") "$conf/host" 0600
        same_or_new "$4" "$conf/known_hosts" 0600
        ssh-keygen -F "$3" -f "$conf/known_hosts" >/dev/null
        if [[ ! -e $conf/id_ed25519 ]]; then
            ssh-keygen -q -t ed25519 -N '' -C "standby-$env" -f "$conf/id_ed25519"
        fi
        safe "$conf/id_ed25519"
        [[ $(stat -c %a "$conf/id_ed25519") == 600 ]]
        ssh-keygen -y -P '' -f "$conf/id_ed25519" | cut -d' ' -f1,2 |
            cmp - <(cut -d' ' -f1,2 "$conf/id_ed25519.pub")
        if [[ -e $etc/$other/id_ed25519.pub ]]; then
            [[ $(cut -d' ' -f2 "$conf/id_ed25519.pub") != "$(cut -d' ' -f2 "$etc/$other/id_ed25519.pub")" ]]
        fi
        for kind in service timer; do
            unit=reminderbot-data@.$kind
            same_or_new "$unit" "/etc/systemd/system/$unit" 0644
        done
        systemctl daemon-reload
        systemd-analyze verify "reminderbot-data@$env.service" "reminderbot-data@$env.timer"
        echo "Передайте на Debian только этот открытый ключ. Таймер не запускался."
        cat "$conf/id_ed25519.pub"
        ;;
    debian)
        [[ $# == 3 && -f $3 && $(wc -l < "$3") == 1 ]]
        read -r type key comment < "$3"
        [[ $type == ssh-ed25519 && $key =~ ^[a-zA-Z0-9+/]{68}$ ]]
        ssh-keygen -l -f "$3" >/dev/null
        bot=reminderbot
        project=/srv/reminder_bot/test
        if [[ $env == prod ]]; then
            bot=reminderbot-prod
            project=/srv/reminderbot-production/prod
        fi
        [[ $(id -u "$bot") != 0 && -x $project/venv/bin/python ]]
        home=/var/lib/$user
        if [[ -e /var/lib/mirror-read-$other/.ssh/authorized_keys ]]; then
            if grep -Fq " $key" "/var/lib/mirror-read-$other/.ssh/authorized_keys"; then
                echo "Для окружений нужны разные ключи." >&2
                exit 1
            fi
        fi
        # A separate locked account with root-owned home and a single restricted key.
        if ! id "$user" >/dev/null 2>&1; then
            [[ ! -e $home ]]
            useradd --system --user-group --home-dir "$home" --no-create-home --shell /bin/sh "$user"
            install -d -o root -g root -m 0755 "$home" "$home/.ssh"
        fi
        [[ $(id -u "$user") != 0 && $(id -Gn "$user") == "$user" ]]
        [[ $(getent passwd "$user" | cut -d: -f6-7) == "$home:/bin/sh" ]]
        [[ $(passwd -S "$user" | cut -d' ' -f2) == L ]]
        safe "$home"
        safe "$home/.ssh"
        install -d -o "$bot" -g "$(id -gn "$bot")" -m 0700 "/var/lib/reminderbot-data-$env"
        wrapper=$bin/export-$env
        tmp=$(mktemp -d "$etc/.install.XXXXXXXX")
        trap 'rm -f -- "$tmp/export" "$tmp/policy" "$tmp/key"; rmdir -- "$tmp"' EXIT
        cat > "$tmp/export" <<EOF
#!/bin/sh
set -eu
umask 077
cd /
exec /usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME=/nonexistent /usr/bin/timeout 360 /usr/bin/flock -n /var/lib/reminderbot-data-$env/export.lock $project/venv/bin/python -IB $bin/mirror.py export $env
EOF
        same_or_new "$tmp/export" "$wrapper" 0755
        printf '%s ALL=(%s) NOPASSWD: %s ""\n' "$user" "$bot" "$wrapper" > "$tmp/policy"
        visudo -cf "$tmp/policy"
        same_or_new "$tmp/policy" "/etc/sudoers.d/reminderbot-data-$env" 0440
        visudo -c >/dev/null
        printf 'restrict,command="/usr/bin/sudo -n -u %s -- %s" ssh-ed25519 %s\n' "$bot" "$wrapper" "$key" > "$tmp/key"
        same_or_new "$tmp/key" "$home/.ssh/authorized_keys" 0644
        echo "Ограниченный экспорт $env подготовлен. Службы ботов и SSH не перезапускались."
        ;;
    *) exit 2 ;;
esac
