#!/bin/bash
set -euo pipefail
umask 077

cd -- "$(dirname -- "$0")/.."
pilot_home=/Users/lima-pilot
identity="$HOME/.ssh/reminder-pilot-controller"
label=org.reminderbot.qemu-vm

if [[ ${1:-} == --status || ${1:-} == --boot-log ]]; then
    [[ $# == 1 ]] || exit 2
    if service=$(/bin/launchctl print "system/$label" 2>/dev/null); then
        printf '%s\n' "$service" | /usr/bin/awk '/^\t(state|pid|last exit code) =/ { print }'
    else
        echo "Служба $label не загружена."
    fi
    if [[ $1 == --boot-log ]]; then
        /usr/bin/sudo -v
        /usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/tail -n 40 "$pilot_home/reminder-pilot-qemu/serial.log"
        exit
    fi
    if ! /usr/bin/nc -z -G 2 127.0.0.1 61920 >/dev/null 2>&1; then
        echo 'QEMU ещё не слушает локальный порт SSH 61920.'
        exit 1
    fi
    echo 'Локальный порт SSH 61920 открыт.'
    if ! bash scripts/pilot_controller_ssh.sh '
        printf "Debian: "
        systemctl is-system-running || true
        printf "SSH: "
        systemctl is-active ssh
        printf "Размер рабочего диска: "
        lsblk -dnro SIZE /dev/vda
        df -h /
        systemd-analyze time || true
        systemctl list-jobs --no-pager
    ' </dev/null; then
        echo 'Гостевой SSH ещё не готов. Для просмотра загрузки используйте --boot-log.' >&2
        exit 1
    fi
    exit 0
fi

wait_for_controller() {
    local log=$1 deadline=$((SECONDS + 360))
    while (( SECONDS < deadline )); do
        if bash scripts/pilot_controller_ssh.sh 'sudo -n true' </dev/null > "$log" 2>&1; then
            printf 'Служба %s запущена. SSH оркестратора доступен без sudo на Mac.\n' "$label"
            return 0
        fi
        sleep 2
    done
    cat "$log" >&2
    echo "За 6 минут SSH не ответил. Проверьте /var/log/reminderbot-qemu.log." >&2
    return 1
}

if [[ ${1:-} == --restart ]]; then
    [[ $# == 1 && $(uname -s) == Darwin && $EUID -ne 0 && -t 0 ]] || exit 2
    /usr/bin/sudo -v
    mkdir -p .tmp/lima-pilot-validation
    staging=$(mktemp -d .tmp/lima-pilot-validation/power-cycle.XXXXXX)
    poweroff_status=0
    bash scripts/pilot_controller_ssh.sh \
        'flock -n /var/lib/reminder-pilot/artifacts/.run.lock sudo -n systemctl --no-block poweroff' \
        </dev/null || poweroff_status=$?
    if [[ $poweroff_status != 0 && $poweroff_status != 255 ]]; then exit "$poweroff_status"; fi
    deadline=$((SECONDS + 120))
    while service=$(/bin/launchctl print "system/$label" 2>/dev/null) &&
          /usr/bin/grep -q $'^\tstate = running$' <<< "$service"; do
        if (( SECONDS >= deadline )); then
            echo 'QEMU не завершилась после штатного выключения Debian.' >&2
            exit 1
        fi
        sleep 2
    done
    printf '%s\n' 'Гостевая VM остановлена. Запускаем её снова через launchd.'
    /usr/bin/sudo -n /bin/launchctl kickstart "system/$label"
    wait_for_controller "$staging/ssh-ready.log"
    exit
fi

if [[ $(uname -s) != Darwin || $EUID -eq 0 || ! -t 0 || $# != 0 ]]; then
    echo 'Запустите из интерактивного терминала Mac после завершения всех задач VM.' >&2
    exit 2
fi

destination="/Library/LaunchDaemons/$label.plist"
mkdir -p .tmp/lima-pilot-validation "$HOME/.ssh"
staging=$(mktemp -d .tmp/lima-pilot-validation/service.XXXXXX)

sudo -v
if sudo -n /bin/launchctl print "system/$label" >/dev/null 2>&1 ||
   sudo -n test -e "$destination"; then
    echo "Служба $label уже установлена. Проверьте её перед повторной настройкой." >&2
    exit 1
fi
/usr/bin/python3 -m scripts.setup_single_nic_pilot --ensure-running
remote=(sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x
    -F "$pilot_home/.lima/reminder-pilot-base/ssh.config"
    -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6
    lima-reminder-pilot-base)
login=$("${remote[@]}" 'id -un; sudo -n true' </dev/null)
[[ $login =~ ^[a-z_][a-z0-9_-]*$ && $login != reminder-pilot ]]
read -r type host_data _ <<< "$("${remote[@]}" 'cat /etc/ssh/ssh_host_ed25519_key.pub' </dev/null)"
[[ $type == ssh-ed25519 && $host_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]

if [[ ! -e $identity && ! -L $identity ]]; then
    /usr/bin/ssh-keygen -q -t ed25519 -N '' -C reminder-pilot-controller -f "$identity"
fi
test ! -L "$identity"
test "$(/usr/bin/stat -f '%u %Lp' "$identity")" = "$(/usr/bin/id -u) 600"
read -r type key_data _ <<< "$(/usr/bin/ssh-keygen -y -f "$identity")"
[[ $type == ssh-ed25519 && $key_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]
printf '[127.0.0.1]:61920 ssh-ed25519 %s\n' "$host_data" > "$staging/known_hosts"
printf '%s\n' "$login" > "$staging/login"
if [[ -e $identity.known_hosts ]]; then
    cmp "$identity.known_hosts" "$staging/known_hosts"
fi
mv "$staging/known_hosts" "$identity.known_hosts"
mv "$staging/login" "$identity.login"
"${remote[@]}" "/bin/sh -s -- '$key_data'" <<'GUEST'
set -eu
umask 077
mkdir -p "$HOME/.ssh"
key="restrict ssh-ed25519 $1 reminder-pilot-controller"
file="$HOME/.ssh/authorized_keys"
test ! -L "$file"
touch "$file"
if ! grep -Fxq "$key" "$file"; then
    printf '\n%s\n' "$key" >> "$file"
fi
GUEST
bash scripts/pilot_controller_ssh.sh 'sudo -n true' </dev/null

/usr/bin/python3 - "$staging/service.plist" <<'PY'
import plistlib
import re
import sys
from pathlib import Path

from scripts import setup_single_nic_pilot as setup

user = setup.pilot_user()
work = Path(user.pw_dir) / "reminder-pilot-qemu"
mac = setup.pilot.text(setup.as_pilot("/bin/cat", str(work / "nic.mac")))
if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
    raise SystemExit("Не подтверждён MAC QEMU")
args = setup.qemu_args(work / "debian.qcow2", work, mac)
args.remove("-daemonize")
# launchd checks the host firewall before starting QEMU under the dedicated UID.
guard = r'''
status=$(/sbin/pfctl -s info 2>/dev/null)
main=$(/sbin/pfctl -sr 2>/dev/null)
profile=$(/sbin/pfctl -a reminder-pilot -sr 2>/dev/null)
if ! printf '%s\n' "$status" | /usr/bin/grep -Eq '^Status:[[:space:]]+Enabled' ||
   ! printf '%s\n' "$main" | /usr/bin/grep -Fq 'anchor "reminder-pilot"' ||
   ! printf '%s\n' "$profile" | /usr/bin/grep -Eq "^block .* user (= )?($2|$1)( |$)"; then
    echo 'PF не подтверждён: QEMU не запущена.' >&2
    exit 1
fi
pilot_user=$1
shift 2
exec /usr/bin/sudo -n -H -u "$pilot_user" -- "$@"
'''
Path(sys.argv[1]).write_bytes(plistlib.dumps({
    "Label": "org.reminderbot.qemu-vm",
    "ProgramArguments": ["/bin/sh", "-ec", guard, "sh", user.pw_name, str(user.pw_uid), *args],
    "WorkingDirectory": str(work),
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "ThrottleInterval": 15,
    "StandardErrorPath": "/var/log/reminderbot-qemu.log",
}))
PY
/usr/bin/plutil -lint "$staging/service.plist"
sudo -v
/usr/bin/python3 - <<'PY'
from scripts import setup_single_nic_pilot as setup

user = setup.pilot_user()
setup.stop_qemu(setup.require_qemu(user))
PY
sudo -n /usr/bin/install -o root -g wheel -m 644 "$staging/service.plist" "$destination"
sudo -n /bin/launchctl bootstrap system "$destination"
wait_for_controller "$staging/ssh-ready.log"
