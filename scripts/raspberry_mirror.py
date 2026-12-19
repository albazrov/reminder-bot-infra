#!/usr/bin/python3 -I
"""Управление холодным резервом reminder_bot на Raspberry Pi."""
import argparse
import fcntl
import getpass
import grp
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import stat
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import warnings

ROOT = Path("/srv/reminderbot-mirrors")
CONTROL = Path("/run/reminderbot-mirror-control")
TEMPLATE = Path(__file__).resolve().parent / "systemd/reminderbot-mirror@.service"
UNIT = Path("/etc/systemd/system") / TEMPLATE.name
ENVS = ("test", "prod")
SCRIPTS = Path(__file__).resolve().parent
REPOSITORY = "https://github.com/albazrov/reminder_bot.git"
SYNC_UNITS = ("reminderbot-mirror-sync@.service", "reminderbot-mirror-sync@.timer")
CREDENTIALS = "reminder_bot_credentials.env"
TEMPLATES = "reminder_bot_templates.json"
CATALOG = "reminder_bot_services.json"
CONFIG = (CREDENTIALS, TEMPLATES, "reminder_bot_webapp_config.json",
          "reminder_bot_schedule_config.json", CATALOG)
REQUIRED = {"reminder_bot.py", "requirements.txt", "bot/__init__.py",
            "bot/build_version.py", "bot/backup_cli.py", CATALOG}
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_CONTENT = 256 * 1024 * 1024
SAFE_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, env=SAFE_ENV, **kwargs)


def verify(path, uid, gid, mode, *, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    require(kind and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, mode),
            f"Проверьте тип, владельца и права {path}")


def directory(path, uid, gid, mode, create):
    if create and not os.path.lexists(path):
        path.mkdir(mode=0o700)
        os.chown(path, uid, gid)
        path.chmod(mode)
    verify(path, uid, gid, mode, directory=True)


def root_file(path, content, gid, mode):
    with path.open("xb") as stream:
        stream.write(content)
        os.fchown(stream.fileno(), 0, gid)
        os.fchmod(stream.fileno(), mode)


def account(env, create=False):
    name = f"reminderbot-{env}"
    home = ROOT / env / "data"
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        require(create, f"Отсутствует пользователь {name}")
        run("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
            "--home-dir", home, "--shell", "/usr/sbin/nologin", name)
        user = pwd.getpwnam(name)
    group = grp.getgrgid(user.pw_gid)
    require(user.pw_uid > 0 and user.pw_gid > 0 and user.pw_shell == "/usr/sbin/nologin"
            and Path(user.pw_dir) == home and group.gr_name == name
            and set(group.gr_mem) <= {name}
            and set(os.getgrouplist(name, user.pw_gid)) == {user.pw_gid}
            and all(entry.pw_name == name or (
                entry.pw_gid != user.pw_gid and entry.pw_uid != user.pw_uid
            ) for entry in pwd.getpwall()), f"Небезопасная учётная запись {name}")
    result = subprocess.run(["/usr/bin/sudo", "-n", "-l", "-U", name], env=SAFE_ENV,
                            capture_output=True, text=True)
    denial = rf"User {re.escape(name)} is not allowed to run sudo on [a-zA-Z0-9._-]+[.]"
    require(result.returncode in (0, 1)
            and re.fullmatch(denial, (result.stdout + result.stderr).strip()),
            f"Не удалось подтвердить отсутствие sudo у {name}")
    return user


