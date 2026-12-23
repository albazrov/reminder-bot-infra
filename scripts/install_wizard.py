"""Мастер установки из подготовленного комплекта reminder-bot-infra."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from urllib.request import urlopen
from urllib.error import HTTPError

if __package__:
    from . import bootstrap_debian as host
else:
    import bootstrap_debian as host

BRANCH = {"test": "test", "prod": "main"}
MODES = {"1": ("test", "prod"), "2": ("test",), "3": ("prod",)}
MENU = """
1  Новый сервер — test и prod
2  Только test
3  Только prod
4  Перенос на новый сервер из финального снимка
5  Восстановление на подготовленном сервере
6  Резервный Raspberry Pi
7  Проверить готовность установленной системы
8  Продолжить прерванную установку
9  Настроить HTTPS и веб-журнал установленного бота
0  Выход"""
STATE = Path.home() / ".reminderbot-installer"
TIMER = "reminderbot-test-deploy.timer"


class Pause(Exception):
    pass


def confirm(question, word="да"):
    if input(f"{question}  [{word} / Enter — остановиться] ").strip() != word:
        raise Pause


def choose(prompt, options):
    while True:
        answer = input(prompt).strip()
        if answer in options:
            return answer
        if not answer or answer == "0":
            raise Pause
        print("Выберите номер из списка.")


def status(unit):
    result = subprocess.run(["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
                            capture_output=True, text=True, timeout=10)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if values.get("LoadState") == "not-found":
        return "absent"
    if result.returncode or values.get("LoadState") != "loaded":
        return "unknown"
    return values.get("ActiveState", "unknown")


def service(env):
    return f"reminderbot-{env}.service"


def check_idle(env, fresh=False):
    for unit in [service(env)] + ([TIMER, "reminderbot-test-deploy.service"] if env == "test" else []):
        state = status(unit)
        if state != "inactive" and not (fresh and state == "absent"):
            raise RuntimeError(f"{unit} — {state}. Проверьте службу перед продолжением.")


def audit():
    print("\nАудит без изменений системы ·", datetime.now().astimezone().isoformat(timespec="seconds"))
    print(platform.system(), platform.machine(), "Python", platform.python_version())
    print("Репозиторий", host.REPOSITORY)
    for path in (host.SERVER_ROOT, host.PROD_ROOT):
        parent = path
        while not parent.exists():
            parent = parent.parent
        print(path, "существует" if path.exists() else "не создан",
              f"· свободно {shutil.disk_usage(parent).free / 2**30:.1f} ГиБ")
    blockers = []
    if not sys.platform.startswith("linux") or not Path("/etc/debian_version").is_file():
        blockers.append("нужен Debian/Ubuntu или Raspberry Pi OS")
    if sys.version_info < (3, 10):
        blockers.append("нужен Python 3.10+")
    if os.geteuid() == 0:
        blockers.append("войдите обычным пользователем с sudo")
    for cmd in ("sudo", "apt-get", "bash", "systemctl", "/usr/bin/python3"):
        if not shutil.which(cmd):
            blockers.append(f"установите {cmd}")
    if sys.platform.startswith("linux") and Path("/proc/meminfo").is_file():
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                print("Доступная RAM", int(line.split()[1]) // 1024, "МиБ")
    if not Path("/run/systemd/system").is_dir():
        blockers.append("нужен работающий systemd")
    elif shutil.which("systemctl"):
        for unit in (service("test"), service("prod"), TIMER,
                     "reminderbot-mirror@test.service", "reminderbot-mirror@prod.service"):
            print(unit, status(unit))
    missing = [c for c in ("git", "curl", "rsync", "tar", "flock") if not shutil.which(c)]
    for package, files in (
        ("fonts-dejavu-core", ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")),
        ("fonts-croscore", ("Arimo-Regular.ttf", "Arimo-Bold.ttf", "Arimo-Italic.ttf", "Arimo-BoldItalic.ttf")),
    ):
        if not all(any(Path("/usr/share/fonts").rglob(name)) for name in files):
            missing.append(package)
    if missing:
        print("Потребуется установка пакетов:", ", ".join(missing))
    if sys.platform.startswith("linux"):
        for domain in ("api.github.com", "github.com", "pypi.org", "api.telegram.org"):
            try:
                with urlopen(f"https://{domain}/", timeout=5) as response:
                    print(domain, "HTTP", response.status)
            except HTTPError as exc:
                print(domain, "HTTP", exc.code)
            except OSError:
                print(domain, "нет прямого HTTPS, проверьте сеть и сертификаты")
    if sys.platform.startswith("linux") and Path("/usr/bin/python3").exists():
        if subprocess.run(["/usr/bin/python3", "-IB", "-c", "import sys; sys.exit(sys.version_info < (3, 10))"]).returncode:
            blockers.append("обновите системный Python до 3.10+")
    if not blockers:
        if (STATE / "session.json").exists():
            print("Есть отчёт предыдущего запуска. Для незавершённого плана выберите 8.")
        if Path("/proc/device-tree/model").is_file() and Path("/proc/device-tree/model").read_bytes().startswith(b"Raspberry Pi "):
            print("Для холодного резерва выберите 6.")
        elif any(status(service(env)) != "absent" for env in BRANCH):
            print("Обнаружены службы бота. Для проверки готовности выберите 7.")
        else:
            print("Для нового сервера выберите 1–3, для переноса из снимка — 4.")
    for issue in blockers:
        print("⚠", issue)
    return not blockers


def check_distinct_bots():
    # Compare only transient digests. Never persist output or forward it to the terminal.
    probe = """
