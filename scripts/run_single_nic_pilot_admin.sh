#!/bin/bash
set -euo pipefail

cd -- "$(/usr/bin/dirname -- "$0")/.."
if [[ ${1:-} == --apply || ${1:-} == --verify-only || ${1:-} == --install-ssh-proxy || ${1:-} == --restart-check || ${1:-} == --codex-smoke-only || ${1:-} == --ensure-running || ${1:-} == --restart-existing ]]; then
    if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
        echo 'Запустите из интерактивного терминала администратора на Mac, без sudo перед скриптом.' >&2
        exit 2
    fi
    /usr/bin/sudo -v
    umask 077
    mkdir -p .tmp/lima-pilot-validation
    report_dir=$(/usr/bin/mktemp -d .tmp/lima-pilot-validation/qemu.XXXXXX)
    printf 'Отчёт: %s/report.log\n' "$report_dir"
    /usr/bin/python3 -m scripts.setup_single_nic_pilot "$@" 2>&1 | /usr/bin/tee "$report_dir/report.log"
    exit
fi
exec /usr/bin/python3 -m scripts.setup_single_nic_pilot "$@"
