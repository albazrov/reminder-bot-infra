#!/usr/bin/env python3
"""Stage small replacements for the two stopped pilot disks on Apple Silicon."""

import argparse
import json
import re
import time
from pathlib import Path

from scripts import setup_lima_pilot as lima
from scripts import setup_single_nic_pilot as qemu


QMP_CLIENT = r"""
import json
import socket
import sys

with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(10)
    connection.connect(sys.argv[1])
    with connection.makefile("rwb") as stream:
        if "QMP" not in json.loads(stream.readline()):
            raise RuntimeError("Unexpected QMP greeting")
        commands = [{"execute": "qmp_capabilities"}, *json.loads(sys.argv[2])]
        for sequence, command in enumerate(commands):
            command["id"] = sequence
            stream.write(json.dumps(command).encode() + b"\n")
            stream.flush()
            for line in stream:
                reply = json.loads(line)
                if reply.get("id") != sequence:
                    continue
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                break
            else:
                raise RuntimeError("QMP closed before replying")
"""


def qmp(socket, commands, *, check=True):
    qemu.as_pilot("/usr/bin/python3", "-c", QMP_CLIENT, str(socket), json.dumps(commands), check=check)


def attach(path, image_format, name, *, read_only):
    return [
        {"execute": "blockdev-add", "arguments": {
            "driver": image_format, "node-name": name,
            "read-only": read_only,
            "file": {"driver": "file", "filename": str(path), "read-only": read_only},
        }},
        {"execute": "device_add", "arguments": {
            "driver": "virtio-blk-pci", "drive": name, "id": name, "serial": name, "bus": name + "-port",
        }},
    ]


def create_image(image, image_format, size):
    qemu.as_pilot(qemu.QEMU_IMG, "create", "-f", image_format, str(image), size)


def stopped_disks():
    user = qemu.pilot_user()
    pilot_home = Path(user.pw_dir)
    work = pilot_home / "reminder-pilot-qemu"
    base = pilot_home / ".lima" / qemu.TARGET / "disk"
    active = work / "debian.qcow2"
    for disk in (base, active):
        qemu.as_pilot("/bin/test", "-f", str(disk))
    if any(line.split()[:2] == [qemu.TARGET, "Running"] for line in lima.vm_listing()):
        raise RuntimeError("Перед обслуживанием штатно остановите базовую Lima.")
    service = lima.command(
        ["sudo", "-n", "/bin/launchctl", "print", "system/org.reminderbot.qemu-vm"], check=False,
    )
    if service.returncode == 0 or qemu.ssh_listeners():
        raise RuntimeError("Перед обслуживанием штатно остановите рабочую QEMU и выгрузите её службу launchd.")
    return base, active


def run_guest(disk, scratch, mac, check_guest, *, hotplug=False):
    control = scratch / "qmp"
    args = qemu.qemu_args(disk, scratch, mac)
    if hotplug:
        args += [
            "-device", "pcie-root-port,id=pilot-source-port,slot=4,chassis=4",
            "-device", "pcie-root-port,id=pilot-target-port,slot=5,chassis=5",
        ]
    qemu.as_pilot(*args, "-qmp", f"unix:{control},server=on,wait=off")
    try:
        qemu.wait_for_ssh(scratch)
        check_guest(control)
    finally:
        qmp(control, [{"execute": "quit"}], check=False)
    for _ in range(20):
        if not qemu.ssh_listeners():
            return
        time.sleep(1)
    raise RuntimeError("Временная QEMU не завершилась. Действующие образы сохранены.")


