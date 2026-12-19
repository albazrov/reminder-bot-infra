#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора на Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
key="$HOME/.ssh/reminder-pilot-export"
mkdir -p "$HOME/.ssh" .tmp/isolated-issue-runs
if [[ ! -e $key && ! -e $key.pub ]]; then
    /usr/bin/ssh-keygen -q -t ed25519 -N '' -C reminder-pilot-export -f "$key"
fi
test ! -L "$key"
test "$(/usr/bin/stat -f '%u %Lp' "$key")" = "$(/usr/bin/id -u) 600"
public=$(/usr/bin/ssh-keygen -y -f "$key")
read -r type key_data _ <<< "$public"
[[ $type == ssh-ed25519 && $key_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]

/usr/bin/sudo -v
/usr/bin/python3 -c 'from scripts.setup_single_nic_pilot import pilot_user, require_qemu; require_qemu(pilot_user())'
remote=(/usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x
    -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config
    -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6
    lima-reminder-pilot-base)
host_key=$("${remote[@]}" 'cat /etc/ssh/ssh_host_ed25519_key.pub' </dev/null)
read -r type host_data _ <<< "$host_key"
[[ $type == ssh-ed25519 && $host_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]

printf 'Настраиваем ограниченный SFTP в Debian.\n'
"${remote[@]}" "set -eu; script=\$(mktemp); trap 'rm -f -- \"\$script\"' EXIT; cat > \"\$script\"; sudo -n /bin/bash \"\$script\" configure '$key_data'" \
    < scripts/pilot_sftp_guest.sh
if [[ -f $key.known_hosts ]]; then
    grep -Fxq "[127.0.0.1]:61920 ssh-ed25519 $host_data" "$key.known_hosts"
else
    printf '[127.0.0.1]:61920 ssh-ed25519 %s\n' "$host_data" > "$key.known_hosts"
fi

sample=issue-900001.6yLI7Q
printf 'Подготавливаем артефакты прошлого прогона для чтения.\n'
for attempt in 1 2 3 4 5; do
    status=0
    "${remote[@]}" "/usr/local/libexec/reminder-pilot/publish-sftp publish '$sample'" </dev/null || status=$?
    if [[ $status == 0 ]]; then break; fi
    if [[ $status != 255 || $attempt == 5 ]]; then exit "$status"; fi
    printf 'SSH ещё восстанавливается после перечитывания конфигурации. Попытка %s из 5.\n' "$attempt" >&2
    /bin/sleep 2
done
result=$(/usr/bin/mktemp -d .tmp/isolated-issue-runs/sftp-check.XXXXXX)
printf 'Проверяем чтение и запрет записи без sudo.\n'
/bin/bash scripts/fetch_pilot_artifacts_sftp.sh "$sample" "$result"
cmp "$result/review.json" ".tmp/isolated-issue-runs/$sample/review.json"
if printf 'mkdir /runs/%s/.sftp-write-probe\n' "$sample" | /usr/bin/sftp -q -F /dev/null -P 61920 \
    -i "$key" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o "UserKnownHostsFile=$key.known_hosts" -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=6 \
    -b - reminder-pilot-export@127.0.0.1 > "$result/write-probe.log" 2>&1; then
    "${remote[@]}" "rmdir /var/lib/reminder-pilot/export-900001/runs/$sample/.sftp-write-probe" </dev/null
    echo 'SFTP unexpectedly allowed writing.' >&2
    exit 1
fi
grep -Eiq 'permission denied|read.only' "$result/write-probe.log"
printf 'SFTP без sudo подтверждён: %s\n' "$result"
