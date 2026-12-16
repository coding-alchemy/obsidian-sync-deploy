"""A6 本地集成验证：用同一份临时状态库串起 A2（状态/锁/渲染）、A3（备份判定）、
A4（监控与发布）与 A5（权限与只读查询）。

只用临时目录、临时 SQLite、合成数据与本机回环替身，不连接任何主机或外部服务。
运行：PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_integration.py' -v
"""
import io
import json
import socket
import sqlite3
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import ops_engine
from opslib import monitor, storage
from opslib.deploy import classify_uri, render_caddy, validate_mappings
from opslib.state import TABLES, maintenance_lock, open_state

GOOD = "a" * 64
OLDER = "b" * 64
MANIFEST = {"couchdb-data/sample.couch": [2, "0" * 64]}
CADDYFILE = Path(__file__).resolve().parents[1] / "docker" / "config" / "Caddyfile"


def dump_state(db):
    """整库快照，用于证明只读查询没有写入。"""
    return {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES}


def snapshot_files(base):
    return {p.relative_to(base).as_posix(): (p.stat().st_mtime_ns, p.read_bytes())
            for p in base.rglob("*") if p.is_file()}


class BackupFailureChainTests(unittest.TestCase):
    """备份尝试退出 3 → 上次完整快照仍受保护 → 监控报告失败 → L1 只读查询不改变状态。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db = open_state(self.base / "ops.db")
        self.addCleanup(self.db.close)

    def complete_backup(self, now):
        run_id = storage.begin_backup(self.db, now=now, prev_couchdb_up=1, deadline_at=now + 3600,
                                      job_pid=111, paths_verified=True)
        self.assertTrue(storage.finish_backup(self.db, run_id, 0, GOOD, json.dumps(MANIFEST), None,
                                              summary={"message_type": "summary", "snapshot_id": GOOD[:8]},
                                              now=now + 600))
        storage.clear_job(self.db, now + 600)
        return run_id

    def test_exit3_keeps_protected_snapshot_and_reports_failure(self):
        first = self.complete_backup(1000)

        second = storage.begin_backup(self.db, now=3000, prev_couchdb_up=1, deadline_at=4000, job_pid=222)
        self.assertFalse(storage.finish_backup(
            self.db, second, 3, None, None, "stage=restic category=network exit=3",
            summary={"message_type": "summary", "snapshot_id": GOOD[:8]}, now=3500))
        storage.clear_job(self.db, 3500)

        # 上次完整快照仍受保护，新尝试没有覆盖它
        self.assertEqual(storage.protected_snapshot_id(self.db), GOOD)
        latest = storage.latest_complete(self.db)
        self.assertEqual(latest["id"], first)
        self.assertEqual(latest["snapshot_id"], GOOD)
        row = self.db.execute("SELECT is_complete, restic_exit_code, snapshot_id, error_summary "
                              "FROM backup_runs WHERE id=?", (second,)).fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 3)
        self.assertIsNone(row[2])
        self.assertEqual(row[3], "stage=restic category=network exit=3")

        # 监控报告失败
        status = monitor.build_status(self.db, now=3600)
        states = {item["rule_id"]: item["state"] for item in status["alerts"]}
        self.assertEqual(states["backup_failed"], "firing")
        self.assertEqual(status["backup"]["latest"]["restic_exit_code"], 3)
        pending = monitor.apply_alert_states(self.db, status["alerts"], 3600)
        self.assertTrue(any(item["rule_id"] == "backup_failed" and item["action"] == "ALERT"
                            for item in pending))
        self.assertEqual(self.db.execute("SELECT is_active FROM alert_states WHERE rule_id='backup_failed'")
                         .fetchone()[0], 1)

        # 发布后 L1 只读查询不改变任何状态
        out_dir = self.base / "dashboard"
        monitor.publish(status, out_dir)
        saved = ops_engine.STATUS_JSON
        ops_engine.STATUS_JSON = out_dir / "status.json"
        self.addCleanup(setattr, ops_engine, "STATUS_JSON", saved)
        before_db, before_files = dump_state(self.db), snapshot_files(self.base)

        def forbidden(*args, **kwargs):
            raise AssertionError("L1 只读查询不得调用子进程或网络")

        saved_run, saved_socket = subprocess.run, socket.socket
        subprocess.run, socket.socket = forbidden, forbidden
        try:
            out = io.StringIO()
            code = ops_engine.main(["status"], env={"SUDO_USER": "ops-probe"}, stdin=io.StringIO(),
                                   stdout=out, isatty=False)
            self.assertEqual(code, 0, out.getvalue())
            text = out.getvalue()
            self.assertIn("backup_failed", text)
            self.assertIn("firing", text)
            self.assertIn("sampled_at: 3600", text)
        finally:
            subprocess.run, socket.socket = saved_run, saved_socket
        self.assertEqual(dump_state(self.db), before_db)
        self.assertEqual(snapshot_files(self.base), before_files)

    def test_residual_job_blocks_new_backup_and_is_reported(self):
        storage.begin_backup(self.db, now=1000, prev_couchdb_up=1, deadline_at=2000, job_pid=111)
        before = dump_state(self.db)
        with self.assertRaises(RuntimeError):
            storage.begin_backup(self.db, now=1100, prev_couchdb_up=1, deadline_at=2100, job_pid=222)
        self.assertEqual(dump_state(self.db), before, "残留记录不得被新任务覆盖")
        self.assertEqual(self.db.execute("SELECT active_job, job_pid FROM maintenance_state").fetchone(),
                         ("backup", 111))

        status = monitor.build_status(self.db, now=1200)
        status["maintenance"]["residual_job"] = "backup"  # 巡检获锁后才有该证据
        states = {item["rule_id"]: item["state"] for item in monitor.evaluate(status, 1200)}
        self.assertEqual(states["backup_aborted"], "firing")

    def test_maintenance_lock_excludes_concurrent_entry(self):
        lock = self.base / "maintenance.lock"
        with maintenance_lock(lock) as fd:
            self.assertIsInstance(fd, int)
            with self.assertRaises(BlockingIOError):
                with maintenance_lock(lock):
                    self.fail("第二次加锁成功")
        with maintenance_lock(lock):
            pass


class BackupStatusReceiptTests(unittest.TestCase):
    """P2-3：最近一次备份尝试与最近一次完整成功备份分开输出，三处输出同源且脱敏。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db = open_state(self.base / "ops.db")
        self.addCleanup(self.db.close)

    def complete(self, now, *, trigger="manual", full_id=GOOD, restored=1, stop_sec=120,
                 duration=600):
        run_id = storage.begin_backup(self.db, now=now, prev_couchdb_up=1, deadline_at=now + 3600,
                                      job_pid=111, paths_verified=True, trigger_source=trigger)
        storage.set_stop_duration(self.db, run_id, stop_sec, now + stop_sec)
        self.assertTrue(storage.finish_backup(
            self.db, run_id, 0, full_id, json.dumps(MANIFEST), None,
            summary={"message_type": "summary", "snapshot_id": full_id[:8]}, now=now + duration))
        storage.set_couchdb_restored(self.db, run_id, restored, now + duration + 10)
        storage.clear_job(self.db, now + duration + 10)
        return run_id

    def status(self, now):
        return monitor.build_status(self.db, now=now)

    def test_first_manual_backup_is_reported_as_attempt_and_complete(self):
        run_id = self.complete(1000)
        backup = self.status(1100)["backup"]
        self.assertEqual(backup["attempt"]["run_id"], run_id)
        self.assertEqual(backup["attempt"]["trigger_source"], "manual")
        self.assertEqual(backup["attempt"]["is_complete"], 1)
        self.assertEqual(backup["attempt"]["snapshot_id"], GOOD)
        self.assertEqual(backup["attempt"]["started_at"], 1000)
        self.assertEqual(backup["attempt"]["finished_at"], 1600)
        self.assertEqual(backup["latest_complete"]["run_id"], run_id)
        self.assertEqual(backup["latest_complete"]["snapshot_id"], GOOD)

    def test_next_cron_backup_is_verified_by_its_own_run_id(self):
        first = self.complete(1000, trigger="manual", full_id=GOOD)
        second = self.complete(2000, trigger="cron", full_id=OLDER)
        backup = self.status(3000)["backup"]
        self.assertEqual(backup["attempt"]["run_id"], second)
        self.assertEqual(backup["attempt"]["trigger_source"], "cron")
        self.assertEqual(backup["latest_complete"]["run_id"], second)
        self.assertEqual(backup["latest_complete"]["snapshot_id"], OLDER)
        self.assertEqual(backup["latest_complete"]["trigger_source"], "cron")
        self.assertNotEqual(first, second)

    def test_exit3_attempt_keeps_previous_complete_snapshot(self):
        first = self.complete(1000, full_id=GOOD)
        second = storage.begin_backup(self.db, now=3000, prev_couchdb_up=1, deadline_at=4000,
                                      job_pid=222, paths_verified=True, trigger_source="cron")
        storage.finish_backup(self.db, second, 3, None, None,
                              "stage=restic category=network exit=3", now=3500)
        storage.clear_job(self.db, 3500)
        backup = self.status(3600)["backup"]
        self.assertEqual(backup["attempt"]["run_id"], second)
        self.assertEqual(backup["attempt"]["restic_exit_code"], 3)
        self.assertEqual(backup["attempt"]["is_complete"], 0)
        self.assertIsNone(backup["attempt"]["snapshot_id"])
        self.assertEqual(backup["latest_complete"]["run_id"], first)
        self.assertEqual(backup["latest_complete"]["snapshot_id"], GOOD)

    def test_complete_backup_with_failed_couchdb_restore_is_shown_separately(self):
        run_id = self.complete(1000, restored=0)
        backup = self.status(1100)["backup"]
        self.assertEqual(backup["attempt"]["is_complete"], 1)
        self.assertEqual(backup["attempt"]["couchdb_restored"], 0)
        self.assertEqual(backup["latest_complete"]["couchdb_restored"], 0)
        self.assertEqual(backup["latest_complete"]["run_id"], run_id)

    def test_backup_shorter_than_sampling_period_is_queryable(self):
        run_id = self.complete(1000, stop_sec=90, duration=180)
        attempt = self.status(1100)["backup"]["attempt"]
        self.assertEqual(attempt["run_id"], run_id)
        self.assertEqual(attempt["stop_duration_sec"], 90)
        self.assertLess(attempt["finished_at"] - attempt["started_at"], 300)

    def test_published_status_html_and_cli_share_one_sanitized_source(self):
        run_id = self.complete(1000)
        # 原始报错与清单不得出现在任何输出中
        second = storage.begin_backup(self.db, now=3000, prev_couchdb_up=1, deadline_at=4000,
                                      job_pid=222, paths_verified=True, trigger_source="cron")
        storage.finish_backup(self.db, second, 3, None, None,
                              "restic: /var/lib/obsidian-livesync/couchdb-data 泄漏原文 S3cret-Value-XYZ",
                              now=3500)
        storage.clear_job(self.db, 3500)
        status = self.status(3600)
        out_dir = self.base / "dashboard"
        monitor.publish(status, out_dir)
        published = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        html = (out_dir / "index.html").read_text(encoding="utf-8")

        saved = ops_engine.STATUS_JSON
        ops_engine.STATUS_JSON = out_dir / "status.json"
        self.addCleanup(setattr, ops_engine, "STATUS_JSON", saved)
        before_db, before_files = dump_state(self.db), snapshot_files(self.base)

        def forbidden(*args, **kwargs):
            raise AssertionError("L1 只读查询不得调用子进程或网络")

        saved_run, saved_socket = subprocess.run, socket.socket
        subprocess.run, socket.socket = forbidden, forbidden
        try:
            out = io.StringIO()
            code = ops_engine.main(["status", "--json"], env={"SUDO_USER": "ops-probe"},
                                   stdin=io.StringIO(), stdout=out, isatty=False)
            self.assertEqual(code, 0, out.getvalue())
        finally:
            subprocess.run, socket.socket = saved_run, saved_socket
        data = json.loads(out.getvalue())
        self.assertEqual(dump_state(self.db), before_db, "L1 查询必须零副作用")
        self.assertEqual(snapshot_files(self.base), before_files, "L1 查询不得写文件")

        # 同一份脱敏状态：CLI JSON 与 status.json 一致，HTML 展示同一批关键值
        self.assertEqual(data["backup"]["attempt"], published["backup"]["attempt"])
        self.assertEqual(data["backup"]["latest_complete"], published["backup"]["latest_complete"])
        self.assertEqual(data["maintenance"], published["maintenance"])
        self.assertIn(str(second), html)
        self.assertIn(GOOD, html)
        blob = json.dumps(published, ensure_ascii=False) + html + out.getvalue()
        for leaked in ("S3cret-Value-XYZ", "couchdb-data/sample.couch", "/var/lib/obsidian-livesync",
                       "泄漏原文", "restic:"):
            self.assertNotIn(leaked, blob)
        # 原始报错只保留「阶段 / 类别 / 退出码」形式的脱敏诊断
        diagnostic = published["backup"]["attempt"]["error_summary"]
        self.assertRegex(diagnostic, r"^stage=[a-z_]{1,32} category=[a-z_]{1,32} exit=-?\d{1,4}$")