def copy_disks():
    base, active = stopped_disks()
    work = active.parent
    mac = lima.text(qemu.as_pilot("/bin/cat", str(work / "nic.mac")))
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise RuntimeError("Не найден MAC подготовленной VM.")

    stage = Path(lima.text(qemu.as_pilot("/usr/bin/mktemp", "-d", str(work / "compact.XXXXXX"))))
    guest_script = Path(__file__).with_name("copy_pilot_disk_guest.sh").read_bytes()
    print(f"Уменьшенные копии будут сохранены в {stage}", flush=True)
    for source, output, image_format, size in (
        (base, stage / "base.raw", "raw", "2G"),
        (active, stage / "work.qcow2", "qcow2", "3G"),
    ):
        create_image(output, image_format, size)
        scratch = stage / output.stem
        qemu.as_pilot("/bin/mkdir", "-m", "700", str(scratch))
        rescue = scratch / "rescue.qcow2"
        qemu.as_pilot(qemu.QEMU_IMG, "create", "-f", "qcow2", "-F", "raw", "-b", str(base), str(rescue))

        def copy(control):
            qmp(control, attach(source, image_format, "pilot-source", read_only=True)
                + attach(output, image_format, "pilot-target", read_only=False))
            result = lima.guest(
                qemu.TARGET, "sudo", "-n", "bash", "-ec",
                """
disk_by_serial() {
    local disk
    disk=$(readlink -e "/dev/disk/by-id/virtio-$1") && { printf '%s\n' "$disk"; return; }
    lsblk -dnpo NAME,SERIAL | awk -v serial="$1" '$2 == serial { print $1; exit }'
}
for ((attempt=0; attempt<30; attempt++)); do
    src=$(disk_by_serial pilot-source)
    dst=$(disk_by_serial pilot-target)
    if [[ -b $src && -b $dst ]]; then
        lsblk -o NAME,SIZE,RO,FSTYPE,PARTTYPE "$src" "$dst"
        exec bash -s -- "$src" "$dst"
    fi
    sleep 1
done
lsblk -o NAME,SIZE,RO,SERIAL,FSTYPE >&2
echo 'Debian не обнаружил оба подключённых диска.' >&2
exit 1
""",
                data=guest_script, timeout=1200, check=False,
            )
            if result.stdout:
                print(lima.text(result), flush=True)
            if result.stderr:
                print(result.stderr.decode(errors="replace").strip(), flush=True)
            if result.returncode:
                raise RuntimeError(f"Копирование {source.name} остановлено: код {result.returncode}.")

        run_guest(rescue, scratch, mac, copy, hotplug=True)
        boot_dir = stage / (output.stem + "-boot")
        qemu.as_pilot("/bin/mkdir", "-m", "700", str(boot_dir))
        boot_disk = boot_dir / "boot.qcow2"
        qemu.as_pilot(qemu.QEMU_IMG, "create", "-f", "qcow2", "-F", image_format, "-b", str(output), str(boot_disk))

        def verify_boot(_control):
            result = lima.guest(
                qemu.TARGET, "sudo", "-n", "sh", "-ec",
                'test "$(findmnt -n -o SOURCE /)" = /dev/vda1; '
                'test "$(blockdev --getsize64 /dev/vda)" = "$1"; df -h /',
                "sh", str(int(size[0]) * 1024**3),
            )
            print(lima.text(result), flush=True)

        run_guest(boot_disk, boot_dir, mac, verify_boot)

    qemu.as_pilot(qemu.QEMU_IMG, "check", "-f", "qcow2", str(stage / "work.qcow2"))
    qemu.as_pilot("/usr/bin/touch", str(stage / "verified"))
    print(f"Копии загрузились. Для переключения используйте --activate {stage.name}.", flush=True)


SWAP_DISKS = r"""
import os
import sys
from pathlib import Path

pairs = [(Path(old), Path(new)) for old, new in zip(sys.argv[2::2], sys.argv[3::2])]
moves = []

def move(source, target):
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    os.rename(source, target)
    moves.append((source, target))

try:
    for old, new in pairs:
        move(old, old.with_name(old.name + ".before-" + sys.argv[1]))
        move(new, old)
except BaseException:
    for source, target in reversed(moves):
        os.rename(target, source)
    raise
"""


def activate(stage_name):
    if not re.fullmatch(r"compact\.[A-Za-z0-9]+", stage_name):
        raise ValueError("Укажите имя проверенного каталога compact.XXXXXX.")
    base, active = stopped_disks()
    stage = active.parent / stage_name
    qemu.as_pilot("/bin/test", "-f", str(stage / "verified"))
    for name, image_format, size in (("base.raw", "raw", 2), ("work.qcow2", "qcow2", 3)):
        info = json.loads(qemu.as_pilot(
            qemu.QEMU_IMG, "info", "-f", image_format, "--output=json", str(stage / name),
        ).stdout)
        if info["virtual-size"] != size * 1024**3 or info.get("backing-filename"):
            raise RuntimeError(f"Размер или зависимость диска {name} не совпадают с проверенным образом.")

    config = base.with_name("lima.yaml")
    original = qemu.as_pilot("/bin/cat", str(config)).stdout
    adjusted, count = re.subn(rb"(?m)^disk:[^\r\n]*", b"disk: 2GiB", original)
    if count != 1:
        raise RuntimeError("В lima.yaml ожидается одно явное значение disk.")
    staged_config = Path(lima.text(qemu.as_pilot(
        "/usr/bin/mktemp", str(config.parent / "lima.compact.XXXXXX.yaml"),
    )))
    qemu.as_pilot("/usr/bin/tee", str(staged_config), data=adjusted)
    qemu.as_pilot(lima.LIMA, "validate", str(staged_config))
    qemu.as_pilot(
        "/usr/bin/python3", "-c", SWAP_DISKS, stage.name,
        str(base), str(stage / "base.raw"), str(config), str(staged_config),
        str(active), str(stage / "work.qcow2"),
    )
    print(f"Активны база 2 ГиБ и рабочий диск 3 ГиБ. Резервные файлы имеют суффикс .before-{stage.name}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activate", metavar="COMPACT_DIR")
    options = parser.parse_args()
    try:
        if options.activate:
            activate(options.activate)
        else:
            copy_disks()
    except (RuntimeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
