#!/usr/bin/python3
"""Подключить HTTPS для журнала работающего бота на выделенном Debian."""
import argparse
import fcntl
import ipaddress
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

SYSTEM = Path("/etc/systemd/system")
NGINX = Path("/etc/nginx")
WEBROOT = Path("/var/lib/reminder-report-acme")
HOOK = Path("/etc/letsencrypt/renewal-hooks/deploy/reminder-report")
CERTBOT = Path("/snap/bin/certbot")
PROD_ROOT = Path("/srv/reminderbot-production")
INSTANCES = {
    "test": (Path("/srv/reminder_bot/test"), "reminderbot", 8095),
    "prod": (PROD_ROOT / "prod", "reminderbot-prod", 8096),
}
LEGACY = "# reminder-report-test2\n"
MARKER = "# Managed by install_report_https.py\n"
RELOAD = """#!/bin/sh
set -eu
/usr/sbin/nginx -t
/usr/bin/systemctl reload nginx
"""
HTTP = MARKER + f"""server {{
    listen 80;
    server_name _;
    access_log off;
    location ^~ /.well-known/acme-challenge/ {{ root {WEBROOT}; }}
    location / {{ return 404; }}
}}
"""


def address(value):
    if re.fullmatch(r"[0-9.]+", value):
        try:
            ip = ipaddress.IPv4Address(value)
        except ValueError:
            pass
        else:
            if ip.is_global and not ip.is_multicast:
                return str(ip)
    elif (len(value) <= 253 and "." in value and re.search(r"[A-Za-z]$", value)
          and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                  for label in value.split("."))):
        return value.lower()
    raise argparse.ArgumentTypeError("Укажите публичный IPv4 или полное имя DNS без схемы, порта и пути.")


def certificate_args(name):
    target = (["--preferred-profile", "shortlived", "--ip-address", name]
              if re.fullmatch(r"[0-9.]+", name) else ["--domain", name])
    return [CERTBOT, "certonly", "--non-interactive", "--agree-tos",
            "--register-unsafely-without-email", "--keep-until-expiring",
            "--cert-name", name, "--webroot", "-w", WEBROOT, *target]


def proxy(name, port, backend):
    return MARKER + f"""server {{
    listen {port} ssl default_server;
    server_name {name};
    ssl_certificate /etc/letsencrypt/live/{name}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{name}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log off;
    if ($host != {name}) {{ return 404; }}
    location / {{ return 404; }}
    location ^~ /reports/ {{
        error_log /dev/null;
        client_max_body_size 128k;
        proxy_pass http://127.0.0.1:{backend};
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_cache off;
        proxy_buffering off;
        proxy_read_timeout 15s;
    }}
}}
"""


