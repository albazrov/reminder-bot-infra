#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора на Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
issue=138
base=b0eb33902ad4fe40ed3ce2fe638bb27f229511d3
context=.tmp/pilot-setup/issue-138-context.md
account="reminder-pilot-export-$issue"
key="$HOME/.ssh/$account"
context_sha=ecd047ef921ce76db4491c4298dff96d37b2569fcc0969ae2de9e7cf73701eef
resume=()
developer_model=gpt-6.2-sol
max_rounds=6
if [[ ${1:-} == --astra-developer ]]; then
    developer_model=gpt-6.2-astra
    max_rounds=1
    shift
fi
if [[ ${1:-} == --max-rounds ]]; then
    [[ ${2:-} =~ ^[1-9][0-9]*$ ]] || exit 2
    max_rounds=$2
    shift 2
fi
qemu_mode=--qemu
if [[ -f /Library/LaunchDaemons/org.reminderbot.qemu-vm.plist ]]; then
    qemu_mode=--qemu-service
fi
if [[ ${1:-} == --attach || ${1:-} == --restart-model ]]; then
    [[ $# == 2 && $2 =~ ^issue-138\.[A-Za-z0-9]+$ ]] || exit 2
    test "$(shasum -a 256 < "$context" | cut -d " " -f 1)" = "$context_sha"
    if [[ $qemu_mode == --qemu ]]; then /usr/bin/sudo -v; fi
    exec /bin/bash scripts/run_isolated_issue.sh "$qemu_mode" --sftp --max-rounds "$max_rounds" \
        --developer-model "$developer_model" "$@" reminder-pilot-base "$issue" "$base" "$context"
fi
if [[ $developer_model == gpt-6.2-astra ]] &&
   [[ $# != 3 || $1 != --resume || $2 != --review-from ]]; then
    echo 'Используйте --astra-developer [--max-rounds N] --resume --review-from <прогон>.' >&2
    exit 2
fi
case $# in
    0) ;;
    1) [[ $1 == --resume ]] || exit 2; resume=(--resume) ;;
    3)
        [[ $1 == --resume && $2 == --review-from && $3 =~ ^issue-138\.[A-Za-z0-9]+$ ]] || exit 2
        resume=(--resume --review-from "$3")
        ;;
    *) exit 2 ;;
esac