import hashlib, sys
sys.path.insert(0, sys.argv[1])
from bot.config import load_credentials
cfg = load_credentials()
for value in (cfg.bot_token.split(":")[0], cfg.max_bot_token):
    print(hashlib.sha256(value.encode()).hexdigest() if value else "-")
"""
    results = []
    for env in BRANCH:
        project = host.project_path(host.SERVER_ROOT, env)
        result = subprocess.run(["sudo", "-u", host.ACCOUNTS[env], "-H", "--",
                                 project / "venv/bin/python", "-IB", "-c", probe, project],
                                capture_output=True, text=True, check=True, timeout=30)
        values = result.stdout.splitlines()
        if len(values) != 2 or not re.fullmatch("[0-9a-f]{64}", values[0]) or not re.fullmatch(
                r"[0-9a-f]{64}|-", values[1]):
            raise RuntimeError(f"Не удалось сверить учётные записи {env}.")
        results.append(values)
    for channel, first, second in zip(("Telegram", "MAX"), *results):
        if first != "-" and first == second:
            raise RuntimeError(f"{channel} совпадает в test и prod. Укажите разных ботов.")


def identity():
    return [platform.node(), host.REPOSITORY, str(host.SERVER_ROOT), str(host.PROD_ROOT)]


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def load(path):
    data = json.loads(path.read_text())
    if (data["host"] != identity() or data["mode"] not in ("1", "2", "3", "4", "5", "6")
            or data["selection"] not in MODES):
        raise RuntimeError("Другой хост, профиль или сценарий. Проверьте отчёт.")
    return data


class Wizard:
    def __init__(self, path, data):
        self.path = path
        self.data = data

    def record(self, label):
        print(label)
        self.data["events"].append([datetime.now().astimezone().isoformat(timespec="seconds"), label])
        save(self.path, self.data)

    def step(self, label, action):
        confirm(label + "?")
        self.record("Начато · " + label)
        result = action()
        self.record("Выполнено · " + label)
        return result

    def restore(self, env):
        base = host.backup_path(host.project_path(host.SERVER_ROOT, env)) / env
        print("Поместите полный снимок в", base, "с владельцем", host.ACCOUNTS[env])
        name = input("Имя каталога снимка (ГГГГ-ММ-ДДTчч-мм-сс): ").strip()
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}(-[0-9a-f]{6})?", name):
            raise RuntimeError("Проверьте имя снимка.")
        check_idle(env)
        confirm(f"Восстановление {base / name} заменит данные {env}. "
                "Убедитесь, что есть отдельная копия текущих данных.", "ВОССТАНОВИТЬ " + env)
        self.data["restoring"] = env
        self.record(f"Начато восстановление {env} · {name}")
        host.as_environment_user(env, "restore", base / name)
        self.data["restoring"] = None
        self.data["restored"].append(env)
        self.record(f"Восстановлено {env} · {name}")

    def prepare(self, envs):
        for env in envs:
            check_idle(env, fresh=True)
        if not self.data["packages"]:
            self.step("Установить системные пакеты через APT",
                      lambda: host.run("bash", host.SCRIPTS / "prepare_host.sh", "packages"))
            self.data["packages"] = True
            save(self.path, self.data)
        for env in envs:
            sha = host.approved_sha(BRANCH[env])
            if not sha or not re.fullmatch("[0-9a-f]{40}", sha):
                raise RuntimeError(f"Нет подтверждённого CI для {BRANCH[env]}.")
            if self.data["versions"].setdefault(env, sha) != sha:
                raise RuntimeError(f"Версия {env} изменилась. Сверьте подготовленный релиз вручную.")
            print(env, BRANCH[env], sha)
        save(self.path, self.data)
        self.step("Подготовить системные учётные записи, каталоги и службы " + ", ".join(envs),
                  lambda: host.install_system_files(envs))
        for env in envs:
            check_idle(env)
            sha = self.data["versions"][env]
            self.step(f"Подготовить {env} {sha}, venv и зависимости",
                      lambda: host.as_environment_user(env, "prepare", sha))

    def configure(self, env):
        project = host.project_path(host.SERVER_ROOT, env)
        print(f"\n{env} · {project / host.CREDENTIALS[0]}")
        print("Заполните BOT_TOKEN, ADMIN_TG_ID, GROUP_CHAT_ID, YANDEX_PUBLIC_URL. "
              "Сохраните путь резервирования. Для разных ботов нужны разные токены.")
        print("При переносе отдельно перенесите локальные настройки и сертификаты.")
        if choose("1 — открыть nano от пользователя бота, 2 — настройки уже готовы: ", ("1", "2")) == "1":
            if not Path("/usr/bin/nano").is_file():
                raise RuntimeError("Установите nano или заполните файл отдельно через sudoedit.")
            check_idle(env)
            host.run("sudo", "-u", host.ACCOUNTS[env], "-H", "--", "/usr/bin/nano",
                     "-I", project / host.CREDENTIALS[0])
        self.step(f"Проверить настройки {env}", lambda: host.as_environment_user(env, "check"))

    def launch(self, env):
        unit = service(env)
        if status(unit) == "active" and env in self.data["starting"]:
            host.require_stable_service(env, unit)
        else:
            check_idle(env)
            if host.approved_sha(BRANCH[env]) != self.data["versions"][env]:
                raise RuntimeError(f"Релиз {env} изменился или CI не подтверждён.")
            confirm(f"Убедитесь, что прежний бот {env} с этими токенами остановлен. "
                    "Запустить новый экземпляр?", "ЗАПУСТИТЬ " + env)
            other = "prod" if env == "test" else "test"
            if self.data["selection"] == "1" or status(service(other)) != "absent":
                check_distinct_bots()
            self.data["starting"].append(env)
            self.record("Запуск " + env)
            host.start_service(env)
            self.record("Проверена служба " + env)
        print("Служба работает. При выходе она останется запущенной.")
        confirm(f"Проверьте /start в личном чате {env}. Получено ожидаемое меню?")
        if env not in self.data["autostart"]:
            enable = choose("1 — включить автозапуск, 2 — пропустить: ", ("1", "2")) == "1"
            update = enable and env == "test" and choose(
                "1 — включить обновления test, 2 — пропустить: ", ("1", "2")) == "1"
            self.data["autostart"][env] = [enable, update]
            save(self.path, self.data)
        enable, update = self.data["autostart"][env]
        if enable:
            self.step("Включить автозапуск " + env,
                      lambda: host.sudo("/usr/bin/systemctl", "enable", unit))
        if update:
            self.step("Включить таймер обновлений test",
                      lambda: host.sudo("/usr/bin/systemctl", "enable", "--now", TIMER))
        if env == "prod":
            print("Автодеплой main и резервирование USB настройте отдельно по docs/PROD_DEPLOY_DEBIAN.md.")
        self.data["finished"].append(env)
        self.record("Принято /start · " + env)

    def run(self):
        mode = self.data["mode"]
        if mode == "6":
            if __package__:
                from .wizard_pi import setup_pi
            else:
                from wizard_pi import setup_pi
            setup_pi(self.step)
            return
        envs = MODES[self.data["selection"]]
        if self.data["restoring"]:
            raise RuntimeError("Предыдущее восстановление не подтверждено. Проверьте данные "
                               "и журнал вручную. Автоматический повтор запрещён.")
        for env in list(self.data["starting"]):
            if env not in self.data["finished"] and status(service(env)) == "inactive":
                self.data["starting"].remove(env)
        if mode != "5":
            pending = [e for e in envs if e not in self.data["finished"] + self.data["starting"]]
            if pending:
                self.prepare(pending)
        for env in envs:
            if env in self.data["finished"]:
                continue
            if env not in self.data["starting"]:
                check_idle(env)
                if mode != "5":
                    self.configure(env)
                if mode in ("4", "5") and env not in self.data["restored"]:
                    self.restore(env)
        if mode == "5":
            print("Восстановление завершено. Бот остаётся остановленным.")
            return
        for env in envs:
            if env not in self.data["finished"]:
                self.launch(env)


def check_readiness():
    checked = False
    for env in BRANCH:
        unit = service(env)
        before = status(unit)
        if before == "absent":
            continue
        if before not in ("inactive", "active"):
            raise RuntimeError(f"{unit} — {before}. Проверьте состояние службы.")
        confirm(f"Проверить настройки {env} с правами пользователя службы?")
        host.as_environment_user(env, "check")
        after = status(unit)
        if after != before:
            raise RuntimeError(f"{unit} — состояние изменилось с {before} на {after}. Повторите проверку.")
        if after == "active":
            host.require_stable_service(env, unit)
        else:
            print(env, "настроен, служба остановлена.")
        checked = True
    if not checked:
        raise RuntimeError("Службы test и prod на Debian не установлены.")


def interactive(directory):
    mode = choose(MENU + "\nВыбор: ", tuple("0123456789"))
    if mode == "0":
        return
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Для отчётов нужен личный каталог с правами 0700.")
    with (directory / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Мастер уже запущен. Дождитесь окончания операции.") from None
        if mode == "9":
            env = {"1": "test", "2": "prod"}[choose("1 — test, 2 — prod: ", ("1", "2"))]
            if status(service(env)) != "active":
                raise RuntimeError("Сначала запустите выбранного бота.")
            address = input("Публичный IPv4 или DNS-имя без схемы и пути: ").strip()
            if not address or address.startswith("-"):
                raise Pause
            port = choose("Откройте TCP 80 и выбранный HTTPS-порт (443 или 8443): ", ("443", "8443"))
            confirm(f"Настроить {env} на {address}:{port}, установить nginx, snapd и Certbot, "
                    "принять условия Let's Encrypt и перезапустить выбранного бота если в окружении процесса нет нужного URL?",
                    "HTTPS " + env)
            host.sudo("/usr/bin/python3", "-IB", host.SCRIPTS / "install_report_https.py",
                      env, address, "--https-port", port)
            return
        if mode == "7":
            check_readiness()
            return
        path = directory / "session.json"
        if mode == "8":
            data = load(path)
            if data["complete"]:
                print("Установка уже завершена.")
                return
        else:
            selection = mode if mode in MODES else "1"
            if mode in ("4", "5"):
                selection = choose("1 — оба, 2 — test, 3 — prod: ", MODES)
            if path.exists():
                if not load(path)["complete"]:
                    confirm("Начать новый план вместо прерванного? Система останется без изменений до подтверждения шагов.",
                            "НОВЫЙ ПЛАН")
                path.rename(directory / datetime.now().strftime("report-%Y%m%d-%H%M%S-%f.json"))
            data = dict(host=identity(), mode=mode, selection=selection, versions={}, autostart={}, packages=False,
                        events=[], complete=False, finished=[], starting=[], restored=[], restoring=None)
        wizard = Wizard(path, data)
        print("Отчёт:", path)
        wizard.record("План " + data["mode"] + " · " +
                      ("Raspberry Pi" if data["mode"] == "6" else ", ".join(MODES[data["selection"]])))
        try:
            wizard.run()
        except (Exception, KeyboardInterrupt) as exc:
            wizard.record("Прервано · " + type(exc).__name__)
            raise
        data["complete"] = True
        wizard.record("План завершён")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true", help="только диагностика, без sudo и записи отчёта")
    args = parser.parse_args()
    try:
        ready = audit()
        if args.audit:
            return 0 if ready else 1
        if not ready or not sys.stdin.isatty():
            raise RuntimeError("Для установки устраните замечания и используйте интерактивный терминал.")
        os.umask(0o077)
        interactive(STATE)
    except (Pause, EOFError, KeyboardInterrupt):
        print("\nОстановлено. Для HTTPS повторите пункт 9. Для сохранённого плана выберите 8.")
        return 2
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Установка остановлена.", exc if isinstance(exc, RuntimeError) else type(exc).__name__,
              "Для HTTPS повторите пункт 9. Для сохранённого плана выберите 8.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
