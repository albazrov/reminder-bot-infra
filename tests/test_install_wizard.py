import fcntl
import io
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch, call

from scripts import install_wizard as w


class WizardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "session.json"
        self.sha = "a" * 40
        self.output = io.StringIO()
        self.enter(redirect_stdout(self.output))
        self.status = self.enter(patch.object(w, "status", return_value="inactive"))
        for key in ("run", "sudo", "install_system_files", "as_environment_user",
                    "start_service", "require_stable_service", "approved_sha"):
            setattr(self, "host_run" if key == "run" else key, self.enter(patch.object(w.host, key)))
        self.approved_sha.return_value = self.sha

    def enter(self, manager):
        result = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return result

    def play(self, *answers):
        with patch("builtins.input", side_effect=answers):
            w.interactive(self.root)

    def test_https_is_separate_and_requires_confirmation(self):
        self.status.return_value = "active"
        with self.assertRaises(w.Pause):
            self.play("9", "2", "example.org", "8443", "")
        self.sudo.assert_not_called()
        self.play("9", "2", "example.org", "8443", "HTTPS prod")
        self.sudo.assert_called_once_with("/usr/bin/python3", "-IB", w.host.SCRIPTS / "install_report_https.py",
                                          "prod", "example.org", "--https-port", "8443")
        self.assertFalse(self.state.exists())
        self.start_service.assert_not_called()

    def test_https_inactive_refused(self):
        with self.assertRaisesRegex(RuntimeError, "Сначала запустите"):
            self.play("9", "1")
        self.sudo.assert_not_called()

    def test_isolated_prod(self):
        self.status.side_effect = lambda unit: "absent" if unit == w.service("test") else "inactive"
        self.play("3", "да", "да", "да", "2", "да", "ЗАПУСТИТЬ prod", "да", "1", "да")
        self.install_system_files.assert_called_once_with(["prod"])
        self.start_service.assert_called_once_with("prod")
        self.sudo.assert_called_once_with("/usr/bin/systemctl", "enable", "reminderbot-prod.service")
        self.assertEqual(self.as_environment_user.call_args_list,
                         [call("prod", "prepare", self.sha), call("prod", "check")])
        self.assertTrue(w.load(self.state)["complete"])
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    @patch.object(w, "check_distinct_bots")
    def test_both_and_resume_without_second_start(self, distinct):
        with self.assertRaises(w.Pause):
            self.play("1", "да", "да", "да", "да", "2", "да", "2", "да", "ЗАПУСТИТЬ test", "")
        self.status.side_effect = lambda unit: "active" if unit == w.service("test") else "inactive"
        self.play("8", "да", "да", "2", "да", "да", "1", "1", "да", "да", "ЗАПУСТИТЬ prod", "да", "2")
        self.assertEqual(self.start_service.call_args_list, [call("test"), call("prod")])
        self.require_stable_service.assert_called_once_with("test", w.service("test"))
        self.sudo.assert_called_with("/usr/bin/systemctl", "enable", "--now", w.TIMER)
        self.assertEqual(w.load(self.state)["finished"], ["test", "prod"])
        self.host_run.assert_called_once()

    def test_transfer_requires_restore_then_separate_start(self):
        snapshot = "2026-12-22T00-05-54-a1b2c3"
        with self.assertRaises(w.Pause):
            self.play("4", "2", "да", "да", "да", "2", "да", snapshot,
                      "ВОССТАНОВИТЬ test", "да")
        self.assertEqual(self.as_environment_user.call_args.args[-1].name, snapshot)
        self.assertEqual(w.load(self.state)["restored"], ["test"])
        self.start_service.assert_not_called()

    def test_standalone_restore_never_starts(self):
        self.play("5", "3", "2026-12-22T00-05-54", "ВОССТАНОВИТЬ prod")
        self.assertEqual(self.as_environment_user.call_args.args[:2], ("prod", "restore"))
        self.install_system_files.assert_not_called()
        self.start_service.assert_not_called()

    def test_interrupted_restore_cannot_be_replayed(self):
        self.as_environment_user.side_effect = RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            self.play("5", "2", "2026-12-22T00-05-54", "ВОССТАНОВИТЬ test")
        with self.assertRaisesRegex(RuntimeError, "восстановление"):
            self.play("8")
        self.as_environment_user.assert_called_once()

    @patch.object(w, "check_distinct_bots", side_effect=RuntimeError("same"))
    def test_separate_install_checks_existing_peer(self, check):
        for mode, env in (("2", "test"), ("3", "prod")):
            answers = [mode] + ([] if mode == "2" else ["НОВЫЙ ПЛАН"])
            with self.assertRaisesRegex(RuntimeError, "same"):
                self.play(*answers, "да", "да", "да", "2", "да", "ЗАПУСТИТЬ " + env)
        self.assertEqual(check.call_count, 2)
        self.start_service.assert_not_called()

    @patch.object(w, "check_distinct_bots")
    def test_pause_at_timer_does_not_enable_autostart(self, check):
        with self.assertRaises(w.Pause):
            self.play("2", "да", "да", "да", "2", "да", "ЗАПУСТИТЬ test", "да", "1", "")
        self.sudo.assert_not_called()
        self.status.return_value = "active"
        self.play("8", "да", "2")
        self.sudo.assert_not_called()
        self.start_service.assert_called_once()

    def test_readiness_respects_running_plan_lock(self):
        with (self.root / "lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "Мастер уже запущен"):
                self.play("7")
        self.as_environment_user.assert_not_called()
        self.assertFalse(self.state.exists())
        self.play("7", "да", "да")
        self.assertEqual(self.as_environment_user.call_count, 2)
        self.assertFalse(self.state.exists())

    def test_readiness_does_not_start_or_install(self):
        self.status.return_value = "active"
        self.play("7", "да", "да")
        self.assertEqual(self.require_stable_service.call_count, 2)
        self.start_service.assert_not_called()
        self.install_system_files.assert_not_called()

    def test_readiness_rejects_bad_state_before_check(self):
        for state in ("unknown", "failed", "activating", "deactivating", "absent"):
            with self.subTest(state=state), self.assertRaises(RuntimeError):
                self.status.return_value = state
                self.play("7")
        self.as_environment_user.assert_not_called()

    def test_readiness_rejects_state_change_during_check(self):
        for state in ("unknown", "failed", "absent", "inactive"):
            with self.subTest(state=state), self.assertRaisesRegex(RuntimeError, "изменилось"):
                self.status.side_effect = ["active", state]
                self.play("7", "да")
        self.require_stable_service.assert_not_called()

    def test_readiness_allows_inactive_prod_without_test(self):
        self.status.side_effect = ["absent", "inactive", "inactive"]
        self.play("7", "да")
        self.as_environment_user.assert_called_once_with("prod", "check")
        self.require_stable_service.assert_not_called()

    def test_not_a_snapshot(self):
        with self.assertRaises(RuntimeError):
            self.play("5", "2", "../other")
        self.as_environment_user.assert_not_called()

    def test_duplicate_bots(self):
        for first, second in ((("a", "-"), ("a", "-")), (("a", "c"), ("b", "c"))):
            results = [SimpleNamespace(stdout=tg * 64 + "\n" + (mx * 64 if mx != "-" else mx))
                       for tg, mx in (first, second)]
            with patch.object(w.subprocess, "run", side_effect=results), self.assertRaises(RuntimeError):
                w.check_distinct_bots()

    def test_cancel_new_plan_keeps_previous(self):
        with self.assertRaises(w.Pause):
            self.play("3", "")
        with self.assertRaises(w.Pause):
            self.play("4", "")
        self.assertEqual(w.load(self.state)["mode"], "3")

    def test_stop_before_packages(self):
        with self.assertRaises(w.Pause):
            self.play("2", "")
        self.host_run.assert_not_called()
        self.sudo.assert_not_called()

    def test_missing_ci(self):
        self.approved_sha.return_value = None
        with self.assertRaises(RuntimeError):
            self.play("2", "да")
        self.install_system_files.assert_not_called()

    def test_changed_release_before_start(self):
        self.approved_sha.side_effect = [self.sha, "b" * 40]
        with self.assertRaises(RuntimeError):
            self.play("2", "да", "да", "да", "2", "да")
        self.start_service.assert_not_called()

    def test_resume_rejects_different_host(self):
        with self.assertRaises(w.Pause):
            self.play("3", "")
        with patch.object(w, "identity", return_value=["other"]), self.assertRaises(RuntimeError):
            self.play("8")

    def test_unknown_or_active_units_fail_closed(self):
        for state in ("unknown", "activating", "active", "failed"):
            self.status.return_value = state
            with self.assertRaises(RuntimeError):
                w.check_idle("test", fresh=True)

    def test_audit_no_sudo_or_session(self):
        with patch.object(w.sys, "argv", ["wizard", "--audit"]), patch.object(w.sys, "platform", "darwin"), \
                patch.object(w, "interactive") as menu, patch.object(w, "urlopen") as network:
            self.assertEqual(w.main(), 1)
            menu.assert_not_called()
            network.assert_not_called()
            self.assertFalse(self.state.exists())
            self.sudo.assert_not_called()

    def test_only_selected_units_are_installed(self):
        account = SimpleNamespace(pw_uid=42, pw_gid=42, pw_dir=str(w.host.SERVER_ROOT / "test"),
                                  pw_shell="/usr/sbin/nologin")
        with patch.object(w.host.pwd, "getpwnam", return_value=account), \
                patch.object(w.host, "install_directory"), patch.object(w.host, "install_once") as files:
            self.install_system_files.side_effect = ORIGINAL_INSTALL
            self.install_system_files(["test"])
        installed = [args.args[0].name for args in files.call_args_list]
        self.assertIn(w.TIMER, installed)
        self.assertNotIn(w.service("prod"), installed)


ORIGINAL_INSTALL = w.host.install_system_files
