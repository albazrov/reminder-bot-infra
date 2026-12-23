#!/usr/bin/env python3
"""Подготовить раздельные test и prod на новом Debian/Ubuntu."""

import argparse
import fcntl
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __package__:
    from .test_release import approved_sha
else:
    from test_release import approved_sha

SCRIPTS = Path(__file__).resolve().parent
SERVER_ROOT = Path("/srv/reminder_bot")
PROD_ROOT = Path("/srv/reminderbot-production")
ACCOUNTS = {"test": "reminderbot", "prod": "reminderbot-prod"}
LIBRARY = Path("/usr/local/lib/reminderbot")
REPOSITORY = "https://github.com/albazrov/reminder_bot.git"
CREDENTIALS = ("reminder_bot_credentials.env", "credentials.env")
TEMPLATES = ("reminder_bot_templates.json", "templates.json")
HOST_FILES = (
    *CREDENTIALS, *TEMPLATES, "webapp_config.json", "reminder_bot_webapp_config.json",
    "schedule_config.json", "reminder_bot_schedule_config.json", ".env", ".runtime", "venv", ".venv",
)
BOOTSTRAP_ASSETS = (
    "prune_test_releases.py",
    "bootstrap_debian.py", "prepare_host.sh", "deploy_test.sh", "test_release.py", "refresh_test_debian.sh", "prepare_test_start.py",
)
UNITS = (
    "reminderbot-test.service", "reminderbot-prod.service",
    "reminderbot-test-deploy.service", "reminderbot-test-deploy.timer",
)
DEFAULT_TEMPLATES = {
    "general": "График на {sunday_date}\nОтветственный: {tg_responsible}\n"
               "Ведущий: {tg_leader}\nПроповедник: {tg_preacher}",
    "roles": {
        "Ответственный": "{name}, вы ответственный на {sunday_date}.",
        "Ведущий": "{name}, вы ведущий на {sunday_date}.",
        "Проповедник": "{name}, вы проповедуете {sunday_date}.",
    },
}


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def project_path(root, environment):
    if root == SERVER_ROOT and environment == "prod":
        return PROD_ROOT / "prod"
    return root / environment


def service_runtime(environment):
    if environment == "prod":
        return PROD_ROOT / "state"
    return Path("/run/reminderbot-test")


def require_service_user(root, environment):
    if os.geteuid() == 0:
        raise RuntimeError("Запустите подготовку от обычного пользователя")
    project = project_path(root, environment)
    if root == SERVER_ROOT:
        if pwd.getpwuid(os.geteuid()).pw_name != ACCOUNTS[environment]:
            raise RuntimeError(f"Используйте системного пользователя {ACCOUNTS[environment]}")
        if project.parent.stat().st_uid != 0 or project.parent.stat().st_mode & 0o022:
            raise RuntimeError(f"Родительский каталог должен принадлежать root: {root}")
    private_directory(project)
    return project


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError(f"Ожидается приватный каталог пользователя: {path}")


def credentials_file(project):
    for name in CREDENTIALS:
        path = project / name
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise RuntimeError(f"Настройте права 600 на обычный файл: {path}")
            return path
    return None


def write_once(path, text):
    with path.open("x", encoding="utf-8") as file:
        file.write(text)


def backup_path(project):
    if project == PROD_ROOT / "prod":
        return PROD_ROOT / "backup/snapshots"
    return project / ".runtime" / "backups"


def seed_local_settings(project):
    if credentials_file(project) is None:
        retention = ""
        if project == PROD_ROOT / "prod":
            retention = (
                "# После проверки отдельного архива USB можно включить лимит.\n"
                "# REMINDER_BOT_PROD_BACKUP_KEEP=2\n"
            )
        write_once(
            project / CREDENTIALS[0],
            "BOT_TOKEN=\nADMIN_TG_ID=\nGROUP_CHAT_ID=\nYANDEX_PUBLIC_URL=\n"
            f"REMINDER_BOT_BACKUP_DIR={backup_path(project)}\n{retention}",
        )
    if not any((project / name).exists() or (project / name).is_symlink() for name in TEMPLATES):
        write_once(project / TEMPLATES[0], json.dumps(DEFAULT_TEMPLATES, ensure_ascii=False) + "\n")


