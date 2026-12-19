#!/usr/bin/env bash
# Run manually from an administrator's terminal on macOS.
set -euo pipefail
umask 077

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
if [[ $(uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора на Mac, без sudo перед скриптом.' >&2
    exit 2
fi
if [[ ${1:-} == --help ]]; then
    printf '%s\n' 'Команда --load-pf загружает уже подготовленный профиль PF на Mac.'
    exec python3 "$here/setup_lima_pilot.py" --help
fi
sudo -v
if [[ ${1:-} != --load-pf ]]; then
    exec python3 "$here/setup_lima_pilot.py" "$@"
fi
if [[ $# != 1 ]]; then
    echo '--load-pf выполняется отдельно, без дополнительных аргументов.' >&2
    exit 2
fi

uid=$(id -u lima-pilot)
[[ $uid != 0 && $uid != "$(id -u)" ]]
config=/etc/pf.conf
anchor=/etc/pf.anchors/reminder-pilot
[[ ! -L "$config" && ! -L "$anchor" ]]
[[ $(stat -f '%u' "$config") == 0 && $(stat -f '%u' "$anchor") == 0 ]]
grep -Fxq 'anchor "reminder-pilot" quick' "$config"
grep -Fxq 'load anchor "reminder-pilot" from "/etc/pf.anchors/reminder-pilot"' "$config"
if grep -Eq '^[[:space:]]*set[[:space:]]+skip.*lo0' "$config"; then
    echo 'PF исключает lo0 из фильтрации, профиль не загружен.' >&2
    exit 1
fi

run_parent="$here/../.tmp/lima-pilot-validation"
mkdir -p "$run_parent"
run=$(mktemp -d "$run_parent/pf.XXXXXX")
sed "s/@PILOT_UID@/$uid/g" "$here/lima-pilot-firewall/reminder-pilot.pf.in" > "$run/expected.pf"
if ! awk 'NF && $1 !~ /^#/' "$anchor" | cmp -s "$run/expected.pf" -; then
    echo 'Установленный anchor отличается от профиля lima-pilot, правила не загружены.' >&2
    exit 1
fi

sudo -n /sbin/pfctl -n -f "$config"
sudo -n /sbin/pfctl -f "$config"
sudo -n /sbin/pfctl -E 2>&1 | tee "$run/enable.log"
sudo -n /sbin/pfctl -a reminder-pilot -vvs rules
printf 'Результат включения PF и токен для отката: %s\n' "$run/enable.log"
