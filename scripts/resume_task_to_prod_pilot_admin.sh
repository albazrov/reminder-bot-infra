#!/bin/bash
set -euo pipefail
umask 077

if [[ $(/usr/bin/uname -s) != Darwin || $EUID -eq 0 || ! -t 0 ]]; then
    echo 'Запустите из интерактивного терминала администратора на Mac.' >&2
    exit 2
fi

cd -- "$(/usr/bin/dirname -- "$0")/.."
assets=.tmp/pilot-setup/recovery-900001
provision_only=false
if [[ ${1:-} == --provision-only ]]; then
    provision_only=true
    assets=${2:-$assets}
    [[ $# -le 2 ]] || exit 2
elif [[ $# -ne 0 ]]; then
    echo 'Использование: resume_task_to_prod_pilot_admin.sh [--provision-only [каталог_комплекта]]' >&2
    exit 2
fi
(
    cd "$assets"
    if $provision_only; then
        /usr/bin/shasum -a 256 -c SHA256SUMS
    fi
    /usr/bin/shasum -a 256 -c <<'HASHES'
3aa036ef5704bd69b6a879a2cd660269fb34419423773fbbe0fe491109b25198  code-mode-host.tar.gz
08a61691f4c5c5cac45bdf3c08b9c68657193bf05cc280aee52d786fce10429b  exec-server.tar.gz
97bca1d0960240b721b6e58ec2dc080519fcd11f979bf64356434ae9d0f96947  python312.tar.gz
d044ba1d7961d835669035fcd1e11121f1dc960a1a2e1c6489a93ea44e083557  bubblewrap.deb
064431ce41543baddcc8ba9f7af1dcb4357a99e12ae7e1d137a29bf01a7821a2  requirements.txt
HASHES
)
/usr/bin/sudo -v
/usr/bin/python3 -c 'from scripts.setup_single_nic_pilot import pilot_user, require_qemu; require_qemu(pilot_user())'

read -r -d '' install_guest <<'GUEST' || true
set -euo pipefail
umask 022
work=$(mktemp -d /var/tmp/reminder-pilot-recovery.XXXXXX)
stage=
cleanup() {
    rm -rf -- "$work"
    if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
}
trap cleanup EXIT
tar -xf - --no-same-owner -C "$work"
cmp "$work/requirements.txt" /opt/reminder-pilot/requirements.txt

runtime=/opt/reminder-pilot/python-3.12.16
if [[ ! -x "$runtime/bin/python3.12" ]]; then
    stage=$(mktemp -d /opt/reminder-pilot/.python312.XXXXXX)
    tar -xzf "$work/python312.tar.gz" --strip-components=1 --no-same-owner -C "$stage"
    chmod 755 "$stage"
    "$stage/bin/python3.12" --version
    mv -T -- "$stage" "$runtime"
    stage=
fi

venv=/opt/reminder-pilot/venv-ci312
"$runtime/bin/python3.12" -m venv "$venv"
"$venv/bin/python" -m pip --disable-pip-version-check install --no-index --find-links "$work/wheels" -r "$work/requirements.txt"
"$venv/bin/python" -m pip check
"$venv/bin/python" -c 'import aiogram, apscheduler; print("Импорт aiogram и APScheduler прошёл")'

for helper in code-mode-host exec-server; do
    file="codex-$helper-aarch64-unknown-linux-musl"
    tar -xzf "$work/$helper.tar.gz" --no-same-owner -C "$work" "$file"
    install -m 755 "$work/$file" "/usr/local/libexec/reminder-pilot/codex-$helper"
done

if [[ ! -x /usr/bin/bwrap ]]; then
    dpkg -i "$work/bubblewrap.deb"
fi
sudo -n -H -u reminder-pilot /usr/bin/bwrap --unshare-user --unshare-pid \
    --ro-bind / / --proc /proc --dev /dev -- /bin/true
chmod 755 "$work"
install -d -m 700 -o reminder-pilot -g reminder-pilot "$work/sandbox-check"
install -m 644 "$work/requirements.txt" "$work/sandbox-check/requirements.txt"
sudo -n -H -u reminder-pilot /bin/bash -ec '
    cd -- "$1"
    git init -q
    exec /usr/local/bin/codex -c "sandbox_mode=\"workspace-write\"" sandbox -- /usr/bin/test -r requirements.txt
' bash "$work/sandbox-check"
printf 'Командная песочница Codex запустилась и читает requirements.txt.\n'
GUEST
quote="'"
escaped=${install_guest//"$quote"/"'\\''"}
remote="sudo -n /bin/bash -c '$escaped'"
# Stream the verified archives without opening Internet access in the guest.
mkdir -p .tmp/lima-pilot-validation
setup_log=$(/usr/bin/mktemp .tmp/lima-pilot-validation/runtime.XXXXXX)
printf 'Журнал подготовки: %s\n' "$setup_log"
COPYFILE_DISABLE=1 /usr/bin/tar -C "$assets" -cf - \
    code-mode-host.tar.gz exec-server.tar.gz python312.tar.gz bubblewrap.deb requirements.txt wheels \
    | /usr/bin/sudo -n -H -u lima-pilot -- /usr/bin/ssh -T -a -x \
        -F /Users/lima-pilot/.lima/reminder-pilot-base/ssh.config \
        -o ControlMaster=no -o ControlPath=none -o BatchMode=yes -o ConnectTimeout=6 \
        lima-reminder-pilot-base "$remote" 2>&1 | /usr/bin/tee "$setup_log"

if ! $provision_only; then
    exec /bin/bash scripts/run_task_to_prod_pilot_admin.sh --resume
fi