def download_release(environment, sha, destination):
    branch = "test" if environment == "test" else "main"
    if environment == "test" and approved_sha() != sha:
        raise RuntimeError("Требуется текущий SHA защищённой test с успешным push-CI")
    with tempfile.TemporaryDirectory(prefix=".release-git-", dir=destination.parent) as temp:
        run("git", "init", "--bare", "-q", temp)
        run("git", "-C", temp, "fetch", "-q", "--depth=1", REPOSITORY, f"refs/heads/{branch}")
        fetched = run("git", "-C", temp, "rev-parse", "FETCH_HEAD", capture_output=True, text=True)
        if fetched.stdout.strip() != sha:
            raise RuntimeError(f"SHA не совпадает с текущей веткой {branch}")
        archive = Path(temp) / "release.tar"
        run("git", "-C", temp, "archive", "-o", archive, sha)
        run("tar", "-xf", archive, "-C", destination)


def sha_argument(value):
    if re.fullmatch(r"[a-f0-9]{40}", value) is None:
        raise argparse.ArgumentTypeError("Укажите полный SHA из 40 строчных шестнадцатеричных символов")
    return value


def prepare(root, environment, sha):
    if re.fullmatch(r"[a-f0-9]{40}", sha) is None:
        raise RuntimeError("Укажите полный SHA из 40 строчных шестнадцатеричных символов")

    project = require_service_user(root, environment)
    runtime = project / ".runtime"
    private_directory(runtime)
    descriptor = os.open(runtime / "bootstrap.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as locked:
        info = os.fstat(locked.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise RuntimeError("Небезопасный файл блокировки подготовки")
        fcntl.flock(locked, fcntl.LOCK_EX)
        marker = runtime / "bootstrap-sha"
        source = runtime / "bootstrap-source"
        if marker.is_symlink() or source.is_symlink():
            raise RuntimeError("Обнаружена ссылка в состоянии подготовки")
        if not marker.exists():
            if any(path != runtime for path in project.iterdir()):
                raise RuntimeError(f"Каталог уже содержит работающий или чужой экземпляр: {project}")
            if not source.exists():
                with tempfile.TemporaryDirectory(prefix=".release-", dir=runtime) as temp:
                    staged = Path(temp) / "source"
                    staged.mkdir()
                    download_release(environment, sha, staged)
                    if any((staged / name).exists() or (staged / name).is_symlink()
                           for name in HOST_FILES):
                        raise RuntimeError("Релиз содержит локальные настройки или состояние")
                    write_once(staged / ".bootstrap-source-sha", sha + "\n")
                    staged.rename(source)
            if (source / ".bootstrap-source-sha").read_text(encoding="ascii").strip() != sha:
                raise RuntimeError("Подготовлен другой SHA, проверьте каталог bootstrap-source")
            write_once(marker, sha + "\n")
        if marker.read_text(encoding="ascii").strip() != sha:
            raise RuntimeError(f"Экземпляр подготовлен из другого SHA: {project}")

        ready = runtime / "bootstrap-ready"
        if ready.is_symlink() or (ready.exists() and ready.read_text(encoding="ascii").strip() != sha):
            raise RuntimeError("Маркер подготовки повреждён")
        if not ready.exists():
            run("rsync", "-rlt", "--exclude=/.bootstrap-source-sha", "--", f"{source}/", f"{project}/")
            seed_local_settings(project)
            backup = backup_path(project)
            private_directory(backup)
            private_directory(backup / environment)
            venv = project / "venv"
            if venv.is_symlink():
                raise RuntimeError("Прерванная подготовка обнаружила ссылку вместо venv")
            run(sys.executable, "-m", "venv", venv)
            python = venv / "bin/python"
            run(python, "-m", "pip", "--disable-pip-version-check", "install", "-r", project / "requirements.txt")
            run(python, "-m", "pip", "check")
            write_once(ready, sha + "\n")
        if source.is_dir():
            shutil.rmtree(source)
        print(f"{environment}: подготовлен {project}, исходный SHA {sha}", flush=True)


def sudo(*command):
    run("sudo", "--", *command)


def install_once(source, destination, mode):
    if destination.exists() or destination.is_symlink():
        info = destination.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != int(mode, 8)
                or source.read_bytes() != destination.read_bytes()):
            raise RuntimeError(f"Уже установлен другой файл, сравните вручную: {destination}")
        return
    sudo("/usr/bin/install", "-m", mode, "--", source, destination)


def install_directory(path, owner, mode):
    # Родитель prod закрыт для оператора. Проверять каталог нужно с теми же
    # правами, с которыми будет выполнена установка.
    probe = subprocess.run(["sudo", "--", "/usr/bin/test", "-e", path], check=False)
    if probe.returncode not in (0, 1):
        raise RuntimeError(f"Не удалось проверить каталог: {path}")
    if probe.returncode == 0:
        details = run("sudo", "--", "/usr/bin/stat", "-c", "%f %u %g", "--", path,
                      capture_output=True, text=True).stdout.split()
        bits = int(details[0], 16)
        if (not stat.S_ISDIR(bits) or int(details[1]) != owner.pw_uid
                or int(details[2]) != owner.pw_gid or stat.S_IMODE(bits) != int(mode, 8)):
            raise RuntimeError(f"Существующий каталог имеет другого владельца или режим: {path}")
        return
    link = subprocess.run(["sudo", "--", "/usr/bin/test", "-L", path], check=False)
    if link.returncode != 1:
        raise RuntimeError(f"Проверьте ссылку или доступ к каталогу: {path}")
    sudo("/usr/bin/install", "-d", "-m", mode, "-o", owner.pw_name, "-g", str(owner.pw_gid), path)


def install_system_files(environments=("test", "prod")):
    if not environments or not set(environments) <= ACCOUNTS.keys():
        raise ValueError("Выберите test или prod")
    units = [name for name in UNITS if any(name.startswith(f"reminderbot-{env}") for env in environments)]
    sources = [SCRIPTS / name for name in BOOTSTRAP_ASSETS]
    sources += [SCRIPTS / "systemd" / name for name in units]
    for source in sources:
        if source.is_symlink() or not source.is_file():
            raise RuntimeError(f"В комплекте отсутствует обычный файл: {source}")
    root = pwd.getpwnam("root")
    if "test" in environments:
        install_directory(SERVER_ROOT, root, "755")
    install_directory(LIBRARY, root, "755")
    for environment in environments:
        name = ACCOUNTS[environment]
        project = project_path(SERVER_ROOT, environment)
        home = Path("/var/lib/reminderbot-prod") if environment == "prod" else project
        try:
            account = pwd.getpwnam(name)
        except KeyError:
            sudo("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                 "--home-dir", home, "--shell", "/usr/sbin/nologin", name)
            account = pwd.getpwnam(name)
        if account.pw_uid == 0 or Path(account.pw_dir) != home or account.pw_shell != "/usr/sbin/nologin":
            raise RuntimeError(f"Проверьте системную учётную запись {name}")
        if environment == "prod":
            if PROD_ROOT.exists() or PROD_ROOT.is_symlink():
                info = PROD_ROOT.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or
                        info.st_gid != account.pw_gid or stat.S_IMODE(info.st_mode) != 0o750):
                    raise RuntimeError(f"Проверьте владельца и права {PROD_ROOT}")
            else:
                sudo("/usr/bin/install", "-d", "-m", "750", "-o", "root", "-g", str(account.pw_gid), PROD_ROOT)
            install_directory(home, account, "750")
            install_directory(PROD_ROOT / "backup", account, "700")
            install_directory(Path("/var/log/reminderbot-prod"), account, "700")
        install_directory(project, account, "700")
        if environment == "test":
            install_directory(SERVER_ROOT / ".test-deploy", account, "700")
        install_directory(service_runtime(environment), account, "700")
    for filename in BOOTSTRAP_ASSETS:
        install_once(SCRIPTS / filename, LIBRARY / filename, "755")
    for filename in units:
        install_once(SCRIPTS / "systemd" / filename, Path("/etc/systemd/system") / filename, "644")
    sudo("/usr/bin/systemctl", "daemon-reload")
    print("Системные файлы установлены. Сервисы и таймер включаются отдельно.", flush=True)


def check_png(environment):
    # This check must work even when the installed bootstrap predates PNG support.
    project = project_path(SERVER_ROOT, environment)
    probe = """
import sys
sys.path.insert(0, sys.argv[1])
from bot.schedule_png import _font, render_month_png
try:
    from PIL import ImageFont
    for variant in ("Regular", "Bold", "Italic", "BoldItalic"):
        ImageFont.truetype(f"Arimo-{variant}.ttf", 14)
    for bold in (False, True):
        _font(14, bold)
    render_month_png("Проверка", [("График", 1)], [(["01.01"], [["Служение"]])])
except (OSError, RuntimeError, ValueError):
    raise SystemExit(42)

"""
    result = subprocess.run(
        ["sudo", "-u", ACCOUNTS[environment], "-H", "--", project / "venv/bin/python",
         "-IB", "-c", probe, project],
        capture_output=True, timeout=30,
    )
    if result.returncode == 42:
        raise RuntimeError(f"{environment}: не удалось создать PNG. Проверьте системные шрифты "
                           "fonts-croscore, fonts-dejavu-core и доступ к ним от имени службы.")
    result.check_returncode()


def as_environment_user(environment, command, *args):
    if command == "check":
        check_png(environment)
    run("sudo", "-u", ACCOUNTS[environment], "-H", "--", "/usr/bin/python3",
        LIBRARY / "bootstrap_debian.py", command, environment, *args)


def start_service(environment):
    as_environment_user(environment, "check")
    if environment == "prod":
        marker = project_path(SERVER_ROOT, environment) / ".runtime/bootstrap-sha"
        # The deployment user owns the directory, so an administrator reads it under that identity.
        sha = run("sudo", "-u", ACCOUNTS[environment], "--", "/usr/bin/cat", marker,
                  capture_output=True, text=True).stdout.strip()
        if approved_sha("main") != sha:
            raise RuntimeError("Для запуска prod требуется подготовленный SHA защищённой main с успешным push-CI")
    unit = f"reminderbot-{environment}.service"
    was_active = subprocess.run(
        ["systemctl", "is-active", "--quiet", unit], check=False
    ).returncode == 0
    try:
        sudo("/usr/bin/systemctl", "start", unit)
        require_stable_service(environment, unit)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if not was_active:
            sudo("/usr/bin/systemctl", "stop", unit)
        raise


def require_stable_service(environment, unit):
    pid_file = service_runtime(environment) / "reminder_bot_bot.pid"
    pid = run("systemctl", "show", unit, "-p", "MainPID", "--value",
              capture_output=True, text=True).stdout.strip()
    for _ in range(30):
        result = subprocess.run(
            ["sudo", "-u", ACCOUNTS[environment], "--", "/usr/bin/cat", pid_file],
            check=False, capture_output=True, text=True,
        )
        if pid.isdecimal() and int(pid) > 0 and result.returncode == 0 and result.stdout.startswith(pid + ":"):
            time.sleep(15)
            final_pid = run("systemctl", "show", unit, "-p", "MainPID", "--value",
                            capture_output=True, text=True).stdout.strip()
            if final_pid == pid:
                run("systemctl", "is-active", "--quiet", unit)
                print(f"{environment}: сервис работает, PID {pid}")
                return
            break
        time.sleep(1)
    raise RuntimeError(f"{unit}: не подтверждён запуск, проверьте systemctl status и журнал")


def validate_configuration(root, environment):
    project = project_path(root, environment)
    config = credentials_file(project)
    if config is None:
        raise RuntimeError(f"Заполните credentials для {environment}")
    # Imports use the prepared release. Credentials never leave the subprocess.
    validate = """
from pathlib import Path
import sys
import time
from aiogram.utils.token import validate_token
from bot.config import _parse_env_file, backup_directory, get_tz, load_credentials, load_templates, service_registry_path

own = _parse_env_file(Path(sys.argv[1]))
for key in ("BOT_TOKEN", "ADMIN_TG_ID", "GROUP_CHAT_ID", "YANDEX_PUBLIC_URL"):
    if not own.get(key):
        raise SystemExit(1)
credentials = load_credentials()
validate_token(credentials.bot_token)
get_tz(credentials.timezone)
load_templates()
if not service_registry_path().resolve().is_relative_to(Path.cwd()) or backup_directory() != Path(sys.argv[2]):
    raise SystemExit(1)
"""
    arguments = [config, backup_path(project)]
    environment_vars = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "REMINDER_BOT_DB_PATH", "REMINDER_BOT_BACKUP_DIR"}
    }
    result = subprocess.run(
        [project / "venv/bin/python", "-c", validate, *arguments],
        check=False, cwd=project, env=environment_vars,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise RuntimeError(
            f"{environment}: проверьте credentials, шаблоны, путь SQLite "
            "и поддержку REMINDER_BOT_BACKUP_DIR выбранным релизом"
        )
    return project, environment_vars


def restore(root, environment, snapshot):
    project, env = validate_configuration(root, environment)
    if root == SERVER_ROOT:
        units = [f"reminderbot-{environment}.service"]
        if environment == "test":
            units += ["reminderbot-test-deploy.timer", "reminderbot-test-deploy.service"]
        for unit in units:
            status = run("systemctl", "show", unit, "-p", "ActiveState", "--value",
                         capture_output=True, text=True).stdout.strip()
            if status != "inactive":
                raise RuntimeError(f"Перед восстановлением остановите {unit}")
        runtime = service_runtime(environment)
        if not runtime.is_dir():
            raise RuntimeError("Сначала выполните install-services для создания runtime")
    else:
        private_directory(root / ".run")
        runtime = root / ".run" / environment
        private_directory(runtime)
    if snapshot.is_symlink() or not snapshot.resolve(strict=True).is_relative_to(backup_path(project) / environment):
        raise RuntimeError("Снимок должен находиться в backup своего окружения")
    run("bash", "./manage.sh", "restore-data", snapshot.resolve(), cwd=project,
        env=env | {"SHM_DIR": str(runtime)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=SERVER_ROOT,
                        help="альтернативный каталог для изолированной проверки без systemd")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("audit", "packages", "install-services"):
        commands.add_parser(name)
    setup = commands.add_parser("setup", help="пакеты, подготовка двух окружений, установка units")
    setup.add_argument("test_sha", type=sha_argument)
    setup.add_argument("prod_sha", type=sha_argument)
    for name in ("prepare", "check", "restore", "start"):
        command = commands.add_parser(name)
        command.add_argument("environment", choices=("test", "prod"))
        if name == "prepare":
            command.add_argument("sha", type=sha_argument)
        elif name == "restore":
            command.add_argument("snapshot", type=Path)
        elif name == "start":
            command.add_argument("--confirm-prod", action="store_true")

    args = parser.parse_args()
    root = args.root.expanduser().absolute()
    if root != root.resolve():
        parser.error("--root должен быть каноническим путём без ссылок")
    system_command = args.command in {"packages", "install-services", "setup", "start"}
    if system_command and root != SERVER_ROOT:
        parser.error("Системные операции доступны только для /srv/reminder_bot")
    if system_command and (not sys.stdin.isatty() or os.geteuid() == 0):
        parser.error("Запустите из интерактивного терминала обычного пользователя с sudo")
    if args.command == "start" and args.environment == "prod" and not args.confirm_prod:
        parser.error("Для prod остановите прежний poller и явно добавьте --confirm-prod")
    if not sys.platform.startswith("linux") or sys.version_info < (3, 10):
        parser.error("Требуется Linux и Python 3.10+")
    os.umask(0o077)
    try:
        if args.command == "audit":
            run("bash", SCRIPTS / "prepare_host.sh", "audit", env=os.environ | {
                "BOT_TEST_DIR": str(root / "test"), "BOT_PROD_DIR": str(project_path(root, "prod")),
                "REMINDER_BOT_BACKUP_DIR": str(root / "<environment>" / ".runtime/backups"), "BOT_SHM_BASE": "/run",
            })
        elif args.command in {"packages", "setup"}:
            run("bash", SCRIPTS / "prepare_host.sh", "packages")
            if args.command == "setup":
                install_system_files()
                as_environment_user("test", "prepare", args.test_sha)
                as_environment_user("prod", "prepare", args.prod_sha)
        elif args.command == "install-services":
            install_system_files()
        elif args.command == "prepare":
            prepare(root, args.environment, args.sha)
        elif args.command == "start":
            start_service(args.environment)
        else:
            require_service_user(root, args.environment)
            if args.command == "restore":
                restore(root, args.environment, args.snapshot)
            else:
                validate_configuration(root, args.environment)
                print(f"{args.environment}: локальная конфигурация проверена.")
    except (OSError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Подготовка хоста: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
