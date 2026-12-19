import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backup as b


SHA = "a" * 40
NAME = f"20261219T121314Z-{SHA}-1234abcd"


class BackupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.stage = self.root / "stage"
        self.stage.mkdir(mode=0o700)

    def bundle(self, environment="prod", database=None, commit=SHA):
        snap = self.root / "2026-12-19T13-13-14"
        snap.mkdir()
        (snap / "schedule.xlsx").write_bytes(b"fixture")
        (snap / "schedule.json").write_text(json.dumps({
            "source_sha256": hashlib.sha256(b"fixture").hexdigest()}))
        (snap / "database.sql").write_bytes(b"sql")
        if database is None:
            with contextlib.closing(sqlite3.connect(snap / "database.sqlite3")) as db:
                db.execute("CREATE TABLE sample(id INTEGER)")
        else:
            (snap / "database.sqlite3").write_bytes(database)
        files = {f.name: {"size_bytes": f.stat().st_size,
                          "sha256": hashlib.sha256(f.read_bytes()).hexdigest()} for f in snap.iterdir()}
        (snap / "manifest.json").write_text(json.dumps({
            "environment": environment, "format_version": 1, "files": files}))
        with tarfile.open(self.stage / "snapshot.tar.gz", "w:gz") as archive:
            archive.add(snap, arcname=snap.name)
        with tarfile.open(self.stage / "project.tar.gz", "w:gz", pax_headers={"comment": commit}) as archive:
            archive.addfile(tarfile.TarInfo("reminder_bot.py"))
        (self.stage / "config.tar.gz.age").write_bytes(b"age-encryption.org/v1\nopaque")
        (self.stage / "commit").write_text(SHA + "\n")
        (self.stage / "SHA256SUMS").write_bytes(b.checksum_manifest(self.stage))

    def test_verified_bundle(self):
        self.bundle()
        b.verify(self.stage, NAME)
        self.assertEqual(set(p.name for p in self.stage.iterdir()), set(b.BUNDLE))

    def test_wrong_environment(self):
        self.bundle(environment="test")
        with self.assertRaisesRegex(b.BackupError, "manifest"):
            b.verify(self.stage, NAME)

    def test_corrupt_database_even_when_checksums_match(self):
        self.bundle(database=b"not a database" * 10)
        with self.assertRaises(sqlite3.DatabaseError):
            b.verify(self.stage, NAME)

    def test_wrong_git_commit(self):
        self.bundle(commit="c" * 40)
        with self.assertRaisesRegex(b.BackupError, "release"):
            b.verify(self.stage, NAME)

    def test_checksum_mismatch(self):
        self.bundle()
        (self.stage / "commit").write_text("wrong")
        with self.assertRaisesRegex(b.BackupError, "mismatch"):
            b.verify(self.stage, NAME)

    def test_no_transfer_if_wrong_usb(self):
        with patch.object(b, "CONFIG", self.root), patch.object(b, "remote") as remote, \
                patch.object(b, "command", return_value=b"wrong 8:1\n"):
            (self.root / "uuid").write_text("right")
            with self.assertRaisesRegex(b.BackupError, "USB mount"):
                b.pull("debian")
            remote.assert_not_called()

    def test_symlink_and_device_substitution(self):
        (self.root / "link").symlink_to(self.stage, target_is_directory=True)
        with self.assertRaises(OSError):
            b.enter_directory(self.root / "link", self.stage.stat().st_dev, os.geteuid())
        with self.assertRaises(b.BackupError):
            b.enter_directory(self.stage, self.stage.stat().st_dev + 1, os.geteuid())

    def test_inactive_and_incomplete(self):
        self.assertIsNone(b.receive_pi(self.stage, io.BytesIO(b"INACTIVE\n")))
        for raw in (b"", b"../no", NAME.encode() + b"\n512\nshort"):
            with self.assertRaises(b.BackupError):
                b.receive_pi(self.stage, io.BytesIO(raw))

    def test_restarted_pi_stops_before_transmission(self):
        (self.root / "control.lock").touch()
        stream = io.BytesIO()
        with patch.object(b, "PROD", self.root), patch.object(b, "prepare_pi", return_value=NAME), \
                patch.object(b, "active_pi", side_effect=[{"pid": 1}, {"pid": 2}]):
            with self.assertRaisesRegex(b.BackupError, "restarted"):
                b.export_pi(stream)
        self.assertEqual(stream.getvalue(), b"")

    def test_debian_requires_activity_confirmation(self):
        (self.root / "host").write_text("example.org")
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.root)), \
                patch.object(b, "command", side_effect=[NAME.encode(), b""]) as command:
            with self.assertRaises(FileNotFoundError):
                b.remote(self.stage)
            self.assertIn(b"/ACTIVE ACTIVE", command.call_args.kwargs["input"])

    def test_failed_debian_does_not_block_local_publication(self):
        self.bundle()
        (self.root / "uuid").write_text("configured")
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.root)

        def receive(stage):
            for file in self.stage.iterdir():
                (stage / file.name).write_bytes(file.read_bytes())
            return NAME

        run = b.command
        with patch.object(b, "CONFIG", self.root), patch.object(b, "pin_mount"), \
                patch.object(b, "enter_directory"), patch.object(b, "local", side_effect=receive), \
                patch.object(b, "remote", side_effect=TimeoutError), \
                patch.object(b, "command", side_effect=lambda *a: None if a[0] == "sync" else run(*a)):
            with self.assertRaises(TimeoutError):
                b.pull("debian")
            self.assertFalse(any(self.root.glob(".incoming-*")))
            b.pull("pi")
            self.assertTrue((self.root / NAME / "SHA256SUMS").is_file())
            with self.assertRaisesRegex(b.BackupError, "duplicate"):
                b.pull("pi")

    def test_scripts_parse(self):
        for script in Path(b.__file__).parent.glob("*.sh"):
            subprocess.run(["bash", "-n", script], check=True)

    def test_debian_wrapper_only_marks_stable_active_service(self):
        # Run the real wrapper against a fake status command and isolated export.
        source = (Path(b.__file__).parent / "prepare-active-debian.sh").read_text()
        source = source.replace("export PATH=/usr/bin:/bin", 'export PATH="$PWD:/usr/bin:/bin"')
        source = source.replace("/usr/local/libexec/reminderbot/prepare-prod-export.original",
                                '"$PWD/prepare"')
        source = source.replace("/srv/reminderbot-export/sets/", "$PWD/")
        source = source.replace("$(id -un)", "reminderbot-prod").replace("mv -T ", "mv ")
        if sys.platform == "darwin":
            source = source.replace("stat -c %g", "stat -f %g")
        (self.root / NAME).mkdir()
        (self.root / "prepare").write_text(f"#!/bin/bash\necho {NAME}\n")
        (self.root / "systemctl").write_text(
            "#!/bin/bash\ncat status\nif [[ -f changed ]]; then mv changed status; fi\n")
        for file in ("prepare", "systemctl"):
            (self.root / file).chmod(0o700)

        def run():
            return subprocess.run(["bash", "-c", source], capture_output=True, cwd=self.root)

        status = self.root / "status"
        status.write_text("LoadState=loaded\nActiveState=inactive\nMainPID=0\n")
        self.assertEqual(run().stdout, b"INACTIVE\n")
        status.write_text("LoadState=loaded\nActiveState=failed\nMainPID=0\n")
        self.assertNotEqual(run().returncode, 0)
        active = "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=1\nInvocationID="
        status.write_text(active + "a" * 32)
        (self.root / "changed").write_text(active + "b" * 32)
        self.assertNotEqual(run().returncode, 0)
        self.assertFalse((self.root / NAME / "ACTIVE").exists())
        self.assertEqual(run().stdout, (NAME + "\n").encode())
        self.assertEqual((self.root / NAME / "ACTIVE").read_text(), NAME + "\n")

    def test_pi_snapshot_uses_private_parent_and_prod_subdirectory(self):
        unit = (Path(b.__file__).parent / "reminderbot-usb-export@.service").read_text()
        self.assertIn(f"REMINDER_BOT_BACKUP_DIR={b.PROD}/backups/snapshots ", unit)
        self.assertIn(f"ReadWritePaths={b.PROD}/backups ", unit)
        prod = self.root.resolve()
        base = prod / "backups/snapshots"
        snapshot = base / "prod/ready"
        snapshot.mkdir(parents=True)
        with patch.object(b, "PROD", prod), patch.dict(os.environ, REMINDER_BOT_BACKUP_DIR=str(base)), \
                patch.object(b, "command", return_value=os.fsencode(snapshot)) as command:
            self.assertEqual(b.create_pi_snapshot(prod / "current"), snapshot)
            command.return_value = os.fsencode(base / "prod")
            with self.assertRaisesRegex(b.BackupError, "snapshot location"):
                b.create_pi_snapshot(prod / "current")
            os.environ["REMINDER_BOT_BACKUP_DIR"] = str(base.parent)
            command.reset_mock()
            with self.assertRaisesRegex(b.BackupError, "backup base"):
                b.create_pi_snapshot(prod / "current")
            command.assert_not_called()
