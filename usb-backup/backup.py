"""Receive independent prod exports on a pinned USB filesystem. Python 3.11+."""
import contextlib
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone

MOUNT = Path("/mnt/external_data")
USB = "reminderbot-backups"
CONFIG = Path("/etc/reminderbot-usb")
PROD = Path("/srv/reminderbot-mirrors/prod")
STATE = Path("/run/reminderbot-mirror-prod")
SOCKET = "/run/reminderbot-usb-export.sock"
SOURCES = ("debian", "pi")
ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-([0-9a-f]{40})-[a-zA-Z0-9]{8}")
FILES = ("project.tar.gz", "snapshot.tar.gz", "config.tar.gz.age", "commit")
BUNDLE = (*FILES, "SHA256SUMS")
LIMIT = 512 * 1024**2


class BackupError(ValueError):
    pass


def check(ok, reason):
    if not ok:
        raise BackupError(reason)


def command(*args, **kwargs):
    # No foreign diagnostics or data from backup_cli in the journal.
    return subprocess.run(args, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, **kwargs).stdout


def enter_directory(path, device, uid, mode=None):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", 0))
    try:
        info = os.fstat(fd)
        check(info.st_dev == device and info.st_uid == uid and not info.st_mode & 0o022,
              "unexpected filesystem or directory permissions")
        if mode is not None:
            check(stat.S_IMODE(info.st_mode) == mode, "directory must be private")
        os.fchdir(fd)
    finally:
        os.close(fd)


def pin_mount(uuid):
    rows = command("findmnt", "-rn", "-M", MOUNT, "-o", "UUID,MAJ:MIN").decode().splitlines()
    check(len(rows) == 1 and rows[0].split()[0] == uuid and uuid, "wrong USB mount")
    major, minor = rows[0].split()[1].split(":")
    device = os.makedev(int(major), int(minor))
    enter_directory(MOUNT, device, 0)
    return device


def initialize(uuid):
    check(os.geteuid() == 0, "root required")
    uid = pwd.getpwnam("reminderbot-backup").pw_uid
    device = pin_mount(uuid)
    if not os.path.lexists(USB):
        os.mkdir(USB, 0o700)
        os.chmod(USB, 0o711)
    enter_directory(USB, device, 0, 0o711)
    for source in SOURCES:
        name = source + "-prod"
        if not os.path.lexists(name):
            os.mkdir(name, 0o700)
            os.chown(name, uid, pwd.getpwnam("reminderbot-backup").pw_gid)
        enter_directory(name, device, uid, 0o700)
        os.chdir("..")


def checksum_manifest(directory):
    lines = []
    for name in FILES:
        with (directory / name).open("rb") as file:
            lines.append(f"{hashlib.file_digest(file, 'sha256').hexdigest()}  {name}\n")
    return "".join(lines).encode()


def active_pi():
    fields = command("systemctl", "show", "reminderbot-mirror@prod.service",
                     "-p", "LoadState", "-p", "ActiveState", "-p", "SubState",
                     "-p", "InvocationID", "-p", "MainPID").decode().splitlines()
    state = dict(line.split("=", 1) for line in fields)
    check(state["LoadState"] == "loaded", "local prod unit not loaded")
    if state["ActiveState"] == "inactive" and state["MainPID"] == "0":
        return None
    check((state["ActiveState"], state["SubState"]) == ("active", "running")
          and int(state["MainPID"]) > 0 and re.fullmatch("[0-9a-f]{32}", state["InvocationID"]),
          "local prod not stable")
    return state


def create_pi_snapshot(app):
    # BackupManager checks and chmods the parent of REMINDER_BOT_BACKUP_DIR too.
    base = PROD / "backups/snapshots"
    check(os.environ.get("REMINDER_BOT_BACKUP_DIR") == str(base), "wrong local backup base")
    output = command(app / "venv/bin/python", "-B", "-m", "bot.backup_cli", "create",
                     "--shm-dir", STATE, cwd=app)
    snapshot = Path(output.decode().strip()).resolve(strict=True)
    check(snapshot.parent == base / "prod" and snapshot.is_dir(),
          "unexpected snapshot location")
    return snapshot