class FirstDeploymentEmptyBackupTests(unittest.TestCase):
    """A2：首次部署尚无任何备份记录时，status.json 与 ops.sh status --json 的空值语义一致。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db = open_state(self.base / "ops.db")
        self.addCleanup(self.db.close)

    def test_empty_backup_records_are_null_everywhere(self):
        status = monitor.build_status(self.db, now=1000)
        self.assertIsNone(status["backup"]["attempt"])
        self.assertIsNone(status["backup"]["latest_complete"])

        out_dir = self.base / "dashboard"
        monitor.publish(status, out_dir)
        published = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        self.assertIsNone(published["backup"]["attempt"])
        self.assertIsNone(published["backup"]["latest_complete"])

        saved = ops_engine.STATUS_JSON
        ops_engine.STATUS_JSON = out_dir / "status.json"
        self.addCleanup(setattr, ops_engine, "STATUS_JSON", saved)

        out = io.StringIO()
        self.assertEqual(ops_engine.main(["status", "--json"], env={"SUDO_USER": "ops-probe"},
                                         stdin=io.StringIO(), stdout=out, isatty=False), 0)
        data = json.loads(out.getvalue())
        # CLI 不得把 null 展开成字段全为 null 的对象
        self.assertIsNone(data["backup"]["attempt"])
        self.assertIsNone(data["backup"]["latest_complete"])
        self.assertEqual(data["backup"], published["backup"])

        text = io.StringIO()
        self.assertEqual(ops_engine.main(["status"], env={"SUDO_USER": "ops-probe"},
                                         stdin=io.StringIO(), stdout=text, isatty=False), 0)
        self.assertIn("backup.attempt: 无记录", text.getvalue())
        self.assertIn("backup.latest_complete: 无记录", text.getvalue())
        self.assertNotIn("backup.attempt.run_id", text.getvalue())


class CrossModuleConfigTests(unittest.TestCase):
    """A2 渲染的访问日志分类与 A4 的请求归类必须一致。"""

    def test_rendered_classification_matches_monitor_counting(self):
        mappings = validate_mappings([{"db_name": "notes", "user_name": "sync-notes"},
                                      {"db_name": "notes-work", "user_name": "sync-work"}], {"admin"})
        names = [item["db_name"] for item in mappings]
        rendered = render_caddy(CADDYFILE.read_text(encoding="utf-8"), names)
        self.assertNotIn("<VAULT_ALT>", rendered)
        vaults = set(names)
        cases = {
            "/notes/_changes": ("notes", "ok"),
            "/notes-work/_changes?feed=longpoll": ("notes-work", "ok"),
            "/notes-old/_bulk_docs": (None, None),
            "/ops-status/status.json": (None, None),
        }
        for uri, (segment, expected) in cases.items():
            with self.subTest(uri=uri):
                logged = classify_uri(uri, names)
                first = logged.strip("/")
                self.assertEqual(monitor.classify_request(first, "GET", 200, vaults), expected)
        self.assertIsNone(monitor.classify_request("notes", "OPTIONS", 200, vaults))


class DeniedActionTests(unittest.TestCase):
    """A5 权限拒绝不得触碰 A2 的状态库。"""

    def test_denied_l2_and_l3_leave_state_untouched(self):
        with TemporaryDirectory() as tmp:
            db = open_state(Path(tmp) / "ops.db")
            self.addCleanup(db.close)
            before = dump_state(db)
            out = io.StringIO()
            handlers = {name: (lambda call: 0) for name in ops_engine.L2 + ops_engine.L3}
            for argv, env, isatty in (
                (["--agent", "stop", "--all", "--confirm-action", "stop", "--confirm-scope", "couchdb-only"],
                 {"SUDO_USER": ""}, False),
                (["--agent", "deploy"], {"SUDO_USER": ""}, True),
                (["--agent", "collect"], {"SUDO_USER": ""}, True),
                (["backup", "--confirm-action", "backup", "--confirm-scope", "all-vaults"],
                 {"SUDO_USER": "ops-probe"}, False),
            ):
                with self.subTest(argv=argv):
                    code = ops_engine.main(argv, env=env, stdin=io.StringIO(), stdout=out,
                                           handlers=handlers, isatty=isatty)
                    self.assertNotEqual(code, 0)
            self.assertEqual(dump_state(db), before)
            self.assertNotIn("handled", out.getvalue())

    def test_cron_render_is_idempotent_across_modules(self):
        text = ops_engine.render_cron(ops_engine.DEPLOY_ROOT)
        self.assertEqual(text.count("ops.sh collect"), 1)
        self.assertNotIn("scheduled-backup", text)
        enabled = ops_engine.render_cron(ops_engine.DEPLOY_ROOT, backup_enabled=True)
        self.assertEqual(ops_engine.render_cron(ops_engine.DEPLOY_ROOT, existing=enabled), enabled)


class MaintenanceWindowLogTests(unittest.TestCase):
    """P2-1：登记维护 → 记录实际停库 → 合成日志 → 记录恢复 → 清标 → 重开库 → 查询区间 → 读日志 → 判定告警。

    全程走真实状态库接口与真实 monitor 函数，不手工传入预先构造的维护区间。
    """

    T0 = 1_800_000_000
    VAULTS = {"notes"}

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "ops.db"
        self.log_path = self.base / "access.log"
        self.db = open_state(self.db_path)
        self.addCleanup(self._close)

    def _close(self):
        try:
            self.db.close()
        except Exception:
            pass

    def reopen(self):
        """关闭并重新打开状态库，证明区间在重开后仍可查询。"""
        self.db.close()
        self.db = open_state(self.db_path)

    def line(self, ts, status, uri="/notes/_changes", method="GET"):
        record = {"request": {"method": method, "uri": uri}, "status": status}
        if ts is not None:
            record["ts"] = ts
        return json.dumps(record)

    def write_log(self, lines):
        self.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def register_backup(self, start):
        return storage.begin_backup(self.db, now=start, prev_couchdb_up=1, deadline_at=start + 3600,
                                    job_pid=4242, paths_verified=True, trigger_source="cron")

    def finish_backup(self, run_id, end):
        storage.finish_backup(self.db, run_id, exit_code=0, full_id=GOOD, manifest_json=json.dumps(MANIFEST),
                              error_summary=None, summary={"message_type": "summary", "snapshot_id": GOOD[:8]},
                              now=end)
        storage.clear_job(self.db, end)

    def collect(self, now, since):
        """查询维护区间 → 读日志 → 生成采样 → 写库 → 取 vault_5xx 状态。"""
        trusted, untrusted = monitor.log_maintenance_windows(self.db, since, now)
        stat = self.log_path.stat()
        window = monitor.read_log_window(self.log_path, {"inode": stat.st_ino, "offset": 0},
                                         self.VAULTS, windows=trusted)
        rows = monitor.sample_vaults(
            self.db, self.VAULTS,
            lambda name: {"update_seq": "1", "doc_count": 1, "doc_del_count": 0,
                          "sizes": {"file": 100, "active": 60}},
            now, log=window)
        monitor.write_samples(self.db, rows, None, log_cursor=window["cursor"])
        status = monitor.build_status(self.db, now)
        states = {(item["rule_id"], item["target"]): item["state"] for item in status["alerts"]}
        return trusted, untrusted, window, states

    def test_full_backup_cycle_classifies_by_recorded_stop_interval(self):
        """维护前 502、维护中 502/503、维护后 502、维护中 500、事件时间不可确认：只有区间内 502/503 可抑制。"""
        run_id = self.register_backup(self.T0)                     # 03:20:00 任务开始
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "backup",   # 03:20:20 实际停库
                                                    run_id=run_id, deadline_at=self.T0 + 3600)
        self.write_log([
            self.line(self.T0 + 10, 502),      # 维护前 → 必须告警
            self.line(self.T0 + 30, 502),      # 维护中 → 可抑制
            self.line(self.T0 + 40, 503),      # 维护中 → 可抑制
            self.line(self.T0 + 50, 500),      # 维护中但非预期 → 必须告警
            self.line(self.T0 + 150, 502),     # 维护后 → 必须告警
            self.line(None, 502),              # 时间不可确认 → 必须告警
        ])
        storage.close_maintenance_window(self.db, window_id, self.T0 + 90)             # 03:21:30 恢复
        self.finish_backup(run_id, self.T0 + 120)                                      # 03:22:00 任务结束
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 90)])
        self.assertEqual(untrusted, [])
        self.assertEqual(window["status"], "ok")
        self.assertEqual(window["expected"]["notes"], 2)
        self.assertEqual(window["counts"]["notes"]["server"], 6)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 4)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_only_errors_inside_recorded_interval_are_suppressed(self):
        """短维护已结束、任务已清标、日志稍后才采集：区间内 502/503 仍可抑制。"""
        run_id = self.register_backup(self.T0)
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)
        self.write_log([self.line(self.T0 + 30, 502), self.line(self.T0 + 40, 503)])
        storage.close_maintenance_window(self.db, window_id, self.T0 + 90)
        self.finish_backup(run_id, self.T0 + 120)
        self.reopen()

        trusted, _, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 90)])
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 0)
        self.assertEqual(window["expected"]["notes"], 2)
        self.assertEqual(states[("vault_5xx", "notes")], "suppressed")

    def test_error_after_maintenance_end_is_never_suppressed(self):
        run_id = self.register_backup(self.T0)
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)
        self.write_log([self.line(self.T0 + 200, 502)])
        storage.close_maintenance_window(self.db, window_id, self.T0 + 90)
        self.finish_backup(run_id, self.T0 + 120)
        self.reopen()

        _, _, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(window["expected"]["notes"], 0)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_manual_stop_and_start_records_interval(self):
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        self.write_log([self.line(self.T0 + 30, 503), self.line(self.T0 + 300, 502)])
        storage.close_maintenance_window(self.db, window_id, self.T0 + 90)
        storage.set_stop_mode(self.db, self.T0 + 100, "none")
        self.reopen()

        trusted, _, window, states = self.collect(now=self.T0 + 400, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 90)])
        self.assertEqual(window["expected"]["notes"], 1)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_backup_during_manual_stop_does_not_end_manual_interval(self):
        """人工停机期间执行备份：备份只结束自己的区间，人工区间保持未闭合且仍生效。"""
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        manual_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        run_id = self.register_backup(self.T0 + 60)
        backup_id = storage.open_maintenance_window(self.db, self.T0 + 70, "backup", run_id=run_id)
        self.write_log([self.line(self.T0 + 80, 502), self.line(self.T0 + 200, 503)])
        storage.close_maintenance_window(self.db, backup_id, self.T0 + 100)
        self.finish_backup(run_id, self.T0 + 110)
        self.reopen()

        # 备份结束只结束自己的窗口：人工停机状态与当前人工窗口关联必须保持
        self.assertEqual(storage.current_manual_window_id(self.db), manual_id)
        self.assertEqual(self.db.execute("SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0],
                         "manual_stop")
        rows = storage.maintenance_windows(self.db)
        self.assertEqual({row["id"]: row["ended_at"] for row in rows},
                         {manual_id: None, backup_id: self.T0 + 100})
        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertIn((self.T0 + 20, self.T0 + 300), trusted)
        self.assertEqual(untrusted, [])
        self.assertEqual(window["expected"]["notes"], 2)
        self.assertEqual(states[("vault_5xx", "notes")], "suppressed")

    def test_unfinished_maintenance_without_state_is_not_trusted(self):
        """维护未正常结束（区间未闭合、状态已清标）时不得抑制。"""
        run_id = self.register_backup(self.T0)
        storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)
        self.write_log([self.line(self.T0 + 30, 502)])
        self.finish_backup(run_id, self.T0 + 120)
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [])
        self.assertEqual(len(untrusted), 1)
        self.assertEqual(window["expected"]["notes"], 0)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_ongoing_maintenance_with_state_is_trusted_until_now(self):
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        self.write_log([self.line(self.T0 + 30, 503)])
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 200, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 200)])
        self.assertEqual(untrusted, [])
        self.assertEqual(states[("vault_5xx", "notes")], "suppressed")

    def test_invalid_interval_timestamps_are_not_trusted(self):
        with self.db:
            self.db.execute("INSERT INTO maintenance_windows(kind, started_at, ended_at) VALUES('backup',?,?)",
                            (self.T0 + 200, self.T0 + 100))
        self.write_log([self.line(self.T0 + 150, 502)])
        self.reopen()

        trusted, untrusted, _, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [])
        self.assertEqual(len(untrusted), 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_stale_unclosed_window_is_not_reactivated_by_a_later_job(self):
        """P2-1 反例 A：上一轮遗留的未闭合窗口不得因下一次维护开始而重新可信。"""
        run_a = self.register_backup(self.T0)                                  # +0   登记任务 A
        stale_id = storage.open_maintenance_window(self.db, self.T0 + 20, "backup",
                                                   run_id=run_a)               # +20  A 实际停库（故意不闭合）
        self.finish_backup(run_a, self.T0 + 120)                               # +120 A 结束并清标
        run_b = self.register_backup(self.T0 + 210)                            # +210 登记任务 B
        current_id = storage.open_maintenance_window(self.db, self.T0 + 220, "backup",
                                                     run_id=run_b)             # +220 B 实际停库
        self.write_log([
            self.line(self.T0 + 180, 502),      # +180 两次维护之间的真实 502 → 必须告警
            self.line(self.T0 + 250, 503),      # +250 B 维护期间 → 可抑制
        ])
        self.reopen()                                                           # +300 重开 SQLite 后采集

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 220, self.T0 + 300)])
        self.assertEqual([item["id"] for item in untrusted], [stale_id])
        self.assertIn(current_id, {row["id"] for row in storage.maintenance_windows(self.db)})
        self.assertEqual(window["expected"]["notes"], 1)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_expired_job_window_without_own_deadline_is_not_trusted(self):
        """P2-1 反例 B：任务已过截止时间时，窗口没有自带 deadline_at 也不得抑制。"""
        run_id = storage.begin_backup(self.db, now=self.T0, prev_couchdb_up=1,
                                      deadline_at=self.T0 + 3600, job_pid=4242,
                                      paths_verified=True, trigger_source="cron")
        storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)  # 不传 deadline_at
        self.write_log([self.line(self.T0 + 3700, 502)])
        self.reopen()                                              # 任务状态保留未清标

        trusted, untrusted, window, states = self.collect(now=self.T0 + 3700, since=self.T0 - 600)
        self.assertEqual(trusted, [])
        self.assertEqual(len(untrusted), 1)
        self.assertEqual(window["expected"]["notes"], 0)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_ongoing_backup_window_of_current_run_is_trusted(self):
        """归属明确（当前未结束运行）且任务截止时间有效时，进行中的备份区间仍可抑制。"""
        run_id = self.register_backup(self.T0)
        storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)
        self.write_log([self.line(self.T0 + 30, 502), self.line(self.T0 + 40, 503)])
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 300)])
        self.assertEqual(untrusted, [])
        self.assertEqual(window["expected"]["notes"], 2)
        self.assertEqual(states[("vault_5xx", "notes")], "suppressed")

    def test_unclosed_window_of_finished_run_is_not_trusted_even_if_job_state_remains(self):
        """运行已写 finished_at 时，即使任务状态未清标，遗留窗口也不得重新可信。"""
        run_id = self.register_backup(self.T0)
        storage.open_maintenance_window(self.db, self.T0 + 20, "backup", run_id=run_id)
        storage.finish_backup(self.db, run_id, exit_code=3, full_id=None, manifest_json=None,
                              error_summary="stage=restic category=network exit=3", now=self.T0 + 120)
        # 故意不调用 clear_job：任务状态仍显示 backup
        self.write_log([self.line(self.T0 + 200, 502)])
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [])
        self.assertEqual(len(untrusted), 1)
        self.assertEqual(window["expected"]["notes"], 0)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    # ------------------------------------------------------------------ #
    # 人工停机专项：历史未闭合窗口不得被新一轮人工停机重新激活
    # ------------------------------------------------------------------ #
    def _fresh_round(self, tag):
        """为每个 subTest 提供独立的临时状态库与日志文件。"""
        base = self.base / tag
        base.mkdir()
        self.db.close()
        self.db_path = base / "ops.db"
        self.log_path = base / "access.log"
        self.db = open_state(self.db_path)

    def test_stale_manual_window_is_not_reactivated_by_a_later_manual_stop(self):
        """连续两次人工停机：上一轮遗留的未闭合窗口不得因新一轮人工停机重新可信。"""
        for mode in ("manual_stop", "manual_stop_all"):
            with self.subTest(mode=mode):
                self._fresh_round(mode)
                storage.set_stop_mode(self.db, self.T0, mode)                          # +0   第一次人工停机
                stale_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")  # +20 窗口 A
                storage.set_stop_mode(self.db, self.T0 + 120, "none")                   # +120 解除（异常遗留 A）
                self.write_log([self.line(self.T0 + 180, 502)])                        # +180 正常期间真实 502
                trusted_mid, untrusted_mid = monitor.log_maintenance_windows(
                    self.db, self.T0 - 600, self.T0 + 190)                              # +190 确认 A 已不可信
                self.assertEqual(trusted_mid, [])
                self.assertEqual([item["id"] for item in untrusted_mid], [stale_id])
                storage.set_stop_mode(self.db, self.T0 + 210, mode)                     # +210 第二次人工停机
                current_id = storage.open_maintenance_window(self.db, self.T0 + 220, "manual_stop")  # +220 窗口 B
                self.write_log([self.line(self.T0 + 180, 502), self.line(self.T0 + 250, 503)])
                self.reopen()                                                           # +300 重开后完整采集

                trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
                self.assertEqual(trusted, [(self.T0 + 220, self.T0 + 300)])
                self.assertEqual([item["id"] for item in untrusted], [stale_id])
                self.assertNotEqual(stale_id, current_id)
                self.assertEqual(window["expected"]["notes"], 1)
                self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
                self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_new_manual_intent_without_window_does_not_reactivate_stale_window(self):
        """新一轮只登记了停机意图、尚未确认实际停库时，不得把遗留窗口当成本轮窗口。"""
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        stale_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        storage.set_stop_mode(self.db, self.T0 + 120, "none")
        storage.set_stop_mode(self.db, self.T0 + 210, "manual_stop")     # 仅登记意图，未建立本轮窗口
        self.write_log([self.line(self.T0 + 180, 502)])
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [])
        self.assertEqual([item["id"] for item in untrusted], [stale_id])
        self.assertEqual(window["expected"]["notes"], 0)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_switching_between_manual_modes_keeps_current_window(self):
        """同一次实际停机内切换停机模式时，不得无故丢失当前可信区间。"""
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        storage.set_stop_mode(self.db, self.T0 + 30, "manual_stop_all")
        self.write_log([self.line(self.T0 + 40, 503)])
        self.reopen()

        trusted, untrusted, window, states = self.collect(now=self.T0 + 100, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 100)])
        self.assertEqual(untrusted, [])
        self.assertEqual(window["expected"]["notes"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "suppressed")

    def test_finish_manual_stop_closes_window_and_clears_state(self):
        """正常结束：原子闭合窗口、解除关联、stop_mode 恢复 none；重开后历史区间仍按真实起止生效。"""
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        self.write_log([self.line(self.T0 + 30, 502), self.line(self.T0 + 40, 503),
                        self.line(self.T0 + 200, 502)])
        storage.finish_manual_stop(self.db, window_id, self.T0 + 90)
        self.reopen()

        ended = self.db.execute("SELECT ended_at FROM maintenance_windows WHERE id=?",
                                (window_id,)).fetchone()[0]
        self.assertEqual(ended, self.T0 + 90)
        self.assertEqual(self.db.execute("SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0],
                         "none")
        self.assertIsNone(storage.current_manual_window_id(self.db))
        trusted, untrusted, window, states = self.collect(now=self.T0 + 300, since=self.T0 - 600)
        self.assertEqual(trusted, [(self.T0 + 20, self.T0 + 90)])
        self.assertEqual(untrusted, [])
        self.assertEqual(window["expected"]["notes"], 2)
        self.assertEqual(window["counts"]["notes"]["server_unexpected"], 1)
        self.assertEqual(states[("vault_5xx", "notes")], "firing")

    def test_finish_manual_stop_rolls_back_on_partial_failure(self):
        """结束事务中途失败必须整体回滚，不留下半提交状态；撤销故障后可正常重试。"""
        storage.set_stop_mode(self.db, self.T0, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.T0 + 20, "manual_stop")
        targets = (("UPDATE", "maintenance_windows"), ("DELETE", "system_kv"),
                   ("UPDATE", "maintenance_state"))
        for event, table in targets:
            with self.subTest(table=table):
                with self.db:
                    self.db.execute(f"CREATE TRIGGER finish_fault BEFORE {event} ON {table}"
                                    " BEGIN SELECT RAISE(ABORT,'fixture'); END")
                try:
                    with self.assertRaises(sqlite3.DatabaseError):
                        storage.finish_manual_stop(self.db, window_id, self.T0 + 90)
                finally:
                    with self.db:
                        self.db.execute("DROP TRIGGER finish_fault")
                probe = sqlite3.connect(self.db_path)      # 独立连接复核：不得出现半提交
                try:
                    self.assertIsNone(probe.execute(
                        "SELECT ended_at FROM maintenance_windows WHERE id=?", (window_id,)).fetchone()[0])
                    self.assertEqual(probe.execute(
                        "SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0], "manual_stop")
                    self.assertEqual(probe.execute(
                        "SELECT value FROM system_kv WHERE key=?",
                        (storage.MANUAL_WINDOW_KEY,)).fetchone()[0], str(window_id))
                finally:
                    probe.close()

        storage.finish_manual_stop(self.db, window_id, self.T0 + 90)      # 撤销故障后重试
        probe = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(probe.execute(
                "SELECT ended_at FROM maintenance_windows WHERE id=?", (window_id,)).fetchone()[0],
                self.T0 + 90)
            self.assertEqual(probe.execute(
                "SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0], "none")
            self.assertIsNone(probe.execute(
                "SELECT value FROM system_kv WHERE key=?", (storage.MANUAL_WINDOW_KEY,)).fetchone())
        finally:
            probe.close()


if __name__ == "__main__":
    unittest.main()
