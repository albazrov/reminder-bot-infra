#!/usr/bin/env python3
"""Build a private installation tree. Never load a site profile from a service."""
import argparse
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config/site.local.json"
EXAMPLE = ROOT / "config/site.example.json"
# Explicit installation contract. Exclude historical one-off migrations and experiments.
PAYLOAD = (
    "docs/RASPBERRY_MIRRORS.md",
    "mirror-data/install.sh",
    "mirror-data/mirror.py",
    "mirror-data/reminderbot-data@.service",
    "mirror-data/reminderbot-data@.timer",
    "scripts/activate_raspberry_mirrors.py",
    "scripts/bootstrap_debian.py",
    "scripts/install_wizard.py",
    "scripts/install_report_https.py",
    "docs/REPORT_HTTPS.md",
    "scripts/wizard_pi.py",
    "scripts/compact_pilot_disks.py",
    "scripts/compact_pilot_disks_admin.sh",
    "scripts/copy_pilot_disk_guest.sh",
    "scripts/deploy_test.sh",
    "scripts/export_test_db.py",
    "scripts/fetch_pilot_artifacts_sftp.sh",
    "scripts/import_test_db.py",
    "scripts/install_pilot_pf_admin.sh",
    "scripts/install_pilot_vm_service_admin.sh",
    "scripts/install_prod_deploy_debian.sh",
    "scripts/lima-pilot-firewall/reminder-pilot-interface.pf.in",
    "scripts/lima-pilot-firewall/reminder-pilot.nft",
    "scripts/lima-pilot-firewall/reminder-pilot.pf.in",
    "scripts/login_pilot_codex_admin.sh",
    "scripts/package_raspberry_mirrors.py",
    "scripts/pilot_controller_ssh.sh",
    "scripts/prepare_host.sh",
    "scripts/prepare_pilot_qemu_guest.sh",
    "scripts/prepare_pilot_squid_launchagent.py",
    "scripts/prepare_test_start.py",
    "scripts/raspberry_mirror.py",
    "scripts/refresh_prod_debian.py",
    "scripts/prune_test_releases.py",
    "scripts/refresh_test_debian.sh",
    "scripts/repair_single_nic_proxy_admin.sh",
    "scripts/request_prod_deploy.sh",
    "scripts/run_isolated_issue.sh",
    "scripts/run_lima_pilot_admin.sh",
    "scripts/run_single_nic_pilot_admin.sh",
    "scripts/setup_lima_pilot.py",
    "scripts/setup_single_nic_pilot.py",
    "scripts/sync_project_status.py",
    "scripts/systemd/reminderbot-mirror-sync@.service",
    "scripts/systemd/reminderbot-mirror-sync@.timer",
    "scripts/systemd/reminderbot-mirror@.service",
    "scripts/systemd/reminderbot-prod-deploy-guard.conf",
    "scripts/systemd/reminderbot-prod-deploy@.service",
    "scripts/systemd/reminderbot-prod-recover@.service",
    "scripts/systemd/reminderbot-prod.service",
    "scripts/systemd/reminderbot-test-deploy.service",
    "scripts/systemd/reminderbot-test-deploy.timer",
    "scripts/systemd/reminderbot-test.service",
    "scripts/test_release.py",
    "usb-backup/backup.py",
    "usb-backup/debian.conf",
    "usb-backup/install-debian.sh",
    "usb-backup/install-pi.sh",
    "usb-backup/pi.conf",
    "usb-backup/prepare-active-debian.sh",
    "usb-backup/reminderbot-usb-export.socket",
    "usb-backup/reminderbot-usb-export@.service",
    "usb-backup/reminderbot-usb@.service",
    "usb-backup/reminderbot-usb@.timer",
)


def require(ok, field):
    if not ok:
        raise ValueError(f"Проверьте {field}")


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), "повторяющиеся поля JSON")
    return dict(pairs)