def prepare_pi(stage):
    app = (PROD / "current").resolve(strict=True)
    sha = (app / "commit").read_text().strip()
    check(re.fullmatch("[a-f0-9]{40}", sha) and app == PROD / "releases" / sha / "prod",
          "invalid installed release")
    config = PROD / "config"
    names = sorted(p.name for p in config.iterdir())
    required = {"reminder_bot_credentials.env", "reminder_bot_templates.json",
                "reminder_bot_services.json"}
    allowed = required | {"reminder_bot_webapp_config.json", "reminder_bot_schedule_config.json",
                           "max-ca.pem"}
    check(required <= set(names) <= allowed, "unexpected or missing prod configuration")
    for name in names:
        info = (config / name).lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
              and stat.S_IMODE(info.st_mode) == 0o640, "unsafe prod configuration")
    for line in (config / "reminder_bot_credentials.env").read_text().splitlines():
        check(line.partition("=")[0].strip() not in {
            "BOT_TOKEN", "MAX_BOT_TOKEN", "REMINDER_BOT_BACKUP_DIR", "REMINDER_BOT_DB_PATH",
            "REMINDER_BOT_ENV"}, "unexpected prod credential override")
    snapshot = create_pi_snapshot(app)
    shutil.copyfile(app / "project.tar.gz", stage / "project.tar.gz")
    with tarfile.open(stage / "snapshot.tar.gz", "w:gz") as archive:
        archive.add(snapshot, arcname=snapshot.name)
    (stage / "commit").write_text(sha + "\n")
    # Keep plaintext off disk, including on failure.
    with subprocess.Popen(["tar", "-C", config, "-czf", "-", "--", *names],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as tar:
        with tar.stdout:
            command("age", "-R", CONFIG / "recipients", "-o", stage / "config.tar.gz.age",
                    stdin=tar.stdout)
        check(tar.wait() == 0, "config archive failed")
    (stage / "SHA256SUMS").write_bytes(checksum_manifest(stage))
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + sha + "-" + secrets.token_hex(4)


def export_pi(stream):
    # The backup account can request an export, never select paths or commands.
    with (PROD / "control.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        before = active_pi()
        if before is None:
            stream.write(b"INACTIVE\n")
            return
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            name = prepare_pi(stage)
            check(active_pi() == before, "local prod restarted during export")
            stream.write(name.encode() + b"\n")
            for filename in BUNDLE:
                with (stage / filename).open("rb") as file:
                    stream.write(str(os.fstat(file.fileno()).st_size).encode() + b"\n")
                    shutil.copyfileobj(file, stream)


def read_id(line):
    if line == b"INACTIVE\n":
        return None
    name = line.decode().removesuffix("\n")
    check(ID.fullmatch(name), "invalid export response")
    return name


def receive_pi(stage, stream):
    name = read_id(stream.readline(100))
    if name:
        for filename in BUNDLE:
            size = int(stream.readline(16))
            check(0 < size <= LIMIT, "invalid local export size")
            with (stage / filename).open("xb") as file:
                while size:
                    chunk = stream.read(min(size, 65536))
                    check(chunk, "incomplete local export")
                    file.write(chunk)
                    size -= len(chunk)
    return name


def local(stage):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2400)
        sock.connect(SOCKET)
        with sock.makefile("rb") as stream:
            return receive_pi(stage, stream)


def remote(stage):
    keys = Path(os.environ["CREDENTIALS_DIRECTORY"])
    host = (keys / "host").read_text().strip()
    check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host), "invalid Debian host")
    options = ["-F", "/dev/null", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
               "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
               "-oUserKnownHostsFile=" + str(keys / "known_hosts"), "-oConnectTimeout=15",
               "-oServerAliveInterval=30", "-oServerAliveCountMax=3"]
    name = read_id(command("ssh", "-T", *options, "-i", keys / "prepare",
                           "prod-export-trigger@" + host, stdin=subprocess.DEVNULL))
    if name:
        batch = "".join(f"get /sets/{name}/{file} {file}\n" for file in ("ACTIVE", *BUNDLE))
        command("sftp", "-q", *options, "-i", keys / "read", "-b", "-",
                "prod-export-read@" + host, input=batch.encode(), cwd=stage)
        check((stage / "ACTIVE").read_bytes() == (name + "\n").encode(),
              "missing active Debian confirmation")
        (stage / "ACTIVE").unlink()
    return name


