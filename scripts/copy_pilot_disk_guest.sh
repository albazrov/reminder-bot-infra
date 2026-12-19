#!/bin/bash
# Run in an ARM64 Debian maintenance guest with the old image attached read-only.
set -Eeuo pipefail
trap 'printf "Копирование диска прервано на строке %s (%s).\n" "$LINENO" "$BASH_COMMAND" >&2' ERR

if [[ $EUID != 0 || $# != 2 || ! $1 =~ ^/dev/vd[b-z]$ || ! $2 =~ ^/dev/vd[b-z]$ || $1 == "$2" ]]; then
    echo 'Укажите исходный диск только для чтения и пустой целевой диск: copy_pilot_disk_guest.sh /dev/vdb /dev/vdc.' >&2
    exit 2
fi
source=$1
target=$2
[[ $(blockdev --getro "$source") == 1 && $(blockdev --getro "$target") == 0 ]]
[[ $(blockdev --getss "$source") == 512 && $(blockdev --getss "$target") == 512 ]]
size=$(blockdev --getsize64 "$target")
[[ $size == $((2 * 1024**3)) || $size == $((3 * 1024**3)) ]]
[[ -z $(wipefs --noheadings "$target") ]]
for tool in e2fsck mkfs.ext4 sfdisk tar; do command -v "$tool" >/dev/null; done
[[ $(lsblk -nr -o NAME,TYPE "$source" | awk '$2 == "part" {print $1}' | sort | paste -sd ' ' -) == "${source##*/}1 ${source##*/}15" ]]
[[ $(blkid -s TYPE -o value "${source}1") == ext4 && $(blkid -s TYPE -o value "${source}15") == vfat ]]
if findmnt -rn -S "${source}1" >/dev/null || findmnt -rn -S "${source}15" >/dev/null; then
    echo 'Исходный диск должен быть отключён от загрузки и размонтирован.' >&2
    exit 2
fi
e2fsck -fn "${source}1"
table=$(sfdisk --dump "$source")
root_start=$(printf '%s\n' "$table" | sed -n "s|^${source}1 : start= *\([0-9][0-9]*\),.*|\1|p")
[[ $root_start =~ ^[0-9]+$ ]]
root_sectors=$((size / 512 - 33 - root_start))
((root_sectors > 0))

temp=$(mktemp -d)
mkdir "$temp/source" "$temp/target"
cleanup() {
    mountpoint -q "$temp/target" && umount "$temp/target"
    mountpoint -q "$temp/source" && umount "$temp/source"
    rmdir "$temp/source" "$temp/target" "$temp"
}
trap cleanup EXIT
mount -t ext4 -o ro,noload "${source}1" "$temp/source"
# Leave room for filesystem metadata and runtime growth. The task checkouts and logs are disposable.
used=$(du -sx --block-size=1 \
    --exclude="$temp/source/var/lib/reminder-pilot/tasks" \
    --exclude="$temp/source/var/lib/reminder-pilot/used" \
    --exclude="$temp/source/var/lib/reminder-pilot/artifacts" \
    --exclude="$temp/source/var/lib/reminder-pilot/export*/runs" "$temp/source" | cut -f 1)
if (( used + 160 * 1024**2 >= root_sectors * 512 )); then
    echo 'Данные не помещаются с рабочим запасом. Используйте диск 3 ГиБ.' >&2
    exit 1
fi

printf '%s\n' "$table" | sed -e '/^last-lba:/d' -e "s|$source|$target|g" \
    -e "s|^\(${target}1 : start= *[0-9]*, size=\) *[0-9]*,|\1 $root_sectors,|" | sfdisk "$target"
udevadm settle
# Preserve the root UUID, EFI volume and GPT identities used by fstab and GRUB.
uuid=$(blkid -s UUID -o value "${source}1")
label=$(blkid -s LABEL -o value "${source}1" || true)
mkfs.ext4 -q -m 1 -U "$uuid" -L "$label" "${target}1"
dd if="${source}15" of="${target}15" bs=1M status=none conv=fsync
mount -t ext4 "${target}1" "$temp/target"
tar --acls --xattrs --xattrs-include='*' --sparse --one-file-system \
    --exclude='./var/lib/reminder-pilot/tasks/*' \
    --exclude='./var/lib/reminder-pilot/used' \
    --exclude='./var/lib/reminder-pilot/artifacts/*' \
    --exclude='./var/lib/reminder-pilot/export*/runs/*' \
    -C "$temp/source" -cpf - . |
    tar --acls --xattrs --xattrs-include='*' --numeric-owner \
        -C "$temp/target" -xpf -
df -h "$temp/target"
umount "$temp/target"
e2fsck -fn "${target}1"
sfdisk --verify "$target"
echo 'Копия проверена. Отключите исходный диск перед первой загрузкой.'
