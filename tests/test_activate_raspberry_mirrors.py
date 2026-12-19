import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import Mock, call, patch

from scripts import activate_raspberry_mirrors as activate

MODULE = Path(__file__).resolve().parents[1] / "mirror-data/mirror.py"
SPEC = importlib.util.spec_from_file_location("mirror_data", MODULE)
data = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(data)
SHA = "a" * 40
OTHER = "b" * 40


class SwitchTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.user = SimpleNamespace(pw_uid=42, pw_gid=42)
        self.ctl = Mock(ROOT=self.root, CONTROL=self.root / "control")
        self.ctl.account.return_value = self.user
        self.ctl.current.return_value = self.root / "releases" / OTHER / "test"
        self.data = Mock(wraps=data)
        self.data.stage = Mock()
        self.data.validate_as_user = Mock()
        self.stamp = str(time.time_ns())
        self.out = io.StringIO()
        self.enterContext(redirect_stdout(self.out))
        self.enterContext(redirect_stderr(self.out))
        for env in activate.ENVS:
            base = self.root / env
            folder = base / "mirror-data"
            folder.mkdir(parents=True)
            (base / "control.lock").touch()
            self.bundle(env).write_bytes(self.make_bundle(env))
            (base / "tokens").write_text("123\n" + "0" * 64 + "\n")
            (base / "max-tokens").write_text("MAX\n" + "1" * 64 + "\n")
        self.isatty = self.enterContext(patch.object(activate.sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(self.out, "isatty", return_value=True))
        self.confirm = self.enterContext(patch.object(activate, "confirm"))
        self.timers = self.enterContext(patch.object(activate, "timer_state", return_value="inactive"))

    def bundle(self, env):
        return self.root / env / "mirror-data" / f"{self.stamp}.bundle"

    def make_bundle(self, env):
        content = b"private-credential-never-print"
        files = {k: [len(content), hashlib.sha256(content).hexdigest()] for k in data.REQUIRED}
        header = dict(v=1, env=env, sha=SHA, nonce="d" * 64, created=int(self.stamp), files=files)
        return json.dumps(header).encode() + b"\n" + content * len(files)

    def plan(self, env="test", *, staged=False, missing=()):
        return activate.Plan(env, self.user, OTHER, SHA, self.stamp, missing,
                             activate.timer_names(env), staged)

    def test_default_is_read_only_even_when_both_selected(self):
        with patch.object(activate, "probe", side_effect=[self.plan(), self.plan("prod")]), \
                patch.object(activate, "switch") as switch:
            activate.execute(self.ctl, self.data, activate.ENVS, False)
        switch.assert_not_called()
        self.ctl.run.assert_not_called()
        self.ctl.layout.assert_not_called()
        self.ctl.activate.assert_not_called()
        self.data.stage.assert_not_called()
        self.confirm.assert_not_called()

    def test_bundle_integrity_and_cross_environment(self):
        path = self.bundle("test")
        self.assertEqual(activate.check_bundle(data, path, "test"), SHA)
        with self.assertRaises(ValueError):
            activate.check_bundle(data, path, "prod")
        blob = path.read_bytes()
        for bad in (blob[:-2], blob + b"x", blob[:-1] + b"X"):
            path.write_bytes(bad)
            with self.assertRaises(activate.Refusal):
                activate.check_bundle(data, path, "test")
        self.assertNotIn("private-credential", self.out.getvalue())

    def test_read_only_probe_checks_release_ca_history_and_frozen_install(self):
        project = self.root / "releases" / SHA / "test"
        (project / "venv/bin").mkdir(parents=True)
        (project / "venv/bin/python").touch()
        self.ctl.checked_release.return_value = project
        base = self.root / "test"
        with patch.object(activate.ssl, "create_default_context") as context:
            plan = activate.probe(self.ctl, data, "test", self.user)
            self.assertEqual(plan.sha, SHA)
            self.assertEqual(plan.current, OTHER)
            self.assertEqual(plan.missing, ())
            self.assertFalse(plan.staged)
            self.assertIn(self.stamp, self.out.getvalue())
            self.assertIn(SHA, self.out.getvalue())
            (base / "max-tokens").unlink()
            plan = activate.probe(self.ctl, data, "test", self.user)
            self.assertEqual(plan.missing, ("max-tokens",))
            context.return_value.load_verify_locations.side_effect = OSError("private")
            with self.assertRaisesRegex(activate.Refusal, "max-ca.pem"):
                activate.probe(self.ctl, data, "test", self.user)
            self.assertNotIn("private", self.out.getvalue())
            (base / "data-frozen").write_text(SHA)
            with self.assertRaisesRegex(activate.Refusal, "Закреплённая"):
                activate.probe(self.ctl, data, "test", self.user)
            self.ctl.current.return_value = project
            with self.assertRaisesRegex(activate.Refusal, "предыдущее восстановление"):
                activate.probe(self.ctl, data, "test", self.user)
            restored = base / "backups/snapshots/test" / f"mirror-{self.stamp}"
            restored.mkdir(parents=True)
            context.return_value.load_verify_locations.side_effect = None
            self.assertTrue(activate.probe(self.ctl, data, "test", self.user).staged)
            (base / "data-staging").touch()
            with self.assertRaisesRegex(activate.Refusal, "незавершённое"):
                activate.probe(self.ctl, data, "test", self.user)
        self.ctl.layout.assert_not_called()
        self.ctl.run.assert_not_called()

    def test_second_target_error_blocks_both_without_leaking_diagnostics(self):
        with patch.object(activate, "probe", side_effect=[self.plan(), OSError("not-for-output")]), \
                patch.object(activate, "switch") as switch:
            with self.assertRaises(activate.Refusal):
                activate.execute(self.ctl, self.data, activate.ENVS, True)
        switch.assert_not_called()
        self.assertNotIn("not-for-output", self.out.getvalue())
        self.ctl.run.assert_not_called()

    def test_rejects_pipe_and_cancelled_confirmation_before_any_change(self):
        plans = [self.plan(), self.plan("prod")]
        self.isatty.return_value = False
        with self.assertRaises(activate.Refusal):
            activate.switch(self.ctl, self.data, plans)
        self.isatty.return_value = True
        self.confirm.side_effect = [None] * 7 + [activate.Refusal("отмена")]
        with self.assertRaises(activate.Refusal):
            activate.switch(self.ctl, self.data, plans)
        self.ctl.run.assert_not_called()
        self.ctl.layout.assert_not_called()
        self.data.stage.assert_not_called()
        self.ctl.activate.assert_not_called()

    def test_preflight_validates_both_before_stopping_any_timer(self):
        self.data.validate_as_user.side_effect = [None, RuntimeError("rejected")]
        with self.assertRaises(RuntimeError):
            activate.switch(self.ctl, self.data, [self.plan(), self.plan("prod")])
        self.ctl.run.assert_not_called()
        self.data.stage.assert_not_called()
        self.ctl.activate.assert_not_called()

    def test_one_target_stops_only_its_timers_then_stages_and_activates_max(self):
        activate.switch(self.ctl, self.data, [self.plan("prod")])
        self.ctl.run.assert_called_once_with("/usr/bin/systemctl", "stop",
                                           "reminderbot-mirror-sync@prod.timer",
                                           "reminderbot-data@prod.timer")
        self.data.stage.assert_called_once_with(self.ctl, "prod", self.user,
                                                self.root / "prod/mirror-data", OTHER, self.stamp, SHA)
        self.ctl.activate.assert_called_once_with("prod", self.user, debian_stopped=True,
                                                 legacy_disabled=True, with_max=True)
        self.assertEqual(self.confirm.call_count, 4)

    def test_failed_second_stage_does_not_start_either_bot(self):
        self.data.stage.side_effect = [None, RuntimeError("offline check failed")]
        with self.assertRaises(RuntimeError):
            activate.switch(self.ctl, self.data, [self.plan(), self.plan("prod")])
        self.assertEqual(self.data.stage.call_count, 2)
        self.ctl.activate.assert_not_called()

    def test_staged_environment_is_never_restored_again(self):
        activate.switch(self.ctl, self.data, [self.plan(staged=True)])
        self.data.validate_as_user.assert_not_called()
        self.data.stage.assert_not_called()
        self.ctl.offline.assert_called_once_with("test", self.user)
        self.ctl.activate.assert_called_once()

    def test_enrollment_uses_hidden_prompts_without_displaying_hashes(self):
        plan = self.plan(missing=("tokens", "max-tokens"))
        with patch.object(activate.getpass, "getpass", side_effect=["123", "c" * 64, "d" * 64]):
            activate.switch(self.ctl, self.data, [plan])
        self.ctl.enroll.assert_called_once_with("test", "123", "c" * 64)
        self.ctl.enroll_max.assert_called_once_with("test", "d" * 64)
        self.assertNotIn("c" * 64, self.out.getvalue())
        self.assertNotIn("d" * 64, self.out.getvalue())

    def test_timer_that_did_not_stop_blocks_stage(self):
        self.timers.return_value = "active"
        with self.assertRaises(activate.Refusal):
            activate.switch(self.ctl, self.data, [self.plan()])
        self.data.stage.assert_not_called()
        self.ctl.activate.assert_not_called()

    def test_failure_after_first_start_reports_states_without_retry(self):
        self.ctl.service_state.side_effect = [{"ActiveState": "active"}, {"ActiveState": "failed"}]
        with patch.object(activate, "probe", side_effect=[self.plan(), self.plan("prod")]), \
                patch.object(activate, "switch", side_effect=RuntimeError("private-error")) as switch:
            with self.assertRaises(RuntimeError):
                activate.execute(self.ctl, self.data, activate.ENVS, True)
        switch.assert_called_once()
        self.assertIn("test Бот активен", self.out.getvalue())
        self.assertIn("prod Бот не активен", self.out.getvalue())
        self.assertNotIn("private-error", self.out.getvalue())

    def test_both_stage_before_first_activation(self):
        history = Mock()
        history.attach_mock(self.data.stage, "stage")
        history.attach_mock(self.ctl.activate, "activate")
        activate.switch(self.ctl, self.data, [self.plan(), self.plan("prod")])
        self.assertEqual([item[0] for item in history.mock_calls], ["stage", "stage", "activate", "activate"])
        self.assertEqual(self.ctl.run.call_args.args[2:],
                         activate.timer_names("test") + activate.timer_names("prod"))
        self.assertEqual(self.timers.call_args_list, [call(timer) for env in activate.ENVS
                                                    for timer in activate.timer_names(env)])