def layout(env, create=False):
    user = account(env, create)
    uid, gid = user.pw_uid, user.pw_gid
    base = ROOT / env
    directory(ROOT, 0, 0, 0o755, create)
    for path in (base, base / "releases", base / "config"):
        directory(path, 0, gid, 0o750, create)
    for path in (base / "data", base / "backups", Path(f"/var/log/reminderbot-mirror-{env}")):
        directory(path, uid, gid, 0o700, create)
    # BackupManager проверяет владельца и 0700 у самой базы и её родителя.
    # Внутри доступного службе дерева не выполняем chown и chmod от root.
    snapshots = base / "backups/snapshots"
    if create:
        as_bot(user, "/usr/bin/mkdir", "-p", "-m", "0700", snapshots, snapshots / env, cwd="/")
    for path in (snapshots, snapshots / env):
        verify(path, uid, gid, 0o700, directory=True)
    # /run исчезает при перезагрузке. Для ручного restore он нужен ещё до старта.
    directory(Path(f"/run/reminderbot-mirror-{env}"), uid, gid, 0o700, True)
    lock = base / "control.lock"
    if create and not os.path.lexists(lock):
        root_file(lock, b"", gid, 0o640)
    verify(lock, 0, gid, 0o640)
    return user


def check_unit():
    verify(UNIT, 0, 0, 0o644)
    require(UNIT.read_bytes() == TEMPLATE.read_bytes(), "Установлен другой шаблон службы")


def install():
    if os.path.lexists(UNIT):
        check_unit()
    for env in ENVS:
        user = layout(env, True)
        as_bot(user, "/usr/bin/test", "-r", SCRIPTS / "test_release.py", cwd="/")
    if not os.path.lexists(UNIT):
        root_file(UNIT, TEMPLATE.read_bytes(), 0, 0o644)
    for name in SYNC_UNITS:
        path = UNIT.parent / name
        source = (TEMPLATE.parent / name).read_bytes()
        if not os.path.lexists(path):
            root_file(path, source, 0, 0o644)
        verify(path, 0, 0, 0o644)
        require(path.read_bytes() == source, f"Установлен другой файл {path}")
    run("/usr/bin/systemctl", "daemon-reload")
    for env in ENVS:
        service_state(env, stopped=True)
    print("Оба зеркала подготовлены. Службы не запущены.")


def unit_name(env):
    return f"reminderbot-mirror@{env}.service"


def service_state(env, *, stopped=False):
    result = run("/usr/bin/systemctl", "show", "--all", unit_name(env),
                 "--property=FragmentPath,DropInPaths,ActiveState,MainPID,UnitFileState,NeedDaemonReload",
                 capture_output=True, text=True)
    state = dict(line.split("=", 1) for line in result.stdout.splitlines())
    require(state.get("FragmentPath") == str(UNIT) and state.get("DropInPaths") == ""
            and state.get("UnitFileState") == "static" and state.get("NeedDaemonReload") == "no",
            "Проверьте systemd, посторонние переопределения или автозапуск")
    if stopped:
        require(state["ActiveState"] in ("inactive", "failed") and state["MainPID"] == "0",
                "Сначала остановите зеркало")
    return state


def read_archive(path, sha, digest):
    require(re.fullmatch("[0-9a-f]{40}", sha) and re.fullmatch("[0-9a-f]{64}", digest),
            "Нужны полные SHA и SHA-256")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_ARCHIVE, "Проверьте файл архива")
        data = stream.read(MAX_ARCHIVE + 1)
    require(len(data) <= MAX_ARCHIVE and hashlib.sha256(data).hexdigest() == digest,
            "SHA-256 архива не совпадает")
    return data


def unpack(data, sha, project, gid):
    """Только runtime-файлы. Ссылки Git на инструкции и manage.sh не устанавливаются."""
    seen = set()
    size = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        require(archive.pax_headers.get("comment") == sha, "SHA в заголовке git archive не совпадает")
        for index, item in enumerate(archive):
            path = PurePosixPath(item.name)
            size += item.size
            require(index < 20000 and 0 <= item.size and size <= MAX_CONTENT
                    and not path.is_absolute() and ".." not in path.parts
                    and str(path) == item.name and item.name not in seen, "Недопустимая запись tar")
            seen.add(item.name)
            if item.name not in REQUIRED and not item.name.startswith("bot/"):
                continue
            if item.isdir() and item.name not in REQUIRED:
                continue
            require(item.isreg() and not item.issparse(), "Вместо файла приложения обнаружена ссылка")
            dest = project / item.name
            for parent in reversed(dest.parents):
                if parent.is_relative_to(project) and parent != project:
                    directory(parent, 0, gid, 0o750, True)
            root_file(dest, archive.extractfile(item).read(), gid, 0o640)
    require(REQUIRED <= seen, "Архив не содержит обязательные файлы приложения")
    version = (project / "bot/build_version.py").read_text(encoding="utf-8")
    require(re.search(rf'^COMMIT_SHA = "{sha}"$', version, re.MULTILINE),
            "Встроенная версия не совпадает с SHA релиза")


