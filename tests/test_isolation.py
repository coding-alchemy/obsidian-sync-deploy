"""P0-5：验证测试进程隔离本身生效（默认路径不指向真实主机，I/O 记录不可被吞）。"""
import subprocess
import unittest

import ops_engine
import _safety


def setUpModule():
    _safety.install()


def tearDownModule():
    _safety.uninstall()


class SafetyGuardTests(unittest.TestCase):
    def test_default_paths_were_redirected_to_temp_tree(self):
        self.assertNotEqual(ops_engine.STATUS_JSON, "/var/lib/obsidian-livesync/dashboard/status.json")
        self.assertIn("obsidian-sync-tests-", str(ops_engine.STATUS_JSON))
        self.assertIn("obsidian-sync-tests-", str(ops_engine.CRON_PATH))
        self.assertIn("obsidian-sync-tests-", str(ops_engine.DEPLOY_ROOT))
        self.assertNotEqual(str(ops_engine.DEPLOY_ROOT), "/opt/obsidian-sync-deploy")

    def test_blocked_io_records_even_if_code_swallows_the_error(self):
        with _safety.blocked_io() as calls:
            try:
                subprocess.run(["true"])
            except AssertionError:
                pass
        self.assertEqual(len(calls), 1)
        with self.assertRaises(AssertionError):
            _safety.assert_no_calls(calls)

    def test_blocked_socket_records(self):
        import socket
        with _safety.blocked_io() as calls:
            try:
                socket.socket()
            except AssertionError:
                pass
        self.assertTrue(any(c[0] == "socket.socket" for c in calls))


    def test_guard_catches_swallowed_http_and_filesystem_calls(self):
        import tempfile
        import urllib.request
        from pathlib import Path

        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            path = Path(outside) / "fixture"
            with _safety.blocked_io(write_root=root) as calls:
                for action in (lambda: urllib.request.urlopen("https://example.invalid/fixture"),
                               lambda: path.write_text("fixture")):
                    with self.assertRaises(AssertionError):
                        action()
            self.assertEqual(calls, [("urllib.request.urlopen",), ("file.write",)])
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