test "$(shasum -a 256 < "$context" | cut -d " " -f 1)" = "$context_sha"
application_checkout=${REMINDER_BOT_REPOSITORY:?Укажите путь к рабочей копии приложения}
git -C "$application_checkout" cat-file -e "$base:docs/HOST_MIGRATION.md"
mkdir -p .tmp/isolated-issue-runs
work=$(/usr/bin/mktemp -d .tmp/isolated-issue-runs/pilot-138.XXXXXX)
printf 'Отчёт запуска: %s/report.log\n' "$work"
{
    if [[ $qemu_mode == --qemu-service ]]; then
        remote=(/bin/bash scripts/pilot_controller_ssh.sh)
        "${remote[@]}" 'sudo -n true' </dev/null
    else
        /usr/bin/sudo -v
        if [[ ${#resume[@]} == 0 ]]; then
            /usr/bin/python3 -m scripts.setup_single_nic_pilot --restart-existing
        else
            /usr/bin/python3 -m scripts.setup_single_nic_pilot --ensure-running
        fi
        /usr/bin/python3 -m scripts.setup_single_nic_pilot --verify-only \
            --deny-endpoint "test=${PILOT_TEST_ENDPOINT:?укажите адрес:порт test}" \
            --deny-endpoint "prod=${PILOT_PROD_ENDPOINT:?укажите адрес:порт prod}"
        /usr/bin/python3 -m scripts.setup_single_nic_pilot --codex-smoke-only \
            --model "$developer_model" --reasoning-effort medium --timeout-seconds 180

        /usr/bin/sudo -v
        remote=(/usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x
            -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config
            -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6
            lima-reminder-pilot-base)
    fi
    if [[ ! -e $key && ! -e $key.pub ]]; then
        /usr/bin/ssh-keygen -q -t ed25519 -N '' -C "$account" -f "$key"
    fi
    test ! -L "$key"
    test "$(/usr/bin/stat -f '%u %Lp' "$key")" = "$(/usr/bin/id -u) 600"
    read -r type key_data _ <<< "$(/usr/bin/ssh-keygen -y -f "$key")"
    [[ $type == ssh-ed25519 && $key_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]

    read -r type host_data _ <<< "$("${remote[@]}" 'cat /etc/ssh/ssh_host_ed25519_key.pub' </dev/null)"
    [[ $type == ssh-ed25519 && $host_data =~ ^[A-Za-z0-9+/]+={0,2}$ ]]
    test ! -L "$key.known_hosts"
    if [[ -f $key.known_hosts ]]; then
        /usr/bin/grep -Fxq "[127.0.0.1]:61920 ssh-ed25519 $host_data" "$key.known_hosts"
    else
        printf '[127.0.0.1]:61920 ssh-ed25519 %s\n' "$host_data" > "$key.known_hosts"
    fi

    # Use the existing guest policy with an independent key, chroot and publisher.
    /usr/bin/sed -e "s/reminder-pilot-export/$account/g" \
        -e "s/900001/$issue/g" -e "s@publish-sftp@publish-sftp-$issue@g" \
        scripts/pilot_sftp_guest.sh > "$work/pilot-sftp-guest.sh"
    /bin/bash -n "$work/pilot-sftp-guest.sh"
    "${remote[@]}" "set -eu; script=\$(mktemp); trap 'rm -f -- \"\$script\"' EXIT; cat > \"\$script\"; sudo -n /bin/bash \"\$script\" configure '$key_data'" \
        < "$work/pilot-sftp-guest.sh"

    ssh_opts=(-i "$key" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes
        -o "UserKnownHostsFile=$key.known_hosts" -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=6)
    sftp=(/usr/bin/sftp -q -F /dev/null -P 61920 "${ssh_opts[@]}" -b - "$account@127.0.0.1")
    for attempt in 1 2 3 4 5; do
        if printf 'ls /runs\n' | "${sftp[@]}" > "$work/sftp-read.log" 2>&1; then break; fi
        if [[ $attempt == 5 ]]; then cat "$work/sftp-read.log" >&2; exit 1; fi
        /bin/sleep 2
    done
    if printf 'mkdir /runs/.write-check\n' | "${sftp[@]}" > "$work/sftp-write.log" 2>&1; then
        "${remote[@]}" "rmdir /var/lib/reminder-pilot/export-$issue/runs/.write-check" </dev/null
        echo 'SFTP разрешил запись.' >&2
        exit 1
    fi
    /usr/bin/grep -Eiq 'permission denied|read.only' "$work/sftp-write.log"
    if printf 'ls /runs/issue-900001.6yLI7Q/manifest\n' | "${sftp[@]}" > "$work/sftp-cross-issue.log" 2>&1; then
        echo 'SFTP открыл артефакты другой задачи.' >&2
        exit 1
    fi
    /usr/bin/grep -Eiq 'no such file|not found|permission denied' "$work/sftp-cross-issue.log"
    if /usr/bin/ssh -T -a -x -F /dev/null -p 61920 "${ssh_opts[@]}" "$account@127.0.0.1" true \
        </dev/null > "$work/sftp-shell.log" 2>&1; then
        echo 'SFTP-ключ открыл shell.' >&2
        exit 1
    fi
    /usr/bin/grep -Fqi 'allows sftp connections only' "$work/sftp-shell.log"
    printf 'SFTP для issue #%s: чтение доступно, запись, shell и чужие артефакты закрыты.\n' "$issue"

    if [[ $qemu_mode == --qemu ]]; then /usr/bin/sudo -v; fi
    /bin/bash scripts/run_isolated_issue.sh "$qemu_mode" --sftp --max-rounds "$max_rounds" \
        --developer-model "$developer_model" \
        ${resume[@]+"${resume[@]}"} reminder-pilot-base "$issue" "$base" "$context" \
        | /usr/bin/tee "$work/orchestrator.log"

    artifacts=$(/usr/bin/sed -n 's/^Artifacts: //p' "$work/orchestrator.log")
    test -s "$artifacts/change.patch"
    test -s "$artifacts/tests.log"
    /usr/bin/grep -Eq '^OK($| \(skipped=[0-9]+\)$)' "$artifacts/tests.log"
    /usr/bin/python3 -c 'import json, sys; assert json.load(open(sys.argv[1])) == {"findings": []}' "$artifacts/review.json"
    files=$(git -C "$application_checkout" apply --numstat "$artifacts/change.patch" | /usr/bin/cut -f 3)
    while IFS= read -r file; do
        case "$file" in
            bot/*.py|tests/*.py|README.md|UI_SKETCHES.md|docs/ADMIN_GUIDE.md|docs/MAX_GROUP_PILOT.md|reminder_bot_credentials.env.example|manage.sh|requirements.txt) ;;
            *) printf 'Неожиданный файл в патче: %s\n' "$file" >&2; exit 1 ;;
        esac
    done <<< "$files"
    export GIT_INDEX_FILE="$PWD/$work/base.index"
    git -C "$application_checkout" read-tree "$base"
    git -C "$application_checkout" apply --cached --check "$artifacts/change.patch"
    printf 'Патч проверен на SHA %s. Артефакты: %s\n' "$base" "$artifacts"
} 2>&1 | /usr/bin/tee "$work/report.log"