def as_bot(user, *args, **kwargs):
    return run("/usr/sbin/runuser", "-u", user.pw_name, "--", "/usr/bin/env", "-i",
               "PATH=/usr/bin:/bin", "LANG=C.UTF-8", f"HOME={user.pw_dir}", *args, **kwargs)


def build_venv(user, project):
    venv = project / "venv"
    directory(venv, user.pw_uid, user.pw_gid, 0o700, True)
    as_bot(user, "/usr/bin/python3", "-I", "-m", "venv", venv, cwd=project)
    python = venv / "bin/python"
    as_bot(user, python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
           "install", "--no-cache-dir", "--only-binary=:all:", "-r", project / "requirements.txt",
           cwd=project)
    as_bot(user, python, "-I", "-m", "pip", "--isolated", "check", cwd=project)
    as_bot(user, python, "-B", "-c", "import bot.reminder_bot, bot.backup_cli", cwd=project)


def checked_release(env, sha, user):
    require(env in ENVS and re.fullmatch("[0-9a-f]{40}", sha), "Некорректный выпуск")
    project = ROOT / env / "releases" / sha / env
    for folder in (project.parent, project):
        verify(folder, 0, user.pw_gid, 0o750, directory=True)
    verify(project / "commit", 0, user.pw_gid, 0o640)
    require((project / "commit").read_text().strip() == sha, "Неверный маркер готовности")
    return project


def select_release(env, sha, user):
    base = ROOT / env
    project = checked_release(env, sha, user)
    with tempfile.TemporaryDirectory(dir=base) as temp:
        if os.path.lexists(base / "current"):
            old = current(env, user)
            if old == project:
                return
            previous = Path(temp) / "previous"
            previous.symlink_to(old)
            previous.replace(base / "previous")
        link = Path(temp) / "current"
        link.symlink_to(project)
        link.replace(base / "current")


def snapshot_releases(env):
    # Ранее проверенные bundle хранятся отдельно под root. Читаем только
    # ограниченный заголовок. При сомнениях оставляем все версии на месте.
    folder = ROOT / env / "mirror-data"
    if not os.path.lexists(folder):
        return set()
    verify(folder, 0, 0, 0o700, directory=True)
    keep = set()
    for path in folder.glob("*.bundle"):
        verify(path, 0, 0, 0o600)
        with path.open("rb") as stream:
            line = stream.readline(8193)
        require(len(line) <= 8192 and line.endswith(b"\n"), "Повреждён заголовок снимка")
        try:
            header = json.loads(line)
        except (ValueError, RecursionError):
            raise RuntimeError("Нечитаемый заголовок снимка") from None
        require(isinstance(header, dict) and header.get("v") == 1 and header.get("env") == env
                and re.fullmatch(r"[0-9]{19}", path.stem) and header.get("created") == int(path.stem)
                and isinstance(header.get("sha"), str) and re.fullmatch("[0-9a-f]{40}", header["sha"]),
                "Недопустимый заголовок снимка")
        keep.add(ROOT / env / "releases" / header["sha"] / env)
    return keep


def prune(env, user):
    """Только завершённые выпуски этого контроллера под общей блокировкой."""
    base = ROOT / env
    if frozen(env) or not os.path.lexists(base / "previous"):
        return
    keep = {current(env, user), current(env, user, name="previous")} | snapshot_releases(env)
    require(shutil.rmtree.avoids_symlink_attacks, "Нужна безопасная очистка каталогов")
    for release in (base / "releases").iterdir():
        project = release / env
        if project in keep or not re.fullmatch("[0-9a-f]{40}", release.name):
            continue
        try:
            for folder in (release, project):
                verify(folder, 0, user.pw_gid, 0o750, directory=True)
            if os.path.lexists(release / "keep"):
                continue
            verify(project / "commit", 0, user.pw_gid, 0o640)
            verify(project / "project.tar.gz", 0, user.pw_gid, 0o640)
            if (project / "commit").read_text().strip() != release.name:
                continue
        except (RuntimeError, OSError, UnicodeError):
            continue
        shutil.rmtree(release)