def service(env):
    project, user, backend = INSTANCES[env]
    return MARKER + f"""[Unit]
Description=Reminderbot {env} journal (loopback only)
After=reminderbot-{env}.service
PartOf=reminderbot-{env}.service
ConditionPathExists={project}/bot/report_server.py

[Service]
User={user}
Group={user}
WorkingDirectory={project}
ExecStart={project}/venv/bin/python -B -m bot.report_server --port {backend}
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_UNIX AF_INET
IPAddressDeny=any
IPAddressAllow=localhost
UMask=0077
LimitCORE=0

[Install]
WantedBy=reminderbot-{env}.service
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def output(*args):
    return run(*args, capture_output=True, text=True, timeout=15).stdout.strip()


def current(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise RuntimeError(f"Проверьте тип, владельца и права {path}")
    return path.read_text()


def install(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        file.write(content)
        os.fchmod(file.fileno(), mode)
    os.replace(file.name, path)


def verify_files(env, name, port, unit, dropin, setting):
    directory = NGINX / "conf.d"
    shared = current(directory / "reminder-report.conf")
    legacy = bool(shared and shared.startswith(LEGACY))
    if (shared != HTTP and not legacy
            and (shared is not None or (NGINX / "nginx.conf").exists())):
        raise RuntimeError("Обнаружен сторонний nginx. Настройте виртуальный хост вручную.")
    if legacy and env == "test" and (port != 443 or f"server_name {name};" not in shared):
        raise RuntimeError("Не совпадает прежний адрес журнала test.")
    other = "prod" if env == "test" else "test"
    other_site = current(directory / f"reminder-report-{other}.conf") or ""
    if (legacy and env == "prod" and port == 443) or f"listen {port} " in other_site:
        raise RuntimeError(f"Порт {port} уже используется журналом {other}. Выберите другой HTTPS-порт.")
    site = directory / f"reminder-report-{env}.conf"
    for path, expected in ((site, proxy(name, port, INSTANCES[env][2])), (unit, service(env)),
                           (dropin, setting), (HOOK, RELOAD)):
        old = current(path)
        if old is not None and old != expected:
            if legacy and env == "test" and old.startswith(LEGACY) and (
                    path == unit or (path == dropin and old.removeprefix(LEGACY) == setting.removeprefix(MARKER))):
                continue
            raise RuntimeError(f"Уже установлена другая конфигурация. Сверьте {path} вручную.")
    return legacy and env == "test"


def packages():
    http = NGINX / "conf.d/reminder-report.conf"
    if not (NGINX / "nginx.conf").exists():
        if output("ss", "-ltnH", "sport = :80"):
            raise RuntimeError("Порт 80 занят. Проверьте конфигурацию веб-сервера.")
        # Reserve our configuration before apt, so a failed installation can resume.
        install(http, HTTP)
    if not Path("/usr/sbin/nginx").exists() or not Path("/usr/bin/snap").exists():
        run("apt-get", "update", "-qq")
        run("apt-get", "install", "-y", "--no-install-recommends", "nginx-light", "snapd",
            env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    default = NGINX / "sites-enabled/default"
    if current(http) == HTTP and default.is_symlink() and default.resolve() == NGINX / "sites-available/default":
        default.unlink()
    run("install", "-d", "-m", "0755", WEBROOT / ".well-known/acme-challenge")
    run("nginx", "-t")
    run("systemctl", "enable", "--now", "nginx")
    run("systemctl", "reload", "nginx")
    if not CERTBOT.exists():
        run("systemctl", "enable", "--now", "snapd.socket")
        run("snap", "wait", "system", "seed.loaded", timeout=180)
        if not Path("/snap").exists():
            Path("/snap").symlink_to("/var/lib/snapd/snap")
        run("snap", "install", "certbot", "--classic")
    run("systemctl", "is-enabled", "--quiet", "snap.certbot.renew.timer")
    run("systemctl", "is-active", "--quiet", "snap.certbot.renew.timer")
    install(HOOK, RELOAD, 0o755)


def probe(base, *options):
    for attempt in range(20):
        try:
            for path, method, code in (("", "GET", "200"), ("api", "POST", "403")):
                actual = output("curl", "-q", "--noproxy", "*", "-sS", "--max-time", "3",
                                "-o", "/dev/null", "-w", "%{http_code}", "-X", method, *options, base + path)
                if actual != code:
                    raise RuntimeError(f"Проверка {base}{path} вернула HTTP {actual}, ожидался {code}.")
            return
        except (RuntimeError, subprocess.CalledProcessError):
            if attempt == 19:
                raise
            time.sleep(1)


def has_url(bot, value):
    pid = output("systemctl", "show", bot, "-p", "MainPID", "--value")
    if not pid.isdecimal() or int(pid) == 0:
        raise RuntimeError("Нет активного процесса бота.")
    return value.encode() in (Path("/proc") / pid / "environ").read_bytes().split(b"\0")


def configure(env, name, port):
    project, user, backend = INSTANCES[env]
    bot = f"reminderbot-{env}.service"
    unit = SYSTEM / f"reminderbot-report-{env}.service"
    dropin = SYSTEM / f"{bot}.d/report-url.conf"
    site = NGINX / f"conf.d/reminder-report-{env}.conf"
    url = f"https://{name}" + ("" if port == 443 else f":{port}") + "/reports/"
    value = f"REMINDER_REPORT_URL={url}"
    setting = MARKER + f"[Service]\nEnvironment={value}\n"
    run("systemctl", "is-active", "--quiet", bot)
    if re.fullmatch(r"[0-9.]+", name) and name not in output("hostname", "-I").split():
        raise RuntimeError("Укажите IPv4, назначенный этому серверу, либо DNS-имя для работы через NAT.")
    for field, expected in (("WorkingDirectory", str(project)), ("User", user)):
        if output("systemctl", "show", bot, "-p", field, "--value") != expected:
            raise RuntimeError(f"Не совпадает {field} службы {bot}.")
    # Credentials files override systemd. Check the effective URL under the service identity.
    probe_config = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from bot.config import load_credentials; import bot.report_server; "
                    "sys.exit(load_credentials().report_url != sys.argv[2])")
    try:
        run("runuser", "-u", user, "--", "env", value, project / "venv/bin/python", "-IB",
            "-c", probe_config, project, url, capture_output=True, timeout=30)
    except subprocess.CalledProcessError:
        raise RuntimeError("Проверьте наличие bot.report_server и REMINDER_REPORT_URL в настройках бота.") from None
    legacy = verify_files(env, name, port, unit, dropin, setting)
    if not Path("/usr/bin/ss").exists() and not Path("/usr/sbin/ss").exists():
        run("apt-get", "update", "-qq")
        run("apt-get", "install", "-y", "--no-install-recommends", "iproute2")
    if not legacy and current(site) is None and output("ss", "-ltnH", f"sport = :{port}"):
        raise RuntimeError(f"Порт {port} занят другой службой.")
    if current(unit) is None and output("ss", "-ltnH", f"sport = :{backend}"):
        raise RuntimeError(f"Локальный порт {backend} занят другой службой.")
    packages()
    run(*certificate_args(name))
    if current(unit) is None:
        with tempfile.TemporaryDirectory() as work:
            staged = Path(work) / unit.name
            staged.write_text(service(env))
            run("systemd-analyze", "verify", staged)
        install(unit, service(env))
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", unit.name)
    probe(f"http://127.0.0.1:{backend}/reports/")
    run("systemctl", "is-active", "--quiet", unit.name)
    new = not legacy and current(site) is None
    if new:
        install(site, proxy(name, port, backend))
    try:
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")
        probe(url, "--connect-to", f"{name}:{port}:127.0.0.1:{port}")
    except BaseException:
        if new:
            site.unlink()
            run("nginx", "-t")
            run("systemctl", "reload", "nginx")
        raise
    if current(dropin) is None:
        install(dropin, setting)
    run("systemctl", "daemon-reload")
    if not has_url(bot, value):
        run("systemctl", "try-restart", bot)
        time.sleep(15)
    run("systemctl", "is-active", "--quiet", bot)
    run("systemctl", "is-active", "--quiet", unit.name)
    if not has_url(bot, value):
        raise RuntimeError("Служба не приняла адрес журнала. Проверьте настройки systemd.")
    probe(url, "--connect-to", f"{name}:{port}:127.0.0.1:{port}")
    print(f"Журнал {env} подключён. Проверьте {url} из Telegram.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=INSTANCES)
    parser.add_argument("address", type=address)
    parser.add_argument("--https-port", type=int, choices=(443, 8443), default=443)
    args = parser.parse_args()
    if os.geteuid() or not Path("/etc/debian_version").is_file():
        parser.error("Нужны sudo и Debian с systemd.")
    os.umask(0o022)
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    deploy = (Path("/run/lock/reminderbot-test-deploy.lock") if args.environment == "test"
              else PROD_ROOT / "release/.deploy.lock")
    try:
        with Path("/run/reminderbot-report.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.environment == "prod" and not deploy.parent.exists():
                run("install", "-d", "-o", "root", "-g", INSTANCES["prod"][1], "-m", "0750", deploy.parent)
            with os.fdopen(os.open(deploy, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as release:
                fcntl.flock(release, fcntl.LOCK_EX | fcntl.LOCK_NB)
                configure(args.environment, args.address, args.https_port)
    except BlockingIOError:
        sys.exit("Уже выполняется установка или обновление. Повторите после завершения.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
