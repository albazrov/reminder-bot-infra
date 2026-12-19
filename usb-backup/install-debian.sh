#!/bin/bash
# Install or undo the activity check. Keep the existing sudoers and SSH rules.
set -euo pipefail
export PATH=/usr/bin:/bin
[[ $EUID == 0 && $# == 1 ]]
cd -- "$(dirname -- "$0")"
dir=/usr/local/libexec/reminderbot
target=$dir/prepare-prod-export.sh
original=$dir/prepare-prod-export.original
safe() {
    [[ -f $1 && ! -L $1 && $(stat -c %u "$1") == 0 && -x $1 ]]
    (( (8#$(stat -c %a "$1") & 0022) == 0 ))
}
safe "$target"
exec 9>/run/lock/reminderbot-usb-install.lock
flock -n 9
case $1 in
    install)
        bash -n prepare-active-debian.sh
        if [[ ! -e $original && ! -L $original ]]; then
            ! cmp -s prepare-active-debian.sh "$target" || exit 1
            cp -p -- "$target" "$original"
        fi
        safe "$original"
        if ! cmp -s "$target" "$original" && ! cmp -s "$target" prepare-active-debian.sh; then
            echo "Изменён действующий экспорт. Сначала сверьте установленную версию." >&2
            exit 1
        fi
        source=prepare-active-debian.sh
        ;;
    rollback)
        safe "$original"
        cmp -s "$target" prepare-active-debian.sh
        source=$original
        ;;
    *) exit 2 ;;
esac
stage=$(mktemp "$dir/.active.XXXXXXXX")
trap 'rm -f -- "$stage"' EXIT
install -m 0755 -o root -g root "$source" "$stage"
mv -T -- "$stage" "$target"
