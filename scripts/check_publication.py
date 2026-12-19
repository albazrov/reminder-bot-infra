#!/usr/bin/env python3
"""Check infrastructure artifacts locally, without printing file contents."""
import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile


MAX_BYTES = 10 * 1024 * 1024
PREVIOUS = "pre-push.before-reminderbot"
OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})")
PRIVATE_DIRS = {
    ".tmp", ".ssh", ".aws", ".gnupg", ".codex", ".runtime", ".venv", "venv",
    "backup", "backups", "snapshots", "secrets", "credentials", "logs", "__pycache__",
}
PRIVATE_NAMES = (
    ".env", ".env.*", "*.env", "*.env.*", "*.local", "*.local.*", "credentials*",
    "reminder_bot_credentials*", "auth.json", "known_hosts*", "*.known_hosts", "authorized_keys*",
    "reminder_state_cache.json", "schedule.json", "reminder_bot_templates.json", "webapp_config.json",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", "*.key", "*.pem", "*.pub",
    "*.p12", "*.pfx", "*.kdbx", "*.age", "*.gpg", "*.asc", "*.crt", "*.cer",
    "*.sqlite*", "*.db", "*.db-*", "*.sql", "*.dump", "*.bak", "*.xlsx", "*.xls*",
    "*.ods", "*.log", "*.log.*", "*.bundle", "*.tar", "*.tar.*", "*.zip", "*.tgz",
    "*.gz", "*.xz", "*.bz2", "*.zst", "*.rar", "*.7z", "*.iso", "*.qcow*", "*.img",
    "*.vmdk", "*.vdi", "*.raw", "*.pyc", ".ds_store",
)
SECRETS = (
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|[A]GE-SECRET-KEY-|[P]uTTY-User-Key-File-",
    rb"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pours]_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{15,})",
    rb"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{24,}",
    rb"(?i)\b(?:https?|socks[45]?|ssh|postgres(?:ql)?|mysql)://[^\s/@:]+:[^\s/@]+@",
    rb'(?i)"(?:[A-Z0-9_]+_)?(?:TOKEN|PASSWORD|API_KEY|PRIVATE_KEY|WEBHOOK_SECRET|CLIENT_SECRET)"'
    rb'\s*:\s*"[^"\s$]{6,}"',
    rb"(?im)^\s*(?:export[ \t]+)?[\"']?(?:(?:MAX_)?BOT_TOKEN|MAX_WEBHOOK_SECRET|"
    rb"(?:[A-Z0-9_]+_)?(?:PASSWORD|API_KEY|PRIVATE_KEY|ACCESS_TOKEN|AUTH_TOKEN|CLIENT_SECRET))"
    rb"[\"']?\s*[:=]\s*[\"']?[a-zA-Z0-9_/+-]{6,}",
)
RULES = tuple(re.compile(pattern) for pattern in SECRETS)


class Blocked(Exception):
    """Only raise with safe diagnostics. Remote URLs may include credentials."""


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def blocked_path(path):
    item = PurePosixPath(path.lower())
    if "config" in item.parts[:-1] and path != "config/site.example.json":
        return True
    return (bool(PRIVATE_DIRS.intersection(item.parts[:-1]))
            or any(fnmatch.fnmatchcase(item.name, pattern) for pattern in PRIVATE_NAMES))


def secret(data):
    return any(pattern.search(data) for pattern in RULES)


def check_content(data, location, gitleaks):
    if len(data) > MAX_BYTES or b"\0" in data:
        raise Blocked(f"{location} — двоичный файл или размер больше 10 МиБ")
    if secret(data):
        raise Blocked(f"{location} — возможный секрет")
    if gitleaks:
        # Never pass data on the command line or forward raw detector output.
        status = subprocess.run(
            [gitleaks, "stdin", "--redact=100", "--no-banner", "--exit-code=23"],
            input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60,
        ).returncode
        if status == 23:
            raise Blocked(f"{location} — Gitleaks обнаружил возможный секрет")
        if status:
            raise Blocked("Ошибка Gitleaks. Требуется версия 8.19+ с командой stdin.")


