#!/bin/bash
set -euo pipefail
umask 027

account=reminder-pilot-export
jail=/var/lib/reminder-pilot/export-900001
publisher=/usr/local/libexec/reminder-pilot/publish-sftp

case ${1:-} in
configure)
    [[ $EUID == 0 && ${2:-} =~ ^[A-Za-z0-9+/]+={0,2}$ && -n ${SUDO_USER:-} && $SUDO_USER != reminder-pilot ]] || exit 2
    owner=$SUDO_USER
    getent group "$account" >/dev/null || groupadd --system "$account"
    if ! id "$account" >/dev/null 2>&1; then
        useradd --system --no-create-home --gid "$account" --home-dir /runs --shell /usr/sbin/nologin "$account"
    fi
    [[ $(id -gn "$account") == "$account" ]]
    [[ $(getent passwd "$account" | cut -d : -f 6-7) == /runs:/usr/sbin/nologin ]]
    usermod -a -G "$account" "$owner"
    install -d -o root -g root -m 755 "$jail"
    install -d -o "$owner" -g "$account" -m 2750 "$jail/runs"

    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    printf 'restrict ssh-ed25519 %s reminder-pilot-export\n' "$2" > "$work/key"
    cat > "$work/conf" <<'SSHD'
Match User reminder-pilot-export
    AuthorizedKeysFile /etc/ssh/reminder-pilot-export.keys
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    ChrootDirectory /var/lib/reminder-pilot/export-900001
    ForceCommand internal-sftp -R -d /runs
    DisableForwarding yes
    PermitTTY no
    PermitUserRC no
Match all
SSHD
    key=/etc/ssh/reminder-pilot-export.keys
    config=/etc/ssh/sshd_config.d/90-reminder-pilot-export.conf
    for existing in "$key" "$config" "$publisher"; do
        test ! -L "$existing"
    done
    [[ ! -e $key ]] || cmp "$work/key" "$key"
    [[ ! -e $config ]] || cmp "$work/conf" "$config"
    if [[ -e $publisher ]] && ! cmp -s "$0" "$publisher"; then
        previous=$(sha256sum "$publisher" | cut -d ' ' -f1)
        [[ $previous == 71730c576d5a1d1ee8328b44cb23e28635e297ca659de1632cf0d58934357c33 ]] || {
            echo 'Unexpected existing SFTP publisher; update refused.' >&2
            exit 1
        }
    fi
    install -o root -g root -m 644 "$work/key" "$key"
    install -o root -g root -m 755 "$0" "$publisher"
    check_policy() {
        local policy
        /usr/sbin/sshd -t || return 1
        policy=$(/usr/sbin/sshd -T -C "user=$account,host=localhost,addr=127.0.0.1") || return 1
        grep -Fxq 'forcecommand internal-sftp -R -d /runs' <<< "$policy" &&
            grep -Fxq "chrootdirectory $jail" <<< "$policy" &&
            grep -Fxq 'disableforwarding yes' <<< "$policy"
    }
    if [[ -e $config ]]; then
        check_policy
    else
        install -o root -g root -m 644 "$work/conf" "$config"
        if ! check_policy || ! systemctl reload ssh; then
            rm -- "$config"
            exit 1
        fi
    fi
    ;;
publish)
    run=${2:-}
    [[ $EUID != 0 && $run =~ ^issue-900001\.[A-Za-z0-9]+$ ]] || exit 2
    source_dir="/var/lib/reminder-pilot/artifacts/$run"
    test -d "$source_dir"
    stage=$(mktemp -d "$jail/runs/.$run.XXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    chmod 2750 "$stage"
    : > "$stage/manifest"
    cd "$source_dir"
    for artifact in change.patch diff-base.txt tests.log review.json developer-*.log reviewer-*.log; do
        if [[ -f $artifact && ! -L $artifact && $artifact =~ ^(change\.patch|diff-base\.txt|tests\.log|review\.json|(developer|reviewer)-[1-9][0-9]*\.log)$ ]]; then
            install -m 640 "$artifact" "$stage/$artifact"
            printf '%s\n' "$artifact" >> "$stage/manifest"
        fi
    done
    test -s "$stage/manifest"
    if [[ ! -e $jail/runs/$run ]]; then
        mv -T -- "$stage" "$jail/runs/$run"
    fi
    ;;
*) exit 2 ;;
esac
