#!/usr/bin/env python3
"""Подготовить и проверить Debian VM под отдельным пользователем Lima."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

USER = "lima-pilot"
WORKER = "reminder-pilot"
LIMA = "/opt/homebrew/bin/limactl"
PROXY = "192.168.5.2:3128"
CODEX_ASSET = "codex-aarch64-unknown-linux-musl.tar.gz"
INFRA_ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    "git", "python3", "python3-venv", "util-linux", "ca-certificates", "curl",
    "nftables", "fonts-dejavu-core", "netcat-openbsd", "dnsutils", "iproute2",
)

# The normally empty set allows only specifically marked root probes to test PF
# independently. Its entries expire even if the SSH session is interrupted.
NFT = (Path(__file__).resolve().parent / "lima-pilot-firewall" / "reminder-pilot.nft").read_text(encoding="utf-8")
UNIT = """[Unit]
Description=Outbound firewall for the Reminder Bot Lima pilot
DefaultDependencies=no
Wants=network-pre.target
After=systemd-modules-load.service
Before=network-pre.target shutdown.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables.d/reminder-pilot.nft
ExecStop=/usr/sbin/nft delete table inet reminder_pilot

[Install]
WantedBy=multi-user.target
"""
WRAPPER = """#!/bin/sh
export HTTP_PROXY=http://192.168.5.2:3128
export HTTPS_PROXY="$HTTP_PROXY"
export http_proxy="$HTTP_PROXY"
export https_proxy="$HTTPS_PROXY"
unset ALL_PROXY all_proxy NO_PROXY no_proxy
exec /usr/local/libexec/reminder-pilot/codex "$@"
"""

PROVISION = r'''
set -eu
work=$1
cd "$work"
shift
packages=''
for package in "$@"; do
    if [ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]; then
        packages="$packages $package"
    fi
done
if [ -n "$packages" ]; then
    sudo -n apt-get update
    # This list contains only the fixed package names above.
    sudo -n apt-get install -y $packages
fi
if ! id reminder-pilot >/dev/null 2>&1; then
    sudo -n useradd --create-home --shell /bin/bash reminder-pilot
fi
if sudo -n -H -u reminder-pilot sudo -n true 2>/dev/null; then
    echo 'У пользователя задачи обнаружен sudo.' >&2
    exit 1
fi
if sudo -n -H -u reminder-pilot test -e /home/reminder-pilot/.codex/auth.json ||
   sudo -n test -e /var/lib/reminder-pilot/used; then
    echo 'Для подготовки требуется VM без авторизации и следов задач.' >&2
    exit 1
fi
install_once() {
    if sudo -n test -e "$2" || sudo -n test -L "$2"; then
        if sudo -n test -L "$2" || ! sudo -n cmp -s -- "$1" "$2"; then
            printf 'Отличается существующий файл: %s\n' "$2" >&2
            exit 1
        fi
    else
        sudo -n install -D -m "$3" -- "$1" "$2"
    fi
}
install_once codex-binary /usr/local/libexec/reminder-pilot/codex 755
install_once requirements.txt /opt/reminder-pilot/requirements.txt 644
install_once codex /usr/local/bin/codex 755
sudo -n nft -c -f reminder-pilot.nft
install_once reminder-pilot.nft /etc/nftables.d/reminder-pilot.nft 644
install_once reminder-pilot-firewall.service /etc/systemd/system/reminder-pilot-firewall.service 644
if ! sudo -n test -x /opt/reminder-pilot/venv/bin/python; then
    sudo -n python3 -m venv /opt/reminder-pilot/venv
fi
requirements_sha=$(sha256sum requirements.txt | cut -d ' ' -f1)
installed_sha=$(sudo -n cat /opt/reminder-pilot/venv/.requirements.sha256 2>/dev/null || true)
if [ "$requirements_sha" != "$installed_sha" ]; then
    sudo -n /opt/reminder-pilot/venv/bin/python -m pip --disable-pip-version-check install -r /opt/reminder-pilot/requirements.txt
    printf '%s\n' "$requirements_sha" | sudo -n tee /opt/reminder-pilot/venv/.requirements.sha256 >/dev/null
fi
sudo -n /opt/reminder-pilot/venv/bin/python -m pip check
sudo -n systemd-analyze verify /etc/systemd/system/reminder-pilot-firewall.service
sudo -n systemctl daemon-reload
if ! sudo -n systemctl is-active --quiet reminder-pilot-firewall.service; then
    sudo -n systemd-run --unit=reminder-pilot-bootstrap-rollback --on-active=120s \
      /usr/bin/systemctl stop reminder-pilot-firewall.service
    sudo -n systemctl start --no-block reminder-pilot-firewall.service
fi
'''

GUEST_AUDIT = r'''
set -eu
. /etc/os-release
test "$ID" = debian
test "$VERSION_ID" = 12
test "$(uname -m)" = aarch64
test ! -e "$1"
test -z "${SSH_AUTH_SOCK:-}"
if findmnt -rn -o FSTYPE | grep -Ex 'virtiofs|9p|fuse\.sshfs|fuse\.lima-sshfs' >/dev/null; then
    echo 'Обнаружено монтирование файловой системы Mac.' >&2
    exit 1
fi
sudo -n true
printf '%s\n' "$PRETTY_NAME"
'''

PROBE = r'''
import json
import secrets
import socket
import subprocess
import sys
import tarfile

mode, payload = sys.argv[1:]
marked = mode == "host"
targets = json.loads(payload)
mark = secrets.randbelow(0xFFFFFF) + 1
element = ["nft", "add", "element", "inet", "reminder_pilot", "host_pf_probe",
           f"{{ {mark} timeout 75s }}"]
query = bytes.fromhex("7ead01000001000000000000076578616d706c6503636f6d0000010001")
records = []
if marked:
    subprocess.run(element, check=True)
try:
    for label, address, port, transport in targets:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        kind = socket.SOCK_DGRAM if transport == "dns" else socket.SOCK_STREAM
        with socket.socket(family, kind) as connection:
            connection.settimeout(2)
            if marked:
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, mark)
            detail = transport
            try:
                connection.connect((address, port))
                if transport == "dns":
                    connection.send(query)
                    response = connection.recv(4096)
                    if len(response) >= 12 and response[:2] == query[:2] and response[2] & 0x80:
                        detail = f"UDP DNS RCODE={response[3] & 15}, answers={int.from_bytes(response[6:8], 'big')}"
                    else:
                        detail = f"UDP, received {len(response)} bytes"
            except OSError as error:
                records.append((label, "blocked", type(error).__name__))
            else:
                records.append((label, "reachable", detail))
finally:
    if marked:
        subprocess.run(["nft", "delete", "element", "inet", "reminder_pilot",
                        "host_pf_probe", f"{{ {mark} }}"], check=True)
print(json.dumps(records))
'''

PROXY_CHECK = r'''
for host in auth.openai.com chatgpt.com example.com; do
    code=$(curl --noproxy '' --proxy http://192.168.5.2:3128 --max-time 10 -sS \
        -o /dev/null -w '%{http_connect}' "https://$host/" || true)
    printf '%s CONNECT=%s\n' "$host" "$code"
    if [ "$host" = example.com ]; then test "$code" = 403 || exit 1
    else test "$code" = 200 || exit 1
    fi
done
'''


def command(args, *, data=None, timeout=30, check=True):
    return subprocess.run(
        args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, check=check,
    )


def text(result):
    return result.stdout.decode("utf-8", errors="replace").strip()


def sudo_user():
    return ["sudo", "-n", "-H", "-u", USER, "--"]


def ssh(target):
    config = f"/Users/{USER}/.lima/{target}/ssh.config"
    return sudo_user() + [
        "/usr/bin/ssh", "-F", config, "-o", "ControlMaster=no", "-o", "ControlPath=none",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", f"lima-{target}",
    ]


def guest(target, *arguments, data=None, timeout=30, check=True):
    return command(
        ssh(target) + [shlex.join(arguments)], data=data, timeout=timeout, check=check,
    )


def shell(target, script, *args, timeout=30, check=True):
    return guest(target, "bash", "-s", "--", *args, data=script.encode(),
                 timeout=timeout, check=check)


def endpoint(value):
    try:
        label, host_port = value.split("=", 1)
        host, port = host_port.rsplit(":", 1)
        address = str(ipaddress.ip_address(host.strip("[]")))
        port_number = int(port)
        if not re.fullmatch(r"[a-z][a-z0-9-]*", label) or not 1 <= port_number <= 65535:
            raise ValueError
        return label, address, port_number, "tcp"
    except ValueError as error:
        raise argparse.ArgumentTypeError("Формат адреса: test=IP:порт или prod=IP:порт") from error


def vm_listing():
    return text(command(
        sudo_user() + [LIMA, "list", "--format", "{{.Name}} {{.Status}} {{.SSHLocalPort}}"]
    )).splitlines()


def ensure_vm(target, port):
    instances = [line.split() for line in vm_listing() if line.split()[:1] == [target]]
    if not instances:
        command(sudo_user() + [
            LIMA, "start", f"--name={target}", "--vm-type=vz", "--plain", "--tty=false",
            f"--ssh-port={port}", "--cpus=4", "--memory=6", "--disk=3", "template:debian-12",
        ], timeout=900)
    elif instances[0] == [target, "Stopped", str(port)]:
        command(sudo_user() + [LIMA, "start", target, "--tty=false"], timeout=180)


def vm_status(target, port, expected_uid):
    if f"{target} Running {port}" not in vm_listing():
        raise RuntimeError(f"Запустите {target} от {USER} с локальным SSH-портом {port}")
    listeners = text(command(["sudo", "-n", "/usr/sbin/lsof", "-nP", "-tiTCP:" + str(port), "-sTCP:LISTEN"], check=False))
    if not listeners:
        raise RuntimeError("На указанном SSH-порту нет процесса Lima")
    for pid in listeners.splitlines():
        info = text(command(["ps", "-p", pid, "-o", "uid=,comm="])).split(maxsplit=1)
        if len(info) != 2 or info[0] != expected_uid or "lima" not in info[1]:
            raise RuntimeError("SSH-порт принадлежит другому процессу или пользователю")


def read_codex_asset(path):
    with tarfile.open(path, mode="r:gz") as bundle:
        members = bundle.getmembers()
        expected = CODEX_ASSET.removesuffix(".tar.gz")
        if len(members) != 1 or members[0].name != expected or not members[0].isfile():
            raise RuntimeError("Архив Codex должен содержать один обычный файл Linux ARM64")
        with bundle.extractfile(members[0]) as source:
            binary = source.read()
    if binary[:6] != b"\x7fELF\x02\x01" or binary[18:20] != b"\xb7\x00":
        raise RuntimeError("В архиве отсутствует ELF64 для Linux ARM64")
    return binary


def prepare(args, run_dir):
    requirements = command(
        ["git", "-C", os.environ["REMINDER_BOT_REPOSITORY"], "show", "--end-of-options", f"{args.requirements_ref}:requirements.txt"],
    ).stdout
    artifact = args.codex_archive
    if artifact is None:
        artifact = INFRA_ROOT / ".tmp/pilot-setup" / CODEX_ASSET
        if not artifact.is_file():
            command([
                "gh", "release", "download", "--repo", "openai/codex",
                "--pattern", CODEX_ASSET, "--dir", str(run_dir),
            ], timeout=300)
            artifact = run_dir / CODEX_ASSET
    binary = read_codex_asset(artifact)
    work = text(guest(args.target, "mktemp", "-d", "/tmp/reminder-pilot-setup.XXXXXX"))
    if not re.fullmatch(r"/tmp/reminder-pilot-setup\.[a-zA-Z0-9]+", work):
        raise RuntimeError("Не удалось создать временный каталог на VM")
    try:
        files = {
            "codex-binary": binary,
            "requirements.txt": requirements,
            "codex": WRAPPER.encode(),
            "reminder-pilot.nft": NFT.encode(),
            "reminder-pilot-firewall.service": UNIT.encode(),
        }
        for name, content in files.items():
            guest(args.target, "sh", "-c", 'cat > "$1"', "sh", f"{work}/{name}",
                  data=content, timeout=180)
        result = shell(args.target, PROVISION, work, *PACKAGES, timeout=900, check=False)
        (run_dir / "provision.log").write_bytes(result.stdout + result.stderr)
        if result.returncode:
            raise RuntimeError("Подготовка Debian не завершена, см. provision.log")
        return hashlib.sha256(binary).hexdigest()
    finally:
        guest(args.target, "rm", "-rf", "--", work, timeout=8, check=False)


def proxy_result(target):
    return text(shell(target, "sudo -n -H -u reminder-pilot bash -s <<'CHECK'\n"
                     + PROXY_CHECK + "\nCHECK\n", timeout=40))


def probes(target, mode, targets):
    runner = ["sudo", "-n"]
    if mode == "guest":
        runner += ["-H", "-u", WORKER]
    result = guest(target, *runner, "python3", "-", mode, json.dumps(targets),
                   data=PROBE.encode(), timeout=45)
    return json.loads(text(result))


def pf_block_hits(uid):
    info = text(command(["sudo", "-n", "/sbin/pfctl", "-s", "info"]))
    main = text(command(["sudo", "-n", "/sbin/pfctl", "-sr"]))
    if not re.search(r"^Status:\s+Enabled", info, re.M) or 'anchor "reminder-pilot"' not in main:
        raise RuntimeError("PF выключен или anchor reminder-pilot не подключён")
    rules = text(command(["sudo", "-n", "/sbin/pfctl", "-a", "reminder-pilot", "-vvs", "rules"]))
    packet_counts = []
    for block in re.split(r"(?m)^(?=@?[0-9]*[ \t]*block\b)", rules):
        if not re.search(rf"\buser\s*(?:=\s*)?(?:{uid}|{USER})\b", block):
            continue
        if not re.search(r"(?m)^@?\d*\s*block\b", block):
            continue
        matches = re.findall(r"Packets:\s*(\d+)", block)
        packet_counts.extend(map(int, matches))
    if not packet_counts:
        raise RuntimeError("У активного PF нет счётчиков блокировки для UID Lima")
    return sum(packet_counts)


def outcome(records):
    failures = [label for label, state, _ in records if state != "blocked"]
    if failures:
        raise RuntimeError(f"Обнаружен прямой доступ: {', '.join(failures)}")
    return ", ".join(label for label, _, _ in records)


def run_pipeline(args, run_dir, report):
    uid = text(command(["id", "-u", USER]))
    if uid == "0" or uid == str(os.getuid()):
        raise RuntimeError("Lima должен работать от отдельного непривилегированного пользователя")
    try:
        pf_block_hits(uid)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, RuntimeError) else "не удалось прочитать активные правила"
        report.append(f"- **Mac PF** Профиль не подтверждён: {detail}.")
    else:
        report.append("- **Mac PF** Anchor подключён, счётчик блокировки UID доступен. Эффективность проверяется отдельно.")
    if not args.verify_only:
        ensure_vm(args.target, args.ssh_port)
    vm_status(args.target, args.ssh_port, uid)
    os_version = text(shell(args.target, GUEST_AUDIT, str(run_dir / "host-marker")))
    report.append(f"- **PASS** VM {args.target}, {os_version}, UID на Mac {uid}, SSH {args.ssh_port}.")
    report.append("- **PASS** Нет общей папки Mac и проброса SSH-агента.")
    if not args.verify_only:
        codex_sha = prepare(args, run_dir)
        report.append(f"- **PASS** Подготовлен Codex ARM64. SHA-256 бинарника: `{codex_sha}`.")

    for _ in range(10):
        try:
            guest(args.target, "systemctl", "is-active", "--quiet", "reminder-pilot-firewall.service")
            break
        except subprocess.CalledProcessError:
            time.sleep(1)
    else:
        raise RuntimeError("Гостевой firewall не активен")
    status = shell(args.target, """
