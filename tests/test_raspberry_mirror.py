import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import raspberry_mirror as mirror


SHA = "a" * 40
OTHER = "b" * 40


def archive(sha=SHA, *, version=None, extra=(), missing=()):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz", pax_headers={"comment": sha}) as tar:
        for name in sorted(mirror.REQUIRED - set(missing)):
            data = (f'COMMIT_SHA = "{version or sha}"\n' if name == "bot/build_version.py"
                    else "content").encode()
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        for name, kind in extra:
            item = tarfile.TarInfo(name)
            item.type = kind
            item.linkname = "/outside"
            tar.addfile(item)
    return output.getvalue()


class Mirrors(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = SimpleNamespace(pw_name="reminderbot-test", pw_uid=os.getuid(),
                                    pw_gid=os.getgid(), pw_dir="/unused")
        self.base = self.root / "test"
        for env in mirror.ENVS:
            (self.root / env / "releases").mkdir(parents=True)
            (self.root / env / "config").mkdir()
        self.patched(mirror, "ROOT", self.root)
        self.patched(mirror, "CONTROL", self.root / "control")
        # На Mac не меняем владельца и эмулируем только соответствие uid/gid.
        self.patched(os, "chown")
        self.patched(os, "fchown")
        original = mirror.verify

        def verify(path, uid, gid, mode, **kwargs):
            original(path, os.getuid(), os.getgid(), mode, **kwargs)

        self.patched(mirror, "verify", verify)
        self.build = self.patched(mirror, "build_venv")
        self.state = self.patched(mirror, "service_state")
        self.run = self.patched(mirror, "run")

    def patched(self, obj, name, *args, **kwargs):
        mock = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def prepare(self, sha=SHA, data=None, env="test"):
        data = data if data is not None else archive(sha)
        path = self.root / "input.tar.gz"
        path.write_bytes(data)
        mirror.prepare(env, self.user, path, sha, hashlib.sha256(data).hexdigest())

    def test_prepare_is_idempotent_and_preserves_settings_and_mirror(self):
        config = self.base / "config" / mirror.CREDENTIALS
        config.write_bytes(b"private")
        self.prepare(data=archive(extra=[(".agents/skills", tarfile.SYMTYPE),
                                         ("reminder_bot_manage.sh", tarfile.SYMTYPE),
                                         ("credentials.env", tarfile.REGTYPE)]))
        first = mirror.current("test", self.user)
        self.prepare(data=(first / "project.tar.gz").read_bytes())
        self.build.assert_called_once()
        self.assertFalse((first / ".agents").exists())
        self.assertFalse((first / "credentials.env").exists())
        self.assertEqual((first / mirror.CREDENTIALS).resolve(), config)
        catalog = self.base / "config" / mirror.CATALOG
        catalog.write_bytes(b"custom")
        self.prepare(OTHER)
        self.assertEqual((self.base / "current" / mirror.CATALOG).read_bytes(), b"custom")
        self.assertEqual(mirror.current("test", self.user).parent.name, OTHER)
        self.assertTrue(first.is_dir())
        self.assertEqual(config.read_bytes(), b"private")
        self.assertFalse((self.root / "prod/current").exists())
        self.run.assert_not_called()

    def test_failure_does_not_replace_selected_release(self):
        self.prepare()
        self.build.side_effect = RuntimeError("pip failed")
        with self.assertRaises(RuntimeError):
            self.prepare(OTHER)
        self.assertEqual(mirror.current("test", self.user).parent.name, SHA)
        self.assertFalse((self.base / "releases" / OTHER).exists())

    def test_rejects_bad_tar_and_mismatched_sha(self):
        for data in (archive(OTHER), archive(version=OTHER), archive(missing=["requirements.txt"]),
                     archive(extra=[("../x", tarfile.REGTYPE)]),
                     archive(extra=[("/absolute", tarfile.REGTYPE)]),
                     archive(extra=[("bot/evil.py", tarfile.SYMTYPE)]),
                     archive(extra=[("bot/evil.py", tarfile.LNKTYPE)]),
                     archive(extra=[("bot/build_version.py", tarfile.REGTYPE)])):
            with self.subTest(digest=hashlib.sha256(data).hexdigest()):
                with self.assertRaises(RuntimeError):
                    self.prepare(data=data)
        self.build.assert_not_called()
        self.assertFalse((self.base / "current").exists())

    def test_rejects_checksum_mismatch_or_symlink_input(self):
        path = self.root / "archive"
        path.write_bytes(archive())
        with self.assertRaises(RuntimeError):
            mirror.read_archive(path, SHA, "0" * 64)
        link = self.root / "link"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            mirror.read_archive(link, SHA, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_snapshot_base_and_environment_are_explicit_private_mkdir_targets(self):
        self.patched(mirror, "account", return_value=self.user)
        self.patched(mirror, "directory")
        self.patched(mirror, "verify")
        create = self.patched(mirror, "as_bot")
        mirror.layout("test", create=True)
        snapshots = self.base / "backups/snapshots"
        create.assert_called_once_with(self.user, "/usr/bin/mkdir", "-p", "-m", "0700",
                                       snapshots, snapshots / "test", cwd="/")

    def test_install_does_not_start_or_enable(self):
        self.patched(mirror, "UNIT", self.root / "template")
        layout = self.patched(mirror, "layout")
        read = self.patched(mirror, "as_bot")
        mirror.install()
        mirror.install()
        self.assertEqual(layout.call_count, 4)
        self.assertEqual(read.call_count, 4)
        self.assertIn(mirror.SCRIPTS / "test_release.py", read.call_args.args)
        self.assertEqual([item.args[1] for item in self.run.call_args_list],
                         ["daemon-reload", "daemon-reload"])

    def test_no_tokens_or_paths_in_persistent_configuration(self):
        for name in (mirror.CREDENTIALS, mirror.TEMPLATES, mirror.CATALOG):
            mirror.root_file(self.base / "config" / name, b"", 0, 0o640)
        path = self.base / "config" / mirror.CREDENTIALS
        for key in ("BOT_TOKEN", "MAX_BOT_TOKEN", "REMINDER_BOT_BACKUP_DIR", "REMINDER_BOT_DB_PATH"):
            path.write_text(f" {key} = value")
            with self.assertRaises(RuntimeError):
                mirror.check_config("test", self.user)
        path.write_text("TIMEZONE=Europe/Moscow")
        mirror.check_config("test", self.user)
        path.chmod(0o644)
        with self.assertRaises(RuntimeError):
            mirror.check_config("test", self.user)

    def test_backup_restore_is_scoped_and_unprivileged(self):
        self.prepare()
        self.patched(mirror, "check_config")
        execute = self.patched(mirror, "as_bot")
        with self.assertRaises(RuntimeError):
            mirror.offline("test", self.user, "../../prod")
        execute.assert_not_called()
        mirror.offline("test", self.user, "2026-01-01")
        args = execute.call_args.args
        self.assertIn(self.base / "backups/snapshots/test/2026-01-01", args)
        self.assertIn("REMINDER_BOT_ENV=test", args)
        self.assertIn(f"REMINDER_BOT_BACKUP_DIR={self.base}/backups/snapshots", args)
        self.assertIn(f"REMINDER_BOT_DB_PATH={self.base}/data/reminder_bot.sqlite3", args)
        self.assertIn("/run/reminderbot-mirror-test", args)
        self.assertIn("restore", args)
        self.run.assert_not_called()

    def test_activation_requires_both_manual_checks(self):
        check = self.patched(mirror, "offline")
        for flags in ((False, True), (True, False)):
            with self.assertRaises(RuntimeError):
                mirror.activate("test", self.user, *flags)
        check.assert_not_called()
        self.run.assert_not_called()

    def test_reject_duplicate_old_and_wrong_bot_tokens(self):
        original = "100:" + "a" * 32
        digest = hashlib.sha256(original.encode()).hexdigest()
        mirror.enroll("test", "100", digest)
        with self.assertRaises(RuntimeError):
            mirror.enroll("prod", "100", digest)
        new = "100:" + "b" * 32
        self.patched(mirror.getpass, "getpass", side_effect=[original, "200:" + "b" * 32, new, new])
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                mirror.rotated_token("test")
        self.assertEqual(mirror.rotated_token("test"), new)
        with self.assertRaises(RuntimeError):
            mirror.rotated_token("test")
        self.assertNotIn(new, (self.base / "tokens").read_text())

    def test_max_requires_private_ca_and_rejects_env_injection(self):
        mirror.enroll_max("test", "0" * 64)
        with self.assertRaises(RuntimeError):
            mirror.enroll_max("prod", "0" * 64)
        ca = self.base / "config/max-ca.pem"
        with self.assertRaises(FileNotFoundError):
            mirror.max_settings("test", self.user)
        mirror.root_file(ca, b"not pem", 0, 0o640)
        with self.assertRaises(mirror.ssl.SSLError):
            mirror.max_settings("test", self.user)
        context = self.patched(mirror.ssl, "create_default_context")
        token = "b" * 32
        self.patched(mirror.getpass, "getpass", side_effect=[token + "\nINJECT=yes", token, token])
        with self.assertRaises(RuntimeError):
            mirror.max_settings("test", self.user)
        result = mirror.max_settings("test", self.user)
        self.assertIn("MAX_UPDATE_MODE=polling\n", result)
        self.assertIn(f"MAX_CA_FILE={ca}\n", result)
        context.return_value.load_verify_locations.assert_called_with(cafile=str(ca))
        self.assertNotIn(token, (self.base / "max-tokens").read_text())
        with self.assertRaises(RuntimeError):
            mirror.max_settings("test", self.user)

    def test_start_gate_exists_only_during_start_even_on_failure(self):
        self.prepare()
        self.patched(mirror, "offline")
        self.patched(mirror, "rotated_token", return_value="placeholder")
        self.patched(mirror.time, "sleep")
        self.state.return_value = {"ActiveState": "active", "MainPID": "50"}
        gate = mirror.CONTROL / "test.env"

        def start(*args):
            self.assertEqual(args, ("/usr/bin/systemctl", "start", "reminderbot-mirror@test.service"))
            self.assertTrue(gate.is_symlink())
            if Path("/proc/self/fd").is_dir():
                self.assertEqual(gate.read_text(), "BOT_TOKEN=placeholder\n")

        self.run.side_effect = start
        mirror.activate("test", self.user, True, True)
        self.assertFalse(os.path.lexists(gate))
        self.run.side_effect = subprocess.CalledProcessError(1, ["systemctl"])
        with self.assertRaises(subprocess.CalledProcessError):
            mirror.activate("test", self.user, True, True)
        self.assertFalse(os.path.lexists(gate))

    def test_prune_preserves_previous_pinned_and_incomplete_releases(self):
        self.prepare()
        releases = self.base / "releases"
        (releases / SHA / "keep").touch()
        incomplete = releases / ("f" * 40)
        incomplete.mkdir()
        foreign = releases / ("d" * 40)
        foreign.symlink_to(self.root / "prod")
        self.prepare(OTHER)
        self.prepare("c" * 40)
        self.assertTrue((releases / SHA).is_dir())
        self.assertTrue((releases / OTHER).is_dir())
        self.assertTrue(foreign.is_symlink())
        self.assertTrue(incomplete.is_dir())
        self.assertEqual(mirror.current("test", self.user, name="previous").parent.name, OTHER)
        (releases / SHA / "keep").unlink()
        mirror.freeze("test", self.user)
        mirror.prune("test", self.user)
        self.assertTrue((releases / SHA).is_dir())
        mirror.thaw("test", self.user, True, True)
        self.prepare("e" * 40)
        self.assertFalse((releases / SHA).exists())
        self.assertFalse((releases / OTHER).exists())
        self.assertTrue((releases / ("c" * 40)).is_dir())
        self.assertTrue((releases / ("e" * 40)).is_dir())
        self.assertTrue((self.root / "prod/config").is_dir())

    def test_two_new_releases_cannot_discard_the_last_matching_bundle(self):
        self.prepare()
        folder = self.base / "mirror-data"
        folder.mkdir(mode=0o700)
        created = 1700000000000000000
        bundle = folder / f"{created}.bundle"
        header = {"v": 1, "env": "test", "created": created, "sha": SHA}
        mirror.root_file(bundle, json.dumps(header).encode() + b"\nbody", 0, 0o600)
        self.prepare(OTHER)
        self.prepare("c" * 40)
        self.prepare("d" * 40)
        self.assertTrue(mirror.checked_release("test", SHA, self.user).is_dir())
        self.assertFalse((self.base / "releases" / OTHER).exists())
        mirror.select_release("test", SHA, self.user)
        self.assertEqual(mirror.current("test", self.user).parent.name, SHA)
        self.assertEqual(mirror.current("test", self.user, name="previous").parent.name, "d" * 40)

    def test_malformed_bundle_disables_prune(self):
        self.prepare()
        self.prepare(OTHER)
        folder = self.base / "mirror-data"
        folder.mkdir(mode=0o700)
        bundle = folder / "1700000000000000000.bundle"
        mirror.root_file(bundle, b"{}\n", 0, 0o600)
        with self.assertRaises(RuntimeError):
            mirror.prune("test", self.user)
        self.assertTrue(mirror.checked_release("test", SHA, self.user).is_dir())

    def test_manual_restore_and_activation_freeze_the_selected_release(self):
        self.prepare()
        mirror.freeze("test", self.user)
        self.assertEqual((self.base / "data-frozen").read_text().strip(), SHA)
        with self.assertRaises(RuntimeError):
            self.prepare(OTHER)
        with self.assertRaises(RuntimeError):
            mirror.thaw("test", self.user, True, False)
        marker = self.base / "data-staging"
        marker.touch()
        with self.assertRaises(RuntimeError):
            mirror.thaw("test", self.user, True, True)
        with self.assertRaises(RuntimeError):
            mirror.activate("test", self.user, True, True)
        marker.unlink()
        mirror.thaw("test", self.user, True, True)
        self.prepare(OTHER)
        self.assertEqual(mirror.current("test", self.user).parent.name, OTHER)

    def test_sync_skips_active_frozen_and_unchanged(self):
        self.prepare()
        fetch = self.patched(mirror, "release_git")
        approved = self.patched(mirror, "verified_sha")
        self.state.return_value = {"ActiveState": "active", "MainPID": "10"}
        mirror.sync("test", self.user)
        self.state.return_value = {"ActiveState": "inactive", "MainPID": "0"}
        mirror.freeze("test", self.user)
        mirror.sync("test", self.user)
        fetch.assert_not_called()
        mirror.thaw("test", self.user, True, True)
        fetch.return_value.stdout = SHA + "\trefs/heads/test\n"
        mirror.sync("test", self.user)
        approved.assert_not_called()
        self.run.assert_not_called()

    def test_sync_verifies_twice_and_keeps_current_on_branch_change(self):
        self.prepare()
        self.state.return_value = {"ActiveState": "inactive", "MainPID": "0"}
        fetch = self.patched(mirror, "release_git")
        fetch.return_value.stdout = OTHER + "\trefs/heads/test\n"
        self.patched(mirror.shutil, "disk_usage", return_value=SimpleNamespace(free=2 ** 32))
        approved = self.patched(mirror, "verified_sha", side_effect=[False, True, False, True, True])
        data = archive(OTHER)
        def download(user, branch, sha, dest):
            dest.write_bytes(data)
            return hashlib.sha256(data).hexdigest()
        received = self.patched(mirror, "download", side_effect=download)
        mirror.sync("test", self.user)
        received.assert_not_called()
        with self.assertRaises(RuntimeError):
            mirror.sync("test", self.user)
        self.assertEqual(mirror.current("test", self.user).parent.name, SHA)
        mirror.sync("test", self.user)
        self.assertEqual(mirror.current("test", self.user).parent.name, OTHER)
        self.assertEqual(approved.call_count, 5)
        self.assertTrue((self.base / "releases" / SHA / "test/commit").is_file())
        self.run.assert_not_called()

    def test_prod_sync_uses_main_and_requires_completed_deployment(self):
        self.state.return_value = {"ActiveState": "inactive", "MainPID": "0"}
        fetch = self.patched(mirror, "release_git")
        fetch.return_value.stdout = SHA + "\trefs/heads/main\n"
        check = self.patched(mirror, "as_bot")
        check.return_value.stdout = ""
        mirror.sync("prod", self.user)
        self.assertIn("refs/heads/main", fetch.call_args.args)
        self.assertIn("main", check.call_args.args)
        self.assertIn("--require-deployed", check.call_args.args)
        self.assertFalse((self.root / "prod/current").exists())

    def test_fetch_head_change_prevents_archiving(self):
        fetch = self.patched(mirror, "release_git")
        fetch.return_value.stdout = OTHER + "\n"
        destination = self.base / "archive"
        with self.assertRaises(RuntimeError):
            mirror.download(self.user, "test", SHA, destination)
        self.assertFalse(destination.exists())
        self.assertFalse(any("archive" in call.args for call in fetch.call_args_list))

    def test_no_autostart_or_shared_paths(self):
        unit = mirror.TEMPLATE.read_text()
        self.assertNotIn("[Install]", unit)
        self.assertIn("Restart=no", unit)
        self.assertIn("User=reminderbot-%i", unit)
        self.assertIn("ConditionPathExists=/run/reminderbot-mirror-control/%i.env", unit)
        self.assertIn("EnvironmentFile=/run/reminderbot-mirror-control/%i.env", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("Environment=REMINDER_BOT_BACKUP_DIR=/srv/reminderbot-mirrors/%i/backups/snapshots\n", unit)
        self.assertNotIn("/mnt/external_data", unit)
        self.assertEqual(set(mirror.environment("test")) & set(mirror.environment("prod")), set())


class SafetyChecks(unittest.TestCase):
    def test_unexpected_uid_or_public_mode_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file"
            path.touch(mode=0o600)
            with self.assertRaises(RuntimeError):
                mirror.verify(path, os.getuid() + 1, os.getgid(), 0o600)
            path.chmod(0o644)
            with self.assertRaises(RuntimeError):
                mirror.verify(path, os.getuid(), os.getgid(), 0o600)

    def test_fail_closed_on_unexpected_sudo_group_or_rule(self):
        user = SimpleNamespace(pw_name="reminderbot-test", pw_uid=500, pw_gid=500,
                               pw_shell="/usr/sbin/nologin", pw_dir=str(mirror.ROOT / "test/data"))
        group = SimpleNamespace(gr_name=user.pw_name, gr_mem=[])
        with patch.object(mirror.pwd, "getpwnam", return_value=user), \
                patch.object(mirror.pwd, "getpwall", return_value=[user]), \
                patch.object(mirror.grp, "getgrgid", return_value=group), \
                patch.object(os, "getgrouplist", return_value=[500, 27]) as groups, \
                patch.object(subprocess, "run") as run:
            with self.assertRaises(RuntimeError):
                mirror.account("test")
            groups.return_value = [500]
            for code, output in [(0, "ALL"), (1, "syntax error"),
                                 (0, "User reminderbot-test is not allowed to run sudo on host.\nALL"),
                                 (0, "User another is not allowed to run sudo on host.")]:
                run.return_value = subprocess.CompletedProcess([], code, output, "")
                with self.assertRaises(RuntimeError):
                    mirror.account("test")
            for code in (0, 1):
                run.return_value = subprocess.CompletedProcess(
                    [], code, "User reminderbot-test is not allowed to run sudo on pi4b.\n", "")
                self.assertEqual(mirror.account("test"), user)

    def test_reject_active_or_overridden_unit(self):
        base = (f"FragmentPath={mirror.UNIT}\nDropInPaths=\nActiveState=inactive\n"
                "MainPID=0\nUnitFileState=static\nNeedDaemonReload=no\n")
        with patch.object(mirror, "run") as run:
            for field in ("ActiveState=activating", "MainPID=42", "DropInPaths=/unsafe",
                          "UnitFileState=enabled", "NeedDaemonReload=yes"):
                run.return_value.stdout = base + field
                with self.assertRaises(RuntimeError):
                    mirror.service_state("test", stopped=True)
            run.return_value.stdout = base
            mirror.service_state("test", stopped=True)
