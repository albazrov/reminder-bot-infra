#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из локального терминала администратора Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
pilot_uid=$(/usr/bin/id -u lima-pilot)
[[ $pilot_uid != 0 && $pilot_uid != "$(/usr/bin/id -u)" ]]
config=/etc/pf.conf
anchor=/etc/pf.anchors/reminder-pilot
pattern='^[[:space:]]*set[[:space:]]+skip.*lo0'
if /usr/bin/grep -Eq "$pattern" "$config"; then
    echo 'В действующем профиле исключён lo0. Сначала согласуйте политику PF для loopback.' >&2
    exit 2
fi

/usr/bin/sudo -v
mkdir -p .tmp/lima-pilot-validation
work=$(/usr/bin/mktemp -d .tmp/lima-pilot-validation/pf-install.XXXXXX)
/usr/bin/sed "s/@PILOT_UID@/$pilot_uid/g" scripts/lima-pilot-firewall/reminder-pilot.pf.in > "$work/reminder-pilot.pf"
/usr/bin/sudo -n /sbin/pfctl -n -f "$work/reminder-pilot.pf"
if [[ -L $anchor ]]; then
    echo 'Обнаружена символическая ссылка на anchor PF.' >&2
    exit 2
elif [[ -e $anchor ]]; then
    /usr/bin/awk 'NF && $1 !~ /^#/' "$anchor" | /usr/bin/cmp - "$work/reminder-pilot.pf"
else
    /usr/bin/sudo -n /usr/bin/install -o root -g wheel -m 644 "$work/reminder-pilot.pf" "$anchor"
fi

if ! /usr/bin/grep -Fxq 'anchor "reminder-pilot" quick' "$config" ||
   ! /usr/bin/grep -Fxq 'load anchor "reminder-pilot" from "/etc/pf.anchors/reminder-pilot"' "$config"; then
    backup=$(/usr/bin/sudo -n /usr/bin/mktemp /etc/pf.conf.before-reminder-pilot.XXXXXX)
    /usr/bin/sudo -n /bin/cp -p "$config" "$backup"
    printf 'Резервная копия /etc/pf.conf: %s\n' "$backup"
    printf '%s\n' 'Добавьте перед anchor "com.apple/*" недостающие строки из этих двух:' \
        'anchor "reminder-pilot" quick' \
        'load anchor "reminder-pilot" from "/etc/pf.anchors/reminder-pilot"'
    SUDO_EDITOR=/usr/bin/nano /usr/bin/sudo -e "$config"
fi
/usr/bin/sudo -n /sbin/pfctl -n -f "$config"
printf '%s\n' 'Проверьте назначение anchor. Для загрузки выполните run_lima_pilot_admin.sh --load-pf из локального терминала.'
