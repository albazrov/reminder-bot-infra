from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import wizard_pi as pi


run_local = subprocess.run


def accept(label, action):
    return action()


class PiWizard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        for key in ("PACKAGE", "MIRRORS", "UNITS", "MODEL", "SYSTEMD", "SUDO"):
            self.enterContext(patch.object(pi, key, base / key))
        pi.MODEL.write_bytes(b"Raspberry Pi 5 Model B\x00")
        pi.SUDO.touch()
        pi.UNITS.mkdir()
        pi.SYSTEMD.mkdir()
        self.enterContext(patch.object(pi.sys, "platform", "linux"))
        self.uid = self.enterContext(patch.object(pi.os, "geteuid", return_value=1000))
        self.prompt = self.enterContext(patch("builtins.input", return_value=""))
        self.enterContext(patch("builtins.print"))
        self.run = self.enterContext(patch.object(pi.subprocess, "run", side_effect=self.command))
        self.missing = set()
        self.drop_in = ""

    def command(self, args, **kwargs):
        self.assertNotIn("shell", kwargs)
        if args[0] == "/usr/bin/dpkg-query":
            return subprocess.CompletedProcess(args, int(args[-1] in self.missing), stdout="installed")
        self.assertTrue(kwargs["check"])
        if args[0] == "/usr/bin/systemctl":
            kind = args[3].rsplit(".", 1)[1]
            return subprocess.CompletedProcess(
                args, 0, stdout=f"FragmentPath={pi.UNITS}/reminderbot-mirror-sync@.{kind}\n"
                f"DropInPaths={self.drop_in}\nNeedDaemonReload=no\n")
        return subprocess.CompletedProcess(args, 0)

    def privileged(self):
        return [call.args[0][2:] for call in self.run.call_args_list if call.args[0][0] == str(pi.SUDO)]

    def test_only_installs_and_checks_both_by_default(self):
        pi.setup_pi(accept)
        commands = self.privileged()
        controller = ["/usr/bin/python3", "-I", pi.PACKAGE / "scripts/raspberry_mirror.py"]
        self.assertEqual(commands[-3:], [controller + ["install"], controller + ["status", "test"],
                                         controller + ["status", "prod"]])
        self.assertEqual([cmd[0] for cmd in commands[:-3]], ["/usr/bin/mkdir"] * 3 + ["/usr/bin/python3"] * 5)
        for call in self.run.call_args_list:
            args = call.args[0]
            if pi.COPY_FILE in args:
                source = pi.SCRIPTS / args[-1].relative_to(pi.PACKAGE / "scripts")
                self.assertEqual(call.kwargs["input"], source.read_bytes())

    def test_install_missing_packages_and_enable_sync_timers_only(self):
        self.missing.add("git")
        self.prompt.return_value = "да"
        pi.setup_pi(accept)
        commands = self.privileged()
        self.assertEqual(commands[:2], [["/usr/bin/apt-get", "update"],
                                        ["/usr/bin/apt-get", "--no-remove", "-y", "install", "git"]])
        self.assertEqual([cmd for cmd in commands if cmd[0] == "/usr/bin/systemctl"], [
            ["/usr/bin/systemctl", "enable", "--now", "reminderbot-mirror-sync@test.timer",
             "reminderbot-mirror-sync@prod.timer"]])

    def test_overridden_unit_prevents_enabling_either_timer(self):
        self.drop_in = "/etc/override.conf"
        self.prompt.return_value = "да"
        with self.assertRaisesRegex(RuntimeError, "переопределения"):
            pi.setup_pi(accept)
        self.assertFalse(any("enable" in args for args in self.privileged()))

    def test_no_changes_on_existing_install_or_broken_link(self):
        for path in (pi.PACKAGE, pi.MIRRORS, pi.UNITS / pi.TEMPLATES[-1]):
            with self.subTest(path=path):
                path.symlink_to("missing")
                with self.assertRaisesRegex(RuntimeError, "Уже существует"):
                    pi.setup_pi(accept)
                self.assertTrue(path.is_symlink())
                path.unlink()
        self.run.assert_not_called()

    def test_requires_pi_and_non_root_operator(self):
        self.uid.return_value = 0
        with self.assertRaisesRegex(RuntimeError, "sudo"):
            pi.setup_pi(accept)
        self.uid.return_value = 1000
        pi.MODEL.write_bytes(b"Other ARM computer")
        with self.assertRaisesRegex(RuntimeError, "Raspberry Pi"):
            pi.setup_pi(accept)
        self.run.assert_not_called()

    def test_cancel_before_install(self):
        def step(label, action):
            if action is pi.preflight:
                return action()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            pi.setup_pi(step)
        self.assertEqual(self.privileged(), [])
        self.prompt.assert_not_called()

    def test_resume_only_writes_missing_files_and_rejects_mismatch(self):
        target = pi.PACKAGE / "scripts"
        target.mkdir(parents=True)
        for folder in (pi.PACKAGE, target):
            folder.chmod(0o755)
        ctl = target / "raspberry_mirror.py"
        ctl.write_bytes((pi.SCRIPTS / ctl.name).read_bytes())
        ctl.chmod(0o755)
        real_lstat = Path.lstat

        def owned(path):
            info = real_lstat(path)
            return type(info)((*info[:4], 0, *info[5:]))

        with patch.object(Path, "lstat", owned):
            pi.setup_pi(accept)
            copied = [cmd[-1] for cmd in self.privileged() if pi.COPY_FILE in cmd]
            self.assertEqual(len(copied), 4)
            self.assertNotIn(ctl, copied)
            self.run.reset_mock()
            ctl.write_bytes(b"other")
            with self.assertRaisesRegex(RuntimeError, "Перезапись запрещена"):
                pi.setup_pi(accept)
            self.assertFalse(any(pi.COPY_FILE in cmd for cmd in self.privileged()))
            self.assertEqual(ctl.read_bytes(), b"other")

    def test_publication_never_replaces_file_created_by_another_installer(self):
        target = pi.UNITS / "controller"
        command = [sys.executable, "-I", "-c", pi.COPY_FILE, "0755", target]
        run_local(command, check=True, input=b"first")
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        result = run_local(command, input=b"second", capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_bytes(), b"first")
        self.assertEqual(list(pi.UNITS.iterdir()), [target])
