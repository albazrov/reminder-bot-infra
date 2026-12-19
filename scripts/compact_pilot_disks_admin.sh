#!/bin/bash
set -euo pipefail

if [[ $(uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала Mac после остановки обеих VM.' >&2
    exit 2
fi
cd -- "$(dirname -- "$0")/.."
sudo -v
(
    while /bin/sleep 45; do sudo -n -v || exit; done
) &
refresh_pid=$!
trap 'kill "$refresh_pid" 2>/dev/null || true' EXIT
/usr/bin/python3 -m scripts.compact_pilot_disks "$@"
