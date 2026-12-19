import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import compact_pilot_disks
from scripts import setup_lima_pilot as setup


class LimaPilotIsolationTest(unittest.TestCase):
    def test_new_vm_uses_three_gib_disk(self):
        with patch.object(setup, "vm_listing", return_value=[]), patch.object(
            setup, "command"
        ) as command:
            setup.ensure_vm("reminder-pilot-base", 61920)

        args = command.call_args.args[0]
        self.assertEqual([arg for arg in args if arg.startswith("--disk=")], ["--disk=3"])

    def test_compaction_swap_restores_previous_disks_if_input_is_missing(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            first, new_first = folder / "base", folder / "base.new"
            second, new_second = folder / "work", folder / "work.new"
            first.write_text("original base")
            new_first.write_text("compact base")
            second.write_text("original work")

            def swap():
                return subprocess.run(
                    [sys.executable, "-c", compact_pilot_disks.SWAP_DISKS, "compact.Test",
                     str(first), str(new_first), str(second), str(new_second)],
                    capture_output=True,
                )

            self.assertNotEqual(swap().returncode, 0)
            self.assertEqual(first.read_text(), "original base")
            self.assertEqual(new_first.read_text(), "compact base")
            self.assertEqual(second.read_text(), "original work")

            new_second.write_text("compact work")
            self.assertEqual(swap().returncode, 0)
            self.assertEqual(first.read_text(), "compact base")
            self.assertEqual(second.read_text(), "compact work")
            self.assertEqual((folder / "base.before-compact.Test").read_text(), "original base")
            self.assertEqual((folder / "work.before-compact.Test").read_text(), "original work")

    def test_endpoint_accepts_ipv4_and_ipv6_and_rejects_names(self):
        self.assertEqual(setup.endpoint("test=192.0.2.1:22"), ("test", "192.0.2.1", 22, "tcp"))
        self.assertEqual(
            setup.endpoint("prod=[2001:db8::1]:443"), ("prod", "2001:db8::1", 443, "tcp")
        )
        with self.assertRaises(argparse.ArgumentTypeError):
            setup.endpoint("test=localhost:22")

    def test_pf_requires_parent_anchor_and_counts_only_pilot_user(self):
        first = subprocess.CompletedProcess([], 0, stdout=b"Status: Enabled\n")
        main = subprocess.CompletedProcess([], 0, stdout=b'anchor "reminder-pilot" quick all\n')
        rules = subprocess.CompletedProcess(
            [], 0, stdout=(
                b"@0 pass out quick on lo0 proto tcp user = 504\n"
                b"  [ Evaluations: 4 Packets: 8 Bytes: 5 States: 0 ]\n"
                b"@1 block drop out quick proto tcp user = 504\n"
                b"  [ Evaluations: 4 Packets: 21 Bytes: 5 States: 0 ]\n"
                b"@2 block drop out quick proto udp user = lima-pilot\n"
                b"  [ Evaluations: 4 Packets: 3 Bytes: 5 States: 0 ]\n"
                b"@3 block drop out quick proto tcp user = 502\n"
                b"  [ Evaluations: 4 Packets: 71 Bytes: 5 States: 0 ]\n"
            ),
        )
        with patch.object(setup, "command", side_effect=[first, main, rules]):
            self.assertEqual(setup.pf_block_hits("504"), 24)
        with patch.object(setup, "command", side_effect=[first, rules]):
            with self.assertRaisesRegex(RuntimeError, "не подключён"):
                setup.pf_block_hits("504")

    def test_reachable_endpoint_fails_acceptance(self):
        with self.assertRaisesRegex(RuntimeError, "test"):
            setup.outcome([("test", "reachable", "tcp")])
        self.assertEqual(setup.outcome([("prod", "blocked", "TimeoutError")]), "prod")

    def test_pipeline_separates_guest_and_pf_proofs(self):
        def result(output=""):
            return subprocess.CompletedProcess([], 0, stdout=output.encode())

        def fake_probe(_target, mode, targets):
            return [
                (label, "reachable" if mode == "host" and port == 3128 else "blocked", "fixture")
                for label, _, port, _ in targets
            ]

        args = argparse.Namespace(
            target="reminder-pilot-base", ssh_port=61920, verify_only=True,
            prepare_only=False, codex_smoke=False,
            deny_endpoint=[setup.endpoint("test=192.0.2.1:22"), setup.endpoint("prod=192.0.2.2:22")],
        )
        with tempfile.TemporaryDirectory() as work:
            for hits, should_pass in (([5, 6], True), ([5, 5], False)):
                with (
                    self.subTest(hits=hits),
                    patch.object(setup, "command", return_value=result("504")),
                    patch.object(setup, "vm_status"),
                    patch.object(setup, "shell", side_effect=[result("Debian"), result("codex, python")]),
                    patch.object(setup, "proxy_result", return_value="CONNECT 200 · CONNECT 403"),
                    patch.object(setup, "guest", side_effect=[
                        result(), result(), result(),
                        result(json.dumps([["Squid в namespace тестов", "blocked", "fixture"]])),
                        result(), result(),
                    ]),
                    patch.object(setup, "pf_block_hits", side_effect=[0, *hits]),
                    patch.object(setup, "probes", side_effect=fake_probe),
                    patch.object(setup.socket, "socket") as socket,
                ):
                    socket.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 49152)
                    report = []
                    if should_pass:
                        self.assertTrue(setup.run_pipeline(args, Path(work), report))
                        self.assertTrue(any("PF при проверке" in line for line in report))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "счётчик блокировки PF не вырос"):
                            setup.run_pipeline(args, Path(work), report)
                    self.assertTrue(any("nftables блокирует" in line for line in report))

    def test_reads_only_linux_arm64_binary_from_codex_archive(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / setup.CODEX_ASSET
            binary = bytearray(32)
            binary[:6] = b"\x7fELF\x02\x01"
            binary[18:20] = b"\xb7\x00"
            for name, valid in ((setup.CODEX_ASSET.removesuffix(".tar.gz"), True), ("../codex", False)):
                with tarfile.open(path, "w:gz") as archive:
                    info = tarfile.TarInfo(name)
                    info.size = len(binary)
                    archive.addfile(info, io.BytesIO(binary))
                if valid:
                    self.assertEqual(setup.read_codex_asset(path), binary)
                else:
                    with self.assertRaises(RuntimeError):
                        setup.read_codex_asset(path)

    def test_creates_only_qualified_lima_instance_if_missing(self):
        with (
            patch.object(setup, "vm_listing", return_value=[]),
            patch.object(setup, "command") as command,
        ):
            setup.ensure_vm("reminder-pilot-base", 61920)
        args = command.call_args.args[0]
        self.assertIn("lima-pilot", args)
        self.assertIn("--plain", args)
        self.assertIn("--ssh-port=61920", args)
        self.assertIn("template:debian-12", args)
        with (
            patch.object(setup, "vm_listing", return_value=["reminder-pilot-base Running 61920"]),
            patch.object(setup, "command") as command,
        ):
            setup.ensure_vm("reminder-pilot-base", 61920)
            command.assert_not_called()