def frozen(env):
    base = ROOT / env
    return any(os.path.lexists(base / name) for name in ("data-frozen", "data-staging"))


def freeze(env, user):
    marker = ROOT / env / "data-frozen"
    sha = current(env, user).parent.name
    if not os.path.lexists(marker):
        root_file(marker, (sha + "\n").encode(), 0, 0o600)
    verify(marker, 0, 0, 0o600)
    require(marker.read_text().strip() == sha, "Данные закреплены за другим выпуском")


def thaw(env, user, debian_active, pi_data_saved):
    require(debian_active and pi_data_saved, "Подтвердите возврат на Debian и сохранение данных Pi")
    require(not os.path.lexists(ROOT / env / "data-staging"), "Не завершено восстановление данных")
    marker = ROOT / env / "data-frozen"
    verify(marker, 0, 0, 0o600)
    freeze(env, user)
    service_state(env, stopped=True)
    marker.unlink()


def release_git(user, *args, **kwargs):
    return as_bot(user, "HOME=/nonexistent", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1",
                  "GIT_TERMINAL_PROMPT=0", "/usr/bin/git", *args, timeout=180, **kwargs)


def verified_sha(user, branch, expected):
    result = as_bot(user, "/usr/bin/python3", "-I", SCRIPTS / "test_release.py",
                    "--branch", branch, "--require-deployed", capture_output=True, text=True, timeout=100)
    actual = result.stdout.strip()
    if not actual:
        return False
    require(actual == expected, "Во время проверки изменился SHA ветки")
    return True


def download(user, branch, sha, destination):
    # Владелец временного bare-репозитория не имеет доступа к root-файлам.
    with tempfile.TemporaryDirectory() as work:
        os.chown(work, user.pw_uid, user.pw_gid)
        release_git(user, "init", "--bare", "--quiet", "--template=", work)
        release_git(user, "-C", work, "-c", "fetch.fsckObjects=true", "fetch", "--quiet",
                    "--no-tags", "--no-recurse-submodules", "--depth=1", REPOSITORY, f"refs/heads/{branch}")
        fetched = release_git(user, "-C", work, "rev-parse", "--verify", "FETCH_HEAD^{commit}",
                              capture_output=True, text=True).stdout.strip()
        require(fetched == sha, "Git получил другой коммит")
        with destination.open("xb") as output:
            release_git(user, "-C", work, "archive", "--format=tar.gz", sha, stdout=output)
    with destination.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sync(env, user):
    state = service_state(env)
    if frozen(env) or state["ActiveState"] not in ("inactive", "failed") or state["MainPID"] != "0":
        print(f"{env} закреплён или запущен. Обновление пропущено.")
        return
    base = ROOT / env
    branch = "test" if env == "test" else "main"
    ref = f"refs/heads/{branch}"
    result = release_git(user, "ls-remote", "--refs", "--exit-code", REPOSITORY, ref,
                         capture_output=True, text=True)
    sha, remote = result.stdout.strip().split()
    require(re.fullmatch("[0-9a-f]{40}", sha) and remote == ref, "Неверная опубликованная ветка")
    if os.path.lexists(base / "current") and current(env, user).parent.name == sha:
        print(f"{env} уже подготовлен, SHA {sha}")
        return
    if not verified_sha(user, branch, sha):
        print(f"Для {branch} пока нет подтверждённого выпуска {sha}")
        return
    require(shutil.disk_usage(base).free >= 1024 ** 3, "Для подготовки нужен запас места 1 ГиБ")
    with tempfile.TemporaryDirectory(dir=base) as private:
        path = Path(private) / "project.tar.gz"
        digest = download(user, branch, sha, path)
        prepare(env, user, path, sha, digest, branch=branch)


