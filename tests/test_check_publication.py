import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts import check_publication as checks


ROOT = Path(checks.__file__).resolve().parents[1]
ZERO = "0" * 40


class PublicationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve()
        tools = self.repo / "bin"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        (tools / "python3").symlink_to(sys.executable)
        self.env = {
            "PATH": str(tools), "HOME": str(self.repo), "LC_ALL": "C",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_EMAIL": "test@example.org",
        }
        self.git("init", "--quiet", "-b", "dev")
        for path in (".githooks/pre-push", "scripts/check_publication.py"):
            (self.repo / path).parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / path, self.repo / path)
        self.hooks = self.repo / ".git/hooks"
        self.hooks.mkdir(exist_ok=True)

    def invoke(self, *args, data=b"", success=True):
        result = subprocess.run(args, cwd=self.repo, env=self.env, input=data, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stderr.decode(errors="replace"))
        return result

    def git(self, *args):
        return self.invoke("git", *args).stdout.decode().strip()

    def scan(self, *args, **kwargs):
        return self.invoke(sys.executable, "-I", "scripts/check_publication.py", *args, **kwargs)

    def commit(self, path, text, message="test"):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.git("add", "--force", "--", path)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def update(tip, old=ZERO):
        return f"refs/heads/dev {tip} refs/heads/dev {old}\n".encode()

    def test_artifacts_blocked_by_path_even_when_empty(self):
        for path in ("config/site.local.json", "config/site.json", ".tmp/x", "dev/.env",
                     "dev/.env.prod", "var/secret.KEY", "a/.ssh/config", "prod/known_hosts",
                     "a.sqlite3-wal", "backup/snapshots/prod/commit", "host.known_hosts",
                     "id_ed25519.pub", "b.xlsx", "d.TAR.GZ", "dump.sql", "auth.json"):
            with self.subTest(path=path):
                self.assertTrue(checks.blocked_path(path))
        self.assertFalse(checks.blocked_path("config/site.example.json"))

    def test_safe_example_and_fallback_without_gitleaks(self):
        tip = self.commit("config/site.example.json", '{"repository": "example-owner/reminder_bot"}')
        result = self.scan("--pre-push", data=self.update(tip))
        self.assertIn(b"brew install gitleaks", result.stderr)
        self.scan("--all")

    def test_index_uses_git_blob_even_after_worktree_redaction(self):
        path = self.repo / "config/site.example.json"
        path.parent.mkdir()
        token = "github_" + "pat_" + "A" * 36
        path.write_text('{"value": "' + token + '"}')
        self.git("add", "--", "config/site.example.json")
        path.write_text("{}")
        result = self.scan("--staged", success=False)
        self.assertNotIn(token.encode(), result.stdout + result.stderr)
        self.assertIn(b"site.example.json", result.stderr)
        (self.repo / ".gitignore").write_text("bin/\n")
        self.scan("--worktree")

    def test_deleted_secret_in_history_and_multiple_refs(self):
        safe = self.commit("ok", "safe")
        bad = self.commit("config/site.local.json", "{}")
        self.git("rm", "-q", "config/site.local.json")
        self.git("commit", "-qm", "Remove local config")
        tip = self.git("rev-parse", "HEAD")
        for base in (safe, ZERO, "f" * 40):
            result = self.scan("--pre-push", data=self.update(safe) + self.update(tip, base),
                               success=False)
            self.assertIn(bad[:12].encode(), result.stderr)
        self.scan("--all", success=False)
        self.scan("--pre-push", data=self.update(tip, bad))
        self.scan("--pre-push", data=self.update(ZERO, tip))

    def test_renaming_a_known_blob_rechecks_filename(self):
        old = self.commit("text", "same")
        tip = self.commit("subdir/key\nfile.pem", "same")
        self.scan("--pre-push", data=self.update(tip, old), success=False)

    def test_malformed_refs_do_not_print_input(self):
        raw = b"unexpected-private-data"
        result = self.scan("--pre-push", data=raw, success=False)
        self.assertNotIn(raw, result.stderr)

    def test_merge_only_change_is_checked(self):
        self.commit("base", "base")
        self.git("branch", "side")
        old = self.commit("left", "left")
        self.git("checkout", "-q", "side")
        self.commit("right", "right")
        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-commit", "side")
        tip = self.commit("database.db", "private")
        self.scan("--pre-push", data=self.update(tip, old), success=False)

    def test_secret_in_commit_or_annotated_tag_message(self):
        token = "gh" + "p_" + "B" * 40
        clean = self.commit("clean", "first")
        self.git("tag", "-a", "sample", "-m", token)
        tag = self.git("rev-parse", "sample")
        tip = self.commit("file", "content", token)
        for obj in (tag, tip):
            result = self.scan("--pre-push", data=self.update(obj, clean), success=False)
            self.assertNotIn(token.encode(), result.stderr)

    def test_gitleaks_failure_is_redacted_and_fails_closed(self):
        tip = self.commit("sample", "clean")
        tool = self.repo / "bin/gitleaks"
        for code in (1, 23):
            tool.write_text(f"#!/bin/sh\necho detector-output >&2\nexit {code}\n")
            tool.chmod(0o755)
            result = self.scan("--pre-push", data=self.update(tip), success=False)
            self.assertIn(b"Gitleaks", result.stderr)
            self.assertNotIn(b"detector-output", result.stderr)

    def test_local_install_preserves_hooks_stdin_args_and_exit_code(self):
        target = self.hooks / "pre-push"
        previous = '#!/bin/sh\nprintf "%s\\n" "$@" > args\n/bin/cat > refs\nexit 9\n'
        target.write_text(previous)
        target.chmod(0o755)
        (self.hooks / "commit-msg").write_text("unchanged")
        tool = self.repo / "my tool"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o700)
        for _ in range(2):
            self.scan("--install-hook", "--gitleaks", str(tool))
        self.assertEqual((self.hooks / checks.PREVIOUS).read_text(), previous)
        self.assertEqual((self.hooks / "commit-msg").read_text(), "unchanged")
        data = self.update(self.commit("file", "text"))
        result = self.invoke(target, "upstream", "local-path", data=data, success=False)
        self.assertEqual(result.returncode, 9)
        self.assertEqual((self.repo / "refs").read_bytes(), data)
        self.assertEqual((self.repo / "args").read_text(), "upstream\nlocal-path\n")
        tool.write_text("#!/bin/sh\nexit 1\n")
        result = self.invoke(target, "upstream", "local-path", data=data, success=False)
        self.assertNotEqual(result.returncode, 9)

    def test_shared_hook_directory_is_not_modified(self):
        shared = self.repo / "other"
        shared.mkdir()
        self.git("config", "core.hooksPath", str(shared))
        self.scan("--install-hook", success=False)
        self.assertEqual(list(shared.iterdir()), [])
        self.assertEqual(self.git("config", "core.hooksPath"), str(shared))

    def test_builtin_secret_rules(self):
        for value in ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "123456789" + ":" + "a" * 32,
                      '{"MAX_' + 'BOT_TOKEN": "samplevalue"}',
                      "BOT_" + "TOKEN=plaintext123456", "https://user:" + "private@host/"):
            with self.subTest(length=len(value)):
                self.assertTrue(checks.secret(value.encode()))