def load(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 16384, "файл профиля")
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "владельца и права профиля (0600)")
        site = json.load(stream, object_pairs_hook=unique)
    validate(site)
    return site


def validate(site):
    example = json.loads(EXAMPLE.read_text())
    require(type(site) is dict and site.keys() == example.keys(), "набор полей профиля")
    for key in example:
        require(type(site[key]) is type(example[key]), key)
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_][a-zA-Z0-9._-]{0,99}",
                         site["repository"]) and not site["repository"].endswith(".git"), "repository")
    require(site["project_number"] > 0, "project_number")
    require(1024 <= site["vm_ssh_port"] <= 65535 and site["vm_ssh_port"] not in (3128, 13128), "vm_ssh_port")
    for key in ("vm_test_endpoint", "vm_prod_endpoint"):
        host, _, port = site[key].rpartition(":")
        require(port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535, key)
        require(re.fullmatch(r"[0-9.]+", host) and str(ipaddress.IPv4Address(host)) == host, key)
    for key in ("debian_host", "pi_host"):
        host = site[key]
        require(len(host) <= 253 and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                                         for label in host.split(".")), key)
        if re.fullmatch(r"[0-9.]+", host):
            ipaddress.IPv4Address(host)
    require(site["pi_host"].lower() != site["debian_host"].lower(), "разные хосты")
    require(re.fullmatch(r"[a-fA-F0-9]+(?:-[a-fA-F0-9]+)*", site["usb_uuid"]), "usb_uuid")
    require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*", site["timezone"]), "timezone")
    ZoneInfo(site["timezone"])
    times = site["usb_times"]
    require(1 <= len(times) <= 24 and all(isinstance(t, str) and re.fullmatch(
        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in times) and len(set(times)) == len(times), "usb_times")
    checkout = Path(site["checkout"])
    require(checkout.is_absolute() and ".." not in checkout.parts and
            not re.search(r"[\x00-\x1f]", site["checkout"]), "checkout")
    roots = [site[k] for k in ("test_root", "prod_root", "mirror_root")]
    require(all(re.fullmatch(r"/srv/[A-Za-z0-9][A-Za-z0-9_-]*", p) for p in roots)
            and len(set(roots)) == 3 and "/srv/reminderbot-export" not in roots, "раздельные каталоги /srv")
    require(re.fullmatch(r"/mnt/[A-Za-z0-9][A-Za-z0-9_-]*", site["usb_mount"]), "usb_mount")


def render(name, text, site):
    # Single pass: a replacement can itself be another default path.
    replacements = {
        "/srv/reminder_bot": site["test_root"],
        "/srv/reminderbot-production": site["prod_root"],
        "/srv/reminderbot-mirrors": site["mirror_root"],
        "/mnt/external_data": site["usb_mount"],
        "albazrov/reminder_bot": site["repository"],
        "Europe/Berlin": site["timezone"],
        "Europe/Samara": site["timezone"],
    }
    text = re.sub("|".join(map(re.escape, replacements)), lambda m: replacements[m[0]], text)
    if name.startswith("scripts/") and ("pilot" in name or "lima" in name):
        text = re.sub(r"(?<![0-9])61920(?![0-9])", str(site["vm_ssh_port"]), text)
    if name == "scripts/sync_project_status.py":
        owner, repo = site["repository"].split("/")
        text = text.replace('OWNER = "albazrov"', f'OWNER = "{owner}"')
        text = text.replace('f"{OWNER}/reminder_bot"', f'"{owner}/{repo}"')
        text = text.replace("PROJECT_NUMBER = 3", f'PROJECT_NUMBER = {site["project_number"]}')
    if name == "usb-backup/reminderbot-usb@.timer" and (
        site["usb_times"] != ["03:17", "15:17"] or site["timezone"] != "Europe/Berlin"
    ):
        entries = "\n".join(f'OnCalendar=*-*-* {t}:00 {site["timezone"]}' for t in site["usb_times"])
        text = re.sub(r"^OnCalendar=.*$", entries, text, flags=re.M)
        text = re.sub(r"^Description=.*$", "Description=Save %i prod on USB", text, flags=re.M)
    return text


def collect(site):
    manifest = json.loads((ROOT / "manifest.json").read_text())["files"]
    result = {}
    for name in PAYLOAD:
        require(name in manifest, f"обязательный файл {name}")
        meta = manifest[name]
        relative = Path(name)
        src = ROOT / relative
        require(src.resolve(strict=True) == src and src.is_file(), name)
        data = src.read_bytes()
        require(sha256(data).hexdigest() == meta["sha256"], f"контрольную сумму {name}")
        require(meta["mode"] in ("0644", "0755"), name)
        result[name] = (render(name, data.decode(), site), int(meta["mode"], 8))
    for name in ("scripts/bootstrap_debian.py", "scripts/deploy_test.sh",
                 "scripts/test_release.py", "scripts/raspberry_mirror.py", "scripts/run_isolated_issue.sh"):
        require(site["repository"] in result[name][0], name)
    return result


def build(site, parent):
    files = collect(site)
    # Private operator inputs are kept outside the installable payload.
    variables = dict(REMINDER_BOT_REPOSITORY=site["checkout"], DEBIAN_HOST=site["debian_host"],
                     PI_HOST=site["pi_host"], USB_UUID=site["usb_uuid"],
                     PILOT_TEST_ENDPOINT=site["vm_test_endpoint"], PILOT_PROD_ENDPOINT=site["vm_prod_endpoint"])
    env = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in variables.items())
    parent.mkdir(mode=0o700, exist_ok=True)
    require(parent.resolve() == parent and parent.is_dir(), "каталог сборки")
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        folder = Path(tmp) / "build"
        folder.mkdir(mode=0o700)
        hashes = []
        for name, (content, mode) in sorted(files.items()):
            target = folder / "payload" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode()
            target.write_bytes(data)
            target.chmod(mode)
            hashes.append(f"{sha256(data).hexdigest()}  {name}\n")
        (folder / "payload/SHA256SUMS").write_text("".join(hashes))
        local = folder / "operator.env"
        local.write_text(env)
        local.chmod(0o600)
        dest = parent / ("site-" + Path(tmp).name)
        require(not os.path.lexists(dest), "новый каталог сборки")
        folder.rename(dest)
        return dest


