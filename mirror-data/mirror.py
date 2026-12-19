#!/usr/bin/python3
"""Cold standby data transfer. Only the manual stage command writes live files."""
import argparse
import asyncio
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import pwd
import re
import resource
import secrets
import shutil
import stat
import sqlite3
from contextlib import closing
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

PI = Path("/srv/reminderbot-mirrors")
CTL = Path("/usr/local/lib/reminderbot-mirrors-v1/scripts/raspberry_mirror.py")
ETC = Path("/etc/reminderbot-data")
SOURCE = {
    "test": ("reminderbot", Path("/srv/reminder_bot/test"), Path("/run/reminderbot-test"),
             Path("/srv/reminder_bot/.test-deploy")),
    "prod": ("reminderbot-prod", Path("/srv/reminderbot-production/prod"),
             Path("/srv/reminderbot-production/state"), Path("/srv/reminderbot-production/release")),
}
CREDS = "reminder_bot_credentials.env"
CATALOG = "reminder_bot_services.json"
TEMPLATES = "reminder_bot_templates.json"
CONFIG = {CREDS, CATALOG, TEMPLATES, "reminder_bot_schedule_config.json",
          "reminder_bot_webapp_config.json"}
ALLOWED = {"ADMIN_TG_ID", "GROUP_CHAT_ID", "YANDEX_PUBLIC_URL", "TIMEZONE",
           "TELEGRAM_PROXY_MODE", "TELEGRAM_PROXY_URL"}
CACHE = "reminder_state_cache.json"
XLSX = "reminder_bot_current.xlsx"
SNAPSHOT = {"manifest.json", "database.sqlite3", "database.sql", "schedule.xlsx", "schedule.json", CACHE}
REQUIRED = (SNAPSHOT - {CACHE}) | {CREDS, CATALOG, TEMPLATES}
MAX_HEADER = 8192
MAX_BUNDLE = 512 * 1024**2
MAX_CONFIG = 4 * 1024**2
BLOCK = 1024 * 1024
HEX = r"[0-9a-f]{64}"
SAFE_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}


def require(ok):
    if not ok:
        raise ValueError("Проверка данных зеркала не пройдена")


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path, data, gid=None):
    with path.open("xb") as out:
        if gid is not None:
            os.fchown(out.fileno(), 0, gid)
            os.fchmod(out.fileno(), 0o640)
        else:
            os.fchmod(out.fileno(), 0o600)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def plain(path, limit=MAX_CONFIG):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit)
        data = src.read(limit + 1)
        require(len(data) == info.st_size and os.fstat(src.fileno()).st_mtime_ns == info.st_mtime_ns)
        return data


def settings(data, *, cleaned=False):
    # Same syntax as bot.config._parse_env_file. Never pass through unknown lines.
    values = {}
    for raw in data.decode().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        require(key not in values and "\x00" not in value)
        values[key] = value
    require(all(values.get(k) for k in ("ADMIN_TG_ID", "GROUP_CHAT_ID", "YANDEX_PUBLIC_URL")))
    filtered = "".join(f'{k}="{values[k]}"\n' for k in sorted(ALLOWED & values.keys())).encode()
    if cleaned:
        require(filtered == data and set(values) <= ALLOWED)
    denied = [values[k].encode() for k in ("BOT_TOKEN", "MAX_BOT_TOKEN", "MAX_WEBHOOK_SECRET")
              if values.get(k)]
    return filtered, denied


def config_files(project):
    files = {}
    for name in sorted(CONFIG):
        path = project / name
        if name != CATALOG and not os.path.lexists(path):
            path = project / name.removeprefix("reminder_bot_")
        if not os.path.lexists(path) and name not in REQUIRED:
            continue
        data = plain(path)
        if name == CREDS:
            require(not (path.stat().st_mode & 0o077))
            data, denied = settings(data)
        else:
            json.loads(data)
        files[name] = data
    return files, denied


def digest(path, denied=()):
    result = hashlib.sha256()
    overlap = max((len(item) for item in denied), default=0)
    tail = b""
    with path.open("rb") as src:
        while chunk := src.read(BLOCK):
            data = tail + chunk
            require(not any(item in data for item in denied))
            tail = data[-overlap:] if overlap else b""
            result.update(chunk)
    return result.hexdigest()


def source_state(env):
    user, project, runtime, release = SOURCE[env]
    require(os.geteuid() == pwd.getpwnam(user).pw_uid != 0)
    for name in ("pending", "installing", "deploy-intent", "previous-installed", "blocked"):
        require(not os.path.lexists(release / name))
    sha = plain(release / "installed", 64).decode().strip()
    require(re.fullmatch(r"[a-f0-9]{40}", sha))
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", f"reminderbot-{env}.service", "--all",
         "--property=ActiveState,MainPID,InvocationID,WorkingDirectory,SubState,LoadState"],
        capture_output=True, check=True, text=True, timeout=10)
    service = dict(row.split("=", 1) for row in result.stdout.splitlines())
    require(service["LoadState"] == "loaded" and service["WorkingDirectory"] == str(project))
    live = service["ActiveState"] == "active" and service["SubState"] == "running"
    require((live and int(service["MainPID"]) > 0 and service["InvocationID"])
            or (service["ActiveState"] == "inactive" and service["MainPID"] == "0"))
    return sha, service


