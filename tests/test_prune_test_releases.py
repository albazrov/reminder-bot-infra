import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import prune_test_releases as cleanup


class TestRotation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / ".test-deploy"
        self.target = self.root / "test"
        self.target.mkdir()
        self.base.mkdir()
        (self.base / "step.lock").touch()
        self.versions = [self.base / f"{i:040x}" for i in range(8)]
        self.rollbacks = [self.base / f"rollback.{i:06d}" for i in range(6)]
        for i, path in enumerate(self.versions + self.rollbacks):
            path.mkdir()
            if path in self.versions:
                (path / "venv").mkdir()
            os.utime(path, (i, i))
        (self.base / "installed").write_text(self.versions[0].name)
        (self.target / "venv").symlink_to(self.versions[0] / "venv")
        (self.rollbacks[-1] / "venv").symlink_to(self.versions[1] / "venv")

    @unittest.skipIf(os.geteuid() == 0, "Очистка выполняется без root")
    @patch.object(cleanup, "active_pid", return_value="12")
    def test_preview_then_apply(self, pid):
        (self.base / "notes").mkdir()
        (self.base / ("a" * 40)).symlink_to(self.root)
        cleanup.prune(self.root, False)
        self.assertTrue(all(path.exists() for path in self.versions + self.rollbacks))
        cleanup.prune(self.root, True)
        self.assertEqual([p for p in self.versions if p.exists()],
                         self.versions[:2] + self.versions[-3:])
        self.assertEqual([p for p in self.rollbacks if p.exists()], self.rollbacks[-3:])
        self.assertTrue((self.base / "notes").is_dir())
        self.assertTrue((self.base / ("a" * 40)).is_symlink())
        self.assertEqual(cleanup.candidates(self.base, self.target), [])

    def test_unfinished_or_inconsistent(self):
        for name in ("pending", "installing"):
            marker = self.base / name
            marker.touch()
            with self.assertRaises(RuntimeError):
                cleanup.candidates(self.base, self.target)
            marker.unlink()
        (self.base / "installed").write_text(self.versions[2].name)
        with self.assertRaises(RuntimeError):
            cleanup.candidates(self.base, self.target)

    def test_link_through_obsolete_directory_blocks_cleanup(self):
        link = self.target / "venv"
        link.unlink()
        link.symlink_to(self.versions[2] / ".." / self.versions[0].name / "venv")
        self.assertTrue(link.is_dir())
        with self.assertRaisesRegex(RuntimeError, "noncanonical"):
            cleanup.candidates(self.base, self.target)

    def test_broken_rollback_blocks_cleanup(self):
        (self.rollbacks[-2] / "venv").symlink_to(self.root / "missing")
        with self.assertRaises(RuntimeError):
            cleanup.candidates(self.base, self.target)