def check_checkout(path):
    root = Path(path).resolve(strict=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], env=env,
                                       stderr=subprocess.DEVNULL, text=True).rstrip("\n")

    try:
        require(Path(git("rev-parse", "--show-toplevel")).resolve() == root, "корень Git приложения")
        for filename in ("reminder_bot.py", "requirements.txt"):
            require((root / filename).is_file() and git("cat-file", "-t", "HEAD:" + filename) == "blob",
                    filename)
    except subprocess.CalledProcessError:
        raise ValueError("Проверьте Git-копию приложения и файлы HEAD") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "check", "build"))
    parser.add_argument("--profile", type=Path, default=PROFILE)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "init":
            with args.profile.open("xb") as out:
                out.write(EXAMPLE.read_bytes())
            print("Заполните", args.profile)
            return
        site = load(args.profile)
        example = json.loads(EXAMPLE.read_text())
        for key in ("repository", "checkout", "debian_host", "pi_host", "usb_uuid",
                    "vm_test_endpoint", "vm_prod_endpoint"):
            require(site[key] != example[key], f"{key} (остался пример)")
        check_checkout(site["checkout"])
        if args.action == "check":
            collect(site)
            print("Профиль и исходные файлы проверены.")
        else:
            print(build(site, ROOT / ".tmp"))
    except ipaddress.AddressValueError:
        parser.error("Проверьте IPv4 в адресах узлов и VM")
    except ZoneInfoNotFoundError:
        parser.error("Проверьте timezone")
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