def prepare(env, user, path, sha, digest, *, branch=None):
    require(not frozen(env), "Выпуск закреплён для восстановления или работы резерва")
    data = read_archive(path, sha, digest)
    base = ROOT / env
    release = base / "releases" / sha
    project = release / env
    gid = user.pw_gid
    if os.path.lexists(release):
        verify(release, 0, gid, 0o750, directory=True)
        verify(project, 0, gid, 0o750, directory=True)
        verify(project / "project.tar.gz", 0, gid, 0o640)
        require((project / "project.tar.gz").read_bytes() == data,
                "Для этого SHA уже есть другой архив")
    else:
        directory(release, 0, gid, 0o750, True)
        try:
            directory(project, 0, gid, 0o750, True)
            unpack(data, sha, project, gid)
            for name in CONFIG:
                source = base / "config" / name
                if name == CATALOG:
                    if not os.path.lexists(source):
                        continue
                    verify(source, 0, gid, 0o640)
                    (project / name).unlink()
                (project / name).symlink_to(source)
            root_file(project / "project.tar.gz", data, gid, 0o640)
            build_venv(user, project)
            if not (project / CATALOG).is_symlink():
                # Сохраняем первый каталог отдельно от последующих выпусков.
                source = base / "config" / CATALOG
                (project / CATALOG).rename(source)
                (project / CATALOG).symlink_to(source)
            root_file(project / "commit", (sha + "\n").encode(), gid, 0o640)
        except BaseException:
            # Только новый приватный каталог этой попытки, без старого current.
            shutil.rmtree(release)
            raise
    if branch:
        require(verified_sha(user, branch, sha), "У выпуска больше нет подтверждения CI")
    service_state(env, stopped=True)
    require(not frozen(env), "Во время подготовки закреплён другой выпуск")
    select_release(env, sha, user)
    try:
        prune(env, user)
    except (RuntimeError, OSError) as exc:
        print(f"Выпуск выбран, проверьте очистку: {exc}", file=sys.stderr)
    print(f"{env} подготовлен, SHA {sha}. Служба остаётся остановленной.")


def current(env, user, *, name="current"):
    base = ROOT / env
    path = (base / name).readlink()
    sha = path.parent.name
    require(re.fullmatch("[0-9a-f]{40}", sha) and path == base / "releases" / sha / env,
            "Недопустимая ссылка current")
    return checked_release(env, sha, user)


def environment(env):
    base = ROOT / env
    return (f"REMINDER_BOT_ENV={env}", f"REMINDER_BOT_BACKUP_DIR={base}/backups/snapshots",
            f"REMINDER_BOT_DB_PATH={base}/data/reminder_bot.sqlite3")


def check_config(env, user):
    folder = ROOT / env / "config"
    for name in CONFIG:
        path = folder / name
        if name in (CREDENTIALS, TEMPLATES, CATALOG) or os.path.lexists(path):
            verify(path, 0, user.pw_gid, 0o640)
    for line in (folder / CREDENTIALS).read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0].strip()
        require(key not in {"BOT_TOKEN", "REMINDER_BOT_BACKUP_DIR", "REMINDER_BOT_DB_PATH",
                            "REMINDER_BOT_ENV", "MAX_BOT_TOKEN", "MAX_CA_FILE",
                            "MAX_WEBHOOK_SECRET", "MAX_UPDATE_MODE", "MAX_WEBHOOK_PORT"},
                "Удалите из конфигурации токены ботов и переопределения путей")