set -eu
for package in "$@"; do
    if [ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]; then
        printf 'Отсутствует пакет: %s\n' "$package" >&2
        exit 1
    fi
done
sudo -n -H -u reminder-pilot test -w /home/reminder-pilot
if sudo -n -H -u reminder-pilot sudo -n true 2>/dev/null; then exit 1; fi
sudo -n -H -u reminder-pilot codex --version
sudo -n /opt/reminder-pilot/venv/bin/python --version
sudo -n /opt/reminder-pilot/venv/bin/python -m pip check
sudo -n /opt/reminder-pilot/venv/bin/python -m pip --disable-pip-version-check install \
  --dry-run --no-index -r /opt/reminder-pilot/requirements.txt >/dev/null
expected=$(sha256sum /opt/reminder-pilot/requirements.txt | cut -d ' ' -f1)
test "$expected" = "$(cat /opt/reminder-pilot/venv/.requirements.sha256)"
""", *PACKAGES)
    report.append(f"- **PASS** Комплектность Debian: {', '.join(PACKAGES)}. requirements.txt совпадает с установленным venv.")
    report.append(f"- **PASS** Рабочий пользователь без sudo. {text(status).replace(chr(10), ' · ')}.")
    authorized = guest(
        args.target, "sudo", "-n", "-H", "-u", WORKER, "codex", "login", "status", check=False,
    ).returncode == 0
    report.append("- **Codex** Авторизация: " + ("есть." if authorized else "не подтверждена, проверьте вход вручную."))
    report.append(f"- **PASS** Squid из VM. {proxy_result(args.target).replace(chr(10), ' · ')}.")

    with socket.socket() as sentinel:
        sentinel.bind(("127.0.0.1", 0))
        sentinel.listen()
        targets = [
            ("Интернет IPv4", "1.1.1.1", 443, "tcp"),
            ("другой порт Mac", "192.168.5.2", sentinel.getsockname()[1], "tcp"),
            ("DNS публичный", "1.1.1.1", 53, "dns"),
            ("DNS шлюза Lima по UDP", "192.168.5.2", 53, "dns"),
            ("Порт DNS шлюза Lima по TCP", "192.168.5.2", 53, "tcp"),
            ("Резолвер Lima по UDP", "192.168.5.3", 53, "dns"),
            ("Порт резолвера Lima по TCP", "192.168.5.3", 53, "tcp"),
            *args.deny_endpoint,
        ]
        route = guest(args.target, "ip", "-6", "route", "show", "default")
        if text(route):
            targets.append(("Интернет IPv6", "2606:4700:4700::1111", 443, "tcp"))
        else:
            report.append("- **Н/Д** IPv6: у VM нет внешнего маршрута.")
        report.append(f"- **PASS** nftables блокирует: {outcome(probes(args.target, 'guest', targets))}.")
        isolated = guest(args.target, "sudo", "-n", "unshare", "--net", "--", "sudo", "-n",
              "-H", "-u", WORKER, "python3", "-", "guest",
              json.dumps([["Squid в namespace тестов", "192.168.5.2", 3128, "tcp"]]),
              data=PROBE.encode())
        outcome(json.loads(text(isolated)))
        report.append("- **PASS** У сетевого пространства тестов нет доступа к Squid.")
        if not args.verify_only:
            guest(args.target, "sudo", "-n", "systemctl", "stop", "reminder-pilot-bootstrap-rollback.timer",
                  check=False)
            guest(args.target, "sudo", "-n", "systemctl", "enable", "reminder-pilot-firewall.service")
        guest(args.target, "systemctl", "is-enabled", "--quiet", "reminder-pilot-firewall.service")
        guest(args.target, "systemctl", "is-active", "--quiet", "reminder-pilot-firewall.service")
        report.append("- **PASS** Гостевой firewall nftables активен и включён при старте.")
        if args.prepare_only:
            report.append("- **Н/Д** PF: включите профиль на Mac и запустите --verify-only.")
            return True
        before = pf_block_hits(uid)
        control = ("Squid, контроль", "192.168.5.2", 3128, "tcp")
        control_result, *validation = probes(args.target, "host", [control, *targets])
        after = pf_block_hits(uid)
        if control_result[1] != "reachable":
            raise RuntimeError("Контрольное соединение с Squid в проверке PF не прошло")
        for label, state, detail in validation:
            result = "доступен" if state == "reachable" else "нет ответа или соединения"
            report.append(f"- **Проба PF** {label}: {result} ({detail}).")
        report.append(f"- **Проба PF** Изменение счётчика блокировки: {after - before}.")
        passed = outcome(validation)
        if after <= before:
            raise RuntimeError("Пробы завершились без подключения, но счётчик блокировки PF не вырос")
        report.append(f"- **PASS** PF при проверке в обход гостевого фильтра блокирует: {passed}.")
    if args.codex_smoke:
        if not authorized:
            raise RuntimeError("Для пробы модели сначала авторизуйте Codex в этой VM")
        response = guest(
            args.target, "sudo", "-n", "-H", "-u", WORKER, "codex", "-a", "never",
            "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
            "--skip-git-repo-check", "-C", "/home/reminder-pilot",
            "Ответь ровно PILOT_OK. Не меняй файлы.", data=b"", timeout=90, check=False,
        )
        if response.returncode or text(response).splitlines()[-1:] != ["PILOT_OK"]:
            raise RuntimeError("Проба модели не вернула PILOT_OK")
        report.append("- **PASS** Авторизованный Codex вернул PILOT_OK.")
    else:
        report.append("- **Вручную** Авторизация Codex и проба модели через --codex-smoke.")
    missing = {"test", "prod"} - {label for label, *_ in args.deny_endpoint}
    if missing:
        report.append(f"- **Н/Д** Нет проверочных адресов: {', '.join(sorted(missing))}. Укажите --deny-endpoint.")
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-archive", type=Path, help="явно выбрать архив Codex ARM64")
    parser.add_argument("--requirements-ref", default="origin/dev", help="доверенная Git-ссылка с requirements.txt")
    parser.add_argument("--target", default="reminder-pilot-base", help="VM пользователя lima-pilot")
    parser.add_argument("--ssh-port", type=int, default=61920)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-only", action="store_true", help="только проверить уже подготовленную VM")
    mode.add_argument("--prepare-only", action="store_true", help="подготовить и проверить гостя до включения PF")
    parser.add_argument("--deny-endpoint", action="append", type=endpoint, default=[])
    parser.add_argument("--codex-smoke", action="store_true", help="проверить модель после ручного входа")
    args = parser.parse_args()
    if not args.verify_only and not os.getenv("REMINDER_BOT_REPOSITORY"):
        parser.error("Укажите путь к рабочей копии приложения в REMINDER_BOT_REPOSITORY")
    if args.codex_smoke and not args.verify_only:
        parser.error("--codex-smoke используется только с --verify-only")
    if sys.platform != "darwin" or os.geteuid() == 0:
        parser.error("Запустите на Mac из сессии администратора без sudo перед скриптом. Сначала sudo -v.")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", args.target):
        parser.error("Недопустимое имя Lima VM")
    if not 1024 <= args.ssh_port <= 65535 or args.ssh_port == 3128:
        parser.error("Укажите отдельный непривилегированный SSH-порт")
    os.umask(0o077)
    output = INFRA_ROOT / ".tmp/lima-pilot-validation"
    output.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=output))
    (run_dir / "host-marker").write_text("lima isolation probe\n", encoding="utf-8")
    report = [
        "# Проверка изоляции Lima",
        "",
        f"Дата: {datetime.now(ZoneInfo('Europe/Samara')):%Y-%m-%d %H:%M %z}",
        "",
    ]
    try:
        if command(["sudo", "-n", "true"], check=False).returncode:
            raise RuntimeError("Сначала выполните sudo -v в этом терминале.")
        complete = run_pipeline(args, run_dir, report)
        if args.prepare_only:
            report.append("\nИтог: VM подготовлена. Независимая изоляция PF ещё не проверена.")
        else:
            report.append("\nИтог: " + ("сетевые проверки пройдены." if complete else "не все сетевые проверки выполнены."))
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError, ValueError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            (run_dir / "error.log").write_bytes((error.stdout or b"") + (error.stderr or b""))
            report.append(f"- **FAIL** Команда завершилась с кодом {error.returncode}. См. error.log.")
        else:
            report.append(f"- **FAIL** {error}")
        report.append("\nИтог: изоляция не подтверждена.")
        complete = False
    finally:
        path = run_dir / "report.md"
        path.write_text("\n".join(report) + "\n", encoding="utf-8")
        print(f"Отчёт: {path}")
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
