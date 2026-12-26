"""A5 离线测试：CLI 参数解析、L1/L2/L3 权限、实际作用域与确认参数、cron/sudoers 渲染。

只用替身、临时目录与合成 restic JSON，不连接任何主机、不安装 cron 或 sudoers。
运行：PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_cli.py' -v
"""
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import ops_engine
from ops_engine import confirm
from opslib import storage
import _safety


def setUpModule():
    _safety.install()


def tearDownModule():
    _safety.uninstall()

ROOT = "/opt/obsidian-sync-deploy"
GOOD = "a" * 64
OLDER = "b" * 64
PROTECTED_NOW = "c" * 64


def pause_receipt(full_id=GOOD, run_id=7, issued_at=None):
    """生产端 pause-backup 签发的回执（单行 JSON）。默认签发于 10 分钟前。"""
    issued = int(time.time()) - 600 if issued_at is None else issued_at
    return storage.render_pause_receipt(storage.build_pause_receipt(full_id, run_id, issued))
VAULTS = json.dumps([{"db_name": "notes", "user_name": "sync-notes"},
                     {"db_name": "notes-work", "user_name": "sync-work"}])


class AgentScopeTests(unittest.TestCase):
    def test_stop_all_cannot_borrow_couchdb_approval(self):
        with self.assertRaises(ValueError):
            confirm("stop", "all-services", "stop", "couchdb-only")
        self.assertIsNone(confirm("stop", "all-services", "stop", "all-services"))

    def test_no_implicit_confirmation(self):
        with self.assertRaises(ValueError):
            confirm("backup", "all-vaults", None, None)

    def test_action_must_match_too(self):
        with self.assertRaises(ValueError):
            confirm("restart", "couchdb", "start", "couchdb")


