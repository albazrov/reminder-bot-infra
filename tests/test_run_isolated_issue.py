"""Exercise the host's detached-run and reconnect protocol with a fake guest."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40


class IsolatedIssueRecoveryTest(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / ".tmp/tests"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.application = self.root / "application checkout"
        self.application.mkdir()
        scripts = self.root / "scripts"
        scripts.mkdir()
        shutil.copy(ROOT / "scripts/run_isolated_issue.sh", scripts)
        self.write(scripts / "pilot_controller_ssh.sh", r"""
set -eu
case "$1" in
    'sudo -n true') ;;
    *'systemctl stop'*)
        echo stop >> "$TEST_VM_EVENTS"
        ;;
    *'systemd-run'*)
        bash -n
        echo launch >> "$TEST_VM_EVENTS"
        ;;
    *'printf "finished "'*)
        if [[ -f $TEST_VM_OUTAGE.once ]]; then
            mv "$TEST_VM_OUTAGE.once" "$TEST_VM_OUTAGE.seen"
            exit 255
        fi
        if [[ -f $TEST_VM_OUTAGE ]]; then exit 255; fi
        printf 'finished 0\nPILOT_STAGE\t2026-12-11 12:00:00 +0100\tGuest finished\n'
        ;;
    *'if test -f "$1"; then echo yes'*)
        echo yes
        ;;
    *'bash'*'-s'*)
        cat >/dev/null
        if [[ "$1" != *'/work'* ]]; then printf '%s\n' change.patch diff-base.txt tests.log review.json; fi
        ;;
    *'index-pack'*|*'context.md'*)
        cat >/dev/null
        ;;
    *'change.patch'*|*'diff-base.txt'*|*'tests.log'*|*'review.json'*)
        cat >/dev/null
        echo patch
        ;;
esac
""")
        self.write(self.root / "git", f"""
case " $* " in
    *" --show-toplevel "*) printf '%s\\n' "$2" ;;
    *" --verify "*) [[ "$2" == "$REMINDER_BOT_REPOSITORY" ]] && echo "{SHA}" ;;
    *" pack-objects "*) cat >/dev/null; echo pack ;;
    *" show "*) echo requirements ;;
esac
""", executable=True)
        self.write(self.root / "sleep", "exit 0\n", executable=True)
        self.context = self.root / "context.md"
        self.context.write_text("Test task\n")
        self.events = self.root / "events"
        self.outage = self.root / "outage"

    @staticmethod
    def write(path, source, executable=False):
        path.write_text("#!/bin/bash\n" + source.lstrip())
        if executable:
            path.chmod(0o700)

    def invoke(self, *options):
        return subprocess.run(
            ["bash", "scripts/run_isolated_issue.sh", "--qemu-service", *options,
             "reminder-pilot-base", "138", SHA, str(self.context)],
            cwd=self.root, capture_output=True, text=True, timeout=15,
            env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
                 "REMINDER_BOT_REPOSITORY": str(self.application), "TEST_VM_EVENTS": str(self.events),
                 "TEST_VM_OUTAGE": str(self.outage)},
        )

    def test_transient_outage_reconnects_without_manual_intervention(self):
        self.outage.with_suffix(".once").touch()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Переподключаемся", result.stdout)
        self.assertIn("Guest finished", result.stdout)
        self.assertEqual(self.events.read_text().splitlines(), ["launch"])

    def test_interrupt_during_observation_does_not_report_completion(self):
        self.outage.touch()
        self.write(self.root / "sleep", 'kill -INT "$PPID"', executable=True)
        result = self.invoke()
        self.assertEqual(result.returncode, 130)
        self.assertIn("Наблюдение прервано", result.stdout)
        self.assertNotIn("Пилот завершён", result.stdout)
        self.assertEqual(self.events.read_text().splitlines(), ["launch"])

    def test_attach_after_outage_does_not_restart_the_model(self):
        self.outage.touch()
        initial = self.invoke()
        self.assertEqual(initial.returncode, 75, initial.stdout + initial.stderr)
        output = next((self.root / ".tmp/isolated-issue-runs").iterdir())
        self.outage.unlink()

        attached = self.invoke("--attach", output.name)
        self.assertEqual(attached.returncode, 0, attached.stdout + attached.stderr)
        self.assertEqual(self.events.read_text().splitlines(), ["launch"])
        self.assertIn("Guest finished", (output / "timeline.md").read_text())
        for artifact in ("change.patch", "diff-base.txt", "tests.log", "review.json"):
            self.assertEqual((output / artifact).read_text().strip(), "patch")

        replayed = self.invoke("--attach", output.name)
        self.assertEqual(replayed.returncode, 0, replayed.stdout + replayed.stderr)
        self.assertEqual((output / "timeline.md").read_text().count("Guest finished"), 1)
        self.context.write_text("Changed task\n")
        mismatched = self.invoke("--attach", output.name)
        self.assertNotEqual(mismatched.returncode, 0)
        self.context.write_text("Test task\n")

        restarted = self.invoke("--restart-model", output.name)
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        self.assertEqual(self.events.read_text().splitlines(), ["launch", "stop", "launch"])
