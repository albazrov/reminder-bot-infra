#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 || $# -ne 1 || ! $1 =~ ^issue-900001\.[A-Za-z0-9]+$ ]]; then
    echo 'Укажите имя каталога прогона issue-900001.XXXXXX из терминала администратора на Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
run=$1
output=".tmp/isolated-issue-runs/$run"
base=03896f1813420a7928083dbfcdd3a6dcc5aeb4ba
grep -Fxq 'issue=900001' "$output/run.txt"
grep -Fxq "head_sha=$base" "$output/run.txt"
/usr/bin/sudo -v
/usr/bin/python3 -c 'from scripts.setup_single_nic_pilot import pilot_user, require_qemu; require_qemu(pilot_user())'

remote_dir="/var/lib/reminder-pilot/artifacts/$run"
remote=(/usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x
    -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config
    -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6
    lima-reminder-pilot-base)
{
    # Archive only regular, explicitly named artifacts from this completed attempt.
    "${remote[@]}" "bash -s -- '$remote_dir' '$base'" <<'GUEST'
set -euo pipefail
artifacts=$1
base=$2
exec 9>/var/lib/reminder-pilot/artifacts/.run.lock
flock -n 9
cd "$artifacts"
test "$(cat diff-base.txt)" = "$base"
for artifact in change.patch diff-base.txt tests.log review.json developer-*.log reviewer-*.log; do
    if [[ -f $artifact && ! -L $artifact && $artifact =~ ^(change\.patch|diff-base\.txt|tests\.log|review\.json|(developer|reviewer)-[1-9][0-9]*\.log)$ ]]; then
        printf '%s\0' "$artifact"
    fi
done | tar -cf - --null -T -
GUEST
} | /usr/bin/tar -xf - -C "$output"

# Keep the candidate separate from the accepted patch if review did not pass.
"${remote[@]}" "sudo -n -H -u reminder-pilot git -C /var/lib/reminder-pilot/used/repo diff --cached --binary --full-index --no-ext-diff --no-textconv '$base'" \
    > "$output/patch-under-review.diff"
printf 'Артефакты сохранены в %s\n' "$output"
