"""D1–D5 默认命令处理器与宿主机接口的离线契约测试。"""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import ops_engine
from opslib import hostio


class HostioTests(unittest.TestCase):
    def test_parse_env_text_last_wins_and_quotes(self):
        text = "A=1\nexport B='two words'\n# C=3\nA=9\nD=\"x\"\n"
        self.assertEqual(hostio.parse_env_text(text), {"A": "9", "B": "two words", "D": "x"})

    def test_require_private_file_rejects_loose_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            path.write_text("x")
            os.chmod(path, 0o644)
            with self.assertRaises(hostio.HostError):
                hostio.require_private_file(path)
            os.chmod(path, 0o600)
            self.assertEqual(hostio.require_private_file(path), path)


class DefaultHandlerTests(unittest.TestCase):
    NAMES = ("deploy", "rotate-password", "start", "stop", "restart", "backup",
             "scheduled-backup", "enable-backup-schedule", "pause-backup", "resume-backup",
             "test-alert", "collect", "compact", "restore-verify", "restore-drill",
             "cert-check", "cert-recover")

    def test_registered_commands_have_default_handlers(self):
        for name in self.NAMES:
            with self.subTest(name=name):
                handler = ops_engine.HANDLERS.get(name)
                self.assertTrue(callable(handler))
                self.assertIsNot(handler, ops_engine.not_wired)
        self.assertEqual(set(self.NAMES), set(ops_engine.HANDLERS) - set(ops_engine.L1))
        self.assertEqual(set(ops_engine.HANDLERS), set(ops_engine.LEVELS))

    def test_backup_without_window_is_rejected_from_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "opt" / "obsidian-sync-deploy"
            (project / "docker").mkdir(parents=True)
            env_file = project / "docker" / ".env"
            env_file.write_text("COUCHDB_USER=admin\nVAULT_MAPPINGS="
                                + json.dumps([{"db_name": "notes", "user_name": "sync-notes"}]) + "\n")
            out = io.StringIO()
            from unittest import mock
            with mock.patch.object(hostio, "DEFAULT_ENV_FILE", str(env_file)), \
                    mock.patch.object(hostio, "DEFAULT_PROJECT_ROOT", str(project)):
                code = ops_engine.main(["backup", "--confirm-action", "backup",
                                        "--confirm-scope", "all-vaults"],
                                       env={"SUDO_USER": "", "DEPLOY_ENV_FILE": str(env_file)},
                                       stdin=io.StringIO(), stdout=out, isatty=True)
            self.assertEqual(code, 3)
            self.assertIn("缺少人工批准的维护窗口", out.getvalue())

    def test_backup_window_minutes_parsed(self):
        args = ops_engine.build_parser().parse_args(["backup", "--window-minutes", "30"])
        self.assertEqual(args.window_minutes, 30)


if __name__ == "__main__":
    unittest.main()


class FixRegressionTests(unittest.TestCase):
    def test_identity_precedes_action_and_scope(self):
        a = ops_engine.authorize
        self.assertIsNone(a("status", agent=False, sudo_user="ops-probe", isatty=False))
        self.assertIsNotNone(a("backup", agent=True, sudo_user="ops-probe", isatty=True))
        self.assertIsNotNone(a("status", agent=False, sudo_user="ops-agent", isatty=True))
        self.assertIsNone(a("start", agent=True, sudo_user="ops-agent", isatty=False))
        self.assertIsNotNone(a("deploy", agent=True, sudo_user="ops-agent", isatty=True))
        self.assertIsNone(a("collect", agent=False, sudo_user="", isatty=False))
        self.assertIsNotNone(a("collect", agent=False, sudo_user="", isatty=True))

    def test_send_feishu_rejects_bool_statuscode_and_array(self):
        from opslib import monitor

        class Reply:
            status = 200
            def __init__(self, body): self.body = body
            def read(self): return self.body

        def ask(body):
            return lambda request, timeout=10: Reply(body)
        for body in (b'{"code": true}', b'{"StatusCode": 0}', b'[]', b'not-json'):
            self.assertFalse(monitor.send_feishu("https://example.invalid/hook", None, "t", opener=ask(body))["ok"])
        self.assertTrue(monitor.send_feishu("https://example.invalid/hook", None, "t", opener=ask(b'{"code": 0}'))["ok"])

    def test_latest_digest_is_rejected(self):
        from opslib import deploy
        line = "image: couchdb:latest@sha256:" + "a" * 64
        self.assertTrue(deploy.check_pinned_images(line))
