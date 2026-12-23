"""Подготовить два остановленных зеркала на новом Raspberry Pi."""
import os
from pathlib import Path
import stat
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
PACKAGE = Path("/usr/local/lib/reminderbot-mirrors-v1")
MIRRORS = Path("/srv/reminderbot-mirrors")
UNITS = Path("/etc/systemd/system")
MODEL = Path("/proc/device-tree/model")
SYSTEMD = Path("/run/systemd/system")
SUDO = Path("/usr/bin/sudo")
TEMPLATES = ("reminderbot-mirror@.service", "reminderbot-mirror-sync@.service",
             "reminderbot-mirror-sync@.timer")
PACKAGES = ("python3-venv", "util-linux", "git", "passwd", "ca-certificates", "fonts-dejavu-core", "fonts-croscore")
ENVS = ("test", "prod")

# Публикуем только полностью записанный файл. link откажет, если имя уже занято.
COPY_FILE = """
import os
import sys
import tempfile

mode, path = sys.argv[1:]
with tempfile.NamedTemporaryFile(dir=os.path.dirname(path)) as output:
    output.write(sys.stdin.buffer.read())
    output.flush()
    os.fchmod(output.fileno(), int(mode, 8))
    os.link(output.name, path)
"""


def existing(path, content=None, mode=0o755):
    if not os.path.lexists(path):
        return False
    info = path.lstat()
    kind = stat.S_ISDIR if content is None else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != mode
            or (content is not None and (info.st_nlink != 1 or info.st_size != len(content)
                                         or path.read_bytes() != content))):
        raise RuntimeError(f"Уже существует другой файл или каталог {path}. Перезапись запрещена.")
    return True


def preflight():
    if (sys.platform != "linux" or not MODEL.is_file()
            or not MODEL.read_bytes().startswith(b"Raspberry Pi ") or not SYSTEMD.is_dir()):
        raise RuntimeError("Выполните этот шаг на самом Raspberry Pi с systemd.")
    if os.geteuid() == 0 or not SUDO.is_file():
        raise RuntimeError("Запустите мастер от обычного пользователя с sudo.")
    if not existing(PACKAGE):
        for path in (MIRRORS, *(UNITS / name for name in TEMPLATES)):
            if os.path.lexists(path):
                raise RuntimeError(f"Уже существует {path}. Мастер не заменяет прежнюю установку.")
    subprocess.run(["/usr/bin/python3", "-I", "-c",
                    "import sys; sys.exit('Нужен Python 3.11+') if sys.version_info < (3, 11) else None"],
                   check=True)
    files = {}
    for name in ("raspberry_mirror.py", "test_release.py", *("systemd/" + n for n in TEMPLATES)):
        path = SCRIPTS / name
        if not path.is_file() or path.resolve() != path:
            raise RuntimeError(f"Проверьте файл сборки {path}")
        files[name] = path.read_bytes()
    for name in TEMPLATES:
        existing(UNITS / name, files["systemd/" + name], 0o644)
    return files


def sudo(*args, **kwargs):
    return subprocess.run([str(SUDO), "--", *args], check=True, **kwargs)


def install(files):
    target = PACKAGE / "scripts"
    for folder in (PACKAGE, target, target / "systemd"):
        if not existing(folder):
            sudo("/usr/bin/mkdir", "-m", "0755", folder)
    for name, content in files.items():
        mode = "0755" if name == "raspberry_mirror.py" else "0644"
        if existing(target / name, content, int(mode, 8)):
            continue
        # Читаем исходники без sudo. Root получает только проверенный набор файлов.
        sudo("/usr/bin/python3", "-I", "-c", COPY_FILE, mode, target / name, input=content)
    controller("install")


def controller(*args):
    sudo("/usr/bin/python3", "-I", PACKAGE / "scripts/raspberry_mirror.py", *args)


def enable_timers():
    timers = []
    for env in ENVS:
        for kind in ("service", "timer"):
            name = f"reminderbot-mirror-sync@{env}.{kind}"
            result = subprocess.run(
                ["/usr/bin/systemctl", "show", "--all", name,
                 "--property=FragmentPath,DropInPaths,NeedDaemonReload"],
                check=True, capture_output=True, text=True,
            )
            state = dict(line.split("=", 1) for line in result.stdout.splitlines())
            if (state.get("FragmentPath") != str(UNITS / f"reminderbot-mirror-sync@.{kind}")
                    or state.get("DropInPaths") != "" or state.get("NeedDaemonReload") != "no"):
                raise RuntimeError(f"Проверьте шаблон и переопределения {name}.")
        timers.append(f"reminderbot-mirror-sync@{env}.timer")
    sudo("/usr/bin/systemctl", "enable", "--now", *timers)


def setup_pi(step):
    files = step("Проверить Raspberry Pi, сборку и совместимость установки", preflight)
    missing = []
    for package in PACKAGES:
        result = subprocess.run(["/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status}", package],
                                capture_output=True, text=True)
        if result.returncode or result.stdout != "installed":
            missing.append(package)
    if missing:
        step("Обновить список пакетов APT", lambda: sudo("/usr/bin/apt-get", "update"))
        step("Установить пакеты " + ", ".join(missing),
             lambda: sudo("/usr/bin/apt-get", "--no-remove", "-y", "install", *missing))
    step(f"Установить контроллер в {PACKAGE} и создать остановленные зеркала test и prod",
         lambda: install(files))
    for env in ENVS:
        step(f"Показать состояние зеркала {env}", lambda env=env: controller("status", env))
    answer = input("Настроить обновление кода test и prod с GitHub каждые 15 минут? [да/Enter — пропустить] ")
    if answer.strip() == "да":
        step("Включить оба таймера обновления кода без запуска ботов", enable_timers)
    print("Боты не запускались. Настройте отдельно данные и регистрацию ботов по docs/RASPBERRY_MIRRORS.md.")