def offline(env, user, snapshot=None):
    project = current(env, user)
    check_config(env, user)
    python = project / "venv/bin/python"
    if snapshot is not None:
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", snapshot), "Укажите имя снимка")
        freeze(env, user)
        source = ROOT / env / "backups/snapshots" / env / snapshot
        as_bot(user, *environment(env), python, "-B", "-m", "bot.backup_cli", "restore",
               "--shm-dir", f"/run/reminderbot-mirror-{env}", "--snapshot", source, cwd=project)
    else:
        # Проверяем настройки и SQLite без инициализации бота, вывода данных и записи.
        code = """
import os
import sqlite3
import stat
import ssl
from bot.config import load_credentials, load_templates, load_timezone, service_registry_path
import bot.reminder_bot
load_credentials()
load_templates()
load_timezone()
path = service_registry_path()
info = path.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size
assert info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600
with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
    assert db.execute('pragma integrity_check').fetchall() == [('ok',)]
    assert db.execute("select 1 from sqlite_master where type='table' and name='services'").fetchone()
"""
        as_bot(user, *environment(env), "BOT_TOKEN=offline", python, "-B", "-c", code,
               cwd=project, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"{env} проверен без запуска и без подключения к Telegram.")


def enroll(env, bot_id, fingerprint):
    require(re.fullmatch("[1-9][0-9]+", bot_id) and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "Нужны ID бота и SHA-256 старого токена")
    for other in ENVS:
        path = ROOT / other / "tokens"
        if os.path.lexists(path):
            verify(path, 0, 0, 0o600)
            require(path.read_text().splitlines()[0] != bot_id, "Этот бот уже зарегистрирован")
    root_file(ROOT / env / "tokens", f"{bot_id}\n{fingerprint}\n".encode(), 0, 0o600)


def enroll_max(env, fingerprint):
    require(re.fullmatch("[0-9a-f]{64}", fingerprint), "Нужен SHA-256 старого токена MAX")
    for other in ENVS:
        path = ROOT / other / "max-tokens"
        if os.path.lexists(path):
            verify(path, 0, 0, 0o600)
            require(fingerprint not in path.read_text().splitlines(), "Токен MAX уже зарегистрирован")
    root_file(ROOT / env / "max-tokens", f"MAX\n{fingerprint}\n".encode(), 0, 0o600)


def rotated_token(env, *, for_max=False):
    path = ROOT / env / ("max-tokens" if for_max else "tokens")
    verify(path, 0, 0, 0o600)
    bot_id, *used = path.read_text().splitlines()
    valid_id = bot_id == "MAX" if for_max else re.fullmatch("[1-9][0-9]+", bot_id)
    require(valid_id and used and all(re.fullmatch("[0-9a-f]{64}", key) for key in used),
            "Не удалось проверить историю токенов")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        prompt = "Новый токен MAX: " if for_max else "Новый токен после отзыва в BotFather: "
        token = getpass.getpass(prompt)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if for_max:
        valid = re.fullmatch(r"[A-Za-z0-9_.:+/~=-]{16,2048}", token)
        other = ROOT / ("prod" if env == "test" else "test") / "max-tokens"
        if os.path.lexists(other):
            verify(other, 0, 0, 0o600)
            used.extend(other.read_text().splitlines())
    else:
        valid = re.fullmatch(r"[1-9][0-9]+:[A-Za-z0-9_-]{20,}", token) and token.partition(":")[0] == bot_id
    require(valid and digest not in used, "Нужен новый токен именно этого бота")
    with path.open("a") as out:
        out.write(digest + "\n")
        out.flush()
        os.fsync(out.fileno())
    return token


def max_settings(env, user):
    ca = ROOT / env / "config/max-ca.pem"
    verify(ca, 0, user.pw_gid, 0o640)
    ssl.create_default_context().load_verify_locations(cafile=str(ca))
    token = rotated_token(env, for_max=True)
    return f"MAX_UPDATE_MODE=polling\nMAX_CA_FILE={ca}\nMAX_BOT_TOKEN={token}\n"


