#!/usr/bin/env python3
"""Собрать воспроизводимый установочный архив зеркал Pi без данных и токенов."""
import gzip
import hashlib
import io
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ("scripts/raspberry_mirror.py", "scripts/test_release.py",
         "scripts/systemd/reminderbot-mirror@.service",
         "scripts/systemd/reminderbot-mirror-sync@.service",
         "scripts/systemd/reminderbot-mirror-sync@.timer",
         "docs/RASPBERRY_MIRRORS.md")


def main():
    out = ROOT / ".tmp/raspberry-mirrors.tar.gz"
    out.parent.mkdir(exist_ok=True)
    with out.open("wb") as target, gzip.GzipFile(
        fileobj=target, filename="", mode="wb", mtime=0
    ) as compressed, tarfile.open(fileobj=compressed, mode="w") as archive:
        for name in ("scripts", "scripts/systemd", "docs"):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            archive.addfile(directory)
        for name in FILES:
            data = (ROOT / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.mode = 0o755 if name.endswith("/raspberry_mirror.py") else 0o644
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    checksum = f"{hashlib.sha256(out.read_bytes()).hexdigest()}  {out.name}\n"
    out.with_name(out.name + ".sha256").write_text(checksum, encoding="ascii")
    print(checksum, end="")


if __name__ == "__main__":
    main()
