import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import bootstrap_debian as bootstrap
from scripts import test_release


class BootstrapDebianTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.sha = "a" * 40
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)

    def test_readiness_probes_fonts_even_with_old_installed_bootstrap(self):
        with patch.object(bootstrap.subprocess, "run") as process:
            process.return_value.returncode = 42
            with self.assertRaisesRegex(RuntimeError, "fonts-croscore"):
                bootstrap.as_environment_user("prod", "check")
            process.assert_called_once()
            args = process.call_args.args[0]
            self.assertEqual(args[2], "reminderbot-prod")
            self.assertIn("Arimo-", args[-2])
            self.assertIn("render_month_png", args[-2])

    def test_retention_example_only_for_new_debian_prod(self):
        with patch.object(bootstrap, "PROD_ROOT", self.root):
            for env in ("test", "prod"):
                project = self.root / env
                project.mkdir()
                bootstrap.seed_local_settings(project)
                config = project / bootstrap.CREDENTIALS[0]
                lines = config.read_text().splitlines()
                self.assertEqual("# REMINDER_BOT_PROD_BACKUP_KEEP=2" in lines, env == "prod")
                self.assertFalse(any(line.startswith("REMINDER_BOT_PROD_BACKUP_KEEP=") for line in lines))
                if env == "prod":
                    self.assertIn(f"REMINDER_BOT_BACKUP_DIR={self.root}/backup/snapshots", lines)
                    config.write_text("REMINDER_BOT_PROD_BACKUP_KEEP=5\n")
                    bootstrap.seed_local_settings(project)
                    self.assertEqual(config.read_text(), "REMINDER_BOT_PROD_BACKUP_KEEP=5\n")

    @staticmethod
    def release(environment, sha, destination):
        (destination / "requirements.txt").write_text("", encoding="utf-8")
        (destination / "reminder_bot.py").write_text("# fixture\n", encoding="utf-8")

    def test_interrupted_prepare_resumes_and_preserves_settings(self):
        if os.geteuid() == 0:
            self.skipTest("Подготовка выполняется от обычного пользователя")
        with (
            patch.object(bootstrap, "download_release", side_effect=self.release) as download,
            patch.object(bootstrap, "run") as run,
        ):
            real_run = subprocess.run
            fail_venv = True

            def execute(*args, **kwargs):
                nonlocal fail_venv
                if args[0] == "rsync":
                    return real_run(args, check=True, **kwargs)
                if fail_venv:
                    raise subprocess.CalledProcessError(1, args)

            run.side_effect = execute
            with self.assertRaises(subprocess.CalledProcessError):
                bootstrap.prepare(self.root, "test", self.sha)
            project = self.root / "test"
            self.assertTrue((project / ".runtime/bootstrap-source").is_dir())
            credentials = project / bootstrap.CREDENTIALS[0]
            contents = credentials.read_text(encoding="utf-8") + "# local settings\n"
            credentials.write_text(contents, encoding="utf-8")

            fail_venv = False
            bootstrap.prepare(self.root, "test", self.sha)
            bootstrap.prepare(self.root, "test", self.sha)
            with self.assertRaisesRegex(RuntimeError, "другого SHA"):
                bootstrap.prepare(self.root, "test", "b" * 40)
            self.assertEqual(download.call_count, 1)
            self.assertEqual(credentials.read_text(encoding="utf-8"), contents)
            self.assertTrue((project / ".runtime/backups/test").is_dir())
            self.assertFalse((project / ".runtime/bootstrap-source").exists())

    def test_refuses_existing_installation_and_links(self):
        if os.geteuid() == 0:
            self.skipTest("Подготовка выполняется от обычного пользователя")
        (self.root / "test").mkdir(mode=0o700)
        (self.root / "test/reminder_bot.py").touch()
        with (
            patch.object(bootstrap, "download_release") as download,
            self.assertRaisesRegex(RuntimeError, "чужой экземпляр"),
        ):
            bootstrap.prepare(self.root, "test", self.sha)
        download.assert_not_called()
        (self.root / "prod").symlink_to(self.root / "test", target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "приватный каталог"):
            bootstrap.prepare(self.root, "prod", self.sha)

    def test_prod_start_refuses_unapproved_sha(self):
        with (
            patch.object(bootstrap, "as_environment_user"),
            patch.object(bootstrap, "run") as run,
            patch.object(bootstrap, "approved_sha", return_value="b" * 40) as approved,
            patch.object(bootstrap, "sudo") as sudo,
        ):
            run.return_value.stdout = self.sha + "\n"
            with self.assertRaisesRegex(RuntimeError, "защищённой main"):
                bootstrap.start_service("prod")
            approved.assert_called_once_with("main")
            sudo.assert_not_called()

    def test_prod_and_test_have_separate_units_and_users(self):
        test_unit = (bootstrap.SCRIPTS / "systemd/reminderbot-test.service").read_text()
        prod_unit = (bootstrap.SCRIPTS / "systemd/reminderbot-prod.service").read_text()
        self.assertIn("User=reminderbot\n", test_unit)
        self.assertIn("User=reminderbot-prod\n", prod_unit)
        self.assertIn("--shm-dir /srv/reminderbot-production/state", prod_unit)
        self.assertNotIn(".test-deploy", prod_unit)

    def test_checks_main_push_ci_on_exact_sha(self):
        run = {
            "id": 13, "run_attempt": 1, "head_sha": self.sha, "head_branch": "main",
            "event": "push", "path": test_release.WORKFLOW,
            "head_repository": {"full_name": test_release.REPOSITORY},
            "status": "completed", "conclusion": "success",
        }
        with patch.object(test_release, "request", side_effect=[
            {"protected": True, "commit": {"sha": self.sha}},
            {"workflow_runs": [run]},
            {"jobs": [{"name": "Модульные тесты", "conclusion": "success"}]},
            [{"type": "pull_request"}, {"type": "required_status_checks",
              "parameters": {"required_status_checks": [{"context": "Модульные тесты"}]}}],
            {"protected": True, "commit": {"sha": self.sha}},
        ]) as request:
            self.assertEqual(test_release.approved_sha("main"), self.sha)
        self.assertEqual(request.call_args_list[0].args[0], "branches/main")
        self.assertIn("branch=main&event=push", request.call_args_list[1].args[0])

    def test_incomplete_kit_fails_before_sudo(self):
        with patch.object(bootstrap, "SCRIPTS", self.root), patch.object(bootstrap, "sudo") as sudo:
            with self.assertRaisesRegex(RuntimeError, "В комплекте отсутствует"):
                bootstrap.install_system_files()
            sudo.assert_not_called()

    def test_failed_first_start_stops_only_new_instance(self):
        for was_active in (False, True):
            with (
                self.subTest(was_active=was_active),
                patch.object(bootstrap, "as_environment_user"),
                patch.object(bootstrap.subprocess, "run") as process,
                patch.object(bootstrap, "require_stable_service", side_effect=RuntimeError("startup")),
                patch.object(bootstrap, "sudo") as sudo,
            ):
                process.return_value.returncode = 0 if was_active else 3
                with self.assertRaisesRegex(RuntimeError, "startup"):
                    bootstrap.start_service("test")
                self.assertEqual(sudo.call_count, 1 if was_active else 2)
                if not was_active:
                    sudo.assert_called_with("/usr/bin/systemctl", "stop", "reminderbot-test.service")