def check_size(oid):
    if int(git("cat-file", "-s", oid)) > MAX_BYTES:
        raise Blocked(f"Объект {oid[:12]} больше 10 МиБ")


class Scanner:
    def __init__(self, tool=None, checksum=None):
        self.checked = 0
        self.commits = set()
        self.blobs = set()
        self.gitleaks = tool or shutil.which("gitleaks")
        if checksum and (not tool or not Path(tool).is_file()
                         or checksum != hashlib.sha256(Path(tool).read_bytes()).hexdigest()):
            raise Blocked("Изменилась локальная копия Gitleaks. Проверьте её и повторите установку хука.")
        if not self.gitleaks:
            print("Gitleaks не найден. Работают встроенные проверки. "
                  "Для дополнительной проверки на Mac выполните brew install gitleaks.",
                  file=sys.stderr)

    def file(self, revision, path, mode, oid=None):
        if secret(path):
            raise Blocked(f"{revision} — возможный секрет в имени файла")
        name = os.fsdecode(path)
        location = revision + " " + json.dumps(name, ensure_ascii=False)
        if blocked_path(name):
            raise Blocked(f"{location} — локальные настройки или закрытый артефакт")
        if mode not in (b"100644", b"100755"):
            raise Blocked(f"{location} — ссылка, подмодуль или нестандартный тип файла")
        if oid is None:
            with Path(name).open("rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        else:
            if oid in self.blobs:
                return
            check_size(oid)
            data = git("cat-file", "blob", oid)
            self.blobs.add(oid)
        check_content(data, location, self.gitleaks)
        self.checked += 1

    def staged(self):
        for entry in git("ls-files", "--stage", "-z").split(b"\0")[:-1]:
            header, path = entry.split(b"\t", 1)
            mode, oid, stage = header.split()
            if stage != b"0":
                raise Blocked("Разрешите конфликт в индексе")
            self.file("index", path, mode, oid.decode())

    def worktree(self):
        paths = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
        for path in paths.split(b"\0")[:-1]:
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            self.file("worktree", path, b"100644" if stat.S_ISREG(info.st_mode) else b"")

    def commit(self, oid):
        if oid in self.commits:
            return
        self.commits.add(oid)
        check_size(oid)
        data = git("cat-file", "commit", oid)
        check_content(data.partition(b"\n\n")[2], oid[:12] + " (сообщение)", self.gitleaks)
        # Compare merges with each parent. No rename detection: inspect every new path.
        changes = git("diff-tree", "--root", "--no-commit-id", "--no-abbrev", "-r", "-m",
                      "--no-renames", "--diff-filter=AMT", "-z", oid).split(b"\0")[:-1]
        if len(changes) % 2:
            raise Blocked("Неверный формат списка изменений Git")
        for header, path in zip(changes[::2], changes[1::2]):
            _, mode, _, blob, _ = header.split()
            self.file(oid[:12], path, mode, blob.decode())

    def history(self, tip, old=None):
        while git("cat-file", "-t", tip).strip() == b"tag":
            check_size(tip)
            tag = git("cat-file", "tag", tip)
            check_content(tag, tip[:12] + " (тег)", self.gitleaks)
            obj = tag.splitlines()[0].split()[1]
            if not OID.fullmatch(obj):
                raise Blocked("Некорректный объект тега")
            tip = obj.decode()
        if git("cat-file", "-t", tip).strip() != b"commit":
            raise Blocked("Ссылка должна указывать на коммит")
        revisions = [tip]
        if old:
            try:
                parent = git("rev-parse", "--verify", old + "^{commit}").strip().decode()
            except subprocess.CalledProcessError:
                pass  # Unknown remote base: include all ancestors instead of skipping them.
            else:
                revisions.append("^" + parent)
        for oid in git("rev-list", *revisions).decode().splitlines():
            self.commit(oid)

    def outgoing(self, raw):
        for record in raw.splitlines():
            fields = record.split()
            if len(fields) != 4 or not OID.fullmatch(fields[1]) or not OID.fullmatch(fields[3]):
                raise Blocked("Неверный список ссылок pre-push")
            _, tip, remote_ref, old = fields
            if tip.strip(b"0"):
                if secret(remote_ref):
                    raise Blocked("Возможный секрет в имени ссылки")
                self.history(tip.decode(), old.decode() if old.strip(b"0") else None)


def hooks_dir():
    return Path(os.fsdecode(git("rev-parse", "--git-path", "hooks").rstrip(b"\n")))


def install_hook(tool=None):
    if hooks_dir().resolve() != Path(os.fsdecode(git("rev-parse", "--git-common-dir").strip())).resolve() / "hooks":
        raise Blocked("Настроен отдельный core.hooksPath. Подключите проверку по docs/PUBLICATION.md.")
    folder = hooks_dir()
    if folder.is_symlink():
        raise Blocked("Каталог hooks является ссылкой. См. docs/PUBLICATION.md.")
    folder.mkdir(exist_ok=True)
    target = folder / "pre-push"
    previous = folder / PREVIOUS
    template = source = Path(".githooks/pre-push").read_bytes()
    if tool:
        path = Path(tool).resolve(strict=True)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise Blocked("Gitleaks должен быть исполняемым файлом")
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        options = f"--gitleaks {shlex.quote(str(path))} --checksum {checksum} "
        source = source.replace(b"--pre-push -- ", b"--pre-push " + options.encode() + b"-- ")
    if target.is_file() and not target.is_symlink() and target.read_bytes() == source:
        target.chmod(0o755)
        return
    managed = False
    if target.is_file() and not target.is_symlink():
        current = target.read_bytes()
        # Only replace a known launcher. Preserve custom code even under our marker.
        prefix, suffix = template.split(b"--pre-push -- ")
        managed = bool(re.fullmatch(
            re.escape(prefix) + rb"--pre-push (?:--gitleaks [^\n]+ --checksum [a-f0-9]{64} )?-- "
            + re.escape(suffix), current,
        ))
    if not managed and os.path.lexists(previous):
        raise Blocked("Уже есть сохранённый pre-push. Проверьте .git/hooks вручную.")
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise Blocked("Нестандартный pre-push. Подключите проверку по docs/PUBLICATION.md.")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as copy:
        copy.write(source)
    replacement = Path(copy.name)
    try:
        replacement.chmod(0o755)
        if target.exists() and not managed:
            os.link(target, previous)
        replacement.replace(target)
    finally:
        replacement.unlink(missing_ok=True)
    print("Локальная проверка pre-push установлена")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("install-hook", "pre-push", "all", "staged", "worktree"):
        modes.add_argument("--" + mode, action="store_true")
    parser.add_argument("--gitleaks", help="путь к проверенному исполняемому файлу Gitleaks")
    parser.add_argument("--checksum", help=argparse.SUPPRESS)
    parser.add_argument("remote", nargs="*")
    args = parser.parse_args()
    os.chdir(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    if args.install_hook:
        install_hook(args.gitleaks)
        return 0
    scanner = Scanner(args.gitleaks, args.checksum)
    if args.staged:
        scanner.staged()
    elif args.worktree:
        scanner.worktree()
    elif args.all:
        tips = git("for-each-ref", "--format=%(objectname)").decode().splitlines()
        head = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if head.returncode == 0:
            tips.append(head.stdout.strip().decode())
        for tip in set(tips):
            scanner.history(tip)
    else:
        raw = sys.stdin.buffer.read()
        scanner.outgoing(raw)
        previous = hooks_dir() / PREVIOUS
        if previous.is_file() and os.access(previous, os.X_OK):
            return subprocess.run([previous, *args.remote], input=raw).returncode
    print(f"Проверка пройдена. Коммитов {len(scanner.commits)}, проверено файлов {scanner.checked}.",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Blocked as error:
        sys.exit(f"Публикация остановлена. {error}")
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("Проверка не завершена. Проверьте репозиторий, права и Git. См. docs/PUBLICATION.md.")
