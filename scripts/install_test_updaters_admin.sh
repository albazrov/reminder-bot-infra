#!/bin/bash
# Run manually on the selected test host to activate the reviewed updater pair.
set -euo pipefail
umask 077

if [[ $(uname -s) != Linux || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала пользователя бота на Linux.' >&2
    exit 2
fi

host=${1:-}
case "$host" in
    raspberry)
        [[ $(id -un) == pi ]]
        destination=/home/pi/.local/lib/reminderbot
        lock=/mnt/external_data/reminder_bot/.test-deploy/refresh.lock
        launcher=(flock -n "$lock" /bin/bash -s)
        ;;
    debian)
        [[ $(id -un) == reminderbot ]]
        destination=/usr/local/lib/reminderbot
        lock=/run/lock/reminderbot-test-deploy.lock
        sudo -v
        launcher=(sudo -n flock -n "$lock" /bin/bash -s)
        ;;
    *)
        echo 'Использование: install_test_updaters_admin.sh raspberry|debian' >&2
        exit 2
        ;;
esac

sha=d445c3d5ef907493e39079f60ae4ac050752b3d8
source_url="https://raw.githubusercontent.com/albazrov/reminder_bot/$sha/scripts"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
for name in deploy_test.sh test_release.py; do
    curl --proto '=https' --tlsv1.2 -fsS --max-time 25 "$source_url/$name" -o "$work/$name"
done
(
    cd -- "$work"
    sha256sum -c <<'HASHES'
e77b5dd08ef5def26de882e0f1db282ea21feee49bf57b0428ef4ac06a47c8f9  deploy_test.sh
f757733e503672edeb60fae3c2c1915917bd776d40cf136457e160d770f1185e  test_release.py
HASHES
    /bin/bash -n deploy_test.sh
    /usr/bin/python3 -m py_compile test_release.py
)

"${launcher[@]}" -- "$destination" "$work" <<'INSTALL'
set -euo pipefail
umask 077
destination=$1
source_dir=$2
stage=$(mktemp -d "$destination/.updaters.XXXXXX")
cleanup() {
    local status=$?
    if [[ $status != 0 && -f "$stage/deploy_test.sh.before" && -f "$stage/test_release.py.before" ]]; then
        mv -fT -- "$stage/deploy_test.sh.before" "$destination/deploy_test.sh"
        mv -fT -- "$stage/test_release.py.before" "$destination/test_release.py"
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
for name in deploy_test.sh test_release.py; do
    [[ -f "$destination/$name" && ! -L "$destination/$name" ]]
    cp -p -- "$destination/$name" "$stage/$name.before"
    install -m 755 -- "$source_dir/$name" "$stage/$name"
done
for name in deploy_test.sh test_release.py; do
    mv -fT -- "$stage/$name" "$destination/$name"
    cmp -- "$source_dir/$name" "$destination/$name"
done
INSTALL
printf 'Обновлятор test установлен из %s. Таймер или cron использует его при следующем запуске.\n' "$sha"
