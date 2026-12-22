import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import configure_site as conf


class SiteTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.site = json.loads(conf.EXAMPLE.read_text())
        self.site.update(repository="other-owner/calendar-app", project_number=22,
                         test_root="/srv/my_test", prod_root="/srv/my_prod",
                         mirror_root="/srv/my_standby", usb_mount="/mnt/archive",
                         usb_times=["00:01", "12:45"], timezone="UTC", vm_ssh_port=59220)
        self.path = self.base / "site.json"
        self.path.write_text(json.dumps(self.site))
        self.path.chmod(0o600)

    def test_strict_settings(self):
        self.assertEqual(conf.load(self.path), self.site)
        for k, v in (("repository", "owner/../../test"), ("repository", "org/name;exit"),
                     ("project_number", True), ("usb_mount", "/mnt/shared folder"),
                     ("mirror_root", "/srv/my_prod"), ("test_root", "/srv/../etc"),
                     ("debian_host", "-Fconfig"), ("pi_host", "host\ncmd"),
                     ("usb_times", ["24:10"]), ("timezone", "../UTC"),
                     ("vm_ssh_port", 3128), ("usb_uuid", "$(id)"),
                     ("vm_test_endpoint", "host:22"), ("unknown", "bad")):
            with self.subTest(field=k), self.assertRaises(ValueError):
                conf.validate(dict(self.site, **{k: v}))

    def test_reject_duplicate_symlink_and_public_profile(self):
        self.path.write_text('{"repository":1,"repository":2}')
        with self.assertRaisesRegex(ValueError, "повтор"):
            conf.load(self.path)
        self.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            conf.load(self.path)
        link = self.base / "link"
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            conf.load(link)

    def test_nondefault_tree(self):
        p = conf.build(conf.load(self.path), self.base) / "payload"
        contents = {f.relative_to(p).as_posix(): f.read_text() for f in p.rglob("*") if f.is_file()}
        for name, text in contents.items():
            if name.endswith(".py"):
                compile(text, name, "exec")
            elif name.endswith(".sh"):
                subprocess.run(["bash", "-n", str(p / name)], check=True)
            for stale in ("albazrov/reminder_bot", "/srv/reminder_bot/", "/srv/reminderbot-production",
                          "/srv/reminderbot-mirrors", "/mnt/external_data", "61920", "Europe/Berlin",
                          self.site["debian_host"], self.site["pi_host"], self.site["usb_uuid"]):
                self.assertNotIn(stale, text, name)
        for name in ("scripts/test_release.py", "scripts/deploy_test.sh",
                     "scripts/bootstrap_debian.py", "scripts/raspberry_mirror.py",
                     "scripts/sync_project_status.py", "scripts/run_isolated_issue.sh"):
            self.assertIn(self.site["repository"], contents[name])
        for name in ("scripts/lima-pilot-firewall/reminder-pilot.pf.in",
                     "scripts/setup_single_nic_pilot.py", "scripts/pilot_controller_ssh.sh"):
            self.assertIn("59220", contents[name])
        self.assertIn("PROJECT_NUMBER = 22", contents["scripts/sync_project_status.py"])
        self.assertIn("/srv/my_test/test", contents["scripts/systemd/reminderbot-test.service"])
        self.assertIn("/srv/my_prod/prod", contents["mirror-data/mirror.py"])
        self.assertIn("/srv/my_standby", contents["usb-backup/backup.py"])
        self.assertIn("/mnt/archive", contents["usb-backup/reminderbot-usb@.service"])
        self.assertIn("OnCalendar=*-*-* 12:45:00 UTC", contents["usb-backup/reminderbot-usb@.timer"])
        self.assertIn("scripts/wizard_pi.py", contents)
        help_text = subprocess.check_output(
            [sys.executable, "-B", "scripts/install_wizard.py", "--help"], cwd=p, text=True)
        self.assertIn("--audit", help_text)
        self.assertNotIn("scripts/install_test_updaters_admin.sh", contents)
        for line in contents["SHA256SUMS"].splitlines():
            checksum, name = line.split("  ")
            self.assertEqual(hashlib.sha256((p / name).read_bytes()).hexdigest(), checksum)
        subprocess.run([sys.executable, "-IB", "scripts/package_raspberry_mirrors.py"],
                       cwd=p, check=True, stdout=subprocess.PIPE)

    def test_private_input_separation(self):
        self.site["checkout"] = "/Users/example/space and 'quote $(false)"
        one = conf.build(self.site, self.base)
        two = conf.build(self.site, self.base)
        self.assertNotEqual(one, two)
        self.assertEqual((one / "operator.env").stat().st_mode & 0o777, 0o600)
        result = subprocess.check_output(
            ["bash", "-ec", 'source "$1"; printf "%s" "$REMINDER_BOT_REPOSITORY"',
             "_", one / "operator.env"], text=True)
        self.assertEqual(result, self.site["checkout"])
        self.assertNotIn(self.site["checkout"], (one / "payload/scripts/run_isolated_issue.sh").read_text())

    def test_checkout_must_be_repository_root_with_app_at_head(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.base), "-c", "user.name=Test",
                            "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
                            "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)
        git("init")
        nested = self.base / "nested"
        nested.mkdir()
        for folder in (nested, self.base):
            for name in ("reminder_bot.py", "requirements.txt"):
                (folder / name).touch()
        git("add", "reminder_bot.py")
        git("commit", "-m", "incomplete")
        with self.assertRaises(ValueError):
            conf.check_checkout(self.base)
        git("add", "requirements.txt")
        git("commit", "-m", "complete")
        conf.check_checkout(self.base)
        with self.assertRaisesRegex(ValueError, "корень"):
            conf.check_checkout(nested)

    def test_missing_unit(self):
        manifest = json.loads((conf.ROOT / "manifest.json").read_text())
        del manifest["files"]["scripts/systemd/reminderbot-test.service"]
        with patch.object(conf.json, "loads", return_value=manifest), self.assertRaisesRegex(
                ValueError, "reminderbot-test.service"):
            conf.collect(self.site)
        self.assertNotIn("scripts/refresh_test_raspberry.sh", conf.PAYLOAD)

    def test_tampered_source(self):
        scripts = self.base / "scripts"
        scripts.mkdir()
        (scripts / "a.sh").write_text("echo altered\n")
        (self.base / "manifest.json").write_text(json.dumps({"files": {"scripts/a.sh": {"sha256": "bad"}}}))
        with patch.object(conf, "ROOT", self.base), patch.object(conf, "PAYLOAD", ("scripts/a.sh",)), self.assertRaisesRegex(ValueError, "контрольную"):
            conf.collect(self.site)

    def test_example_does_not_pass_real_check(self):
        with patch.object(sys, "argv", ["configure_site.py", "check", "--profile", str(self.path)]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as exc:
            conf.main()
        self.assertEqual(exc.exception.code, 2)