def make_snapshot(env, project, runtime, tmp):
    # Run only in the deployed venv under the matching unprivileged service account.
    sys.path.insert(0, str(project))
    from bot.backup import BackupManager
    from bot.config import backup_directory, load_timezone, service_registry_path
    db = service_registry_path()
    require(db.resolve(strict=True).is_relative_to(project.resolve()) and not db.is_symlink())
    shadow = tmp / "state"
    shadow.mkdir(mode=0o700)
    for name in (CACHE, XLSX):
        source = runtime / name
        if not os.path.lexists(source):
            if name == CACHE:
                continue
            source = backup_directory() / env / "latest-schedule.xlsx"
        info = source.lstat()
        require(info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode))
        write_new(shadow / name, plain(source, MAX_BUNDLE))
        os.utime(shadow / name, ns=(info.st_mtime_ns, info.st_mtime_ns))
    # SQLite copies the source WAL journal mode. Normalize only our isolated copy:
    # opening a WAL snapshot read-only can otherwise add unlisted -shm/-wal files.
    standalone = tmp / "online.sqlite3"
    require(db.stat().st_uid == os.geteuid() and not db.stat().st_mode & 0o077)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as live, \
            closing(sqlite3.connect(standalone)) as copied:
        standalone.chmod(0o600)
        live.backup(copied, pages=512)
        require(copied.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
        require(copied.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='services'").fetchone())
    # Native snapshot validation, Excel parsing and retention only see this private tree.
    manager = BackupManager(env, shadow, load_timezone(), logging.getLogger("mirror"),
                            registry_path=standalone, backup_base=tmp / "snapshots", require_mount=False)
    return asyncio.run(manager.create_snapshot("mirror"))


def block_info(paths, denied):
    require(REQUIRED <= paths.keys() <= SNAPSHOT | CONFIG)
    sizes = {name: path.stat().st_size for name, path in paths.items()}
    require(sum(sizes.values()) < MAX_BUNDLE - MAX_HEADER)
    return {name: [sizes[name], digest(path, denied)] for name, path in paths.items()}


def emit(out, paths, header):
    line = json.dumps(header, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    require(len(line) <= MAX_HEADER)
    out.write(line)
    for name in sorted(paths):
        with paths[name].open("rb") as data:
            shutil.copyfileobj(data, out, BLOCK)


def export(env):
    if env == "prod":
        path = SOURCE[env][2] / "export.lock"
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CREAT, 0o600)
        with os.fdopen(fd, "rb") as lock:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            send_snapshot(env)
    else:
        send_snapshot(env)


def runtime_version(runtime):
    result = []
    for path in (runtime / CACHE, runtime / XLSX):
        if not os.path.lexists(path):
            result.append(None)
        else:
            info = path.lstat()
            result.append((info.st_ino, info.st_size, info.st_mtime_ns))
    return result


def send_snapshot(env):
    nonce = sys.stdin.buffer.readline(66).decode()
    require(re.fullmatch(HEX + r"\n", nonce) and not sys.stdin.buffer.read(1))
    _, project, runtime, _ = SOURCE[env]
    before = source_state(env)
    with tempfile.TemporaryDirectory(prefix="mirror-", dir=f"/var/lib/reminderbot-data-{env}") as folder:
        tmp = Path(folder)
        config, denied = config_files(project)
        created = time.time_ns()
        state = runtime_version(runtime)
        snapshot = make_snapshot(env, project, runtime, tmp)
        paths = {path.name: path for path in snapshot.iterdir()}
        for name, data in config.items():
            write_new(tmp / name, data)
            paths[name] = tmp / name
        header = {"v": 1, "env": env, "sha": before[0], "nonce": nonce.strip(),
                  "created": created, "files": block_info(paths, denied)}
        require(runtime_version(runtime) == state and config_files(project) == (config, denied)
                and source_state(env) == before)
        emit(sys.stdout.buffer, paths, header)


def read_header(stream, env, sha, nonce=None, previous=0):
    line = stream.readline(MAX_HEADER + 1)
    require(line.endswith(b"\n") and len(line) <= MAX_HEADER)
    hdr = json.loads(line)
    require(set(hdr) == {"v", "env", "sha", "nonce", "created", "files"} and hdr["v"] == 1)
    require(hdr["env"] == env and hdr["sha"] == sha and re.fullmatch(HEX, hdr["nonce"]))
    created = hdr["created"]
    require(type(created) is int and previous < created <= time.time_ns() + 60 * 10**9)
    if nonce is not None:
        require(hdr["nonce"] == nonce and created >= time.time_ns() - 900 * 10**9)
    blocks = hdr["files"]
    require(REQUIRED <= blocks.keys() <= SNAPSHOT | CONFIG)
    size = len(line)
    for name, (length, checksum) in blocks.items():
        require(type(length) is int and 0 < length <= (MAX_CONFIG if name in CONFIG else MAX_BUNDLE))
        require(re.fullmatch(HEX, checksum))
        size += length
    require(size <= MAX_BUNDLE)
    return hdr


def unpack(stream, header, folder):
    config = {}
    for name in sorted(header["files"]):
        length, expected = header["files"][name]
        dst = folder / name
        with dst.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            while length:
                chunk = stream.read(min(length, BLOCK))
                require(chunk)
                out.write(chunk)
                length -= len(chunk)
            out.flush()
            os.fsync(out.fileno())
        require(digest(dst) == expected)
        if name in CONFIG:
            config[name] = plain(dst)
            if name == CREDS:
                settings(config[name], cleaned=True)
            else:
                json.loads(config[name])
            dst.unlink()
    require(not stream.read(1))
    return config


def worker(env, sha, install):
    # Never open an incoming SQLite DB with a privileged interpreter.
    require(os.geteuid() == pwd.getpwnam(f"reminderbot-{env}").pw_uid != 0)
    base = PI / env
    project = base / "releases" / sha / env
    sys.path.insert(0, str(project))
    from bot.backup import BackupManager
    stream = sys.stdin.buffer
    header = read_header(stream, env, sha)
    backups = base / "backups" / "snapshots" / env
    folder = Path(tempfile.mkdtemp(prefix=".mirror-", dir=backups if install else None))
    try:
        unpack(stream, header, folder)
        manifest = BackupManager._validate_snapshot(folder, env)
        saved = datetime.fromisoformat(manifest["schedule_saved_at"])
        require(saved.utcoffset() is not None)
        os.utime(folder / "schedule.xlsx", (saved.timestamp(), saved.timestamp()))
        if install:
            target = backups / f"mirror-{header['created']}"
            require(not os.path.lexists(target))
            sync_dir(folder)
            folder.rename(target)
            sync_dir(backups)
    finally:
        if folder.exists():
            shutil.rmtree(folder)


def validate_as_user(user, env, sha, stream, install=False):
    # A buffered seek within the read-ahead window may leave the OS descriptor
    # past the header. Invalidate the buffer before handing stdin to the child.
    stream.seek(0, os.SEEK_END)
    stream.seek(0)
    python = PI / env / "releases" / sha / env / "venv/bin/python"
    subprocess.run([python, "-IB", Path(__file__).resolve(), "install-copy" if install else "verify",
                    env, "--sha", sha], stdin=stream, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=SAFE_ENV, user=user.pw_uid, group=user.pw_gid,
                   extra_groups=[], cwd="/", check=True, timeout=180)


def controller():
    spec = importlib.util.spec_from_file_location("mirror_ctl", CTL)
    ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ctl)
    ctl.check_unit()
    return ctl


def check_cold(ctl, env, user):
    base = PI / env
    ctl.service_state(env, stopped=True)
    require(not any(os.path.lexists(base / name) for name in ("data-frozen", "data-staging")))
    require(not os.path.lexists(ctl.CONTROL / f"{env}.env"))
    return ctl.current(env, user).parent.name


def limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_BUNDLE, MAX_BUNDLE))


