#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора на Mac.' >&2
    exit 2
fi

infra_root=$(cd -- "$(/usr/bin/dirname -- "$0")/.." && pwd -P)
cd "$infra_root"
base=03896f1813420a7928083dbfcdd3a6dcc5aeb4ba
context=.tmp/pilot-setup/task-to-prod.md
resume_args=()
if [[ ${1:-} == --resume ]]; then
    resume_args=(--resume)
    shift
fi
if [[ ${1:-} == --review-from && ${2:-} =~ ^issue-900001\.[A-Za-z0-9]+$ ]]; then
    resume_args+=(--review-from "$2")
    shift 2
fi
if [[ ${1:-} == --max-rounds && ${2:-} =~ ^[1-9][0-9]*$ ]]; then
    resume_args+=(--max-rounds "$2")
    shift 2
fi
if [[ $# -ne 0 ]]; then
    echo 'Допустимые аргументы: [--resume [--review-from issue-900001.XXXXXX]] [--max-rounds N]' >&2
    exit 2
fi
test -r "$context"
application_checkout=${REMINDER_BOT_REPOSITORY:?Укажите путь к рабочей копии приложения}
git -C "$application_checkout" cat-file -e "$base:docs/HOST_MIGRATION.md"
/usr/bin/sudo -v

mkdir -p .tmp/isolated-issue-runs
work=$(/usr/bin/mktemp -d .tmp/isolated-issue-runs/pilot-900001.XXXXXX)
printf 'Отчёт запуска: %s/report.log\n' "$work"
{
    bash scripts/run_single_nic_pilot_admin.sh --ensure-running
    bash scripts/run_single_nic_pilot_admin.sh --verify-only \
        --deny-endpoint "test=${PILOT_TEST_ENDPOINT:?укажите адрес:порт test}" \
            --deny-endpoint "prod=${PILOT_PROD_ENDPOINT:?укажите адрес:порт prod}"
    bash scripts/run_isolated_issue.sh --qemu ${resume_args[@]+"${resume_args[@]}"} reminder-pilot-base 900001 "$base" "$context" \
        | /usr/bin/tee "$work/orchestrator.log"

    artifacts=$(/usr/bin/sed -n 's/^Artifacts: //p' "$work/orchestrator.log")
    test -s "$artifacts/change.patch"
    test -s "$artifacts/tests.log"
    test -s "$artifacts/review.json"
    files=$(git -C "$application_checkout" apply --numstat "$artifacts/change.patch" | /usr/bin/cut -f 3)
    [[ $files == docs/HOST_MIGRATION.md ]]
    export GIT_INDEX_FILE="$infra_root/$work/base.index"
    git -C "$application_checkout" read-tree "$base"
    git -C "$application_checkout" apply --cached --check "$artifacts/change.patch"
    printf 'Патч проверен на SHA %s. Артефакты: %s\n' "$base" "$artifacts"
} 2>&1 | /usr/bin/tee "$work/report.log"
