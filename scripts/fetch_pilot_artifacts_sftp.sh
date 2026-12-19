#!/bin/bash
set -euo pipefail
umask 077

run=${1:-}
output=${2:-}
if [[ ! $run =~ ^issue-([1-9][0-9]*)\.[A-Za-z0-9]+$ || ! -d $output ]]; then
    echo 'Укажите каталог прогона issue-НОМЕР.XXXXXX и существующий каталог назначения.' >&2
    exit 2
fi
issue=${BASH_REMATCH[1]}
account=reminder-pilot-export
[[ $issue == 900001 ]] || account+="-$issue"
identity="$HOME/.ssh/$account"
known_hosts="$identity.known_hosts"
if [[ ! -r $identity || ! -r $known_hosts ]]; then
    echo 'SFTP ещё не настроен. Запустите setup_pilot_sftp_admin.sh.' >&2
    exit 2
fi
sftp=(/usr/bin/sftp -q -F /dev/null -P 61920 -i "$identity" -o IdentitiesOnly=yes
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$known_hosts"
    -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=6 -b - "$account@127.0.0.1")

cd -- "$output"
stage=$(/usr/bin/mktemp -d .sftp.XXXXXX)
trap 'rm -r -- "$stage"' EXIT
printf 'get /runs/%s/manifest %s/manifest\n' "$run" "$stage" | "${sftp[@]}"
test -s "$stage/manifest"
while IFS= read -r artifact; do
    if [[ ! $artifact =~ ^(change\.patch|diff-base\.txt|tests\.log|review\.json|(developer|reviewer)-[1-9][0-9]*\.log)$ ]]; then
        echo "Недопустимое имя файла в манифесте: $artifact" >&2
        exit 1
    fi
    printf 'get /runs/%s/%s %s/%s\n' "$run" "$artifact" "$stage" "$artifact"
done < "$stage/manifest" > "$stage/batch"
"${sftp[@]}" < "$stage/batch"
while IFS= read -r artifact; do
    /bin/mv -f -- "$stage/$artifact" "$artifact"
done < "$stage/manifest"