def fetch(env, out, nonce):
    conf = ETC / env
    host = plain(conf / "host", 255).decode().strip()
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host))
    subprocess.run(
        ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
         "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oStrictHostKeyChecking=yes",
         "-oConnectTimeout=12", "-oServerAliveInterval=20", "-oServerAliveCountMax=3",
         "-oGlobalKnownHostsFile=/dev/null", f"-oUserKnownHostsFile={conf / 'known_hosts'}",
         "-oUpdateHostKeys=no", "-i", conf / "id_ed25519", f"mirror-read-{env}@{host}", "fetch-v1"],
        input=(nonce + "\n").encode(), stdout=out, stderr=subprocess.DEVNULL, timeout=420,
        env=SAFE_ENV, check=True, preexec_fn=limits)


def generations(folder):
    return sorted(p for p in folder.iterdir() if re.fullmatch(r"[0-9]{19}\.bundle", p.name))


def pull(ctl, env, user, folder, sha):
    existing = generations(folder)
    previous = int(existing[-1].stem) if existing else 0
    nonce = secrets.token_hex(32)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "incoming"
        with path.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            fetch(env, out, nonce)
            out.flush()
            os.fsync(out.fileno())
        with path.open("rb") as stream:
            header = read_header(stream, env, sha, nonce, previous)
            validate_as_user(user, env, sha, stream)
        require(check_cold(ctl, env, user) == sha)
        target = folder / f"{header['created']}.bundle"
        require(not os.path.lexists(target))
        path.rename(target)
        sync_dir(folder)
    for old in existing[:-1]:
        old.unlink()
    print(f"{env} SHA={sha} snapshot={target.stem}")


