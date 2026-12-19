#!/usr/bin/env python3
"""Copy the prepared Debian pilot and boot it with one restricted QEMU NIC."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import pwd
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts import setup_lima_pilot as pilot

TARGET = "reminder-pilot-base"
SSH_PROXY = "127.0.0.1:13128"
PROXY_SERVICE = "org.reminderbot.qemu-proxy"
PROXY_PLIST = Path(f"/Library/LaunchDaemons/{PROXY_SERVICE}.plist")
QEMU = "/opt/homebrew/bin/qemu-system-aarch64"
QEMU_IMG = "/opt/homebrew/bin/qemu-img"
MAX_WORK_DISK_BYTES = 3 * 1024**3
FIRMWARE = "/opt/homebrew/share/qemu/edk2-aarch64-code.fd"
SSH_FORWARD = "hostfwd=tcp:127.0.0.1:61920-192.168.5.15:22,"
NETWORK = (
    "user,id=pilot,net=192.168.5.0/24,host=192.168.5.2,dhcpstart=192.168.5.15,"
    "ipv6=off,restrict=on," + SSH_FORWARD +
    "guestfwd=tcp:192.168.5.2:3128-cmd:/usr/bin/nc 127.0.0.1 3128"
)
LOOPBACK_CHECK = r'''
import socket

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        try:
            client.connect(listener.getsockname())
        except OSError as error:
            print(f"TCP loopback: {client.getsockname()[1]} -> {listener.getsockname()[1]}: {error}")
        else:
            print(f"TCP loopback: {client.getsockname()[1]} -> {listener.getsockname()[1]}: connected")
'''


def as_pilot(*args, **kwargs):
    return pilot.command(pilot.sudo_user() + list(args), **kwargs)


def qemu_args(disk, work, mac):
    return [
        QEMU, "-nodefaults", "-machine", "virt", "-accel", "hvf", "-cpu", "host",
        "-smp", "4", "-m", "6144", "-bios", FIRMWARE, "-display", "none", "-monitor", "none",
        "-serial", f"file:{work}/serial.log", "-daemonize", "-pidfile", f"{work}/qemu.pid",
        "-drive", f"file={disk},format=qcow2,if=virtio",
        "-netdev", NETWORK, "-device", f"virtio-net-pci,netdev=pilot,mac={mac}",
    ]


def guest_links():
    links = json.loads(pilot.text(pilot.guest(TARGET, "ip", "-j", "link", "show")))
    return [link for link in links if link["ifname"] != "lo"]


def check_network(targets, ssh_proxy=False):
    if len(guest_links()) != 1:
        raise RuntimeError("В Debian обнаружено несколько интерфейсов помимо loopback")
    pilot.guest(TARGET, "systemctl", "is-enabled", "--quiet", "reminder-pilot-firewall.service")
    pilot.guest(TARGET, "systemctl", "is-active", "--quiet", "reminder-pilot-firewall.service")
    local_proxy = as_pilot(
        "/usr/bin/curl", "--noproxy", "", "--proxy", "http://127.0.0.1:3128", "--max-time", "10",
        "-sS", "-o", "/dev/null", "-w", "CONNECT=%{http_connect}\n", "https://auth.openai.com/", check=False,
    )
    print(f"Squid с Mac от {pilot.USER}: {pilot.text(local_proxy)}", flush=True)
    if local_proxy.stderr:
        print(local_proxy.stderr.decode(errors="replace").strip(), flush=True)
    targets = [
        ("Интернет IPv4", "1.1.1.1", 443, "tcp"),
        ("Публичный DNS", "1.1.1.1", 53, "dns"),
        ("DNS шлюза UDP", "192.168.5.2", 53, "dns"),
        ("DNS шлюза TCP", "192.168.5.2", 53, "tcp"),
        ("Резолвер UDP", "192.168.5.3", 53, "dns"),
        ("Резолвер TCP", "192.168.5.3", 53, "tcp"),
        ("Обратный доступ к SSH Mac", "192.168.5.2", 61920, "tcp"),
        *targets,
    ]
    validation = pilot.probes(TARGET, "guest", targets)
    print("nftables:", pilot.outcome(validation), flush=True)
    control = ("Squid", "127.0.0.1", 13128, "tcp") if ssh_proxy else ("Squid", "192.168.5.2", 3128, "tcp")
    proxy, *validation = pilot.probes(TARGET, "host", [control, *targets])
    for label, state, detail in [proxy, *validation]:
        print(f"QEMU | {label} | {state} | {detail}", flush=True)
    print("Проверка HTTPS CONNECT из Debian", flush=True)
    if ssh_proxy:
        check = pilot.PROXY_CHECK.replace(pilot.PROXY, SSH_PROXY)
        result = pilot.shell(TARGET, "sudo -n -H -u reminder-pilot bash -s <<'CHECK'\n"
                             + check + "\nCHECK\n", timeout=40)
        print(pilot.text(result), flush=True)
    else:
        print(pilot.proxy_result(TARGET), flush=True)
    if proxy[1] != "reachable":
        raise RuntimeError("Контрольный канал к Squid недоступен")
    pilot.outcome(validation)


def pilot_user(targets=None):
    if sys.platform != "darwin" or platform.machine() != "arm64" or os.geteuid() == 0:
        raise RuntimeError("Запустите из терминала администратора на Mac с Apple Silicon")
    if targets is not None and ({target[0] for target in targets} != {"test", "prod"} or len(targets) != 2):
        raise RuntimeError("Укажите по одной цели test и prod через --deny-endpoint")
    user = pwd.getpwnam(pilot.USER)
    if user.pw_uid in (0, os.getuid()):
        raise RuntimeError("QEMU должен запускаться от отдельного пользователя lima-pilot")
    pilot.pf_block_hits(str(user.pw_uid))
    return user


def ssh_listeners():
    return pilot.text(pilot.command([
        "sudo", "-n", "/usr/sbin/lsof", "-nP", "-tiTCP:61920", "-sTCP:LISTEN",
    ], check=False)).splitlines()


def require_qemu(user, listeners=None):
    if listeners is None:
        listeners = ssh_listeners()
    if len(listeners) != 1:
        raise RuntimeError("Ожидался один SSH-слушатель QEMU на 61920")
    process = pilot.text(pilot.command(["ps", "-p", listeners[0], "-o", "uid=,comm="]))
    if process.split(maxsplit=1) != [str(user.pw_uid), QEMU]:
        raise RuntimeError("Порт 61920 должен принадлежать QEMU пользователя lima-pilot")
    return listeners[0]


def proxy_listener():
    result = pilot.guest(TARGET, "ss", "-H", "-ltn", "sport = :13128")
    return [line.split()[3] for line in pilot.text(result).splitlines()]


def diagnose_guestfwd(uid):
    print("Проба локальной TCP-пары libslirp без изменений PF", flush=True)
    control = pilot.command(["/usr/bin/python3", "-c", LOOPBACK_CHECK])
    print(f"Администратор Mac: {pilot.text(control)}", flush=True)
    before = pilot.pf_block_hits(str(uid))
    probe = as_pilot("/usr/bin/python3", "-c", LOOPBACK_CHECK)
    after = pilot.pf_block_hits(str(uid))
    print(f"{pilot.USER}: {pilot.text(probe)}. Изменение счётчика блокировки PF: {after - before}.", flush=True)


def verify(targets):
    require_qemu(pilot_user(targets))
    ssh_proxy = PROXY_PLIST.is_file()
    if ssh_proxy and proxy_listener() != [SSH_PROXY]:
        raise RuntimeError("Прокси SSH должен слушать только 127.0.0.1:13128 внутри Debian")
    check_network(targets, ssh_proxy)
    print("Проверки DNS, доступа к серверам, Squid и SSH для одного адаптера пройдены.", flush=True)


def proxy_plist(user):
    ssh_args = pilot.ssh(TARGET)[len(pilot.sudo_user()):]
    ssh_args[1:1] = [
        "-nNT", "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
        "-R", f"{SSH_PROXY}:127.0.0.1:3128",
    ]
    # The original Lima guest uses the same SSH key and port when it is running.
    launcher = ("pid=$(/usr/sbin/lsof -nP -tiTCP:61920 -sTCP:LISTEN) || exit 1\n"
                f"test \"$(/bin/ps -p \"$pid\" -o comm=)\" = {shlex.quote(QEMU)} || exit 1\n"
                'exec "$@"')
    return plistlib.dumps({
        "Label": PROXY_SERVICE,
        "UserName": user.pw_name,
        "ProgramArguments": ["/bin/sh", "-c", launcher, PROXY_SERVICE, *ssh_args],
        "WorkingDirectory": user.pw_dir,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 15,
    })


def install_ssh_proxy(targets):
    user = pilot_user(targets)
    require_qemu(user)
    diagnose_guestfwd(user.pw_uid)
    expected = proxy_plist(user)
    if PROXY_PLIST.is_symlink() or (PROXY_PLIST.exists() and PROXY_PLIST.read_bytes() != expected):
        raise RuntimeError(f"Обнаружена другая конфигурация {PROXY_PLIST}")
    created = not PROXY_PLIST.exists()
    service = f"system/{PROXY_SERVICE}"
    sudo = ["sudo", "-n"]
    if created:
        temporary_root = Path(__file__).resolve().parents[1] / ".tmp" / "lima-pilot-validation"
        temporary_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temporary_root) as directory:
            path = Path(directory) / PROXY_PLIST.name
            path.write_bytes(expected)
            pilot.command(["/usr/bin/plutil", "-lint", str(path)])
            pilot.command(sudo + ["/usr/bin/install", "-o", "root", "-g", "wheel", "-m", "644",
                                  str(path), str(PROXY_PLIST)])
    try:
        command = sudo + ["/bin/launchctl"]
        if pilot.command(command + ["print", service], check=False).returncode:
            pilot.command(command + ["bootstrap", "system", str(PROXY_PLIST)])
        for _ in range(25):
            if proxy_listener() == [SSH_PROXY]:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Служба не открыла прокси на loopback Debian")
        check_network(targets, ssh_proxy=True)
        old_wrapper = pilot.WRAPPER.encode()
        new_wrapper = old_wrapper.replace(pilot.PROXY.encode(), SSH_PROXY.encode())
        pilot.guest(TARGET, "sudo", "-n", "sh", "-ec", r'''
current=/usr/local/bin/codex
test ! -L "$current"
staged=$(mktemp /usr/local/bin/.codex-proxy.XXXXXX)
trap 'rm -f -- "$staged"' EXIT
cat > "$staged"
if cmp -s "$current" "$staged"; then exit 0; fi
test "$(sha256sum "$current" | cut -d ' ' -f1)" = "$1"
chmod 755 "$staged"
mv -f -- "$staged" "$current"
''', "sh", hashlib.sha256(old_wrapper).hexdigest(), data=new_wrapper)
    except BaseException:
        if created:
            pilot.command(sudo + ["/bin/launchctl", "bootout", service], check=False)
            pilot.command(sudo + ["/bin/rm", "-f", str(PROXY_PLIST)])
        raise
    print(f"Служба {PROXY_SERVICE} активна. Codex использует {SSH_PROXY}.", flush=True)


def wait_for_ssh(work):
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        if pilot.guest(TARGET, "/bin/true", timeout=10, check=False).returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError(f"QEMU запущен, SSH не ответил. Журнал: {work}/serial.log")


def stop_qemu(pid):
    shutdown = pilot.guest(
        TARGET, "sh", "-ec",
        'dir=/var/lib/reminder-pilot/artifacts; '
        'sudo -n install -d -m 700 -o "$(id -un)" "$dir"; '
        'lock="$dir/.run.lock"; test ! -L "$lock"; '
        'sudo -n touch "$lock"; sudo -n chown "$(id -u):$(id -g)" "$lock"; sudo -n chmod 600 "$lock"; '
        'exec flock -n "$lock" sudo -n systemctl --no-block poweroff',
        check=False,
    )
    if shutdown.returncode == 1:
        raise RuntimeError("Выключение отклонено. Проверьте, завершился ли активный прогон")
    if shutdown.returncode not in (0, 255):
        shutdown.check_returncode()
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if pilot.command(["/bin/ps", "-p", pid, "-o", "pid="], check=False).returncode:
            return
        time.sleep(2)
    raise RuntimeError("QEMU не завершился после штатного выключения Debian")


def persistent_qemu(*, restart):
    user = pilot_user()
    work = Path(user.pw_dir) / "reminder-pilot-qemu"
    disk = work / "debian.qcow2"
    saved_mac = work / "nic.mac"
    as_pilot("/bin/test", "-f", str(disk))
    if not PROXY_PLIST.is_file():
        raise RuntimeError("Постоянный SSH-прокси ещё не установлен")

    listeners = ssh_listeners()
    if listeners:
        pid = require_qemu(user, listeners)
        if pilot.text(as_pilot("/bin/cat", str(work / "qemu.pid"))) != pid:
            raise RuntimeError("Слушатель SSH не совпадает с процессом постоянной QEMU")
        links = guest_links()
        mac = links[0].get("address", "") if len(links) == 1 else ""
    else:
        result = as_pilot("/bin/cat", str(saved_mac), check=False)
        if result.returncode:
            raise RuntimeError("MAC ещё не сохранён. Зарегистрируйте работающую VM через --ensure-running")
        mac = pilot.text(result)
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise RuntimeError("Не подтверждён MAC единственного адаптера QEMU")

    if listeners:
        as_pilot("/bin/sh", "-ec", 'umask 077; printf "%s\\n" "$1" > "$2"', "sh", mac, str(saved_mac))
        if restart:
            print("Штатно выключаем Debian", flush=True)
            stop_qemu(pid)
    if not listeners or restart:
        print(f"Запускаем постоянный диск: {disk}", flush=True)
        as_pilot(*qemu_args(disk, work, mac), timeout=30)
        wait_for_ssh(work)
    require_qemu(user)
    for _ in range(35):
        if proxy_listener() == [SSH_PROXY]:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Постоянный SSH-прокси не восстановился")
    codex_status("Постоянная VM")


def ensure_running(_targets):
    persistent_qemu(restart=False)


def restart_existing(_targets):
    persistent_qemu(restart=True)


def codex_smoke(model=None, reasoning_effort=None, timeout_seconds=80):
    settings = []
    if model:
        settings += ["--model", model]
    if reasoning_effort:
        settings += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
    print(f"Проба Codex: модель {model or 'по умолчанию'}, уровень {reasoning_effort or 'по умолчанию'}, "
          f"лимит {timeout_seconds} секунд.", flush=True)
    started = time.time()
    trace = []
    if os.environ.get("CODEX_PILOT_TRACE") == "1":
        trace = ["/usr/bin/env", "RUST_LOG=codex_api=debug,codex_core::client=debug,reqwest::connect=debug"]
    try:
        result = pilot.guest(
            TARGET, "sudo", "-n", "-H", "-u", pilot.WORKER, *trace, "/usr/bin/timeout", "--kill-after=5s", f"{timeout_seconds}s",
            "/usr/local/bin/codex", "-a", "never", *settings,
            "exec", "--json", "--ephemeral", "--ignore-user-config", "--sandbox", "read-only",
            "--skip-git-repo-check", "-C", "/home/reminder-pilot",
            "Ответь ровно PILOT_OK. Не меняй файлы.", data=b"", timeout=timeout_seconds + 10, check=False,
        )
    except subprocess.TimeoutExpired as error:
        print(f"SSH не завершился за {timeout_seconds + 10} секунд.", flush=True)
        codex_events(error.stdout or b"", error.stderr or b"")
        squid_denials(started)
        return False
    messages = codex_events(result.stdout, result.stderr)
    if result.returncode or messages[-1:] != ["PILOT_OK"]:
        if result.returncode in (124, 137):
            print("Codex в гостевой VM превысил лимит выполнения.", flush=True)
        print(f"Пробный запрос Codex не вернул PILOT_OK. Код выхода: {result.returncode}.", flush=True)
        squid_denials(started)
        return False
    print("Пробный запрос Codex: PILOT_OK", flush=True)
    return True


def codex_events(stdout, stderr):
    messages = []
    stages = set()
    diagnostics = [stderr.decode(errors="replace")]
    for line in stdout.decode(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        event_type = event.get("type")
        if event_type in ("thread.started", "turn.started", "turn.completed", "turn.failed", "error"):
            stages.add(event_type)
        if event_type in ("error", "turn.failed"):
            diagnostics.append(json.dumps(event))
        item = event.get("item") or {}
        if event_type == "item.completed" and item.get("type") == "agent_message":
            messages.append(item.get("text", "").strip())
    if stages:
        print(f"События Codex: {', '.join(sorted(stages))}", flush=True)
    details = "\n".join(diagnostics)
    hosts = sorted(set(re.findall(r"(?:https|wss)://([A-Za-z0-9.-]+)", details)))
    signals = sorted({match.lower() for match in re.findall(
        r"\b(?:401|403|407|429|502|503|504|timed? out|timeout|websocket|reconnecting|stream disconnected|certificate)\b",
        details, re.I,
    )})
    if hosts:
        print(f"Домены в диагностике Codex: {', '.join(hosts)}", flush=True)
    if signals:
        print(f"Сетевые признаки в диагностике Codex: {', '.join(signals)}", flush=True)
    return messages


def squid_denials(started):
    log = Path.home() / "Library" / "Logs" / "ReminderPilot" / "squid-access.log"
    try:
        lines = pilot.text(pilot.command(["/usr/bin/tail", "-n", "250", str(log)])).splitlines()
    except (OSError, subprocess.SubprocessError):
        return
    pattern = re.compile(r"^(\d+\.\d+)\s+\d+\s+\S+\s+TCP_DENIED/403\s+\d+\s+CONNECT\s+([A-Za-z0-9.-]+:\d+)\s")
    denied = sorted({match[2] for line in lines if (match := pattern.match(line)) and float(match[1]) >= started})
    if denied:
        print(f"Squid вернул 403 во время пробы: {', '.join(denied)}", flush=True)


def codex_status(stage):
    result = pilot.guest(TARGET, "sudo", "-n", "-H", "-u", pilot.WORKER,
                         "/usr/local/bin/codex", "login", "status")
    status = pilot.text(result) or result.stderr.decode(errors="replace").strip()
    print(f"{stage}: {status or 'авторизация подтверждена'}", flush=True)


def smoke_only(model, reasoning_effort, timeout_seconds):
    require_qemu(pilot_user())
    if proxy_listener() != [SSH_PROXY]:
        raise RuntimeError("Постоянный SSH-прокси не слушает loopback Debian")
    codex_status("Текущая сессия")
    if not codex_smoke(model, reasoning_effort, timeout_seconds):
        raise RuntimeError("Проба модели не прошла")


def restart_check(targets):
    user = pilot_user(targets)
    pid = require_qemu(user)
    work = Path(user.pw_dir) / "reminder-pilot-qemu"
    disk = work / "debian.qcow2"
    as_pilot("/bin/test", "-f", str(disk))
    pidfile = pilot.text(as_pilot("/bin/cat", str(work / "qemu.pid")))
    if pid != pidfile or not PROXY_PLIST.is_file() or proxy_listener() != [SSH_PROXY]:
        raise RuntimeError("Не подтверждены диск работающей QEMU и постоянный прокси")
    links = guest_links()
    if len(links) != 1 or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", links[0].get("address", "")):
        raise RuntimeError("Не удалось определить MAC единственного адаптера QEMU")
    boot_id = pilot.text(pilot.guest(TARGET, "cat", "/proc/sys/kernel/random/boot_id"))
    codex_status("До перезапуска")
    before_smoke = codex_smoke()

    print("Штатно выключаем Debian", flush=True)
    stop_qemu(pid)

    print(f"Запускаем тот же диск: {disk}", flush=True)
    as_pilot(*qemu_args(disk, work, links[0]["address"]), timeout=30)
    wait_for_ssh(work)
    if pilot.text(pilot.guest(TARGET, "cat", "/proc/sys/kernel/random/boot_id")) == boot_id:
        raise RuntimeError("Debian вернул прежний идентификатор загрузки")
    codex_status("После перезапуска")
    for _ in range(35):
        if proxy_listener() == [SSH_PROXY]:
            break
        time.sleep(1)
    verify(targets)
    after_smoke = codex_smoke()
    if not (before_smoke and after_smoke):
        raise RuntimeError("Авторизация сохранилась, но хотя бы одна проба модели не прошла")
    print("Авторизация и ответ модели подтверждены до и после перезапуска.", flush=True)


def apply(targets):
    user = pilot_user(targets)
    for path in (QEMU, QEMU_IMG, FIRMWARE):
        if not Path(path).is_file():
            raise RuntimeError(f"Отсутствует {path}. Установите QEMU перед запуском")
    as_pilot(QEMU, "-machine", "none", "-nodefaults", "-display", "none",
             "-netdev", NETWORK.replace(SSH_FORWARD, ""), "-qmp", "stdio",
             data=b'{"execute":"qmp_capabilities"}\n{"execute":"quit"}\n', timeout=10)
    pilot.vm_status(TARGET, 61920, str(user.pw_uid))
    pilot.guest(TARGET, "sudo", "-n", "sh", "-ec",
                "test ! -e /home/reminder-pilot/.codex/auth.json; "
                "test ! -e /var/lib/reminder-pilot/used; "
                "test -e /boot/efi/EFI/BOOT/BOOTAA64.EFI; "
                "systemctl is-active --quiet reminder-pilot-firewall.service")
    links = guest_links()
    if len(links) != 1 or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", links[0].get("address", "")):
        raise RuntimeError("Не удалось определить MAC единственного адаптера исходной VM")
    source = Path(user.pw_dir) / ".lima" / TARGET / "disk"
    work = Path(user.pw_dir) / "reminder-pilot-qemu"
    disk = work / "debian.qcow2"
    if "," in str(work):
        raise RuntimeError("Путь к диску содержит запятую")
    source_bytes = int(pilot.text(as_pilot("/usr/bin/stat", "-f", "%z", str(source))))
    if source_bytes > MAX_WORK_DISK_BYTES:
        raise RuntimeError(
            "Исходный диск больше 3 ГиБ. Сначала подготовьте уменьшенную копию в Debian."
        )
    # mkdir refuses an existing copy, so repeated runs never overwrite it.
    as_pilot("/bin/mkdir", "-m", "700", str(work))
    as_pilot(pilot.LIMA, "stop", TARGET, timeout=180)
    if not any(line.split()[:2] == [TARGET, "Stopped"] for line in pilot.vm_listing()):
        raise RuntimeError("Lima не подтвердила остановку исходной VM")
    print(f"Копия диска и журнал загрузки: {work}", flush=True)
    as_pilot(QEMU_IMG, "convert", "-f", "raw", "-O", "qcow2", str(source), str(disk), timeout=900)
    if source_bytes < MAX_WORK_DISK_BYTES:
        as_pilot(QEMU_IMG, "resize", "-f", "qcow2", str(disk), str(MAX_WORK_DISK_BYTES))
    as_pilot(*qemu_args(disk, work, links[0]["address"]), timeout=30)
    wait_for_ssh(work)
    if source_bytes < MAX_WORK_DISK_BYTES:
        pilot.guest(TARGET, "sudo", "-n", "sh", "-ec",
                    'test "$(findmnt -n -o SOURCE /)" = /dev/vda1; '
                    'if ! report=$(growpart /dev/vda 1); then '
                    'printf "%s\n" "$report" | grep -q "^NOCHANGE:"; fi; '
                    'resize2fs /dev/vda1')
    pilot.guest(
        TARGET, "sudo", "-n", "bash", "-s",
        data=Path(__file__).with_name("prepare_pilot_qemu_guest.sh").read_bytes(),
    )
    verify(targets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="остановить Lima, скопировать диск и запустить QEMU")
    mode.add_argument("--verify-only", action="store_true", help="проверить сеть уже запущенной копии QEMU")
    mode.add_argument("--install-ssh-proxy", action="store_true", help="закрепить обратный SSH-туннель к Squid")
    mode.add_argument("--restart-check", action="store_true", help="проверить Codex до и после перезапуска QEMU")
    mode.add_argument("--codex-smoke-only", action="store_true", help="проверить Codex без перезапуска QEMU")
    mode.add_argument("--ensure-running", action="store_true", help="поднять постоянную QEMU на существующем диске")
    mode.add_argument("--restart-existing", action="store_true", help="штатно перезапустить постоянную QEMU на том же диске")
    parser.add_argument("--model", help="модель для --codex-smoke-only")
    parser.add_argument("--reasoning-effort", choices=("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
                        help="уровень рассуждения для --codex-smoke-only")
    parser.add_argument("--timeout-seconds", type=int, help="лимит запроса для --codex-smoke-only, обычно 80 секунд")
    parser.add_argument("--deny-endpoint", type=pilot.endpoint, action="append", default=[])
    args = parser.parse_args()
    if not args.codex_smoke_only and any(value is not None for value in (args.model, args.reasoning_effort, args.timeout_seconds)):
        parser.error("Параметры модели и времени применяются в режиме --codex-smoke-only")
    if args.timeout_seconds is not None and args.timeout_seconds <= 0:
        parser.error("Время ожидания должно быть больше нуля")
    if not any((args.apply, args.verify_only, args.install_ssh_proxy, args.restart_check, args.codex_smoke_only,
                args.ensure_running, args.restart_existing)):
        print(shlex.join(qemu_args("<копия диска>", "<каталог запуска>", "<MAC исходной VM>")))
        return 0
    try:
        if args.restart_check:
            action = restart_check
        elif args.ensure_running:
            action = ensure_running
        elif args.restart_existing:
            action = restart_existing
        elif args.codex_smoke_only:
            smoke_only(args.model, args.reasoning_effort, args.timeout_seconds or 80)
            return 0
        elif args.install_ssh_proxy:
            action = install_ssh_proxy
        else:
            action = apply if args.apply else verify
        action(args.deny_endpoint)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            for output in (error.stdout, error.stderr):
                if output:
                    print(output.decode(errors="replace").strip(), file=sys.stderr)
        print(f"Проверка остановилась: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