class CliCase(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.out = io.StringIO()
        self.handlers = {name: self.record for name in
                         ("status", "logs", "test-alert", "start", "restart", "stop", "backup", "compact",
                          "restore-verify", "deploy", "rotate-password", "restore-drill",
                          "enable-backup-schedule", "pause-backup", "resume-backup", "collect",
                          "scheduled-backup", "cert-status", "cert-check", "cert-recover")}
        # P2-4B：库名白名单来自受控部署映射来源（临时合成 docker/.env），不是进程环境变量。
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.deploy_env_file = Path(tmp.name) / "docker.env"
        self.deploy_env_file.write_text(f"COUCHDB_USER=admin\nVAULT_MAPPINGS='{VAULTS}'\n",
                                        encoding="utf-8")
        self.env = {"DEPLOY_ENV_FILE": str(self.deploy_env_file), "VAULT_MAPPINGS": VAULTS}

    def record(self, call):
        self.calls.append((call.command, call.scope))
        self.out.write(f"handled {call.command} {call.scope}\n")
        return 0

    def run_cli(self, argv, *, agent=False, sudo_user="", isatty=False, env=None, handlers=None):
        if agent and sudo_user == "":
            sudo_user = "ops-agent"   # P1-7：--agent 只认受控包装器的 SUDO_USER 来源
        args = (["--agent"] if agent else []) + list(argv)
        merged = {**self.env, **(env or {}), "SUDO_USER": sudo_user}
        with contextlib.redirect_stderr(io.StringIO()):  # argparse 用法错误不应污染测试输出
            return ops_engine.main(args, env=merged,
                                   stdin=io.StringIO(), stdout=self.out,
                                   handlers=self.handlers if handlers is None else handlers, isatty=isatty, euid=0)


class PermissionTests(CliCase):
    def test_agent_wrapper_denies_l3_and_internal_forever(self):
        for command in (["deploy"], ["rotate-password", "notes"], ["restore-drill", "--snapshot", GOOD],
                        ["enable-backup-schedule"], ["pause-backup"], ["resume-backup"],
                        ["collect"], ["scheduled-backup"]):
            with self.subTest(command=command):
                self.assertEqual(self.run_cli(command, agent=True, isatty=True), 4)
        self.assertEqual(self.calls, [], "被拒绝的命令不得分派到处理器")
        self.assertNotIn("handled", self.out.getvalue())

    def test_agent_wrapper_allows_l1_and_l2(self):
        self.assertEqual(self.run_cli(["status"], agent=True), 0)
        self.assertEqual(self.run_cli(["logs", "caddy"], agent=True), 0)
        self.assertEqual(self.run_cli(["stop", "--confirm-action", "stop",
                                       "--confirm-scope", "couchdb-only"], agent=True), 0)
        self.assertEqual([c[0] for c in self.calls], ["status", "logs", "stop"])

    def test_ops_agent_without_wrapper_is_denied(self):
        self.assertEqual(self.run_cli(["status"], sudo_user="ops-agent"), 4)
        self.assertEqual(self.calls, [])

    def test_ops_probe_is_l1_only(self):
        self.assertEqual(self.run_cli(["status", "--json"], sudo_user="ops-probe"), 0)
        self.assertEqual(self.run_cli(["backup", "--confirm-action", "backup",
                                       "--confirm-scope", "all-vaults"], sudo_user="ops-probe"), 4)
        self.assertEqual(self.run_cli(["collect"], sudo_user="ops-probe"), 4)
        self.assertEqual([c[0] for c in self.calls], ["status"])

    def test_l3_needs_interactive_admin_terminal(self):
        for command in (["deploy"], ["pause-backup"], ["enable-backup-schedule"]):
            with self.subTest(command=command):
                self.assertEqual(self.run_cli(command, isatty=False), 4)
                self.assertEqual(self.run_cli(command, isatty=True), 0)
        self.assertEqual([c[0] for c in self.calls], ["deploy", "pause-backup", "enable-backup-schedule"])

    def test_l3_denied_for_agent_even_with_pty(self):
        self.assertEqual(self.run_cli(["rotate-password", "notes"], agent=True, isatty=True), 4)

    def test_permission_is_checked_before_dispatch_and_credentials(self):
        opened = []

        def boom(call):
            opened.append(call.command)
            raise AssertionError("不得分派")

        self.assertEqual(self.run_cli(["backup"], agent=True, handlers={"backup": boom}), 2)
        self.assertEqual(self.run_cli(["deploy"], agent=True, handlers={"deploy": boom}), 4)
        self.assertEqual(opened, [])


class ScopeTests(CliCase):
    def test_stop_scopes(self):
        self.assertEqual(self.run_cli(["stop", "--confirm-action", "stop",
                                       "--confirm-scope", "couchdb-only"], agent=True), 0)
        self.assertEqual(self.run_cli(["stop", "--all", "--confirm-action", "stop",
                                       "--confirm-scope", "couchdb-only"], agent=True), 2)
        self.assertEqual(self.run_cli(["stop", "--all", "--confirm-action", "stop",
                                       "--confirm-scope", "all-services"], agent=True), 0)
        self.assertEqual(self.calls, [("stop", "couchdb-only"), ("stop", "all-services")])

    def test_backup_scope(self):
        self.assertEqual(self.run_cli(["backup", "--confirm-action", "backup",
                                       "--confirm-scope", "all-vaults"], agent=True), 0)
        self.assertEqual(self.run_cli(["backup", "--confirm-action", "backup",
                                       "--confirm-scope", "notes"], agent=True), 2)
        self.assertEqual(self.run_cli(["backup"], agent=True), 2)  # 无确认参数
        self.assertEqual(self.calls, [("backup", "all-vaults")])

    def test_compact_scope_must_match_configured_vault(self):
        self.assertEqual(self.run_cli(["compact", "notes", "--confirm-action", "compact",
                                       "--confirm-scope", "notes"], agent=True), 0)
        self.assertEqual(self.run_cli(["compact", "all", "--confirm-action", "compact",
                                       "--confirm-scope", "all"], agent=True), 0)
        self.assertEqual(self.run_cli(["compact", "notes", "--confirm-action", "compact",
                                       "--confirm-scope", "all"], agent=True), 2)
        self.assertEqual(self.run_cli(["compact", "notes-old", "--confirm-action", "compact",
                                       "--confirm-scope", "notes-old"], agent=True), 2)  # 未配置库名
        self.assertEqual(self.calls, [("compact", "notes"), ("compact", "all")])

    def test_compact_requires_deployed_mapping_source(self):
        """部署映射来源缺失、非法或与环境变量不一致时必须明确失败，不得退化为空集合。"""
        missing = {"DEPLOY_ENV_FILE": str(self.deploy_env_file.parent / "absent.env")}
        self.assertEqual(self.run_cli(["compact", "notes", "--confirm-action", "compact",
                                       "--confirm-scope", "notes"], agent=True, env=missing), 2)
        self.assertEqual(self.run_cli(["compact", "all", "--confirm-action", "compact",
                                       "--confirm-scope", "all"], agent=True, env=missing), 2)
        stale = {"DEPLOY_ENV_FILE": str(self.deploy_env_file),
                 "VAULT_MAPPINGS": json.dumps([{"db_name": "notes", "user_name": "sync-notes"}])}
        self.assertEqual(self.run_cli(["compact", "notes", "--confirm-action", "compact",
                                       "--confirm-scope", "notes"], agent=True, env=stale), 2)
        self.assertEqual(self.calls, [], "映射来源不可用时不得分派到处理器")

    def test_restore_verify_scope(self):
        self.assertEqual(self.run_cli(["restore-verify", "--confirm-action", "restore-verify",
                                       "--confirm-scope", "latest-complete"], agent=True), 0)
        self.assertEqual(self.run_cli(["restore-verify", "--snapshot", GOOD, "--confirm-action",
                                       "restore-verify", "--confirm-scope", GOOD], agent=True), 0)
        self.assertEqual(self.run_cli(["restore-verify", "--snapshot", GOOD, "--confirm-action",
                                       "restore-verify", "--confirm-scope", "latest-complete"], agent=True), 2)
        self.assertEqual(self.run_cli(["restore-verify", "--snapshot", "abc123", "--confirm-action",
                                       "restore-verify", "--confirm-scope", "abc123"], agent=True), 2)
        self.assertEqual(self.calls, [("restore-verify", "latest-complete"), ("restore-verify", GOOD)])

    def test_test_alert_and_service_scopes(self):
        self.assertEqual(self.run_cli(["test-alert", "--confirm-action", "test-alert",
                                       "--confirm-scope", "feishu"], agent=True), 0)
        for command in ("start", "restart"):
            self.assertEqual(self.run_cli([command, "--confirm-action", command,
                                           "--confirm-scope", "couchdb"], agent=True), 0)
            self.assertEqual(self.run_cli([command, "--confirm-action", command,
                                           "--confirm-scope", "all-services"], agent=True), 2)
        self.assertEqual([c[0] for c in self.calls], ["test-alert", "start", "restart"])

    def test_l2_without_wrapper_still_needs_confirmation_when_not_interactive(self):
        self.assertEqual(self.run_cli(["backup"], isatty=False), 2)
        self.assertEqual(self.run_cli(["backup"], isatty=True), 0)  # 管理员交互终端
        self.assertEqual(self.calls, [("backup", "all-vaults")])


class ParseTests(CliCase):
    def test_unknown_and_malformed_arguments_return_2(self):
        cases = [
            ["nope"], ["logs"], ["logs", "syslog"], ["logs", "caddy", "extra"],
            ["status", "--json", "extra"], ["backup", "--confirm-action", "backup",
                                            "--confirm-action", "backup", "--confirm-scope", "all-vaults"],
            ["backup", "--confirm-scope", "all-vaults", "--confirm-scope", "all-vaults",
             "--confirm-action", "backup"],
            ["backup", "--conf-action", "backup"], ["stop", "--al"], ["restore-verify", "--snap", GOOD],
            ["restore-drill"], ["compact"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(argv, agent=True, isatty=True), 2)
        self.assertEqual(self.calls, [])

    def test_l1_rejects_paths_and_extra_sources(self):
        for argv in (["status", "/etc/passwd"], ["logs", "../../etc/passwd"], ["logs", "caddy", "--json"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(argv, agent=True), 2)

    def test_production_actions_use_default_handlers_not_stub(self):
        """默认分派已接通真实处理器；缺配置时安全拒绝，不再有「尚未接通」占位。"""
        for name in ("deploy", "backup", "collect", "pause-backup"):
            with self.subTest(name=name):
                self.assertIsNot(ops_engine.HANDLERS.get(name), ops_engine.not_wired)
                self.assertTrue(callable(ops_engine.HANDLERS.get(name)))
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent" / "docker.env"
            before = sorted((p, p.stat().st_size) for p in Path(tmp).rglob("*") if p.is_file())
            out = io.StringIO()
            with _safety.blocked_io() as calls:
                for argv in (["backup"], ["deploy"], ["collect"], ["pause-backup"]):
                    with self.subTest(argv=argv):
                        code = ops_engine.main(
                            argv, env={"SUDO_USER": "", "DEPLOY_ENV_FILE": str(missing)},
                            stdin=io.StringIO(), stdout=out, isatty=True)
                        self.assertNotEqual(code, 0)
            _safety.assert_no_calls(calls)
            after = sorted((p, p.stat().st_size) for p in Path(tmp).rglob("*") if p.is_file())
            self.assertEqual(before, after)
            text = out.getvalue()
            self.assertNotIn("尚未接通生产动作", text)
            self.assertNotIn("成功", text)

    def test_default_rejection_does_not_touch_a_usable_simulated_deployment(self):
        """有可用模拟部署也不得被缺配置的拒绝用例读取/写状态/发通知/改服务。"""
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "docker").mkdir()
            (base / "state").mkdir()
            env = base / "docker" / ".env"
            env.write_text("COUCHDB_USER=admin\nCOUCHDB_PASSWORD=secret\n"
                           "VAULT_MAPPINGS=[{\"db_name\": \"notes\", \"user_name\": \"sync-notes\"}]\n")
            stat_before = (env.stat().st_mtime_ns, sorted(p.name for p in base.rglob("*")))
            out = io.StringIO()
            with _safety.blocked_io() as calls:
                code = ops_engine.main(["backup"], env={"SUDO_USER": "",
                                                        "DEPLOY_ENV_FILE": str(base / "none.env")},
                                       stdin=io.StringIO(), stdout=out, isatty=True)
            self.assertNotEqual(code, 0)
            _safety.assert_no_calls(calls)
            self.assertEqual((env.stat().st_mtime_ns, sorted(p.name for p in base.rglob("*"))),
                             stat_before)


class ReadOnlyQueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "logs").mkdir()
        self.status = self.base / "status.json"
        self.status.write_text(json.dumps({
            "sampled_at": 1700000000,
            "maintenance": {"stop_mode": "none", "active_job": "none", "job_deadline_at": None,
                            "job_started_at": 1699999000, "job_pid": 4242},
            "backup": {"schedule_enabled": "1", "paused": "0", "last_complete_at": 1699990000,
                       "secret": "S3cret-Value-XYZ",
                       "attempt": {"run_id": 12, "trigger_source": "cron", "started_at": 1699998000,
                                   "finished_at": 1699998600, "stop_duration_sec": 30,
                                   "paths_verified": 1, "restic_exit_code": 3, "is_complete": 0,
                                   "snapshot_id": None, "couchdb_restored": 1,
                                   "error_summary": "redacted", "manifest": "机密笔记_test.md"},
                       "latest_complete": {"run_id": 11, "trigger_source": "manual",
                                           "started_at": 1699980000, "finished_at": 1699980600,
                                           "snapshot_id": "a" * 64, "couchdb_restored": 1,
                                           "password": "S3cret-Value-XYZ"}},
            "host": {"caddy_up": 1, "couchdb_up": 1, "cert_days_left": 30, "disk_used_pct": 12.5,
                     "disk_free_bytes": 100, "mem_avail_bytes": 200, "swap_used_bytes": 0,
                     "raw_log": "机密笔记_test.md"},
            "cos": {"ref_dedup_bytes": 1024, "stale": "0"},
            "vaults": {"notes": {"db_status": "ok", "log_window_status": "ok", "file_bytes": 10,
                                 "active_bytes": 8, "external_bytes": 0, "est_frag_bytes": 2,
                                 "doc_count": 3, "doc_del_count": 0, "last_ok_req_at": 1,
                                 "last_seq_change_at": 2, "win_ok_reqs": 5, "win_auth_err_reqs": 0,
                                 "win_server_err_reqs": 0, "uri": "/notes/机密笔记_test.md"}},
            "alerts": [{"rule_id": "backup_failed", "target": "backup", "severity": "CRITICAL",
                        "state": "firing", "webhook": "https://example.invalid/hook"}],
            "secret_field": "S3cret-Value-XYZ",
        }), encoding="utf-8")
        (self.base / "logs" / "caddy.json").write_text(json.dumps(
            {"source": "caddy", "counts": {"total": 3, "ok": 2, "auth_err": 1, "server_err": 0, "other": 0}}),
            encoding="utf-8")
        self.saved = (ops_engine.STATUS_JSON, ops_engine.LOG_SUMMARY_DIR)
        ops_engine.STATUS_JSON = self.status
        ops_engine.LOG_SUMMARY_DIR = self.base / "logs"
        self.addCleanup(lambda: setattr(ops_engine, "STATUS_JSON", self.saved[0]) or
                        setattr(ops_engine, "LOG_SUMMARY_DIR", self.saved[1]))

    def run_readonly(self, argv):
        out = io.StringIO()
        code = ops_engine.main(argv, env={"SUDO_USER": "ops-probe"}, stdin=io.StringIO(), stdout=out,
                               isatty=False)
        return code, out.getvalue()

    def test_status_and_logs_touch_nothing(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("L1 只读查询不得调用子进程或网络")

        saved_run, saved_socket = subprocess.run, socket.socket
        subprocess.run, socket.socket = forbidden, forbidden
        try:
            before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.base.rglob("*") if p.is_file()}
            for argv in (["status"], ["status", "--json"], ["logs", "caddy"],
                         ["status"], ["status", "--json"], ["logs", "caddy"]):
                code, text = self.run_readonly(argv)
                self.assertEqual(code, 0, text)
            after = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.base.rglob("*") if p.is_file()}
            self.assertEqual(before, after, "只读查询不得写文件")
        finally:
            subprocess.run, socket.socket = saved_run, saved_socket

    def test_status_outputs_only_allowed_fields(self):
        code, text = self.run_readonly(["status", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertEqual(data["sampled_at"], 1700000000)
        self.assertEqual(data["maintenance"], {"stop_mode": "none", "active_job": "none",
                                               "job_started_at": 1699999000, "job_deadline_at": None})
        self.assertEqual(data["backup"]["last_complete_at"], 1699990000)
        # P2-3：最近一次尝试与最近一次完整成功备份分开输出，且同样只保留白名单字段。
        self.assertEqual(set(data["backup"]["attempt"]), set(ops_engine.ALLOWED_BACKUP_ATTEMPT_KEYS))
        self.assertEqual(set(data["backup"]["latest_complete"]),
                         set(ops_engine.ALLOWED_BACKUP_COMPLETE_KEYS))
        self.assertEqual(data["backup"]["attempt"]["restic_exit_code"], 3)
        self.assertEqual(data["backup"]["attempt"]["is_complete"], 0)
        self.assertEqual(data["backup"]["latest_complete"]["snapshot_id"], "a" * 64)
        self.assertEqual(data["host"]["disk_used_pct"], 12.5)
        self.assertEqual(data["vaults"]["notes"]["doc_count"], 3)
        self.assertEqual(data["alerts"], [{"rule_id": "backup_failed", "target": "backup",
                                           "severity": "CRITICAL", "state": "firing"}])
        for leaked in ("S3cret-Value-XYZ", "机密笔记_test.md", "secret_field", "raw_log", "job_pid",
                       "example.invalid", "uri"):
            self.assertNotIn(leaked, text)
        self.assertEqual(set(data), {"sampled_at", "maintenance", "backup", "host", "cos", "vaults", "alerts"})
        self.assertEqual(set(data["host"]), set(ops_engine.ALLOWED_HOST_KEYS))
        self.assertEqual(set(data["vaults"]["notes"]), set(ops_engine.ALLOWED_VAULT_KEYS))

    def test_status_table_shows_unknown_for_missing_values(self):
        self.status.write_text(json.dumps({"sampled_at": 1, "host": {"caddy_up": None}}), encoding="utf-8")
        code, text = self.run_readonly(["status"])
        self.assertEqual(code, 0)
        self.assertIn("host.caddy_up: unknown", text)
        self.assertIn("maintenance.stop_mode: unknown", text)

    def test_unpublished_state_is_unknown_not_zero(self):
        self.status.unlink()
        code, text = self.run_readonly(["status"])
        self.assertEqual(code, 0)
        self.assertIn("未知", text)
        code, text = self.run_readonly(["status", "--json"])
        self.assertEqual(json.loads(text)["state"], "unknown")
        code, text = self.run_readonly(["logs", "backup"])
        self.assertIn("未知", text)

    def test_log_summary_never_passes_raw_lines(self):
        summary = ops_engine.summarize_records("caddy", [
            {"ts": 2, "status": 200, "uri": "/notes/机密笔记_test.md", "headers": {"Authorization": "Basic x"}},
            {"ts": 1, "status": 403, "uri": "/notes"}, {"ts": 3, "status": 502}, {"ts": 4, "status": "x"},
            "not a dict",
        ])
        self.assertEqual(summary["counts"], {"total": 4, "ok": 1, "auth_err": 1, "server_err": 1, "other": 1})
        self.assertEqual((summary["first_ts"], summary["last_ts"]), (1, 4))
        blob = json.dumps(summary, ensure_ascii=False)
        for leaked in ("机密笔记_test.md", "Authorization", "Basic", "/notes"):
            self.assertNotIn(leaked, blob)


class CronRenderTests(unittest.TestCase):
    def test_first_deploy_has_only_collect(self):
        text = ops_engine.render_cron(ROOT)
        self.assertEqual(text, f"*/5 * * * * root {ROOT}/scripts/ops.sh collect\n")
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("scheduled-backup", text)

    def test_repeat_render_keeps_exactly_one_task_each(self):
        text = ops_engine.render_cron(ROOT, backup_enabled=True)
        for _ in range(3):
            text = ops_engine.render_cron(ROOT, existing=text)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(lines.count(f"*/5 * * * * root {ROOT}/scripts/ops.sh collect"), 1)
        self.assertEqual(lines.count(f"20 3 * * * root {ROOT}/scripts/ops.sh scheduled-backup"), 1)

    def test_enabled_state_survives_repeat_deploy(self):
        enabled = ops_engine.render_cron(ROOT, backup_enabled=True)
        self.assertEqual(ops_engine.render_cron(ROOT, existing=enabled), enabled)  # 不回退
        disabled = ops_engine.render_cron(ROOT)
        self.assertEqual(ops_engine.render_cron(ROOT, existing=disabled), disabled)

    def test_duplicated_existing_lines_collapse(self):
        messy = (f"*/5 * * * * root {ROOT}/scripts/ops.sh collect\n"
                 f"*/5 * * * * root {ROOT}/scripts/ops.sh collect\n"
                 f"20 3 * * * root {ROOT}/scripts/ops.sh scheduled-backup\n")
        text = ops_engine.render_cron(ROOT, existing=messy)
        self.assertEqual(text.count("ops.sh collect"), 1)
        self.assertEqual(text.count("ops.sh scheduled-backup"), 1)

    def test_atomic_write_in_temp_dir(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "cron.d" / "obsidian-livesync"
            ops_engine.write_atomic(path, ops_engine.render_cron(ROOT))
            self.assertEqual(path.read_text(encoding="utf-8").count("ops.sh collect"), 1)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))
            self.assertEqual([p.name for p in path.parent.iterdir()], ["obsidian-livesync"],
                             "原子替换后不得残留临时文件")
            ops_engine.write_atomic(path, ops_engine.render_cron(ROOT, backup_enabled=True))
            self.assertEqual(path.read_text(encoding="utf-8").count("scheduled-backup"), 1)


class SudoersRenderTests(unittest.TestCase):
    def test_probe_gets_exact_l1_commands_only(self):
        text = ops_engine.render_sudoers(ROOT)
        self.assertIn(f"{ROOT}/scripts/ops.sh status,", text)
        self.assertIn(f"{ROOT}/scripts/ops.sh status --json", text)
        self.assertIn(f"{ROOT}/scripts/ops.sh cert-status", text)
        for source in ("couchdb", "caddy", "backup", "monitor"):
            self.assertIn(f"{ROOT}/scripts/ops.sh logs {source}", text)
        self.assertIn(f"ops-agent ALL=(root) NOPASSWD: {ROOT}/scripts/ops-agent-exec.sh", text)
        for forbidden in ("backup", "compact", "deploy", "rotate-password", "prune-remote", "collect",
                          "scheduled-backup", "cert-check", "cert-recover", "ALL=(root) NOPASSWD: ALL"):
            self.assertNotIn(f"ops.sh {forbidden}", text)
        self.assertNotIn("*", text)
        self.assertNotIn("SETENV", text)
        self.assertIn("env_reset", text)


    @unittest.skipUnless(shutil.which("visudo") or Path("/usr/sbin/visudo").exists(), "本机未安装 visudo")
    def test_rendered_sudoers_parses_with_visudo(self):
        visudo = shutil.which("visudo") or "/usr/sbin/visudo"
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sudoers"
            path.write_text(ops_engine.render_sudoers(ROOT), encoding="utf-8")
            proc = subprocess.run([visudo, "-cf", str(path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PruneRemoteTests(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        self.calls = []
        self.answers = []

    def runner(self, fail=()):
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail in fail:
                return 1, ""
            if tail == "snapshots":
                return 0, json.dumps([{"id": GOOD, "short_id": GOOD[:8]}])
            if tail == "forget" and "--dry-run" in argv:
                return 0, json.dumps([{"remove": [{"id": GOOD}, {"id": OLDER}]}])
            return 0, ""
        return run

    def confirm_fn(self, prompt):
        self.answers.append(prompt)
        return len(self.answers) <= getattr(self, "approve", 2)

    def test_protected_snapshot_is_excluded(self):
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.runner(), self.out, self.confirm_fn)
        self.assertEqual(code, 0)
        self.assertEqual(final, [OLDER])
        forget = [c for c in self.calls if c[3] == "forget" and "--dry-run" not in c]
        self.assertEqual(forget, [["restic", "-o", "s3.bucket-lookup=dns", "forget", OLDER]])
        self.assertEqual([c[3] for c in self.calls][-2:], ["prune", "check"])

    def test_mismatched_confirmation_deletes_nothing(self):
        code, final = ops_engine.prune_remote(OLDER, pause_receipt(GOOD), self.runner(), self.out, self.confirm_fn)
        self.assertEqual(code, 2)
        self.assertEqual(final, [])
        self.assertEqual(self.calls, [], "核对失败不得调用 restic")

    def test_short_id_must_resolve_to_protected_full_id(self):
        code, final = ops_engine.prune_remote(GOOD[:8], pause_receipt(GOOD), self.runner(), self.out, self.confirm_fn)
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])

    def test_forget_requires_confirmation_and_prune_requires_second(self):
        self.approve = 0
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.runner(), self.out, self.confirm_fn)
        self.assertEqual(code, 3)
        self.assertEqual(final, [OLDER])
        self.assertNotIn("forget", [c[3] for c in self.calls if "--dry-run" not in c])
        self.approve = 1
        self.calls.clear()
        self.answers.clear()
        code, _ = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.runner(), self.out, self.confirm_fn)
        self.assertEqual(code, 3)
        self.assertIn("forget", [c[3] for c in self.calls])
        self.assertNotIn("prune", [c[3] for c in self.calls])

    def test_restic_failure_keeps_production_paused(self):
        code, _ = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.runner(fail=("prune",)), self.out, self.confirm_fn)
        self.assertEqual(code, 3)
        self.assertIn("保留生产挂起", self.out.getvalue())

    def test_empty_removal_set_skips_forget(self):
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail == "snapshots":
                return 0, json.dumps([{"id": GOOD}])
            if tail == "forget" and "--dry-run" in argv:
                return 0, json.dumps([{"remove": [{"id": GOOD}]}])
            return 0, ""
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), run, self.out, self.confirm_fn)
        self.assertEqual(code, 0)
        self.assertEqual(final, [])
        self.assertNotIn("forget", [c[3] for c in self.calls if "--dry-run" not in c])

    def dry_run_failure_runner(self, payload, exit_code=1):
        """预演（forget --dry-run）以非零退出，但 stdout 仍是合法 JSON。"""
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail == "snapshots":
                return 0, json.dumps([{"id": GOOD, "short_id": GOOD[:8]}])
            if tail == "forget" and "--dry-run" in argv:
                return exit_code, payload
            return 0, ""
        return run

    def assert_nothing_after_dry_run(self, code, final):
        self.assertNotEqual(code, 0, "预演失败必须返回非零")
        self.assertEqual(final, [], "预演失败不得产出待删集合")
        self.assertEqual(self.answers, [], "预演失败不得请求人工确认")
        self.assertEqual([c[3] for c in self.calls], ["snapshots", "forget"],
                         "预演失败后不得再调用 forget / prune / check")
        self.assertFalse(any(c[3] == "forget" and "--dry-run" not in c for c in self.calls),
                         "不得执行真实 forget")
        self.assertNotIn("prune", [c[3] for c in self.calls])
        self.assertNotIn("check", [c[3] for c in self.calls])
        self.assertIn("未执行任何删除", self.out.getvalue())

    def test_dry_run_failure_with_empty_array_stops_everything(self):
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.dry_run_failure_runner("[]"),
                                              self.out, self.confirm_fn)
        self.assert_nothing_after_dry_run(code, final)

    def test_dry_run_failure_with_candidate_ids_stops_everything(self):
        payload = json.dumps([{"remove": [{"id": GOOD}, {"id": OLDER}]}])
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.dry_run_failure_runner(payload),
                                              self.out, self.confirm_fn)
        self.assert_nothing_after_dry_run(code, final)

    def test_dry_run_failure_codes_all_stop(self):
        for exit_code in (1, 3, 10, 127):
            with self.subTest(exit_code=exit_code):
                self.calls.clear()
                self.answers.clear()
                self.out = io.StringIO()
                payload = json.dumps([{"remove": [{"id": OLDER}]}])
                code, final = ops_engine.prune_remote(
                    GOOD, pause_receipt(GOOD), self.dry_run_failure_runner(payload, exit_code),
                    self.out, self.confirm_fn)
                self.assert_nothing_after_dry_run(code, final)

    def test_dry_run_failure_does_not_even_ask_when_protected_would_be_removed(self):
        payload = json.dumps([{"remove": [{"id": GOOD}]}])
        code, final = ops_engine.prune_remote(GOOD, pause_receipt(GOOD), self.dry_run_failure_runner(payload),
                                              self.out, self.confirm_fn)
        self.assert_nothing_after_dry_run(code, final)

    # ---- P1-2：独立回执 ----
    def repo_runner(self, snapshot_id, remove_ids, fail=()):
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail in fail:
                return 1, ""
            if tail == "snapshots":
                return 0, json.dumps([{"id": snapshot_id, "short_id": snapshot_id[:8]}])
            if tail == "forget" and "--dry-run" in argv:
                return 0, json.dumps([{"remove": [{"id": item} for item in remove_ids]}])
            return 0, ""
        return run

    def test_old_valid_snapshot_cannot_replace_current_receipt(self):
        """反例：本次回执为 B，管理员误传同仓较旧但合法的 A —— 必须拒绝且不调用 restic。"""
        runner = self.repo_runner(OLDER, [OLDER, PROTECTED_NOW, GOOD])
        code, final = ops_engine.prune_remote(OLDER, pause_receipt(PROTECTED_NOW), runner,
                                              self.out, self.confirm_fn)
        self.assertEqual(code, 2)
        self.assertEqual(final, [])
        self.assertEqual(self.calls, [], "回执不一致不得调用 restic")
        self.assertIn("未执行任何删除", self.out.getvalue())

    def test_two_identical_old_ids_are_not_a_substitute_for_receipt(self):
        """两个同来源的相同 ID 不再构成保护依据：旧回执已超出时效，必须拒绝。"""
        runner = self.repo_runner(OLDER, [OLDER, GOOD])
        stale = pause_receipt(OLDER, issued_at=int(time.time()) - 30 * 86400)
        code, final = ops_engine.prune_remote(OLDER, stale, runner, self.out, self.confirm_fn)
        self.assertEqual(code, 2)
        self.assertEqual(final, [])
        self.assertEqual(self.calls, [])

    def test_missing_or_malformed_receipt_deletes_nothing(self):
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        for receipt in (None, "", "   ", "{}", "not json", json.dumps({"kind": "x"}), 42):
            with self.subTest(receipt=receipt):
                self.calls.clear()
                code, final = ops_engine.prune_remote(GOOD, receipt, runner, self.out, self.confirm_fn)
                self.assertEqual(code, 2)
                self.assertEqual(final, [])
                self.assertEqual(self.calls, [])

    def test_tampered_receipt_deletes_nothing(self):
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        data = json.loads(pause_receipt(GOOD))
        data["full_id"] = OLDER  # 篡改保护 ID 但未重算摘要
        code, final = ops_engine.prune_remote(OLDER, json.dumps(data), runner, self.out, self.confirm_fn)
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])

    def test_correct_receipt_excludes_protected_snapshot(self):
        runner = self.repo_runner(PROTECTED_NOW, [PROTECTED_NOW, OLDER, GOOD])
        code, final = ops_engine.prune_remote(PROTECTED_NOW, pause_receipt(PROTECTED_NOW), runner,
                                              self.out, self.confirm_fn)
        self.assertEqual(code, 0)
        self.assertEqual(final, sorted([OLDER, GOOD]))
        self.assertNotIn(PROTECTED_NOW, final)

    def test_correct_receipt_with_empty_removal_set_keeps_prune_and_check(self):
        runner = self.repo_runner(PROTECTED_NOW, [PROTECTED_NOW])
        code, final = ops_engine.prune_remote(PROTECTED_NOW, pause_receipt(PROTECTED_NOW), runner,
                                              self.out, self.confirm_fn)
        self.assertEqual(code, 0)
        self.assertEqual(final, [])
        self.assertNotIn("forget", [c[3] for c in self.calls if "--dry-run" not in c])
        self.assertEqual([c[3] for c in self.calls][-2:], ["prune", "check"])