def stage(ctl, env, user, folder, current_sha, requested, sha):
    base = PI / env
    bundles = generations(folder)
    require(bundles and bundles[-1].stem == requested)
    require(sha and re.fullmatch("[0-9a-f]{40}", sha))
    source = bundles[-1]
    ctl.verify(source, 0, 0, 0o600)
    config = base / "config"
    runtime = Path(f"/run/reminderbot-mirror-{env}")
    # No automatic replacement of any local state, even after a manual thaw.
    require(not any(os.path.lexists(base / "data" / f"reminder_bot.sqlite3{suffix}")
                    for suffix in ("", "-wal", "-shm", "-journal")))
    require(not any(os.path.lexists(runtime / name) for name in (CACHE, XLSX)))
    with source.open("rb") as stream, tempfile.TemporaryDirectory(dir=folder) as tmp:
        header = read_header(stream, env, sha)
        require(str(header["created"]) == requested)
        files = unpack(stream, header, Path(tmp))
        for name in CONFIG - {CATALOG}:
            require(not os.path.lexists(config / name))
        catalog = config / CATALOG
        if os.path.lexists(catalog):
            ctl.verify(catalog, 0, user.pw_gid, 0o640)
        # A newer release may already be current without a matching data set.
        # Validate and restore with the retained version explicitly chosen by the operator.
        project = base / "releases" / sha / env
        for directory in (project.parent, project):
            ctl.verify(directory, 0, user.pw_gid, 0o750, directory=True)
        ctl.verify(project / "commit", 0, user.pw_gid, 0o640)
        require(plain(project / "commit", 64).decode().strip() == sha)
        validate_as_user(user, env, sha, stream, install=True)
    require(check_cold(ctl, env, user) == current_sha)
    write_new(base / "data-staging", (requested + "\n").encode())
    sync_dir(base)
    write_new(base / "data-frozen", (sha + "\n").encode())
    sync_dir(base)
    if current_sha != sha:
        ctl.select_release(env, sha, user)
    require(ctl.current(env, user).parent.name == sha)
    if os.path.lexists(catalog):
        # The controller seeds this one file from the Git archive on first prepare.
        saved = folder / f"previous-catalog-{requested}.json"
        require(not os.path.lexists(saved))
        catalog.rename(saved)
        sync_dir(folder)
    for name, data in files.items():
        write_new(config / name, data, user.pw_gid)
    sync_dir(config)
    ctl.offline(env, user, f"mirror-{requested}")
    ctl.offline(env, user)
    (base / "data-staging").unlink()
    sync_dir(base)
    print(f"{env} SHA={sha} snapshot={requested} проверен. Служба остаётся остановленной.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "pull", "status", "stage", "verify", "install-copy"))
    parser.add_argument("env", choices=SOURCE)
    parser.add_argument("--sha")
    parser.add_argument("--snapshot")
    parser.add_argument("--debian-stopped", action="store_true")
    args = parser.parse_args()
    env = args.env
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    if args.action == "export":
        return export(env)
    if args.action in ("verify", "install-copy"):
        require(re.fullmatch("[0-9a-f]{40}", args.sha))
        return worker(env, args.sha, args.action == "install-copy")
    require(os.geteuid() == 0)
    ctl = controller()
    user = ctl.layout(env)
    base = PI / env
    with (base / "control.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        folder = base / "mirror-data"
        ctl.directory(folder, 0, 0, 0o700, True)
        if args.action == "status":
            files = generations(folder)
            if not files:
                print(f"{env} Нет проверенных снимков")
                return
            with files[-1].open("rb") as stream:
                info = json.loads(stream.readline(MAX_HEADER + 1))
            print(f"{env} SHA={info['sha']} snapshot={files[-1].stem} "
                  f"UTC={datetime.fromtimestamp(info['created']/1e9, timezone.utc).isoformat()} "
                  f"frozen={os.path.lexists(base / 'data-frozen')}")
            return
        sha = check_cold(ctl, env, user)
        if args.action == "pull":
            pull(ctl, env, user, folder, sha)
        else:
            require(args.debian_stopped and args.snapshot)
            stage(ctl, env, user, folder, sha, args.snapshot, args.sha)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Never disclose paths, account details, settings, stderr, or snapshot data.
        raise SystemExit(f"Операция зеркала не выполнена ({type(error).__name__}).") from None
