"""A2.2 离线测试：共享状态库与维护锁。只用临时目录、临时 SQLite 文件和无害子进程。

运行：PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_state.py' -v
"""
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from opslib import state as state_module
from opslib.state import TABLES, checkpoint, get_kv, maintenance_lock, open_state, set_kv


class StateTests(unittest.TestCase):
    def test_durability_and_exclusion(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = open_state(base / "ops.db")
            try:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT stop_mode FROM maintenance_state").fetchone()[0], "none")
            finally:
                db.close()
            lock = base / "maintenance.lock"
            with maintenance_lock(lock), self.assertRaises(BlockingIOError):
                with maintenance_lock(lock):
                    self.fail("第二次加锁成功")

    def test_all_tables_and_job_pid(self):
        with TemporaryDirectory() as tmp:
            db = open_state(Path(tmp) / "ops.db")
            try:
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in TABLES:
                    self.assertIn(table, names)
                self.assertEqual(len(TABLES), 8)
                columns = {row[1] for row in db.execute("PRAGMA table_info(maintenance_state)")}
                self.assertIn("job_pid", columns)
                row = db.execute("SELECT id, stop_mode, active_job, job_prev_couchdb_up, job_pid "
                                 "FROM maintenance_state").fetchone()
                self.assertEqual(row, (1, "none", "none", 1, None))
            finally:
                db.close()

    def test_wal_and_full_sync_are_effective(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ops.db"
            db = open_state(path)
            try:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
                self.assertTrue(path.with_name("ops.db-wal").exists())
            finally:
                db.close()
            again = open_state(path)
            try:
                self.assertEqual(again.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(again.execute("PRAGMA synchronous").fetchone()[0], 2)
            finally:
                again.close()

    def test_reopening_does_not_reset_state(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "ops.db"
            db = open_state(path)
            with db:
                db.execute("UPDATE maintenance_state SET stop_mode='manual_stop', active_job='backup', "
                           "job_prev_couchdb_up=0, job_pid=4242, updated_at=99 WHERE id=1")
                set_kv(db, "backup_paused", 1, 99)
            db.close()
            for _ in range(3):
                db = open_state(path)
                try:
                    self.assertEqual(db.execute("SELECT stop_mode, active_job, job_prev_couchdb_up, job_pid, "
                                                "updated_at FROM maintenance_state").fetchone(),
                                     ("manual_stop", "backup", 0, 4242, 99))
                    self.assertEqual(get_kv(db, "backup_paused"), "1")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM maintenance_state").fetchone()[0], 1)
                finally:
                    db.close()

    def test_kv_roundtrip_and_checkpoint(self):
        with TemporaryDirectory() as tmp:
            db = open_state(Path(tmp) / "ops.db")
            try:
                self.assertIsNone(get_kv(db, "backup_schedule_enabled"))
                self.assertEqual(get_kv(db, "backup_schedule_enabled", "0"), "0")
                with db:
                    set_kv(db, "backup_schedule_enabled", 1, 7)
                with db:
                    set_kv(db, "backup_schedule_enabled", 0, 8)
                self.assertEqual(get_kv(db, "backup_schedule_enabled"), "0")
                self.assertEqual(db.execute("SELECT updated_at FROM system_kv WHERE key='backup_schedule_enabled'")
                                 .fetchone()[0], 8)
                checkpoint(db)  # 不抛异常即可；TRUNCATE 后 WAL 文件被清空
            finally:
                db.close()

    def test_failed_lock_does_not_change_records(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = open_state(base / "ops.db")
            lock = base / "maintenance.lock"
            try:
                with db:
                    db.execute("UPDATE maintenance_state SET active_job='backup', job_pid=111 WHERE id=1")
                before = db.execute("SELECT * FROM maintenance_state").fetchone()
                with maintenance_lock(lock) as fd:
                    self.assertIsInstance(fd, int)
                    with self.assertRaises(BlockingIOError):
                        with maintenance_lock(lock):
                            self.fail("第二次加锁成功")
                    self.assertEqual(db.execute("SELECT * FROM maintenance_state").fetchone(), before)
                self.assertEqual(db.execute("SELECT * FROM maintenance_state").fetchone(), before)
                self.assertEqual(os.stat(lock).st_size, 0, "抢锁失败不得写入锁文件内容")
            finally:
                db.close()

    def test_lock_is_reacquirable_after_normal_and_abnormal_exit(self):
        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / "maintenance.lock"
            with maintenance_lock(lock):
                pass
            with maintenance_lock(lock):  # 正常退出后重新取得
                pass
            with self.assertRaises(RuntimeError):
                with maintenance_lock(lock):
                    raise RuntimeError("模拟异常退出")
            with maintenance_lock(lock):  # 异常退出后重新取得
                pass
            self.assertEqual(os.stat(lock).st_mode & 0o777, 0o600)

    def test_lock_excludes_another_process(self):
        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / "maintenance.lock"
            script = ("import sys, time\n"
                      "from opslib.state import maintenance_lock\n"
                      "with maintenance_lock(sys.argv[1]) as fd:\n"
                      "    print('locked', flush=True)\n"
                      "    time.sleep(1.5)\n")
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "scripts"))
            child = subprocess.Popen([sys.executable, "-c", script, str(lock)], env=env,
                                     stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertRaises(BlockingIOError):
                    with maintenance_lock(lock):
                        self.fail("子进程持锁期间不得取得锁")
            finally:
                child.stdout.close()
                child.wait(timeout=30)
            self.assertEqual(child.returncode, 0)
            with maintenance_lock(lock):  # 子进程退出后锁可重新取得
                pass


class LegacyMigrationTests(unittest.TestCase):
    """P1-3 / P2-3：旧库迁移必须幂等，且保留历史采样、告警与维护状态。"""

    LEGACY_SCHEMA = """
    CREATE TABLE system_kv(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL);
    CREATE TABLE maintenance_state(id INTEGER PRIMARY KEY CHECK(id=1), stop_mode TEXT NOT NULL,
        active_job TEXT NOT NULL, job_target TEXT, job_prev_couchdb_up INTEGER, job_started_at INTEGER,
        job_deadline_at INTEGER, job_pid INTEGER, updated_at INTEGER NOT NULL);
    INSERT INTO maintenance_state(id, stop_mode, active_job, job_prev_couchdb_up, updated_at)
        VALUES(1, 'manual_stop', 'backup', 1, 77);
    CREATE TABLE vault_samples(id INTEGER PRIMARY KEY AUTOINCREMENT, sampled_at INTEGER NOT NULL,
        db_name TEXT NOT NULL, db_status TEXT NOT NULL, log_window_status TEXT NOT NULL,
        file_bytes INTEGER, active_bytes INTEGER, external_bytes INTEGER, est_frag_bytes INTEGER,
        doc_count INTEGER, doc_del_count INTEGER, update_seq_digest TEXT, last_seq_change_at INTEGER,
        last_ok_req_at INTEGER, win_ok_reqs INTEGER, win_auth_err_reqs INTEGER,
        win_server_err_reqs INTEGER);
    INSERT INTO vault_samples(sampled_at, db_name, db_status, log_window_status, update_seq_digest,
        last_seq_change_at, last_ok_req_at, win_ok_reqs)
        VALUES(100, 'notes', 'ok', 'ok', 'digest-1', 90, 95, 3);
    CREATE TABLE vault_daily_rollup(day TEXT NOT NULL, db_name TEXT NOT NULL, ok_reqs INTEGER NOT NULL,
        auth_err_reqs INTEGER NOT NULL, total_server_err_reqs INTEGER NOT NULL,
        unexpected_server_err_reqs INTEGER NOT NULL, PRIMARY KEY(day, db_name));
    CREATE TABLE host_samples(sampled_at INTEGER PRIMARY KEY, couchdb_up INTEGER NOT NULL,
        caddy_up INTEGER NOT NULL, cert_days_left INTEGER, disk_used_pct REAL NOT NULL,
        disk_free_bytes INTEGER NOT NULL, mem_avail_bytes INTEGER NOT NULL,
        swap_used_bytes INTEGER NOT NULL);
    INSERT INTO host_samples VALUES(100, 1, 1, 30, 60.0, 5, 6, 0);
    INSERT INTO host_samples VALUES(200, 0, 1, 30, 61.0, 5, 6, 0);
    CREATE TABLE backup_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, started_at INTEGER NOT NULL,
        finished_at INTEGER, stop_duration_sec INTEGER, paths_verified INTEGER NOT NULL DEFAULT 0,
        restic_exit_code INTEGER, is_complete INTEGER NOT NULL DEFAULT 0, snapshot_id TEXT,
        quiesced_manifest_json TEXT, couchdb_restored INTEGER, error_summary TEXT);
    INSERT INTO backup_runs(started_at, finished_at, paths_verified, restic_exit_code, is_complete,
        snapshot_id, couchdb_restored) VALUES(100, 700, 1, 0, 1, 'aa', 1);
    CREATE TABLE alert_states(alert_key TEXT PRIMARY KEY, rule_id TEXT NOT NULL, target TEXT NOT NULL,
        severity TEXT NOT NULL, is_active INTEGER NOT NULL, first_triggered_at INTEGER,
        last_notified_at INTEGER, last_summary TEXT);
    INSERT INTO alert_states VALUES('caddy_down|caddy', 'caddy_down', 'caddy', 'CRITICAL', 1, 90, 95,
        'stage=notify category=network exit=1');
    """

    def legacy_db(self, base):
        path = base / "legacy.db"
        raw = sqlite3.connect(path)
        try:
            raw.executescript(self.LEGACY_SCHEMA)
            raw.commit()
        finally:
            raw.close()
        return path

    def test_legacy_database_keeps_history_and_becomes_nullable(self):
        with TemporaryDirectory() as tmp:
            path = self.legacy_db(Path(tmp))
            db = open_state(path)
            try:
                rows = db.execute("SELECT sampled_at, couchdb_up, caddy_up, disk_used_pct "
                                  "FROM host_samples ORDER BY sampled_at").fetchall()
                self.assertEqual(rows, [(100, 1, 1, 60.0), (200, 0, 1, 61.0)])
                notnull = {row[1]: row[3] for row in db.execute("PRAGMA table_info(host_samples)")}
                self.assertEqual(notnull["couchdb_up"], 0)
                self.assertEqual(notnull["disk_used_pct"], 0)
                self.assertEqual(db.execute("SELECT stop_mode, active_job, updated_at "
                                            "FROM maintenance_state").fetchone(),
                                 ("manual_stop", "backup", 77))
                self.assertEqual(db.execute("SELECT alert_key, is_active, first_triggered_at, "
                                            "last_notified_at FROM alert_states").fetchone(),
                                 ("caddy_down|caddy", 1, 90, 95))
                self.assertEqual(db.execute("SELECT id, is_complete, snapshot_id, trigger_source "
                                            "FROM backup_runs").fetchone(), (1, 1, "aa", "manual"))
                self.assertEqual(db.execute("SELECT couchdb_recovery_probe_started_at FROM backup_runs"
                                            ).fetchone(), (None,))
                self.assertEqual(db.execute("SELECT last_seq_change_at, win_server_err_unexpected, "
                                            "seq_baseline_at FROM vault_samples").fetchone(),
                                 (90, None, None))
                # 迁移后可写入缺测项
                with db:
                    db.execute("INSERT INTO host_samples(sampled_at, couchdb_up, caddy_up, "
                               "cert_days_left, disk_used_pct, disk_free_bytes, mem_avail_bytes, "
                               "swap_used_bytes) VALUES(300, NULL, 0, NULL, 89.0, 5, 6, 0)")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 3)
            finally:
                db.close()

    def test_reopening_migrated_database_is_idempotent(self):
        with TemporaryDirectory() as tmp:
            path = self.legacy_db(Path(tmp))
            for _ in range(3):
                db = open_state(path)
                try:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM alert_states").fetchone()[0], 1)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM backup_runs").fetchone()[0], 1)
                    names = {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertNotIn("host_samples_migrated", names)
                finally:
                    db.close()


class InterruptedMigrationTests(LegacyMigrationTests):
    """P1-2：迁移必须在显式事务内原子完成，中断后可再次正常打开。"""

    def _connect_with_failing_copy(self):
        """返回 (patcher, 连接工厂)：在复制历史数据到临时表时一次性拒绝写入。"""
        real_connect = sqlite3.connect
        armed = {"left": 1}

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)

            def authorizer(action, arg1, arg2, dbname, source):
                if (armed["left"] and action == sqlite3.SQLITE_INSERT
                        and arg1 == "host_samples_migrated"):
                    armed["left"] -= 1
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorizer)
            return conn

        return mock.patch.object(state_module.sqlite3, "connect", connect)

    def _assert_legacy_intact(self, path):
        raw = sqlite3.connect(path)
        try:
            names = {row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("host_samples_migrated", names, "失败迁移不得遗留临时表")
            notnull = {row[1]: row[3] for row in raw.execute("PRAGMA table_info(host_samples)")}
            self.assertEqual(notnull["caddy_up"], 1, "原表结构必须保持不变")
            self.assertEqual(raw.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
            self.assertEqual(raw.execute("SELECT stop_mode, active_job FROM maintenance_state").fetchone(),
                             ("manual_stop", "backup"))
            self.assertEqual(raw.execute("SELECT alert_key, is_active FROM alert_states").fetchone(),
                             ("caddy_down|caddy", 1))
        finally:
            raw.close()

    def test_interrupted_migration_rolls_back_and_retry_succeeds(self):
        with TemporaryDirectory() as tmp:
            path = self.legacy_db(Path(tmp))
            patcher = self._connect_with_failing_copy()
            with patcher:
                with self.assertRaises(sqlite3.DatabaseError):
                    open_state(path)
            # 失败后原表、历史数据、告警与维护状态保持原样，且没有临时表残留
            self._assert_legacy_intact(path)

            db = open_state(path)  # 撤销故障后经正常入口重试
            try:
                rows = db.execute("SELECT sampled_at, couchdb_up, caddy_up, disk_used_pct "
                                  "FROM host_samples ORDER BY sampled_at").fetchall()
                self.assertEqual(rows, [(100, 1, 1, 60.0), (200, 0, 1, 61.0)])
                notnull = {row[1]: row[3] for row in db.execute("PRAGMA table_info(host_samples)")}
                self.assertEqual(notnull["couchdb_up"], 0)
                self.assertEqual(db.execute("SELECT stop_mode, active_job, updated_at "
                                            "FROM maintenance_state").fetchone(),
                                 ("manual_stop", "backup", 77))
                self.assertEqual(db.execute("SELECT alert_key, is_active FROM alert_states").fetchone(),
                                 ("caddy_down|caddy", 1))
            finally:
                db.close()

            for _ in range(2):  # 已迁移成功的库重复打开必须幂等
                db = open_state(path)
                try:
                    names = {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertNotIn("host_samples_migrated", names)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
                finally:
                    db.close()

    def test_unique_record_in_stale_table_is_preserved_and_reported(self):
        """P2-2：残留表含主表没有的记录时必须保留并报错，不得静默删除。"""
        with TemporaryDirectory() as tmp:
            path = self.legacy_db(Path(tmp))
            raw = sqlite3.connect(path)
            try:
                raw.executescript(
                    "CREATE TABLE host_samples_migrated (sampled_at INTEGER PRIMARY KEY,"
                    " couchdb_up INTEGER, caddy_up INTEGER, cert_days_left INTEGER,"
                    " disk_used_pct REAL, disk_free_bytes INTEGER, mem_avail_bytes INTEGER,"
                    " swap_used_bytes INTEGER);"
                    "INSERT INTO host_samples_migrated VALUES(999, 1, 1, 1, 1.0, 1, 1, 1);")
                raw.commit()
            finally:
                raw.close()
            with self.assertRaises(RuntimeError) as caught:
                open_state(path)
            self.assertIn("host_samples_migrated", str(caught.exception))

            raw = sqlite3.connect(path)  # 独立连接复核：残留表与主表数据都还在
            try:
                self.assertEqual(raw.execute("SELECT sampled_at FROM host_samples_migrated").fetchall(),
                                 [(999,)])
                self.assertEqual(raw.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
                notnull = {row[1]: row[3] for row in raw.execute("PRAGMA table_info(host_samples)")}
                self.assertEqual(notnull["caddy_up"], 1, "迁移被拒绝时原表结构必须保持不变")
            finally:
                raw.close()

    def test_unknown_structure_migration_table_is_never_deleted(self):
        with TemporaryDirectory() as tmp:
            path = self.legacy_db(Path(tmp))
            raw = sqlite3.connect(path)
            try:
                raw.executescript("CREATE TABLE host_samples_migrated (other TEXT);"
                                  "INSERT INTO host_samples_migrated VALUES('keep');")
                raw.commit()
            finally:
                raw.close()
            with self.assertRaises(RuntimeError):
                open_state(path)
            raw = sqlite3.connect(path)
            try:
                self.assertEqual(raw.execute("SELECT other FROM host_samples_migrated").fetchone()[0],
                                 "keep")
                self.assertEqual(raw.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
            finally:
                raw.close()


class StaleMigrationTableTests(unittest.TestCase):
    """P2-2：残留迁移表只有在能够由主表完整重建时才允许自动清理。"""

    STALE_DDL = ("CREATE TABLE host_samples_migrated (sampled_at INTEGER PRIMARY KEY,"
                 " couchdb_up INTEGER, caddy_up INTEGER, cert_days_left INTEGER,"
                 " disk_used_pct REAL, disk_free_bytes INTEGER, mem_avail_bytes INTEGER,"
                 " swap_used_bytes INTEGER);")
    COLUMNS = ("sampled_at", "couchdb_up", "caddy_up", "cert_days_left", "disk_used_pct",
               "disk_free_bytes", "mem_avail_bytes", "swap_used_bytes")

    def upgraded_db(self, base, rows=()):
        """已经迁移完成的合法状态库（列可空），可写入含 NULL 的缺测行。"""
        path = base / "upgraded.db"
        db = open_state(path)
        try:
            with db:
                for row in rows:
                    db.execute("INSERT INTO host_samples({}) VALUES({})".format(
                        ", ".join(self.COLUMNS), ", ".join("?" * len(self.COLUMNS))), row)
        finally:
            db.close()
        return path

    def add_stale(self, path, rows):
        raw = sqlite3.connect(path)
        try:
            raw.executescript(self.STALE_DDL)
            for row in rows:
                raw.execute("INSERT INTO host_samples_migrated({}) VALUES({})".format(
                    ", ".join(self.COLUMNS), ", ".join("?" * len(self.COLUMNS))), row)
            raw.commit()
        finally:
            raw.close()

    def stale_rows(self, path):
        raw = sqlite3.connect(path)   # 独立连接复核
        try:
            return raw.execute("SELECT {} FROM host_samples_migrated ORDER BY sampled_at".format(
                ", ".join(self.COLUMNS))).fetchall()
        finally:
            raw.close()

    def has_stale(self, path):
        raw = sqlite3.connect(path)
        try:
            return raw.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='host_samples_migrated'"
                               ).fetchone()[0] == 1
        finally:
            raw.close()

    def test_empty_stale_table_is_cleaned(self):
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp), rows=[(100, 1, 1, 30, 60.0, 5, 6, 0)])
            self.add_stale(path, rows=[])
            db = open_state(path)
            try:
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn("host_samples_migrated", names)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 1)
            finally:
                db.close()

    def test_stale_table_fully_present_in_main_table_is_cleaned(self):
        row = (100, 1, 1, 30, 60.0, 5, 6, 0)
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp), rows=[row])
            self.add_stale(path, rows=[row])
            db = open_state(path)
            try:
                names = {row_[0] for row_ in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn("host_samples_migrated", names)
                self.assertEqual(db.execute("SELECT {} FROM host_samples".format(", ".join(self.COLUMNS)))
                                 .fetchall(), [row])
            finally:
                db.close()

    def test_unique_record_in_upgraded_database_is_never_silently_lost(self):
        """已升级库的正常 open_state() 不得静默删除残留表中的独有记录。"""
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp), rows=[(100, 1, 1, 30, 60.0, 5, 6, 0)])
            unique = (999, 1, 1, 1, 1.0, 1, 1, 1)
            self.add_stale(path, rows=[unique])
            with self.assertRaises(RuntimeError):
                open_state(path)
            self.assertTrue(self.has_stale(path), "残留表必须保留")
            self.assertEqual(self.stale_rows(path), [unique])

            raw = sqlite3.connect(path)
            try:
                self.assertEqual(raw.execute("SELECT sampled_at FROM host_samples").fetchall(), [(100,)])
            finally:
                raw.close()

    def test_same_timestamp_with_different_fields_is_preserved_and_reported(self):
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp), rows=[(100, 1, 1, 30, 60.0, 5, 6, 0)])
            conflicting = (100, 1, 1, 30, 61.0, 5, 6, 0)   # sampled_at 相同，字段值不同
            self.add_stale(path, rows=[conflicting])
            with self.assertRaises(RuntimeError):
                open_state(path)
            self.assertTrue(self.has_stale(path))
            self.assertEqual(self.stale_rows(path), [conflicting])

    def test_null_containing_consistent_rows_compare_correctly(self):
        with TemporaryDirectory() as tmp:
            row = (100, None, 0, None, 89.0, None, None, 0)
            path = self.upgraded_db(Path(tmp), rows=[row])
            self.add_stale(path, rows=[row])
            db = open_state(path)
            try:
                names = {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn("host_samples_migrated", names)
                self.assertEqual(db.execute("SELECT {} FROM host_samples".format(", ".join(self.COLUMNS)))
                                 .fetchall(), [row])
            finally:
                db.close()

    def test_null_versus_value_difference_is_detected(self):
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp), rows=[(100, 1, 0, None, 89.0, None, None, 0)])
            differing = (100, None, 0, None, 89.0, None, None, 0)
            self.add_stale(path, rows=[differing])
            with self.assertRaises(RuntimeError):
                open_state(path)
            self.assertTrue(self.has_stale(path))
            self.assertEqual(self.stale_rows(path), [differing])

    def test_missing_main_table_is_never_auto_deleted(self):
        with TemporaryDirectory() as tmp:
            path = self.upgraded_db(Path(tmp))
            self.add_stale(path, rows=[(100, 1, 1, 30, 60.0, 5, 6, 0)])
            raw = sqlite3.connect(path)
            try:
                raw.executescript("DROP TABLE host_samples;")
                raw.commit()
            finally:
                raw.close()
            with self.assertRaises(RuntimeError):
                open_state(path)
            self.assertTrue(self.has_stale(path), "无法确认内容一致性时残留表必须保留")


class OpenStateFailureTests(unittest.TestCase):
    def test_unwritable_path_raises_and_leaves_no_connection(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "missing-dir" / "ops.db"
            with self.assertRaises(sqlite3.OperationalError):
                open_state(target)


if __name__ == "__main__":
    unittest.main()