def activate(env, user, debian_stopped, legacy_disabled, with_max=False):
    require(debian_stopped and legacy_disabled, "Подтвердите остановку Debian и старого запуска Pi")
    require(not os.path.lexists(ROOT / env / "data-staging"), "Не завершено восстановление данных")
    offline(env, user)
    freeze(env, user)
    directory(CONTROL, 0, 0, 0o700, True)
    gate = CONTROL / f"{env}.env"
    require(not os.path.lexists(gate), "Остался незакрытый допуск, выполните stop")
    settings = max_settings(env, user) if with_max else ""
    token = rotated_token(env)
    service_state(env, stopped=True)
    # Даже SIGKILL контроллера закрывает анонимный файл с токеном.
    with tempfile.TemporaryFile(dir=CONTROL) as secret:
        secret.write(f"BOT_TOKEN={token}\n{settings}".encode())
        secret.flush()
        gate.symlink_to(f"/proc/{os.getpid()}/fd/{secret.fileno()}")
        try:
            run("/usr/bin/systemctl", "start", unit_name(env))
        finally:
            gate.unlink(missing_ok=True)
    time.sleep(3)
    state = service_state(env)
    require(state["ActiveState"] == "active" and int(state["MainPID"]) > 0,
            "Служба не запустилась, проверьте журнал")
    print(f"{env} запущен. Проверьте polling и ответ бота.")


def stop(env):
    directory(CONTROL, 0, 0, 0o700, True)
    (CONTROL / f"{env}.env").unlink(missing_ok=True)
    run("/usr/bin/systemctl", "stop", unit_name(env))
    service_state(env, stopped=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("install")
    for action in ("status", "prepare", "sync", "thaw", "check", "restore", "enroll", "enroll-max", "activate", "stop"):
        command = commands.add_parser(action)
        command.add_argument("env", choices=ENVS)
        if action == "prepare":
            command.add_argument("--archive", required=True, type=Path)
            command.add_argument("--sha", required=True)
            command.add_argument("--sha256", required=True)
        elif action in {"enroll", "enroll-max"}:
            if action == "enroll":
                command.add_argument("--bot-id", required=True)
            command.add_argument("--previous-sha256", required=True)
        elif action == "activate":
            command.add_argument("--with-max", action="store_true")
            command.add_argument("--debian-stopped", action="store_true", required=True)
            command.add_argument("--legacy-disabled", action="store_true", required=True)
        elif action == "thaw":
            command.add_argument("--debian-active", action="store_true", required=True)
            command.add_argument("--pi-data-saved", action="store_true", required=True)
        elif action == "restore":
            command.add_argument("--snapshot", required=True)
    args = parser.parse_args(argv)
    require(os.geteuid() == 0 and sys.platform == "linux", "Запустите от root на Raspberry Pi OS")
    os.umask(0o077)
    if args.action == "install":
        install()
        return
    env = args.env
    check_unit()
    user = layout(env)
    with (ROOT / env / "control.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.action == "sync":
                print(f"{env} занят, повтор при следующем запуске таймера")
                return
            raise
        if args.action == "sync":
            sync(env, user)
            return
        if args.action == "stop":
            stop(env)
            return
        state = service_state(env, stopped=args.action != "status")
        if args.action == "status":
            sha = current(env, user).parent.name if os.path.lexists(ROOT / env / "current") else "—"
            print(f"{env} {state['ActiveState']} PID={state['MainPID']} SHA={sha} frozen={frozen(env)}")
        elif args.action == "thaw":
            thaw(env, user, args.debian_active, args.pi_data_saved)
        elif args.action == "prepare":
            prepare(env, user, args.archive, args.sha, args.sha256)
        elif args.action == "check":
            offline(env, user)
        elif args.action == "restore":
            offline(env, user, args.snapshot)
        elif args.action in {"enroll", "enroll-max"}:
            # Между двумя окружениями ID проверяется под общей блокировкой.
            fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if args.action == "enroll":
                    enroll(env, args.bot_id, args.previous_sha256)
                else:
                    enroll_max(env, args.previous_sha256)
            finally:
                os.close(fd)
        elif args.action == "activate":
            activate(env, user, args.debian_stopped, args.legacy_disabled, args.with_max)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, tarfile.TarError, subprocess.CalledProcessError,
            getpass.GetPassWarning) as error:
        raise SystemExit(f"Операция не выполнена. {error}") from None
