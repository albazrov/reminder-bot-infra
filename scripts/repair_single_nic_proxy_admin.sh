#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 || $# -ne 2 ]]; then
    echo 'Запустите из терминала обычного пользователя с двумя аргументами test=IP:порт prod=IP:порт.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
/usr/bin/sudo -v
uid=$(/usr/bin/id -u lima-pilot)
first=$(/usr/bin/sudo -n /usr/sbin/sysctl -n net.inet.ip.portrange.first)
last=$(/usr/bin/sudo -n /usr/sbin/sysctl -n net.inet.ip.portrange.last)
if [[ ! $first =~ ^[0-9]+$ || ! $last =~ ^[0-9]+$ ]] || (( first < 1024 || last > 65535 || first > last )); then
    echo 'Не удалось определить диапазон временных TCP-портов macOS.' >&2
    exit 1
fi

anchor=/etc/pf.anchors/reminder-pilot
mkdir -p .tmp/lima-pilot-validation
work=$(/usr/bin/mktemp -d .tmp/lima-pilot-validation/qemu-pf.XXXXXX)
printf 'Диагностика PF и tcpdump: %s\n' "$work"
/usr/bin/sudo -n /bin/cat "$anchor" > "$work/previous.pf"
sed "s/@PILOT_UID@/$uid/g" scripts/lima-pilot-firewall/reminder-pilot.pf.in > "$work/expected.pf"
if ! awk 'NF && $1 !~ /^#/' "$work/previous.pf" | cmp -s "$work/expected.pf" -; then
    echo 'Установленный anchor отличается от исходного профиля.' >&2
    exit 1
fi

# libslirp connects two local TCP sockets before it starts the proxy helper.
printf 'pass out quick on lo0 inet proto tcp from 127.0.0.1 port %s:%s to 127.0.0.1 port %s:%s user %s flags S/SA keep state\n' \
    "$first" "$last" "$first" "$last" "$uid" > "$work/candidate.pf"
cat "$work/previous.pf" >> "$work/candidate.pf"

/usr/bin/sudo -n /sbin/pfctl -n -a reminder-pilot -f "$work/candidate.pf"
capture_pid=
candidate_active=no
stop_capture() {
    if [[ -n $capture_pid ]]; then
        /usr/bin/sudo -n /bin/kill -TERM "$capture_pid" 2>/dev/null || true
        wait "$capture_pid" || true
        capture_pid=
    fi
}
rollback() {
    stop_capture
    if [[ $candidate_active == yes ]]; then
        /usr/bin/sudo -n /sbin/pfctl -a reminder-pilot -f "$work/previous.pf"
    fi
}

trace_proxy() {
    local stage=$1 log="$work/$1.tcpdump.log" attempt
    local filter="ip and tcp and src host 127.0.0.1 and dst host 127.0.0.1 and (port 3128 or (src portrange $first-$last and dst portrange $first-$last))"
    /usr/bin/sudo -n /sbin/pfctl -a reminder-pilot -vvs rules > "$work/$stage.pf-before.log" 2>&1
    /usr/bin/sudo -n /usr/sbin/tcpdump -i lo0 -nn -tttt -l -s 64 -c 100 "$filter" > "$log" 2>&1 &
    capture_pid=$!
    for attempt in 1 2 3 4 5; do
        grep -q 'listening on' "$log" && break
        sleep 0.2
    done
    if ! grep -q 'listening on' "$log"; then
        cat "$log" >&2
        return 1
    fi
    /usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh \
        -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config \
        -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6 \
        lima-reminder-pilot-base 'sudo -n -H -u reminder-pilot curl --noproxy "" --proxy http://192.168.5.2:3128 --max-time 10 -sS -o /dev/null -w "CONNECT=%{http_connect}\n" https://auth.openai.com/' \
        > "$work/$stage.connect.log" 2>&1 || true
    stop_capture
    /usr/bin/sudo -n /sbin/pfctl -a reminder-pilot -vvs rules > "$work/$stage.pf-after.log" 2>&1
    printf '\nПроба %s\n' "$stage"
    cat "$work/$stage.connect.log"
}

trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trace_proxy original
candidate_active=yes
/usr/bin/sudo -n /sbin/pfctl -a reminder-pilot -f "$work/candidate.pf"
trace_proxy candidate

bash scripts/run_single_nic_pilot_admin.sh --verify-only --deny-endpoint "$1" --deny-endpoint "$2"
/usr/bin/sudo -n /usr/bin/install -o root -g wheel -m 644 "$work/candidate.pf" "$anchor"
trap - EXIT INT TERM
printf 'Проверка пройдена. Правило сохранено. Резервная копия: %s/previous.pf\n' "$work"