def verify_snapshot(path, temp):
    required = {"database.sqlite3", "database.sql", "schedule.xlsx", "schedule.json"}
    allowed = required | {"reminder_state_cache.json", "manifest.json"}
    files = {}
    root = None
    with tarfile.open(path, "r:gz") as archive:
        for entry in archive:
            parts = entry.name.split("/")
            if root is None:
                check(len(parts) == 1 and entry.isdir() and entry.name not in ("", ".", ".."),
                      "invalid snapshot root")
                root = entry.name
                continue
            check(len(parts) == 2 and parts[0] == root and entry.isfile()
                  and 0 <= entry.size <= LIMIT and parts[1] in allowed and parts[1] not in files,
                  "unexpected snapshot member")
            name = parts[1]
            with archive.extractfile(entry) as reader, (temp / name).open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            with (temp / name).open("rb") as reader:
                files[name] = {"size_bytes": entry.size,
                               "sha256": hashlib.file_digest(reader, "sha256").hexdigest()}
    manifest = json.loads((temp / "manifest.json").read_bytes())
    del files["manifest.json"]
    check(manifest["environment"] == "prod" and manifest["format_version"] == 1
          and required <= files.keys() and manifest["files"] == files,
          "invalid prod manifest")
    schedule = json.loads((temp / "schedule.json").read_bytes())
    check(schedule["source_sha256"] == files["schedule.xlsx"]["sha256"], "schedule mismatch")
    check(files["database.sqlite3"]["size_bytes"] >= 100, "empty database")
    with contextlib.closing(sqlite3.connect(
            f"file:{temp}/database.sqlite3?immutable=1", uri=True)) as db:
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "invalid database")


def verify(stage, name):
    sha = ID.fullmatch(name).group(1)
    check(checksum_manifest(stage) == (stage / "SHA256SUMS").read_bytes()
          and (stage / "commit").read_bytes() == (sha + "\n").encode(), "bundle mismatch")
    with (stage / "config.tar.gz.age").open("rb") as file:
        check(file.readline(32) == b"age-encryption.org/v1\n", "expected age ciphertext")
    for filename in ("project.tar.gz", "snapshot.tar.gz"):
        command("gzip", "-t", stage / filename)
    with tarfile.open(stage / "project.tar.gz", "r:gz") as archive:
        check(archive.pax_headers.get("comment") == sha and "reminder_bot.py" in archive.getnames(),
              "project release mismatch")
    temp = stage / ".verify"
    temp.mkdir(mode=0o700)
    verify_snapshot(stage / "snapshot.tar.gz", temp)
    shutil.rmtree(temp)


def pull(source):
    check(source in SOURCES, "unknown source")
    device = pin_mount((CONFIG / "uuid").read_text().strip())
    enter_directory(USB, device, 0, 0o711)
    enter_directory(source + "-prod", device, os.geteuid(), 0o700)
    check(shutil.disk_usage(".").free >= LIMIT, "insufficient USB space")
    # Keep paths relative to the pinned directory, even if the mount disappears.
    stage = Path(".incoming-" + secrets.token_hex(12))
    stage.mkdir(mode=0o700)
    try:
        name = (remote if source == "debian" else local)(stage)
        if name is None:
            print(f"{source} prod inactive, skipped")
            return
        check(not os.path.lexists(name), "duplicate bundle")
        verify(stage, name)
        stage.rename(name)
        command("sync", "-f", ".")
        print(f"{source} prod verified on USB: {name}")
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if sys.argv[1:2] == ["initialize"]:
            initialize(sys.argv[2])
        elif sys.argv[1:] == ["export-pi"]:
            export_pi(sys.stdout.buffer)
        else:
            pull(sys.argv[1])
    except Exception as error:
        # Never log SSH command lines, archive contents or config values.
        reason = str(error) if isinstance(error, BackupError) else ""
        print(f"USB backup failed ({type(error).__name__}) {reason}", file=sys.stderr)
        sys.exit(1)
