import importlib.util
import io
import logging
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

MODULE = Path(__file__).resolve().parents[1] / "mirror.py"
spec = importlib.util.spec_from_file_location("mirror_data", MODULE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

SHA = "a" * 40
NONCE = "f" * 64
PUBLIC = b"ADMIN_TG_ID=123\nGROUP_CHAT_ID=-55\nYANDEX_PUBLIC_URL=https://example.org\n"


class MirrorDataTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / "test/mirror-data"
        self.folder.mkdir(parents=True)
        for part in ("config", "data"):
            (self.root / "test" / part).mkdir()
        saved = self.root / "test/releases" / SHA / "test"
        saved.mkdir(parents=True)
        (saved / "commit").write_text(SHA)
        self.ctl = Mock(CONTROL=self.root / "control")
        self.ctl.current.return_value = self.root / "test/releases" / SHA / "test"
        patcher = patch.object(m, "PI", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.paths = {}
        for name in m.REQUIRED:
            path = self.root / name
            path.write_bytes(m.settings(PUBLIC)[0] if name == m.CREDS else b"{}")
            self.paths[name] = path

    def bundle(self, **updates):
        header = dict(v=1, env="test", sha=SHA, nonce=NONCE, created=time.time_ns(),
                      files=m.block_info(self.paths, []))
        header.update(updates)
        out = io.BytesIO()
        m.emit(out, self.paths, header)
        out.seek(0)
        return out

    def test_worker_stdin_starts_at_header_after_buffered_read(self):
        def read_in_child(cmd, *, stdin, **kwargs):
            result = original_run([sys.executable, "-IB", "-c",
                                   "import sys; sys.stdout.buffer.write(sys.stdin.buffer.readline())"],
                                  stdin=stdin, capture_output=True, check=True)
            self.assertEqual(result.stdout, data.splitlines(keepends=True)[0])

        original_run = subprocess.run
        data = self.bundle().getvalue() + b"x" * 32768
        path = self.root / "incoming"
        path.write_bytes(data)
        with patch.object(m.subprocess, "run", side_effect=read_in_child):
            for install in (False, True):
                with path.open("rb") as stream:
                    m.read_header(stream, "test", SHA)
                    if install:
                        stream.read()
                    m.validate_as_user(Mock(), "test", SHA, stream, install)

    def test_only_whitelisted_configuration_survives(self):
        creds = PUBLIC + (b'BOT_TOKEN="old-token"\nMAX_BOT_TOKEN=max-secret\n'
                          b'MAX_WEBHOOK_SECRET=private-value\nREMINDER_BOT_DB_PATH=/live\n'
                          b'REMINDER_BOT_BACKUP_DIR=/private\nOTHER_CREDENTIAL=unknown\n')
        (self.root / m.CREDS).write_bytes(creds)
        (self.root / m.CREDS).chmod(0o600)
        files, denied = m.config_files(self.root)
        self.assertEqual(files[m.CREDS], m.settings(PUBLIC)[0])
        self.assertEqual(denied, [b"old-token", b"max-secret", b"private-value"])
        self.assertEqual(set(files), {m.CREDS, m.CATALOG, m.TEMPLATES})
        with self.assertRaises(ValueError):
            m.settings(creds, cleaned=True)

    def test_cross_block_secret_in_sql_aborts_export(self):
        self.paths["database.sql"].write_bytes(b"x" * (m.BLOCK - 2) + b"hidden")
        with self.assertRaises(ValueError):
            m.block_info(self.paths, [b"hidden"])

    def test_duplicate_keys_and_symlinks_rejected(self):
        with self.assertRaises(ValueError):
            m.settings(PUBLIC + b"ADMIN_TG_ID=123\n")
        link = self.root / "link"
        link.symlink_to(self.root / m.CREDS)
        with self.assertRaises(OSError):
            m.plain(link)

    def test_replay_wrong_environment_and_version_rejected(self):
        for changed in ({"nonce": "e" * 64}, {"env": "prod"}, {"sha": "b" * 40}, {"v": 2},
                        {"created": time.time_ns() - 901 * 10**9},
                        {"created": time.time_ns() + 300 * 10**9}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                m.read_header(self.bundle(**changed), "test", SHA, NONCE)
        with self.assertRaises(ValueError):
            m.read_header(self.bundle(created=123), "test", SHA, None, 123)

    def test_malformed_headers_rejected(self):
        for key in ("../local", "log", "BOT_TOKEN", None):
            files = m.block_info(self.paths, [])
            if key is not None:
                files[key] = [1, NONCE]
            else:
                files[m.TEMPLATES] = [m.MAX_CONFIG + 1, NONCE]
            with self.assertRaises(ValueError):
                m.read_header(self.bundle(files=files), "test", SHA)
        with self.assertRaises(ValueError):
            m.read_header(io.BytesIO(b"X" * (m.MAX_HEADER + 1)), "test", SHA)

    def test_corruption_truncation_and_trailing_bytes_rejected(self):
        data = self.bundle().read()
        for broken in (data[:-1], data + b"extra", data[:-1] + b"!"):
            raw = io.BytesIO(broken)
            with tempfile.TemporaryDirectory(dir=self.root) as tmp, self.assertRaises(ValueError):
                m.unpack(raw, m.read_header(raw, "test", SHA), Path(tmp))

    def test_active_frozen_staging_and_activation_gate_rejected(self):
        self.ctl.service_state.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            m.check_cold(self.ctl, "test", None)
        self.ctl.service_state.assert_called_once_with("test", stopped=True)
        self.ctl.service_state.side_effect = None
        self.ctl.CONTROL.mkdir()
        for flag in (self.root / "test/data-frozen", self.root / "test/data-staging",
                     self.ctl.CONTROL / "test.env"):
            flag.write_bytes(b"")
            with self.assertRaises(ValueError):
                m.check_cold(self.ctl, "test", None)
            flag.unlink()
        self.assertEqual(m.check_cold(self.ctl, "test", None), SHA)

    def test_publish_only_validated_generation_preserves_previous(self):
        def fake(env, out, nonce):
            out.write(self.bundle(nonce=nonce).read())
        with (patch.object(m, "fetch", side_effect=fake),
              patch.object(m, "validate_as_user") as validate, redirect_stdout(io.StringIO())):
            for _ in range(3):
                m.pull(self.ctl, "test", None, self.folder, SHA)
            files = m.generations(self.folder)
            self.assertEqual(len(files), 2)
            self.assertEqual(files[-1].stat().st_mode & 0o777, 0o600)
            validate.side_effect = RuntimeError()
            with self.assertRaises(RuntimeError):
                m.pull(self.ctl, "test", None, self.folder, SHA)
            self.assertEqual(m.generations(self.folder), files)
            validate.side_effect = None
            self.ctl.current.return_value = self.root / "test/releases" / ("b" * 40) / "test"
            with self.assertRaises(ValueError):
                m.pull(self.ctl, "test", None, self.folder, SHA)
            self.assertEqual(m.generations(self.folder), files)

    def test_stage_refuses_existing_database_and_local_configuration(self):
        stamp = str(time.time_ns())
        (self.folder / (stamp + ".bundle")).write_bytes(self.bundle(created=int(stamp)).read())
        with patch.object(m, "validate_as_user") as validate:
            for name in ("data/reminder_bot.sqlite3", "data/reminder_bot.sqlite3-wal",
                         "config/reminder_bot_credentials.env"):
                path = self.root / "test" / name
                path.write_bytes(b"local")
                with self.assertRaises(ValueError):
                    m.stage(self.ctl, "test", None, self.folder, SHA, stamp, SHA)
                self.assertEqual(path.read_bytes(), b"local")
                path.unlink()
            validate.assert_not_called()

    def test_last_dataset_selects_retained_pair_even_if_code_advanced(self):
        stamp = str(time.time_ns())
        (self.folder / (stamp + ".bundle")).write_bytes(self.bundle(created=int(stamp)).read())
        newer = "b" * 40
        self.ctl.current.return_value = self.root / "test/releases" / newer / "test"
        user = Mock(pw_gid=1)
        def select(env, sha, account):
            self.assertTrue((self.root / "test/data-staging").exists())
            self.ctl.current.return_value = self.root / "test/releases" / sha / "test"
        self.ctl.select_release.side_effect = select
        with (patch.object(m, "validate_as_user") as validate, patch.object(m.os, "fchown"),
              redirect_stdout(io.StringIO())):
            with self.assertRaises(ValueError):
                m.stage(self.ctl, "test", user, self.folder, newer, stamp, newer)
            self.ctl.select_release.assert_not_called()
            validate.assert_not_called()
            m.stage(self.ctl, "test", user, self.folder, newer, stamp, SHA)
            self.ctl.select_release.assert_called_once_with("test", SHA, user)
            self.assertEqual(validate.call_args.args[2], SHA)
        self.assertEqual((self.root / "test/data-frozen").read_text().strip(), SHA)
        self.assertFalse((self.root / "test/data-staging").exists())
        self.assertEqual(self.ctl.offline.call_count, 2)

    def test_restore_failure_leaves_activation_blocked(self):
        stamp = str(time.time_ns())
        (self.folder / (stamp + ".bundle")).write_bytes(self.bundle(created=int(stamp)).read())
        self.ctl.offline.side_effect = RuntimeError("restore")
        with (patch.object(m, "validate_as_user"), patch.object(m.os, "fchown"),
              self.assertRaisesRegex(RuntimeError, "restore")):
            m.stage(self.ctl, "test", Mock(pw_gid=1), self.folder, SHA, stamp, SHA)
        self.assertEqual((self.root / "test/data-frozen").read_text().strip(), SHA)
        self.assertTrue((self.root / "test/data-staging").exists())

    def test_source_disallows_transition_pending_and_changed_deploy(self):
        marker = self.root / "installed"
        marker.write_text(SHA)
        source = ("bot", self.root, self.root, self.root)
        state = ("LoadState=loaded\nActiveState=active\nMainPID=1\nSubState=running\n"
                 f"InvocationID=id\nWorkingDirectory={self.root}\n")
        with (patch.dict(m.SOURCE, test=source), patch.object(m.pwd, "getpwnam", return_value=Mock(pw_uid=42)),
              patch.object(m.os, "geteuid", return_value=42),
              patch.object(m.subprocess, "run", return_value=Mock(stdout=state)) as run):
            self.assertEqual(m.source_state("test")[0], SHA)
            run.return_value.stdout = state.replace("active", "activating")
            with self.assertRaises(ValueError):
                m.source_state("test")
            run.return_value.stdout = state
            (self.root / "pending").touch()
            with self.assertRaises(ValueError):
                m.source_state("test")

    def test_only_pinned_ssh_identity_for_one_environment(self):
        with (patch.object(m, "plain", return_value=b"debian.example.net\n"),
              patch.object(m.subprocess, "run") as process):
            m.fetch("prod", io.BytesIO(), NONCE)
        command = list(map(str, process.call_args.args[0]))
        self.assertIn("-oStrictHostKeyChecking=yes", command)
        self.assertIn("/etc/reminderbot-data/prod/id_ed25519", command)
        self.assertIn("mirror-read-prod@debian.example.net", command)
        self.assertEqual(process.call_args.kwargs["input"], (NONCE + "\n").encode())

    def test_installer_shell_syntax(self):
        subprocess.run(["bash", "-n", MODULE.parent / "install.sh"], check=True)

    @unittest.skipUnless(os.environ.get("REMINDER_BOT_REPOSITORY"), "Укажите Git-копию бота")
    def test_native_snapshot_includes_uncheckpointed_wal_cache_and_workbook(self):
        project = Path(os.environ["REMINDER_BOT_REPOSITORY"]).resolve()
        with patch.object(sys, "path", [str(project)] + sys.path):
            from bot import config
            from bot.backup import BackupManager
            from tests.test_backup import BackupManagerTest
            state = self.root / "runtime"
            state.mkdir()
            backup = self.root / "work"
            backup.mkdir()
            db = self.root / "live.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA wal_autocheckpoint=0")
                conn.execute("CREATE TABLE services(id TEXT)")
                conn.execute("INSERT INTO services VALUES ('from-wal')")
                conn.commit()
                db.chmod(0o600)
                BackupManagerTest._write_workbook(state / m.XLSX)
                (state / m.CACHE).write_text('{"complete":true}')
                with patch.object(config, "service_registry_path", return_value=db):
                    snapshot = m.make_snapshot("test", self.root, state, backup)
                BackupManager._validate_snapshot(snapshot, "test")
                with closing(sqlite3.connect(snapshot / "database.sqlite3")) as copied:
                    self.assertEqual(copied.execute("SELECT id FROM services").fetchall(), [("from-wal",)])
                self.assertEqual((state / m.XLSX).read_bytes(), (snapshot / "schedule.xlsx").read_bytes())
                self.assertTrue(json.loads((snapshot / m.CACHE).read_bytes())["complete"])
                self.assertFalse((state / "backup.lock").exists())

                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                self.assertEqual(snapshot.parent, backup / "snapshots/test")
                self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
                parts = {p.name: p for p in snapshot.iterdir()}
                parts.update({k: self.paths[k] for k in m.CONFIG & self.paths.keys()})
                raw = io.BytesIO()
                stamp = time.time_ns()
                m.emit(raw, parts, dict(v=1, env="test", sha=SHA, nonce=NONCE,
                                        created=stamp, files=m.block_info(parts, [])))
                raw.seek(0)
                base = self.root / "test/backups/snapshots"
                (base / "test").mkdir(parents=True)
                with (patch.object(sys, "stdin", Mock(buffer=raw)),
                      patch.object(m.pwd, "getpwnam", return_value=Mock(pw_uid=os.geteuid()))):
                    if os.geteuid() == 0:
                        with patch.object(m.pwd, "getpwnam", return_value=Mock(pw_uid=42)), \
                                patch.object(m.os, "geteuid", return_value=42):
                            with patch.object(BackupManager, "_validate_snapshot",
                                              return_value=json.loads((snapshot / "manifest.json").read_bytes())):
                                m.worker("test", SHA, True)
                    else:
                        m.worker("test", SHA, True)
                imported = base / "test" / f"mirror-{stamp}"
                BackupManager._validate_snapshot(imported, "test")
                restored = self.root / "test/data/reminder_bot.sqlite3"
                target = self.root / "test/runtime"
                target.mkdir(mode=0o700)
                manager = BackupManager("test", target, ZoneInfo("UTC"), logging.getLogger("test"),
                                        backup_base=base, require_mount=False, registry_path=restored)
                with patch("bot.backup.assert_bot_stopped"):
                    manager.restore_snapshot(imported)
                self.assertEqual((target / m.CACHE).read_bytes(), (state / m.CACHE).read_bytes())
                self.assertEqual((target / m.XLSX).read_bytes(), (state / m.XLSX).read_bytes())
                with closing(sqlite3.connect(restored)) as copy:
                    self.assertEqual(copy.execute("SELECT id FROM services").fetchall(), [("from-wal",)])
