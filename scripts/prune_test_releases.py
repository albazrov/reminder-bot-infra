"""Debian test only. Caller holds the updater lock. Preview unless --apply."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

ROOT = Path("/srv/reminder_bot")
KEEP = 3


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def active_pid():
    output = subprocess.check_output(
        ["/usr/bin/systemctl", "show", "reminderbot-test.service",
         "-p", "ActiveState", "-p", "MainPID"], text=True, timeout=10,
    )
    values = dict(line.split("=", 1) for line in output.splitlines())
    require(values["ActiveState"] == "active" and int(values["MainPID"]) > 0,
            "test is not running")
    return values["MainPID"]


def recent(paths):
    return sorted(paths, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)[:KEEP]


def candidates(base, target):
    for marker in ("pending", "installing"):
        require(not os.path.lexists(base / marker), "deployment in progress")
    marker = base / "installed"
    require(stat.S_ISREG(marker.lstat().st_mode), "invalid installed marker")
    sha = marker.read_text().strip()
    require(re.fullmatch("[0-9a-f]{40}", sha), "invalid installed SHA")
    current = base / sha
    require((target / "venv").resolve(strict=True) == current / "venv",
            "installed version differs from running venv")
    releases, rollbacks = set(), set()
    for path in base.iterdir():
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            continue
        if re.fullmatch("[0-9a-f]{40}", path.name):
            releases.add(path)
        elif re.fullmatch(r"rollback\.[a-zA-Z0-9]{6}", path.name):
            rollbacks.add(path)
        else:
            continue
        require(info.st_uid == os.geteuid() and not path.is_mount(), "unsafe directory")
    require(current in releases, "unknown release")
    keep = {target, current, *recent(releases - {current}), *recent(rollbacks)}
    pending = list(keep)
    while pending:
        root = pending.pop()
        for name in ("venv", ".venv"):
            link = root / name
            if not link.is_symlink():
                continue
            # Retain intermediate links too. Fail closed on unexpected layouts.
            # A directory before ".." must exist even if normalization drops it.
            dest = Path(os.readlink(link))
            require(dest.is_absolute() and ".." not in dest.parts, "noncanonical venv link")
            require(dest.parent.parent == base and dest.name in ("venv", ".venv")
                    and dest.parent in releases | rollbacks and dest.resolve(strict=True).is_dir(),
                    "unexpected venv link")
            if dest.parent not in keep:
                keep.add(dest.parent)
                pending.append(dest.parent)
    return sorted((releases | rollbacks) - keep)


def prune(root, apply):
    base, target = root / ".test-deploy", root / "test"
    require(os.geteuid() != 0 and shutil.rmtree.avoids_symlink_attacks, "unsafe execution")
    for directory in (base, target):
        require(directory.resolve(strict=True) == directory and directory.is_dir()
                and directory.stat().st_uid == os.geteuid(), "unsafe test root")
    fd = os.open(base / "step.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b") as lock:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "invalid lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pid = active_pid()
        paths = candidates(base, target)
        if not apply:
            print("Preview:", len(paths), *(path.name for path in paths))
            return
        before = shutil.disk_usage(base).free
        for path in paths:
            shutil.rmtree(path)
        require(active_pid() == pid, "test restarted during cleanup")
        print("Test releases removed:", len(paths), "free space change MiB:",
              (shutil.disk_usage(base).free - before) // (1024 * 1024))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    prune(ROOT, parser.parse_args().apply)
