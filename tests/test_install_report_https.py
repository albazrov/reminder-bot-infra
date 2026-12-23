from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

from scripts import install_report_https as https


class ReportHttpsTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        for key in ("NGINX", "SYSTEM", "HOOK", "CERTBOT"):
            self.patch(https, key, self.root / key)
        self.command = self.patch(https, "run")
        self.output = self.patch(https, "output", side_effect=self.answer)
        self.patch(https.time, "sleep")
        self.url = self.patch(https, "has_url", return_value=True)
        self.env = "test"
        self.host = "journal.example.org"
        self.shared = https.NGINX / "conf.d/reminder-report.conf"
        self.site = https.NGINX / "conf.d/reminder-report-test.conf"
        self.patch(https, "print", create=True)
        https.CERTBOT.touch()

    def patch(self, obj, key, *args, **kwargs):
        patcher = patch.object(obj, key, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def answer(self, *args):
        if args[0] == "ss":
            return ""
        if args[0] == "curl":
            return "403" if args[-1].endswith("/api") else "200"
        project, user, _ = https.INSTANCES[self.env]
        return user if args[-2] == "User" else str(project)

    def test_strict_host_and_certificate_mode(self):
        self.assertEqual(https.address("Reports.Example.org"), "reports.example.org")
        for value in ("127.0.0.1", "10.0.0.1", "224.1.1.1", "0.0.0.0", "999.1.2.3", "localhost",
                      "a.-b.com", "a.b\n", "https://a.org/", "host.org:443", "x.org;#", "$host.net"):
            with self.subTest(value=value), self.assertRaises(https.argparse.ArgumentTypeError):
                https.address(value)
        ip = https.address("8.8.8.8")
        args = https.certificate_args(ip)
        self.assertEqual(args[-4:], ["--preferred-profile", "shortlived", "--ip-address", ip])
        self.assertIn("--keep-until-expiring", args)
        self.assertEqual(https.certificate_args(self.host)[-2:], ["--domain", self.host])

    def test_install_repeat_and_second_instance(self):
        self.url.side_effect = [False, True, True, True, False, True]
        https.configure("test", self.host, 443)
        (https.NGINX / "nginx.conf").touch()
        https.configure("test", self.host, 443)
        self.env = "prod"
        https.configure("prod", self.host, 8443)
        restarts = [c for c in self.command.call_args_list if c.args[:2] == ("systemctl", "try-restart")]
        self.assertEqual(restarts, [call("systemctl", "try-restart", f"reminderbot-{env}.service")
                                    for env in ("test", "prod")])
        self.assertIn("/.well-known/acme-challenge/", self.shared.read_text())
        self.assertNotIn("proxy_pass", self.shared.read_text())
        self.command.assert_any_call("systemctl", "is-active", "--quiet", "snap.certbot.renew.timer")
        self.assertIn("reload nginx", https.HOOK.read_text())
        self.assertEqual(https.HOOK.stat().st_mode & 0o777, 0o755)
        for env, port, suffix in (("test", 8095, ""), ("prod", 8096, ":8443")):
            unit = (https.SYSTEM / f"reminderbot-report-{env}.service").read_text()
            self.assertIn(f"PartOf=reminderbot-{env}.service", unit)
            self.assertIn(f"User={https.INSTANCES[env][1]}\n", unit)
            self.assertIn("IPAddressAllow=localhost", unit)
            self.assertIn("ProtectSystem=strict", unit)
            self.assertIn(f"bot.report_server --port {port}", unit)
            proxy = (https.NGINX / f"conf.d/reminder-report-{env}.conf").read_text()
            self.assertIn(f"proxy_pass http://127.0.0.1:{port};", proxy)
            self.assertIn("location / { return 404; }", proxy)
            self.assertIn("access_log off;", proxy)
            self.assertIn("location ^~ /reports/", proxy)
            setting = (https.SYSTEM / f"reminderbot-{env}.service.d/report-url.conf").read_text()
            self.assertIn(f"REMINDER_REPORT_URL=https://{self.host}{suffix}/reports/", setting)

    def test_conflict_precedes_changes(self):
        https.configure("test", self.host, 443)
        self.command.reset_mock()
        self.env = "prod"
        with self.assertRaisesRegex(RuntimeError, "443"):
            https.configure("prod", self.host, 443)
        self.assertFalse(any(c.args[0] in ("apt-get", "nginx", https.CERTBOT) for c in self.command.call_args_list))
        self.assertFalse((https.SYSTEM / "reminderbot-report-prod.service").exists())

    def test_foreign_ip_rejected_before_package_changes(self):
        with self.assertRaisesRegex(RuntimeError, "IPv4"):
            https.configure("test", "8.8.8.8", 443)
        self.command.assert_called_once_with("systemctl", "is-active", "--quiet", "reminderbot-test.service")

    def test_foreign_nginx_and_symlinks_are_untouched(self):
        https.NGINX.mkdir()
        (https.NGINX / "nginx.conf").touch()
        with self.assertRaisesRegex(RuntimeError, "nginx"):
            https.configure("test", self.host, 443)
        self.assertFalse(self.shared.exists())
        https.install(self.shared, https.HTTP)
        https.HOOK.symlink_to(self.root / "other")
        with self.assertRaisesRegex(RuntimeError, "владельца"):
            https.configure("test", self.host, 443)
        self.assertTrue(https.HOOK.is_symlink())

    def test_legacy_test_site_is_preserved(self):
        legacy = https.LEGACY + "server {\n    server_name journal.example.org;\n}\n"
        https.install(self.shared, legacy)
        (https.NGINX / "nginx.conf").touch()
        https.configure("test", self.host, 443)
        self.assertFalse(self.site.exists())
        self.assertEqual(self.shared.read_text(), legacy)
        with self.assertRaisesRegex(RuntimeError, "адрес"):
            https.configure("test", "other.example.org", 443)

    def test_unauthenticated_api_must_refuse_before_bot_restart(self):
        def unsafe(*args):
            if args[0] == "curl" and args[-1].startswith("https://"):
                return "200"
            return self.answer(*args)
        self.output.side_effect = unsafe
        with self.assertRaisesRegex(RuntimeError, "403"):
            https.configure("test", self.host, 443)
        self.assertFalse(self.site.exists())
        self.assertFalse((https.SYSTEM / "reminderbot-test.service.d/report-url.conf").exists())
        self.url.assert_not_called()

    def test_certbot_failure_keeps_http_for_retry_and_bot_untouched(self):
        def fail(*args, **kwargs):
            if args[0] == https.CERTBOT:
                raise subprocess.CalledProcessError(1, args)
        self.command.side_effect = fail
        with self.assertRaises(subprocess.CalledProcessError):
            https.configure("test", self.host, 443)
        self.assertEqual(self.shared.read_text(), https.HTTP)
        self.assertFalse(self.site.exists())
        self.assertFalse(https.SYSTEM.exists())
        self.command.side_effect = None
        (https.NGINX / "nginx.conf").touch()
        https.configure("test", self.host, 443)
        self.assertTrue(self.site.exists())


if __name__ == "__main__":
    unittest.main()