class PruneReceiptExpiryTests(unittest.TestCase):
    """P2-3：等待人工确认期间回执可能过期，必须在 forget 前与 prune 前各重新核验一次。"""

    BASE = 1_800_000_000
    LIMIT = storage.PAUSE_RECEIPT_MAX_AGE_SEC

    def setUp(self):
        self.out = io.StringIO()
        self.calls = []
        self.answers = []
        self.now = self.BASE
        self.steps = []

    def repo_runner(self, snapshot_id, remove_ids):
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail == "snapshots":
                return 0, json.dumps([{"id": snapshot_id, "short_id": snapshot_id[:8]}])
            if tail == "forget" and "--dry-run" in argv:
                return 0, json.dumps([{"remove": [{"id": item} for item in remove_ids]}])
            return 0, ""
        return run

    def clock(self):
        return self.now

    def confirm_and_advance(self, prompt):
        """管理员确认期间时间继续流逝：每确认一次按预设步长推进可注入时钟。"""
        self.answers.append(prompt)
        if self.steps:
            self.now += self.steps.pop(0)
        return True

    def receipt(self, full_id=GOOD):
        return pause_receipt(full_id, issued_at=self.BASE)

    def tails(self):
        return [c[3] for c in self.calls]

    def test_expired_before_dry_run_deletes_nothing(self):
        self.now = self.BASE + self.LIMIT + 1
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        code, final = ops_engine.prune_remote(GOOD, self.receipt(), runner, self.out,
                                              self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 2)
        self.assertEqual(final, [])
        self.assertEqual(self.calls, [])
        self.assertIn("未执行任何删除", self.out.getvalue())

    def test_expires_during_first_confirmation_blocks_forget(self):
        self.now = self.BASE + self.LIMIT - 1
        self.steps = [10]                      # 确认后年龄 = LIMIT + 9 → 已过期
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        code, final = ops_engine.prune_remote(GOOD, self.receipt(), runner, self.out,
                                              self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 2)
        self.assertEqual(final, [OLDER])
        self.assertEqual(self.tails(), ["snapshots", "forget"], "只允许预演，不得执行真实 forget/prune/check")
        self.assertNotIn("prune", self.tails())
        self.assertNotIn("check", self.tails())
        self.assertIn("第一次确认后、forget 前", self.out.getvalue())

    def test_expires_during_second_confirmation_reports_completed_forget(self):
        self.now = self.BASE + self.LIMIT - 10
        self.steps = [5, 20]                    # forget 时仍有效，prune 前已过期
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        code, final = ops_engine.prune_remote(GOOD, self.receipt(), runner, self.out,
                                              self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 3)
        self.assertEqual(final, [OLDER])
        self.assertIn("forget", [t for t in self.tails() if t == "forget"])
        self.assertTrue(any(c[3] == "forget" and "--dry-run" not in c for c in self.calls),
                        "forget 已经完成")
        self.assertNotIn("prune", self.tails())
        self.assertNotIn("check", self.tails())
        text = self.out.getvalue()
        self.assertIn("forget 已完成", text)
        self.assertIn("生产保持挂起", text)

    def test_empty_removal_set_still_rechecks_before_prune(self):
        self.now = self.BASE + self.LIMIT - 1
        self.steps = [10]
        runner = self.repo_runner(GOOD, [GOOD])   # 待删集合为空
        code, final = ops_engine.prune_remote(GOOD, self.receipt(), runner, self.out,
                                              self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 2)
        self.assertEqual(final, [])
        self.assertEqual(self.tails(), ["snapshots", "forget"])
        self.assertIn("第二次确认后、prune 前", self.out.getvalue())

    def test_both_confirmations_within_validity_succeed(self):
        self.now = self.BASE + self.LIMIT - 100
        self.steps = [10, 10]
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        code, final = ops_engine.prune_remote(GOOD, self.receipt(), runner, self.out,
                                              self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 0)
        self.assertEqual(final, [OLDER])
        self.assertEqual(self.tails()[-2:], ["prune", "check"])

    def test_wrong_id_and_damaged_receipt_still_refused_with_injected_clock(self):
        self.now = self.BASE + 10
        runner = self.repo_runner(GOOD, [GOOD, OLDER])
        code, _ = ops_engine.prune_remote(OLDER, self.receipt(GOOD), runner, self.out,
                                          self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])
        data = json.loads(self.receipt(GOOD))
        data["full_id"] = OLDER
        self.calls.clear()
        code, _ = ops_engine.prune_remote(OLDER, json.dumps(data), runner, self.out,
                                          self.confirm_and_advance, clock=self.clock)
        self.assertEqual(code, 2)
        self.assertEqual(self.calls, [])


