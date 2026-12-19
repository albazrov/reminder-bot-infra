#!/usr/bin/python3 -IB
"""Проверить холодный резерв Pi. Только --activate разрешает ручное переключение."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import getpass
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import resource
import ssl
import stat
import subprocess
import sys
import time
from typing import NamedTuple
import warnings


DATA = Path("/usr/local/libexec/reminderbot-data/mirror.py")
CTL = Path("/usr/local/lib/reminderbot-mirrors-v1/scripts/raspberry_mirror.py")
ENVS = ("test", "prod")


class Refusal(Exception):
    """Только подготовленные сообщения без внешних значений и секретов."""


def require(condition, message):
    if not condition:
        raise Refusal(message)


def trusted_module(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        kind = stat.S_ISREG if entry == path else stat.S_ISDIR
        require(kind(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
                "Проверьте владельца и права установленных контроллеров.")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Plan(NamedTuple):
    env: str
    user: object
    current: str
    sha: str
    snapshot: str
    missing: tuple
    timers: tuple
    staged: bool


def timer_state(name):
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", name, "--property=LoadState,ActiveState"],
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        capture_output=True, text=True, timeout=15, check=True,
    )
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines())
    require(fields.get("LoadState") == "loaded" and fields.get("ActiveState") in {"active", "inactive"},
            "Проверьте наличие и состояние таймеров синхронизации.")
    return fields["ActiveState"]


def timer_names(env):
    return (f"reminderbot-mirror-sync@{env}.timer", f"reminderbot-data@{env}.timer")


def check_bundle(data, path, env):
    # Проверка без распаковки, запуска кода релиза, записи временных файлов и обращения к Debian.
    with path.open("rb") as stream:
        first = stream.readline(data.MAX_HEADER + 1)
        require(len(first) <= data.MAX_HEADER, "Слишком большой заголовок снимка.")
        sha = json.loads(first)["sha"]
        require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha),
                "Повреждён идентификатор выпуска.")
        stream.seek(0)
        header = data.read_header(stream, env, sha)
        require(str(header["created"]) == path.stem, "Время снимка не совпадает с именем файла.")
        for name, (size, expected) in sorted(header["files"].items()):
            digest = hashlib.sha256()
            while size:
                part = stream.read(min(size, data.BLOCK))
                require(part, "Комплект данных обрезан.")
                digest.update(part)
                size -= len(part)
            require(digest.hexdigest() == expected, "Не совпала контрольная сумма снимка.")
        require(not stream.read(1), "В комплекте есть лишние данные.")
    return sha


def check_enrollment(ctl, base):
    missing = []
    for name in ("tokens", "max-tokens"):
        path = base / name
        if not os.path.lexists(path):
            missing.append(name)
            continue
        ctl.verify(path, 0, 0, 0o600)
        lines = path.read_text(encoding="ascii").splitlines()
        require(len(lines) >= 2 and
                (lines[0] == "MAX" if name == "max-tokens" else re.fullmatch("[1-9][0-9]+", lines[0]))
                and all(re.fullmatch("[0-9a-f]{64}", value) for value in lines[1:]),
                "Проверьте историю регистрации Telegram и MAX.")
    return tuple(missing)


def probe(ctl, data, env, user):
    base = ctl.ROOT / env
    ctl.service_state(env, stopped=True)
    require(not os.path.lexists(base / "data-staging"), "Осталось незавершённое восстановление.")
    require(not os.path.lexists(ctl.CONTROL / f"{env}.env"), "Проверьте прежний допуск запуска.")
    for path in (base / "releases", base / "config"):
        ctl.verify(path, 0, user.pw_gid, 0o750, directory=True)
    for path in (base / "data", base / "backups", base / "backups/snapshots",
                 base / "backups/snapshots" / env, Path(f"/var/log/reminderbot-mirror-{env}")):
        ctl.verify(path, user.pw_uid, user.pw_gid, 0o700, directory=True)
    runtime = Path(f"/run/reminderbot-mirror-{env}")
    if os.path.lexists(runtime):
        ctl.verify(runtime, user.pw_uid, user.pw_gid, 0o700, directory=True)
    folder = base / "mirror-data"
    ctl.verify(folder, 0, 0, 0o700, directory=True)
    bundles = data.generations(folder)
    require(bundles, "Нет проверенных комплектов данных.")
    latest = bundles[-1]
    ctl.verify(latest, 0, 0, 0o600)
    sha = check_bundle(data, latest, env)
    current = ctl.current(env, user).parent.name
    project = ctl.checked_release(env, sha, user)
    require((project / "venv/bin/python").is_file(), "Нет интерпретатора соответствующей версии.")
    stamp = datetime.fromtimestamp(int(latest.stem) / 1e9, timezone.utc)
    age = max(0, int((time.time() - stamp.timestamp()) / 60))
    print(f"{env}  snapshot={latest.stem}  {stamp:%Y-%m-%d %H:%M:%S} UTC  возраст {age} мин")
    print(f"  SHA снимка {sha}")
    if current != sha:
        print(f"  Код будет возвращён с {current} к версии снимка.")
    config = base / "config"
    db = base / "data/reminder_bot.sqlite3"
    frozen = base / "data-frozen"
    staged = os.path.lexists(frozen)
    if staged:
        ctl.verify(frozen, 0, 0, 0o600)
        require(frozen.read_text().strip() == sha == current,
                "Закреплённая версия отличается от версии последнего снимка.")
        ctl.check_config(env, user)
        ctl.verify(db, user.pw_uid, user.pw_gid, 0o600)
        restored = base / "backups/snapshots" / env / f"mirror-{latest.stem}"
        require(restored.is_dir() and not restored.is_symlink(),
                "Нельзя подтвердить предыдущее восстановление этого снимка.")
        ctl.verify(restored, user.pw_uid, user.pw_gid, 0o700, directory=True)
        print("  Данные уже развёрнуты. Повторного восстановления не будет.")
    else:
        existing = [Path(f"{db}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")]
        existing += [runtime / data.XLSX, runtime / data.CACHE,
                     base / "backups/snapshots" / env / f"mirror-{latest.stem}"]
        existing += [config / name for name in data.CONFIG - {data.CATALOG}]
        require(not any(os.path.lexists(path) for path in existing),
                "Обнаружены рабочие данные. Сохраните их и проверьте регламент повторного переключения.")
        if os.path.lexists(config / data.CATALOG):
            ctl.verify(config / data.CATALOG, 0, user.pw_gid, 0o640)
    missing = check_enrollment(ctl, base)
    if missing:
        labels = ["enroll" if name == "tokens" else "enroll-max" for name in missing]
        print("  Нужна регистрация " + ", ".join(labels) + ". При переключении потребуется старый SHA-256.")
    ca = config / "max-ca.pem"
    try:
        ctl.verify(ca, 0, user.pw_gid, 0o640)
        ssl.create_default_context().load_verify_locations(cafile=str(ca))
    except (OSError, RuntimeError, ValueError):
        raise Refusal(f"Установите проверенный PEM в {ca} с правами root:reminderbot-{env} 0640.") from None
    timers = tuple(name for name in timer_names(env) if timer_state(name) == "active")
    return Plan(env, user, current, sha, latest.stem, missing, timers, staged)


def confirm(text, answer):
    require(input(f"{text}\nВведите «{answer}» для подтверждения. ").strip() == answer,
            "Подтверждение не получено. Переключение отменено.")


def register(ctl, plans):
    if not any(plan.missing for plan in plans):
        return
    fd = os.open(ctl.ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for plan in plans:
            for name in plan.missing:
                env = plan.env
                if name == "tokens":
                    bot_id = getpass.getpass(f"{env} ID бота Telegram без токена: ").strip()
                    digest = getpass.getpass(f"{env} SHA-256 старого токена Telegram: ").strip()
                    ctl.enroll(env, bot_id, digest)
                else:
                    digest = getpass.getpass(f"{env} SHA-256 старого токена MAX: ").strip()
                    ctl.enroll_max(env, digest)
    finally:
        os.close(fd)


def switch(ctl, data, plans):
    require(sys.stdin.isatty() and sys.stdout.isatty(), "Для переключения нужен интерактивный терминал.")
    for plan in plans:
        env = plan.env
        confirm(f"{env} Остановлены бот Debian и его автозапуск, PID равен 0.",
                f"DEBIAN OFF {env}")
        confirm(f"{env} Остановлены прежние процессы Pi, их cron и watchdog отключены.",
                f"LEGACY OFF {env}")
        action = "запустить с уже развёрнутыми данными" if plan.staged else "восстановить и запустить"
        confirm(f"{env} Подтверждаю {action}. Проверил время снимка, SHA и риск повторной отправки.",
                f"{env} {plan.snapshot}")
        confirm(f"{env} Прежние токены отозваны, новые готовы. Webhook MAX отключён.",
                f"ROTATED {env}")
    # Оба комплекта проверяются до остановки любого таймера.
    for plan in plans:
        env = plan.env
        ctl.layout(env)
        ctl.service_state(env, stopped=True)
        if plan.staged:
            ctl.offline(env, plan.user)
        else:
            folder = ctl.ROOT / env / "mirror-data"
            with (folder / f"{plan.snapshot}.bundle").open("rb") as stream:
                data.validate_as_user(plan.user, env, plan.sha, stream)
    register(ctl, plans)
    timers = [name for plan in plans for name in plan.timers]
    if timers:
        print("Останавливаю " + ", ".join(timers), flush=True)
        ctl.run("/usr/bin/systemctl", "stop", *timers)
    for plan in plans:
        require(all(timer_state(name) == "inactive" for name in timer_names(plan.env)),
                "Один из таймеров не остановлен.")
    for plan in plans:
        if not plan.staged:
            folder = ctl.ROOT / plan.env / "mirror-data"
            data.stage(ctl, plan.env, plan.user, folder, plan.current, plan.snapshot, plan.sha)
    for plan in plans:
        print(f"{plan.env} Введите новые токены выбранного бота.", flush=True)
        ctl.service_state(plan.env, stopped=True)
        ctl.activate(plan.env, plan.user, debian_stopped=True, legacy_disabled=True, with_max=True)
        print(f"{plan.env} Проверьте polling Telegram, MAX и ответ бота.", flush=True)


def execute(ctl, data, envs, activate):
    ctl.check_unit()
    ctl.verify(ctl.ROOT, 0, 0, 0o755, directory=True)
    plans = []
    with ExitStack() as stack:
        for env in envs:
            try:
                user = ctl.account(env)
                base = ctl.ROOT / env
                ctl.verify(base, 0, user.pw_gid, 0o750, directory=True)
                ctl.verify(base / "control.lock", 0, user.pw_gid, 0o640)
                lock = stack.enter_context((base / "control.lock").open("rb"))
                # Режим проверки допускает параллельное чтение с экспортёром USB.
                mode = fcntl.LOCK_EX if activate else fcntl.LOCK_SH
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
                plan = probe(ctl, data, env, user)
                plans.append(plan)
                print(f"{env} " + ("Требуется регистрация." if plan.missing else "Проверка пройдена."))
            except Refusal as error:
                print(f"{env} {error}", file=sys.stderr)
            except BlockingIOError:
                print(f"{env} Обновление или экспорт уже выполняется. Повторите позже.", file=sys.stderr)
            except Exception:
                print(f"{env} Проверьте права, службы, код и целостность комплекта.", file=sys.stderr)
        require(len(plans) == len(envs), "Выбранные окружения не готовы.")
        if activate:
            try:
                switch(ctl, data, plans)
            except (Exception, KeyboardInterrupt):
                # Состояние двух ботов может различаться после отказа второго запуска.
                for plan in plans:
                    try:
                        state = ctl.service_state(plan.env)
                        status = "активен" if state["ActiveState"] == "active" else "не активен"
                        update = "закреплены" if ctl.frozen(plan.env) else "не закреплены"
                        print(f"{plan.env} Бот {status}, данные {update}.", file=sys.stderr)
                    except Exception:
                        print(f"{plan.env} Проверьте вручную состояние службы.", file=sys.stderr)
                raise
        else:
            print("Только проверка. Ничего не изменено.")
            require(not any(plan.missing for plan in plans), "Нужны исходные отпечатки для регистрации.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("target", choices=(*ENVS, "both"))
    parser.add_argument("--activate", action="store_true", help="выполнить ручное переключение с MAX")
    args = parser.parse_args(argv)
    sys.dont_write_bytecode = True
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        require(sys.platform == "linux" and os.geteuid() == 0, "Используйте sudo на Raspberry Pi.")
        ctl, data = trusted_module(CTL), trusted_module(DATA)
        require(data.PI == ctl.ROOT and data.CTL == CTL, "Пути контроллеров расходятся.")
        execute(ctl, data, ENVS if args.target == "both" else (args.target,), args.activate)
        return 0
    except Refusal as error:
        print(error, file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("Операция прервана. Проверьте состояние выбранных служб и таймеров.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