class ProductionCliCleanupTests(unittest.TestCase):
    """普通生产 CLI 在任何参数组合下都不得分派真实清理。"""

    def setUp(self):
        self.calls = []
        self.out = io.StringIO()

    def forbidden_run(self, *args, **kwargs):
        self.calls.append(list(args[0]) if args else [])
        raise AssertionError("生产 CLI 不得调用子进程")

    def run_cli(self, argv, *, sudo_user="", isatty=True):
        with contextlib.redirect_stderr(io.StringIO()), \
                mock.patch("subprocess.run", self.forbidden_run):
            return ops_engine.main(argv, env={"SUDO_USER": sudo_user},
                                   stdin=io.StringIO("yes\nyes\n"), stdout=self.out, isatty=isatty)

    def test_every_parameter_combination_is_refused(self):
        combos = [
            ["prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(GOOD)],
            ["prune-remote"],
            ["--maintenance", "prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(GOOD)],
            ["--maintenance"],
            ["--agent", "prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(GOOD)],
            ["--agent", "--maintenance", "prune-remote", "--protect-snapshot", GOOD,
             "--pause-receipt", pause_receipt(GOOD)],
            ["--maintenance", "backup"],
        ]
        for argv in combos:
            with self.subTest(argv=argv):
                self.calls.clear()
                self.assertNotEqual(self.run_cli(argv), 0)
                self.assertEqual(self.calls, [], "生产 CLI 不得调用 restic")
        for sudo_user in ("ops-agent", "ops-probe"):
            with self.subTest(sudo_user=sudo_user):
                self.calls.clear()
                self.assertNotEqual(self.run_cli(
                    ["prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(GOOD)],
                    sudo_user=sudo_user), 0)
                self.assertEqual(self.calls, [])

    def test_cleanup_is_not_a_registered_command(self):
        self.assertNotIn("prune-remote", ops_engine.LEVELS)
        self.assertNotIn("prune-remote", ops_engine.HANDLERS)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            ops_engine.build_parser().parse_args(["prune-remote"])
        self.assertEqual(raised.exception.code, 2)


class FakeTty:
    """模拟管理员交互终端：isatty() 为真，readline() 按序返回预设回答。"""

    def __init__(self, text=""):
        self._lines = text.splitlines(keepends=True)

    def isatty(self):
        return True

    def readline(self):
        return self._lines.pop(0) if self._lines else ""


class MaintenanceEntryTests(unittest.TestCase):
    """独立维护入口：L3 身份/终端门禁、生产主机检查、保护快照核对与两次人工确认。"""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.calls = []
        self.out = io.StringIO()

    def runner(self, snapshots=(0, None), dry_run=(0, None)):
        def run(argv):
            self.calls.append(list(argv))
            tail = argv[3] if len(argv) > 3 else ""
            if tail == "snapshots":
                code, payload = snapshots
                return code, json.dumps([{"id": GOOD, "short_id": GOOD[:8]}]) if payload is None else payload
            if tail == "forget" and "--dry-run" in argv:
                code, payload = dry_run
                if payload is None:
                    payload = json.dumps([{"remove": [{"id": GOOD}, {"id": OLDER}]}])
                return code, payload
            return 0, ""
        return run

    def run_entry(self, argv=None, answers="yes\nyes\n", runner=None, production_state=None,
                  stdin=None, sudo_user="ubuntu"):
        import ops_maintenance
        if argv is None:
            argv = ["prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(GOOD)]
        if production_state is None:
            production_state = self.base / "absent-state" / "ops.db"
        return ops_maintenance.main(argv, runner=runner or self.runner(),
                                    stdin=stdin if stdin is not None else FakeTty(answers),
                                    stdout=self.out, production_state=production_state,
                                    env={"SUDO_USER": sudo_user} if sudo_user is not None else {})

    def real_forget(self):
        return [c for c in self.calls if c[3] == "forget" and "--dry-run" not in c]

    def test_non_tty_is_refused_before_any_runner_call(self):
        code = self.run_entry(stdin=io.StringIO("yes\nyes\n"))
        self.assertNotEqual(code, 0)
        self.assertEqual(self.calls, [], "非交互输入不得调用 runner")
        self.assertIn("交互终端", self.out.getvalue())

    def test_restricted_identities_are_refused_even_with_tty(self):
        for user in ("ops-agent", "ops-probe"):
            with self.subTest(sudo_user=user):
                self.calls.clear()
                self.out = io.StringIO()
                code = self.run_entry(sudo_user=user)
                self.assertNotEqual(code, 0)
                self.assertEqual(self.calls, [], "受限身份不得调用 runner")
                self.assertIn("拒绝", self.out.getvalue())

    def test_admin_tty_still_needs_each_confirmation(self):
        self.assertNotEqual(self.run_entry(answers="yes\nno\n"), 0)
        self.assertEqual(self.real_forget(), [["restic", "-o", "s3.bucket-lookup=dns", "forget", OLDER]])
        self.assertNotIn("prune", [c[3] for c in self.calls])
        self.calls.clear()
        self.out = io.StringIO()
        self.assertEqual(self.run_entry(answers="yes\nyes\n"), 0, self.out.getvalue())
        self.assertEqual([c[3] for c in self.calls][-3:], ["forget", "prune", "check"])

    def test_production_host_is_refused(self):
        state = self.base / "ops.db"
        state.write_text("")
        self.assertNotEqual(self.run_entry(production_state=state), 0)
        self.assertEqual(self.calls, [])
        self.assertIn("生产状态库", self.out.getvalue())

    def test_receipt_must_match_protected_snapshot(self):
        argv = ["prune-remote", "--protect-snapshot", GOOD, "--pause-receipt", pause_receipt(OLDER)]
        self.assertNotEqual(self.run_entry(argv), 0)
        self.assertEqual(self.calls, [])

    def test_short_id_is_refused(self):
        argv = ["prune-remote", "--protect-snapshot", GOOD[:8], "--pause-receipt", pause_receipt(GOOD)]
        self.assertNotEqual(self.run_entry(argv), 0)
        self.assertEqual(self.calls, [])

    def test_missing_receipt_is_refused_before_any_runner_call(self):
        argv = ["prune-remote", "--protect-snapshot", GOOD]
        self.assertNotEqual(self.run_entry(argv), 0)
        self.assertEqual(self.calls, [])
        self.assertIn("回执", self.out.getvalue())

    def test_both_receipt_forms_together_are_refused(self):
        argv = ["prune-remote", "--protect-snapshot", GOOD,
                "--pause-receipt", pause_receipt(GOOD),
                "--pause-receipt-file", str(self.base / "receipt.json")]
        self.assertNotEqual(self.run_entry(argv), 0)
        self.assertEqual(self.calls, [])

    def test_receipt_file_is_accepted(self):
        path = self.base / "receipt.json"
        path.write_text(pause_receipt(GOOD), encoding="utf-8")
        argv = ["prune-remote", "--protect-snapshot", GOOD, "--pause-receipt-file", str(path)]
        self.assertEqual(self.run_entry(argv, answers="yes\nyes\n"), 0, self.out.getvalue())
        self.assertEqual([c[3] for c in self.calls][-3:], ["forget", "prune", "check"])

    def test_needs_two_confirmations(self):
        self.assertNotEqual(self.run_entry(answers="yes\nno\n"), 0)
        self.assertEqual(self.real_forget(), [["restic", "-o", "s3.bucket-lookup=dns", "forget", OLDER]])
        self.assertNotIn("prune", [c[3] for c in self.calls])
        self.assertNotIn("check", [c[3] for c in self.calls])

    def test_completes_after_two_confirmations(self):
        self.assertEqual(self.run_entry(answers="yes\nyes\n"), 0, self.out.getvalue())
        self.assertEqual([c[3] for c in self.calls][-3:], ["forget", "prune", "check"])
        self.assertEqual(self.real_forget(), [["restic", "-o", "s3.bucket-lookup=dns", "forget", OLDER]])

    def test_dry_run_nonzero_stops_before_confirmation(self):
        code = self.run_entry(runner=self.runner(dry_run=(1, "[]")))
        self.assertNotEqual(code, 0)
        self.assertEqual([c[3] for c in self.calls], ["snapshots", "forget"])
        self.assertFalse(any(c[3] == "forget" and "--dry-run" not in c for c in self.calls))
        self.assertNotIn("prune", [c[3] for c in self.calls])
        self.assertNotIn("确认", self.out.getvalue())

    def test_malformed_dry_run_json_stops_before_confirmation(self):
        payloads = ["{}", "null", '"text"', "[1]", '[{"remove": "not-a-list"}]',
                    '[{"remove": [{"id": 5}]}]', '[{"remove": [{"id": "zz"}]}]', "not json"]
        for payload in payloads:
            with self.subTest(payload=payload):
                self.calls.clear()
                self.out = io.StringIO()
                self.assertNotEqual(self.run_entry(runner=self.runner(dry_run=(0, payload))), 0)
                self.assertEqual([c[3] for c in self.calls], ["snapshots", "forget"])
                self.assertFalse(any(c[3] == "forget" and "--dry-run" not in c for c in self.calls))
                self.assertNotIn("prune", [c[3] for c in self.calls])
                self.assertNotIn("check", [c[3] for c in self.calls])
                self.assertNotIn("确认", self.out.getvalue())

    def test_valid_empty_set_skips_forget_but_still_checks(self):
        code = self.run_entry(runner=self.runner(dry_run=(0, "[]")), answers="yes\n")
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertEqual([c[3] for c in self.calls], ["snapshots", "forget", "prune", "check"])
        self.assertEqual(self.real_forget(), [])

    def test_protected_snapshot_is_excluded(self):
        self.assertEqual(self.run_entry(), 0, self.out.getvalue())
        self.assertEqual(self.real_forget(), [["restic", "-o", "s3.bucket-lookup=dns", "forget", OLDER]])


class WrapperScriptTests(unittest.TestCase):
    SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

    def test_wrappers_are_the_fixed_forwarding_commands(self):
        ops = (self.SCRIPTS / "ops.sh").read_text(encoding="utf-8")
        agent = (self.SCRIPTS / "ops-agent-exec.sh").read_text(encoding="utf-8")
        for text in (ops, agent):
            self.assertTrue(text.startswith("#!/usr/bin/env bash"))
            self.assertIn("set -euo pipefail", text)
            self.assertIn("/usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_engine.py", text)
        self.assertIn('ops_engine.py "$@"', ops)
        self.assertIn('ops_engine.py --agent "$@"', agent)
        for name in ("ops.sh", "ops-agent-exec.sh", "prune-remote.sh"):
            path = self.SCRIPTS / name
            self.assertTrue(path.exists(), name)
            self.assertEqual(subprocess.run(["bash", "-n", str(path)]).returncode, 0, name)

    def test_prune_script_refuses_production_host(self):
        text = (self.SCRIPTS / "prune-remote.sh").read_text(encoding="utf-8")
        self.assertIn("/var/lib/obsidian-livesync/state/ops.db", text)
        self.assertIn("ops_maintenance.py prune-remote", text,
                      "维护端必须使用与生产 CLI 分离的入口")
        self.assertNotIn("ops_engine.py", text)


if __name__ == "__main__":
    unittest.main()
