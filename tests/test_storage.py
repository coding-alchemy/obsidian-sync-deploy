"""A3 离线测试：备份 / 恢复 / 压缩 / 快照保护的判定逻辑。

只用临时目录、临时 SQLite、合成 restic JSON、命令与 HTTP 替身和无害子进程；
不连接 SSH / Docker / 云服务，不执行任何 forget / prune / GC / 覆盖恢复。

运行：PYTHONPATH=scripts python3 -B -m unittest discover -s tests -p 'test_storage.py' -v
"""
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from opslib import storage
from opslib.state import get_kv, maintenance_lock, open_state

FULL_A = "a" * 64
FULL_B = "b" * 64
FULL_C = "c" * 64


class BackupTests(unittest.TestCase):
    def test_residual_backup_preserves_original_state(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE maintenance_state (id, active_job, job_prev_couchdb_up)")
        db.execute("INSERT INTO maintenance_state VALUES (1, 'backup', 1)")
        with self.assertRaises(RuntimeError):
            storage.require_idle(db)
        self.assertEqual(db.execute("SELECT * FROM maintenance_state").fetchone(), (1, "backup", 1))

    def test_missing_state_row_is_rejected(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE maintenance_state (id, active_job, job_prev_couchdb_up)")
        with self.assertRaises(RuntimeError):
            storage.require_idle(db)

    def test_manifest_changes_after_same_size_edit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("couchdb-data", "couchdb-config"):
                (root / name).mkdir()
            file = root / "couchdb-data" / "sample.couch"
            file.write_bytes(b"ab")
            before = storage.manifest(root)
            file.write_bytes(b"cd")
            after = storage.manifest(root)
            self.assertNotEqual(after, before)
            self.assertEqual(before["couchdb-data/sample.couch"][0], 2)
            self.assertFalse(storage.compare_manifests(before, after))

    def test_manifest_never_skips_silently(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "couchdb-data").mkdir()
            # 缺 couchdb-config：必须抛出，不能返回部分清单
            with self.assertRaises(FileNotFoundError):
                storage.manifest(root)

    def test_manifest_reports_unreadable_file(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("couchdb-data", "couchdb-config"):
                (root / name).mkdir()
            secret = root / "couchdb-data" / "locked.couch"
            secret.write_bytes(b"x")
            secret.chmod(0o000)
            try:
                if os.access(secret, os.R_OK):
                    self.skipTest("当前用户可读 000 文件，跳过权限用例")
                with self.assertRaises(PermissionError):
                    storage.manifest(root)
            finally:
                secret.chmod(0o600)

    def test_compare_manifests_detects_path_size_and_digest(self):
        base = {"a": [1, "0" * 64], "b": [2, "1" * 64]}
        self.assertTrue(storage.compare_manifests(base, dict(base)))
        self.assertFalse(storage.compare_manifests(base, {"a": [1, "0" * 64]}))
        self.assertFalse(storage.compare_manifests(base, {"a": [2, "0" * 64], "b": [2, "1" * 64]}))
        self.assertFalse(storage.compare_manifests(base, {"a": [1, "0" * 64], "b": [2, "2" * 64]}))

    def build_dual_roots(self, tmp):
        """按正式部署的两棵目录树构造八项来源。"""
        data_root = Path(tmp) / "var-lib"
        project_root = Path(tmp) / "opt-project"
        for name, kind in storage.DATA_SOURCES:
            target = data_root / name
            target.mkdir(parents=True, exist_ok=True)
            (target / "sample.couch").write_bytes(b"x")
        for name, kind in storage.PROJECT_SOURCES + storage.ADDITIONAL_PROJECT_SOURCES:
            target = project_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("placeholder", encoding="utf-8")
        return data_root, project_root

    def test_missing_sources_blocks_before_stopping_services(self):
        calls = []

        def stop_couchdb():
            calls.append("stop")

        with TemporaryDirectory() as tmp:
            data_root, project_root = self.build_dual_roots(tmp)
            # 附加的 Caddyfile 未就绪：预检失败，且不得调用停库
            (project_root / "docker/config/Caddyfile").unlink()

            def precheck():
                missing = storage.missing_sources(data_root, project_root)
                if missing:
                    return missing
                stop_couchdb()
                return []

            self.assertEqual(precheck(), ["docker/config/Caddyfile"])
            self.assertEqual(calls, [])
            self.assertEqual(len(storage.REQUIRED_SOURCES), 7)
            self.assertEqual(len(storage.ADDITIONAL_SOURCES), 1)

            (project_root / "docker/config/Caddyfile").write_text("placeholder", encoding="utf-8")
            self.assertEqual(precheck(), [])
            self.assertEqual(calls, ["stop"])

    def test_two_roots_are_not_merged(self):
        """数据根与工程根是两棵不同的树：任何一侧为空都必须判败。"""
        with TemporaryDirectory() as tmp:
            data_root, project_root = self.build_dual_roots(tmp)
            self.assertEqual(storage.missing_sources(data_root, project_root), [])
            empty = Path(tmp) / "empty"
            empty.mkdir()
            self.assertEqual(sorted(storage.missing_sources(empty, project_root)),
                             sorted(storage.REQUIRED_SOURCES[:2]))
            self.assertEqual(sorted(storage.missing_sources(data_root, empty)),
                             sorted(storage.REQUIRED_SOURCES[2:] + storage.ADDITIONAL_SOURCES))

    def test_removing_any_single_source_fails(self):
        with TemporaryDirectory() as tmp:
            data_root, project_root = self.build_dual_roots(tmp)
            for root_kind, name, kind in storage.source_specs():
                path = (data_root if root_kind == "data" else project_root) / name
                if kind == "dir":
                    backup = path.with_name(path.name + ".keep")
                    path.rename(backup)
                    try:
                        self.assertEqual(storage.missing_sources(data_root, project_root), [name])
                    finally:
                        backup.rename(path)
                else:
                    content = path.read_text(encoding="utf-8")
                    path.unlink()
                    try:
                        self.assertEqual(storage.missing_sources(data_root, project_root), [name])
                    finally:
                        path.write_text(content, encoding="utf-8")
            self.assertEqual(storage.missing_sources(data_root, project_root), [])

    def test_wrong_file_or_directory_type_fails(self):
        with TemporaryDirectory() as tmp:
            data_root, project_root = self.build_dual_roots(tmp)
            compose = project_root / "docker/docker-compose.yml"
            compose.unlink()
            compose.mkdir()
            self.assertEqual(storage.source_problems(data_root, project_root),
                             {"docker/docker-compose.yml": "not_a_file"})
            compose.rmdir()
            compose.write_text("placeholder", encoding="utf-8")

            data_dir = data_root / "couchdb-data"
            for child in data_dir.iterdir():
                child.unlink()
            data_dir.rmdir()
            data_dir.write_text("placeholder", encoding="utf-8")
            self.assertEqual(storage.source_problems(data_root, project_root),
                             {"couchdb-data": "not_a_directory"})

    def test_unreadable_source_is_rejected(self):
        with TemporaryDirectory() as tmp:
            data_root, project_root = self.build_dual_roots(tmp)
            target = project_root / "docker/.env"
            target.chmod(0o000)
            try:
                if os.access(target, os.R_OK):
                    self.skipTest("当前用户可读 000 文件，跳过权限用例")
                self.assertEqual(storage.source_problems(data_root, project_root),
                                 {"docker/.env": "unreadable"})
            finally:
                target.chmod(0o600)

    def test_restored_tree_keeps_two_roots(self):
        """隔离恢复目录内保持 var/lib/... 与 opt/... 两棵树，复用同一来源定义。"""
        with TemporaryDirectory() as tmp:
            restore_dir = Path(tmp) / "restore"
            data_root, project_root = storage.restored_roots(restore_dir)
            self.assertEqual(data_root, restore_dir / "var/lib/obsidian-livesync")
            self.assertEqual(project_root, restore_dir / "opt/obsidian-sync-deploy")
            for name, _ in storage.DATA_SOURCES:
                (data_root / name).mkdir(parents=True)
            for name, _ in storage.PROJECT_SOURCES + storage.ADDITIONAL_PROJECT_SOURCES:
                target = project_root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("placeholder", encoding="utf-8")
            self.assertEqual(storage.missing_restored_sources(restore_dir), [])
            (project_root / "docker/DEPLOYED_IMAGES.txt").unlink()
            self.assertEqual(storage.missing_restored_sources(restore_dir),
                             ["docker/DEPLOYED_IMAGES.txt"])

    def build_restored_tree(self, tmp):
        restore_dir = Path(tmp) / "restore"
        data_root, project_root = storage.restored_roots(restore_dir)
        for name, _ in storage.DATA_SOURCES:
            (data_root / name).mkdir(parents=True)
            (data_root / name / "sample.couch").write_bytes(b"x")
        for name, _ in storage.PROJECT_SOURCES + storage.ADDITIONAL_PROJECT_SOURCES:
            target = project_root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("placeholder", encoding="utf-8")
        return restore_dir, data_root, project_root

    def test_restored_source_symlinked_outside_tree_is_rejected(self):
        """A3：必备来源被替换为指向隔离树外的符号链接，必须判为不合格。"""
        with TemporaryDirectory() as tmp:
            restore_dir, data_root, project_root = self.build_restored_tree(tmp)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "real.env").write_text("placeholder", encoding="utf-8")
            env = project_root / "docker/.env"
            env.unlink()
            env.symlink_to(outside / "real.env")
            self.assertEqual(storage.source_problems(data_root, project_root),
                             {"docker/.env": "outside_root"})
            self.assertEqual(storage.missing_restored_sources(restore_dir), ["docker/.env"])

    def test_restored_intermediate_directory_symlink_outside_tree_is_rejected(self):
        """A3：中间目录为符号链接并越出隔离根目录时同样拒绝。"""
        with TemporaryDirectory() as tmp:
            restore_dir, data_root, project_root = self.build_restored_tree(tmp)
            outside = Path(tmp) / "outside-config"
            outside.mkdir()
            (outside / "livesync.ini").write_text("placeholder", encoding="utf-8")
            (outside / "Caddyfile").write_text("placeholder", encoding="utf-8")
            config = project_root / "docker/config"
            for child in config.iterdir():
                child.unlink()
            config.rmdir()
            config.symlink_to(outside, target_is_directory=True)
            problems = storage.source_problems(data_root, project_root)
            self.assertEqual(problems.get("docker/config/livesync.ini"), "outside_root")
            self.assertEqual(problems.get("docker/config/Caddyfile"), "outside_root")
            self.assertIn("docker/config/livesync.ini",
                          storage.missing_restored_sources(restore_dir))

    def test_restored_symlink_inside_tree_is_still_accepted(self):
        """归属仍在隔离树内的符号链接不越界，保持通过。"""
        with TemporaryDirectory() as tmp:
            restore_dir, data_root, project_root = self.build_restored_tree(tmp)
            real = project_root / "docker/real-compose.yml"
            real.write_text("placeholder", encoding="utf-8")
            compose = project_root / "docker/docker-compose.yml"
            compose.unlink()
            compose.symlink_to(real)
            self.assertEqual(storage.missing_restored_sources(restore_dir), [])

    def test_manifest_refuses_to_follow_links_outside_root(self):
        """A3：清单扫描不得跟随指向树外的链接，也不得跟随越界的必备目录。"""
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            for name in ("couchdb-data", "couchdb-config"):
                (root / name).mkdir(parents=True)
            (root / "couchdb-data" / "a.couch").write_bytes(b"x")
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "secret.couch").write_bytes(b"leak")
            (root / "couchdb-data" / "linked.couch").symlink_to(outside / "secret.couch")
            with self.assertRaises(ValueError):
                storage.manifest(root)
            (root / "couchdb-data" / "linked.couch").unlink()
            self.assertEqual(sorted(storage.manifest(root)), ["couchdb-data/a.couch"])

            escape = Path(tmp) / "escape-data"
            (escape / "couchdb-data").mkdir(parents=True)
            (escape / "couchdb-data" / "b.couch").write_bytes(b"y")
            (escape / "couchdb-config").mkdir()
            (root / "couchdb-data" / "a.couch").unlink()
            (root / "couchdb-data").rmdir()
            (root / "couchdb-data").symlink_to(escape / "couchdb-data", target_is_directory=True)
            with self.assertRaises(ValueError):
                storage.manifest(root)

    def test_manifest_refuses_directory_link_inside_data_tree_pointing_outside(self):
        """A3：数据目录内部的子目录链接指向树外时同样拒绝，不得静默漏扫。"""
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            for name in ("couchdb-data", "couchdb-config"):
                (root / name).mkdir(parents=True)
            (root / "couchdb-data" / "a.couch").write_bytes(b"x")
            outside = Path(tmp) / "outside-dir"
            outside.mkdir()
            (outside / "secret.couch").write_bytes(b"leak")
            link = root / "couchdb-data" / "escape"
            link.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                storage.manifest(root)
            link.unlink()
            self.assertEqual(sorted(storage.manifest(root)), ["couchdb-data/a.couch"])

    def test_source_paths_keep_absolute_roots(self):
        paths = storage.source_paths("/var/lib/obsidian-livesync", "/opt/obsidian-sync-deploy")
        self.assertEqual(len(paths), 8)
        self.assertEqual(str(paths[0]), "/var/lib/obsidian-livesync/couchdb-data")
        self.assertEqual(str(paths[-1]),
                         "/opt/obsidian-sync-deploy/docker/config/Caddyfile")


class RestoreBoundaryTests(unittest.TestCase):
    """P1-1：恢复上下文的可信边界必须是解析后的 RESTORE_DIR 本身。"""

    def build_tree(self, base):
        data = base / storage.RESTORED_DATA_ROOT
        project = base / storage.RESTORED_PROJECT_ROOT
        for name, _ in storage.DATA_SOURCES:
            (data / name).mkdir(parents=True, exist_ok=True)
            (data / name / "sample.couch").write_bytes(b"x")
        for name, _ in storage.PROJECT_SOURCES + storage.ADDITIONAL_PROJECT_SOURCES:
            target = project / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("placeholder", encoding="utf-8")
        return data, project

    def make(self, tmp):
        restore = Path(tmp) / "restore"
        self.build_tree(restore)
        return restore

    def make_outside(self, tmp):
        outside = Path(tmp) / "outside"
        self.build_tree(outside)
        return outside

    def test_normal_tree_passes(self):
        with TemporaryDirectory() as tmp:
            restore = self.make(tmp)
            self.assertEqual(storage.missing_restored_sources(restore), [])
            self.assertEqual(sorted(storage.restored_manifest(restore)),
                             ["couchdb-config/sample.couch", "couchdb-data/sample.couch"])

    def test_upper_level_var_link_outside_is_rejected(self):
        """$RESTORE_DIR/var 被重定向到树外完整目录时必须拒绝，不得把派生根当作可信根。"""
        with TemporaryDirectory() as tmp:
            restore = self.make(tmp)
            outside = self.make_outside(tmp)
            shutil.rmtree(restore / "var")
            (restore / "var").symlink_to(outside / "var", target_is_directory=True)
            with self.assertRaises(ValueError) as caught:
                storage.missing_restored_sources(restore)
            self.assertIn("var/lib/obsidian-livesync", str(caught.exception))
            with self.assertRaises(ValueError):
                storage.restored_manifest(restore)

    def test_upper_level_opt_link_outside_is_rejected(self):
        with TemporaryDirectory() as tmp:
            restore = self.make(tmp)
            outside = self.make_outside(tmp)
            shutil.rmtree(restore / "opt")
            (restore / "opt").symlink_to(outside / "opt", target_is_directory=True)
            with self.assertRaises(ValueError) as caught:
                storage.missing_restored_sources(restore)
            self.assertIn("opt/obsidian-sync-deploy", str(caught.exception))

    def test_root_itself_linked_outside_is_rejected(self):
        for label in (storage.RESTORED_DATA_ROOT, storage.RESTORED_PROJECT_ROOT):
            with self.subTest(root=label), TemporaryDirectory() as tmp:
                restore = self.make(tmp)
                outside = self.make_outside(tmp)
                target = restore / label
                shutil.rmtree(target)
                target.symlink_to(outside / label, target_is_directory=True)
                with self.assertRaises(ValueError):
                    storage.missing_restored_sources(restore)
                with self.assertRaises(ValueError):
                    storage.restored_manifest(restore)

    def test_rejection_happens_before_reading_outside_content(self):
        """树外目录不可读时仍然先得到越界拒绝，证明恢复核验没有读取树外内容。"""
        with TemporaryDirectory() as tmp:
            restore = self.make(tmp)
            outside = self.make_outside(tmp)
            shutil.rmtree(restore / "var")
            (restore / "var").symlink_to(outside / "var", target_is_directory=True)
            sealed = outside / storage.RESTORED_DATA_ROOT / "couchdb-data"
            sealed.chmod(0o000)
            try:
                if os.access(sealed, os.R_OK):
                    self.skipTest("当前用户仍可读 000 目录，无法用权限证明未读取")
                with self.assertRaises(ValueError):
                    storage.restored_manifest(restore)
            finally:
                sealed.chmod(0o755)

    def test_in_tree_symlink_still_accepted(self):
        with TemporaryDirectory() as tmp:
            restore = self.make(tmp)
            project = restore / storage.RESTORED_PROJECT_ROOT
            real = project / "docker/real-compose.yml"
            real.write_text("placeholder", encoding="utf-8")
            compose = project / "docker/docker-compose.yml"
            compose.unlink()
            compose.symlink_to(real)
            self.assertEqual(storage.missing_restored_sources(restore), [])

    def test_restored_roots_still_returns_paths_without_validation(self):
        """现有调用方会在目录尚未创建时调用 restored_roots()，该行为必须保持。"""
        with TemporaryDirectory() as tmp:
            restore = Path(tmp) / "not-created-yet"
            data_root, project_root = storage.restored_roots(restore)
            self.assertEqual(data_root, restore / storage.RESTORED_DATA_ROOT)
            self.assertEqual(project_root, restore / storage.RESTORED_PROJECT_ROOT)
            self.assertFalse(restore.exists())


class CapacityTests(unittest.TestCase):
    def test_exact_margin(self):
        margin = 5 * 1024**3
        self.assertFalse(storage.enough_space(19 + margin, 20))
        self.assertTrue(storage.enough_space(20 + margin, 20))

    def test_restore_space_boundary(self):
        restore = 20 * 1024**3
        self.assertEqual(storage.restore_required_bytes(restore), restore + 5 * 1024**3)
        self.assertTrue(storage.restore_space_ok(restore + 5 * 1024**3, restore))
        self.assertFalse(storage.restore_space_ok(restore + 5 * 1024**3 - 1, restore))

    def test_compact_space_boundary(self):
        active = 10 * 1024**3
        required = storage.compact_required_bytes(active)
        self.assertEqual(required, (6 * active + 4) // 5)
        self.assertEqual(storage.compact_required_bytes(5), 6)
        self.assertEqual(storage.compact_required_bytes(0), 0)
        self.assertTrue(storage.enough_space(required + 5 * 1024**3, required))
        self.assertFalse(storage.enough_space(required + 5 * 1024**3 - 1, required))

    def test_free_bytes_from_real_directory(self):
        with TemporaryDirectory() as tmp:
            self.assertGreater(storage.free_bytes(tmp), 0)


class SnapshotIdTests(unittest.TestCase):
    def test_full_id_resolves_to_itself(self):
        candidates = [{"id": FULL_A, "short_id": FULL_A[:8]},
                      {"id": FULL_B, "short_id": FULL_B[:8]}]
        # 生产端 pause-backup 输出的就是完整 64 位 ID，必须唯一解析为自身
        self.assertEqual(storage.resolve_full_id(candidates, FULL_A), FULL_A)
        self.assertEqual(storage.resolve_full_id(candidates, FULL_B), FULL_B)
        with self.assertRaises(ValueError):
            storage.resolve_full_id(candidates, FULL_C)

    def test_short_id_resolves_uniquely(self):
        candidates = [{"id": FULL_A, "short_id": FULL_A[:8]},
                      {"id": FULL_B, "short_id": FULL_B[:8]}]
        self.assertEqual(storage.resolve_full_id(candidates, FULL_A[:8]), FULL_A)
        self.assertEqual(storage.resolve_full_id(candidates, FULL_B), FULL_B)
        self.assertEqual(storage.resolve_full_id(candidates, FULL_A[:12]), FULL_A)

    def test_ambiguous_or_missing_raises(self):
        prefix = "ab" * 4
        ambiguous = [{"id": prefix + "0" * 48, "short_id": prefix},
                     {"id": prefix + "1" * 48, "short_id": prefix}]
        with self.assertRaises(ValueError):
            storage.resolve_full_id(ambiguous, prefix)
        with self.assertRaises(ValueError):
            storage.resolve_full_id([{"id": FULL_A, "short_id": FULL_A[:8]}], "f" * 8)
        with self.assertRaises(ValueError):
            storage.resolve_full_id([], FULL_A)
        with self.assertRaises(ValueError):
            storage.resolve_full_id([{"id": FULL_A}], "not-an-id")

    def test_same_day_partial_cannot_evict_protected(self):
        good, older = "a" * 64, "b" * 64
        groups = [{"remove": [{"id": good}, {"id": older}]}]
        self.assertEqual(storage.removals(groups, good, good), [older])
        with self.assertRaises(ValueError):
            storage.removals(groups, older, good)

    def test_removals_rejects_non_full_ids(self):
        groups = [{"remove": [{"id": "abc123"}]}]
        with self.assertRaises(ValueError):
            storage.removals(groups, FULL_A, FULL_A)
        self.assertEqual(storage.removals([{"remove": None}], FULL_A, FULL_A), [])


class DiagnosticTests(unittest.TestCase):
    def test_categories_are_fixed(self):
        self.assertEqual(storage.classify_restic_error("Fatal: wrong password or no key found"),
                         "password_or_auth")
        self.assertEqual(storage.classify_restic_error("unable to create lock in backend"),
                         "repo_lock")
        self.assertEqual(storage.classify_restic_error("dial tcp 10.0.0.1:443: connect: " +
                                                      "connection refused"), "network")
        self.assertEqual(storage.classify_restic_error("open /var/lib/x: permission denied"),
                         "source_read")
        self.assertEqual(storage.classify_restic_error("something else entirely"), "unknown")
        self.assertEqual(storage.classify_restic_error(None), "unknown")

    def test_diagnostic_keeps_only_stage_category_and_exit_code(self):
        raw = ("Fatal: unable to open config file https://cos.example.com/bucket "
               "with SecretKey=PLACEHOLDER_SECRET at /var/lib/obsidian-livesync/state "
               "password=hunter2")
        text = storage.diagnostic("upload", raw, 3)
        self.assertRegex(text, r"^stage=upload category=[a-z_]+ exit=3$")
        for leak in ("http", "cos.example.com", "PLACEHOLDER_SECRET", "hunter2",
                     "/var/lib", "bucket", "Fatal"):
            self.assertNotIn(leak, text)

    def test_sanitize_diagnostic_rejects_raw_text(self):
        raw = "error talking to https://example.com/path with password=x"
        safe = storage.sanitize_diagnostic(raw, 1)
        self.assertEqual(safe, "stage=unknown category=unknown exit=1")
        self.assertEqual(storage.sanitize_diagnostic("stage=upload category=network exit=1"),
                         "stage=upload category=network exit=1")


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)

    def _complete_backup(self, full_id, now=1000):
        # 合法完整备份必须显式核验本次必备来源（默认未核验）
        run_id = storage.begin_backup(self.db, now, 1, now + 3600, 4242, paths_verified=True)
        summary = {"message_type": "summary", "snapshot_id": full_id[:8]}
        complete = storage.finish_backup(self.db, run_id, 0, full_id,
                                         json.dumps({"couchdb-data/a.couch": [1, "0" * 64]}),
                                         None, summary=summary, now=now + 10)
        storage.clear_job(self.db, now + 11)
        return run_id, complete

    def test_exit_code_three_keeps_last_complete_snapshot(self):
        _, complete = self._complete_backup(FULL_A)
        self.assertTrue(complete)
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_A)

        run_id = storage.begin_backup(self.db, 2000, 1, 2000 + 3600, 4243)
        result = storage.finish_backup(
            self.db, run_id, 3, None, None,
            storage.diagnostic("upload", "Fatal: wrong password", 3),
            summary=None, now=2010)
        self.assertFalse(result)
        storage.clear_job(self.db, 2011)

        record = storage.latest_complete(self.db)
        self.assertEqual(record["snapshot_id"], FULL_A)
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_A)
        row = self.db.execute(
            "SELECT is_complete, snapshot_id, restic_exit_code, error_summary"
            " FROM backup_runs WHERE id=?", (run_id,)).fetchone()
        self.assertEqual(row[0], 0)
        self.assertIsNone(row[1])
        self.assertEqual(row[2], 3)
        self.assertEqual(row[3], "stage=upload category=password_or_auth exit=3")

    def test_missing_summary_is_not_complete(self):
        self.assertFalse(storage.judge_backup(0, None, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"message_type": "summary"}, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": "abc"}, "short"))
        self.assertFalse(storage.judge_backup(3, {"snapshot_id": FULL_A[:8]}, FULL_A))
        self.assertTrue(storage.judge_backup(0, {"snapshot_id": FULL_A[:8]}, FULL_A))

    def test_summary_id_must_match_resolved_full_id(self):
        # 短 ID / 全 ID 均须唯一对应传入的 full_id
        self.assertTrue(storage.judge_backup(0, {"snapshot_id": FULL_A}, FULL_A))
        self.assertTrue(storage.judge_backup(0, {"snapshot_id": FULL_A[:12]}, FULL_A))
        self.assertTrue(storage.judge_backup(0, {"snapshot_id": FULL_A[:8].upper()}, FULL_A))
        # 用错 ID、长度不足、非法字符一律无效
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": FULL_B[:8]}, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": FULL_B}, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": FULL_A[:7]}, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": "zzzzzzzz"}, FULL_A))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": FULL_A[:8]}, FULL_A + "a"))
        self.assertFalse(storage.judge_backup(0, {"snapshot_id": FULL_A[:8]}, None))

    def test_begin_backup_refuses_residual_and_keeps_record(self):
        storage.begin_backup(self.db, 1000, 1, 4600, 4242)
        before = self.db.execute("SELECT * FROM maintenance_state").fetchone()
        with self.assertRaises(RuntimeError):
            storage.begin_backup(self.db, 2000, 0, 5600, 4243)
        self.assertEqual(self.db.execute("SELECT * FROM maintenance_state").fetchone(), before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM backup_runs").fetchone()[0], 1)

    def test_pause_and_resume_backup(self):
        self.assertIsNone(storage.protected_snapshot_id(self.db))
        # 没有完整快照：挂起成功但不签发回执，清理不可执行
        self.assertIsNone(storage.set_backup_paused(self.db, 100, True))
        self.assertEqual(get_kv(self.db, "backup_paused"), "1")
        self.assertIsNone(storage.pause_receipt(self.db))
        with self.assertRaises(RuntimeError):
            storage.begin_backup(self.db, 101, 1, 4600, 4242)
        storage.set_backup_paused(self.db, 102, False)
        self.assertEqual(get_kv(self.db, "backup_paused"), "0")
        self._complete_backup(FULL_A)
        self.assertEqual(storage.set_backup_paused(self.db, 103, True), FULL_A)
        # P1-2：挂起时签发本次挂起回执，恢复时立即作废
        receipt = storage.pause_receipt(self.db)
        self.assertEqual(receipt["full_id"], FULL_A)
        self.assertEqual(receipt["issued_at"], 103)
        self.assertTrue(storage.verify_pause_receipt(receipt, FULL_A, 104)[0])
        storage.set_backup_paused(self.db, 105, False)
        self.assertIsNone(storage.pause_receipt(self.db))

    def test_residual_job_blocks_pause(self):
        storage.begin_backup(self.db, 1000, 1, 4600, 4242)
        with self.assertRaises(RuntimeError):
            storage.set_backup_paused(self.db, 1001, True)
        self.assertEqual(get_kv(self.db, "backup_paused", "0"), "0")


class BackupCompletenessTests(unittest.TestCase):
    """任务 2：只有来源核验 + 合法清单 + 退出码 0 + ID 对应，才允许写完整记录。"""

    GOOD_MANIFEST = json.dumps({"couchdb-data/a.couch": [1, "0" * 64]})

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)
        # 基线：先做一次合法完整备份，得到受保护的上一条完整快照
        run_id = storage.begin_backup(self.db, 1000, 1, 4600, 4242, paths_verified=True)
        self.assertTrue(storage.finish_backup(
            self.db, run_id, 0, FULL_A, self.GOOD_MANIFEST, None,
            summary={"message_type": "summary", "snapshot_id": FULL_A[:8]}, now=1010))
        storage.clear_job(self.db, 1011)
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_A)

    def _attempt(self, now, exit_code=0, full_id=FULL_B, manifest_json=None,
                 summary=None, verified=False, error=None):
        run_id = storage.begin_backup(self.db, now, 1, now + 3600, 5000 + now % 1000,
                                      paths_verified=verified)
        complete = storage.finish_backup(self.db, run_id, exit_code, full_id,
                                         self.GOOD_MANIFEST if manifest_json is None else manifest_json,
                                         error, summary=summary, now=now + 10)
        storage.clear_job(self.db, now + 11)
        row = self.db.execute(
            "SELECT is_complete, snapshot_id, quiesced_manifest_json, paths_verified,"
            " error_summary FROM backup_runs WHERE id=?", (run_id,)).fetchone()
        return run_id, complete, row

    def _assert_protected_and_rejected(self, run_id, complete, row, verified=False):
        self.assertFalse(complete)
        self.assertEqual(row[0], 0, "反例不得写 is_complete=1")
        self.assertIsNone(row[1], "反例不得保存 snapshot_id")
        self.assertIsNone(row[2], "反例不得保存清单")
        # paths_verified 必须原样保留 begin_backup / verify_backup_paths 的值，不得被 finish_backup 改写
        self.assertEqual(row[3], 1 if verified else 0)
        self.assertRegex(row[4] or "", r"^stage=[a-z_]{1,32} category=[a-z_]{1,32} exit=-?\d{1,4}$")
        # 上一条完整快照保持受保护
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_A)
        latest = storage.latest_complete(self.db)
        self.assertEqual(latest["id"], 1)
        self.assertEqual(latest["snapshot_id"], FULL_A)

    # ---- 反例 a：用错 ID ----
    def test_wrong_snapshot_id_cannot_overwrite_protected_snapshot(self):
        cases = {
            "短 ID 指向另一快照": {"message_type": "summary", "snapshot_id": FULL_B[:8]},
            "全 ID 指向另一快照": {"message_type": "summary", "snapshot_id": FULL_C},
            "长度不足 8 位": {"message_type": "summary", "snapshot_id": FULL_B[:7]},
            "非十六进制": {"message_type": "summary", "snapshot_id": "zzzzzzzz"},
            "空字符串": {"message_type": "summary", "snapshot_id": "   "},
        }
        for index, (label, summary) in enumerate(cases.items()):
            with self.subTest(label):
                run_id, complete, row = self._attempt(2000 + index * 100, full_id=FULL_A,
                                                      summary=summary, verified=True)
                self._assert_protected_and_rejected(run_id, complete, row, verified=True)

    # ---- 反例 b：非法清单 ----
    def test_invalid_manifest_cannot_overwrite_protected_snapshot(self):
        hex64 = "0" * 64
        cases = {
            "空字符串": "",
            "非法 JSON": "{not json",
            "空对象": "{}",
            "顶层非对象": "[]",
            "缺 sha256": json.dumps({"couchdb-data/a.couch": [1]}),
            "size 非整数": json.dumps({"couchdb-data/a.couch": ["1", hex64]}),
            "size 为布尔": json.dumps({"couchdb-data/a.couch": [True, hex64]}),
            "size 为负数": json.dumps({"couchdb-data/a.couch": [-1, hex64]}),
            "sha256 非 64 位十六进制": json.dumps({"couchdb-data/a.couch": [1, "z" * 64]}),
            "sha256 长度不足": json.dumps({"couchdb-data/a.couch": [1, hex64[:63]]}),
            "sha256 非字符串": json.dumps({"couchdb-data/a.couch": [1, 123]}),
            "值不是二元列表": json.dumps({"couchdb-data/a.couch": {"size": 1, "sha256": hex64}}),
            "值是三元列表": json.dumps({"couchdb-data/a.couch": [1, hex64, "extra"]}),
            "键为空字符串": json.dumps({"": [1, hex64]}),
            "键为绝对路径": json.dumps({"/etc/passwd": [1, hex64]}),
            "非 JSON 文本（Python dict）": {"couchdb-data/a.couch": [1, hex64]},
        }
        for index, (label, manifest_json) in enumerate(cases.items()):
            with self.subTest(label):
                run_id, complete, row = self._attempt(
                    3000 + index * 100, manifest_json=manifest_json, verified=True,
                    summary={"message_type": "summary", "snapshot_id": FULL_B[:8]})
                self._assert_protected_and_rejected(run_id, complete, row, verified=True)

    def test_manifest_valid_accepts_uppercase_hex_and_rejects_others(self):
        self.assertTrue(storage.manifest_valid(json.dumps({"a/b.couch": [0, "A" * 64]})))
        self.assertTrue(storage.manifest_valid({"a/b.couch": [0, "a" * 64]}))
        self.assertFalse(storage.manifest_valid("{}"))
        self.assertFalse(storage.manifest_valid("nope"))
        self.assertFalse(storage.manifest_valid(None))

    # ---- 反例 c：缺来源核验 ----
    def test_unverified_paths_cannot_overwrite_protected_snapshot(self):
        run_id, complete, row = self._attempt(
            4000, full_id=FULL_B, verified=False,
            summary={"message_type": "summary", "snapshot_id": FULL_B[:8]})
        self._assert_protected_and_rejected(run_id, complete, row)

    def test_paths_verified_is_not_inherited_from_previous_run(self):
        # 上一条完整记录 paths_verified=1，新尝试未核验：不得沿用历史值
        self.assertEqual(self.db.execute(
            "SELECT paths_verified FROM backup_runs WHERE id=1").fetchone()[0], 1)
        run_id, complete, row = self._attempt(
            4100, full_id=FULL_B, verified=False,
            summary={"message_type": "summary", "snapshot_id": FULL_B[:8]})
        self._assert_protected_and_rejected(run_id, complete, row)

    def test_explicit_verification_entry_marks_only_this_run(self):
        run_id = storage.begin_backup(self.db, 5000, 1, 8600, 6001)
        self.assertEqual(self.db.execute(
            "SELECT paths_verified FROM backup_runs WHERE id=?", (run_id,)).fetchone()[0], 0)
        storage.verify_backup_paths(self.db, run_id, 5001)
        self.assertEqual(self.db.execute(
            "SELECT paths_verified FROM backup_runs WHERE id=?", (run_id,)).fetchone()[0], 1)
        # 其它 run 不受影响
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM backup_runs WHERE paths_verified=1").fetchone()[0], 2)
        complete = storage.finish_backup(
            self.db, run_id, 0, FULL_B, self.GOOD_MANIFEST, None,
            summary={"message_type": "summary", "snapshot_id": FULL_B[:8]}, now=5010)
        self.assertTrue(complete)
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_B)

    def test_verification_cannot_be_backfilled_after_finish(self):
        run_id, complete, row = self._attempt(
            5500, full_id=FULL_B, verified=False,
            summary={"message_type": "summary", "snapshot_id": FULL_B[:8]})
        self._assert_protected_and_rejected(run_id, complete, row)
        with self.assertRaises(RuntimeError):
            storage.verify_backup_paths(self.db, run_id, 5511)
        self.assertEqual(self.db.execute(
            "SELECT paths_verified FROM backup_runs WHERE id=?", (run_id,)).fetchone()[0], 0)

    # ---- 正常路径与既有约束 ----
    def test_verified_complete_backup_still_succeeds(self):
        run_id, complete, row = self._attempt(
            6000, full_id=FULL_B, verified=True,
            summary={"message_type": "summary", "snapshot_id": FULL_B[:8]})
        self.assertTrue(complete)
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], FULL_B)
        self.assertEqual(row[2], self.GOOD_MANIFEST)
        self.assertIsNone(row[4])
        self.assertEqual(storage.protected_snapshot_id(self.db), FULL_B)

    def test_exit_code_three_and_missing_summary_stay_incomplete(self):
        run_id, complete, row = self._attempt(
            7000, exit_code=3, full_id=None, verified=True, summary=None,
            error=storage.diagnostic("upload", "Fatal: wrong password", 3))
        self._assert_protected_and_rejected(run_id, complete, row, verified=True)
        self.assertEqual(row[4], "stage=upload category=password_or_auth exit=3")

        run_id, complete, row = self._attempt(
            7100, exit_code=0, full_id=FULL_B, verified=True, summary=None)
        self._assert_protected_and_rejected(run_id, complete, row, verified=True)


class ReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)

    def test_matching_digests_allow_reuse_and_tampering_is_rejected(self):
        storage.begin_restore_verify(self.db, 100, "restore.abc", 5151)
        record = storage.finish_restore_verify(self.db, 200, FULL_A, "restore.abc",
                                               "dir-digest-1", "sha256:image", True)
        self.assertIsNotNone(record)
        self.assertEqual(self.db.execute(
            "SELECT active_job FROM maintenance_state").fetchone()[0], "none")

        stored = get_kv(self.db, storage.REUSE_RECORD_KEY)
        self.assertTrue(storage.reuse_allowed(stored, FULL_A, "dir-digest-1", "sha256:image"))
        self.assertTrue(storage.reuse_allowed(record, FULL_A, "dir-digest-1", "sha256:image"))
        # 篡改：目录摘要、镜像摘要、快照 ID 任一变化即拒绝
        self.assertFalse(storage.reuse_allowed(stored, FULL_A, "dir-digest-2", "sha256:image"))
        self.assertFalse(storage.reuse_allowed(stored, FULL_A, "dir-digest-1", "sha256:other"))
        self.assertFalse(storage.reuse_allowed(stored, FULL_B, "dir-digest-1", "sha256:image"))
        # 记录异常
        self.assertFalse(storage.reuse_allowed(None, FULL_A, "dir-digest-1", "sha256:image"))
        self.assertFalse(storage.reuse_allowed("{not json", FULL_A, "d", "i"))
        self.assertFalse(storage.reuse_allowed({"verified": True}, FULL_A, "d", "i"))

    def test_failed_verification_stores_no_reuse_record(self):
        storage.begin_restore_verify(self.db, 100, "restore.xyz", 5152)
        record = storage.finish_restore_verify(self.db, 200, FULL_A, "restore.xyz",
                                               "d", "i", False)
        self.assertIsNone(record)
        self.assertFalse(storage.reuse_allowed(get_kv(self.db, storage.REUSE_RECORD_KEY),
                                              FULL_A, "d", "i"))

    def test_restore_verify_refuses_residual_job_before_download(self):
        downloads = []

        def download():
            downloads.append("download")

        storage.begin_backup(self.db, 100, 1, 4600, 4242)
        with self.assertRaises(RuntimeError):
            storage.begin_restore_verify(self.db, 200, "restore.q", 5153)
        self.assertEqual(downloads, [])


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += float(seconds)


class FakeHttp:
    """按脚本返回 /_active_tasks；其余路径返回固定库信息。"""

    def __init__(self, task_script, active_bytes=100):
        self.task_script = list(task_script)
        self.events = []
        self.active_bytes = active_bytes

    def get(self, path):
        self.events.append(("GET", path))
        if path == "/_active_tasks":
            if self.task_script:
                return self.task_script.pop(0)
            return []
        return {"sizes": {"active": self.active_bytes}, "compact_running": False}

    def post(self, path):
        self.events.append(("POST", path))
        return 202


class BackupWindowConfigTests(unittest.TestCase):
    """P2-5：定时窗口来自受控部署 .env；人工首备窗口必须由管理员批准。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "docker.env"

    def env(self, text):
        self.path.write_text(text, encoding="utf-8")
        return {"DEPLOY_ENV_FILE": str(self.path)}

    def test_scheduled_window_comes_from_deployed_env(self):
        self.assertEqual(storage.deployed_backup_window_sec(self.env("BACKUP_WINDOW_SEC=43200\n")),
                         43200)
        self.assertEqual(storage.deployed_backup_window_sec(
            self.env("BACKUP_WINDOW_SEC='43200'\n")), 43200)

    def test_missing_unreadable_or_invalid_window_is_none(self):
        self.assertIsNone(storage.deployed_backup_window_sec(self.env("COUCHDB_USER=admin\n")))
        self.assertIsNone(storage.deployed_backup_window_sec(self.env("BACKUP_WINDOW_SEC=abc\n")))
        self.assertIsNone(storage.deployed_backup_window_sec(self.env("BACKUP_WINDOW_SEC=0\n")))
        self.assertIsNone(storage.deployed_backup_window_sec(self.env("BACKUP_WINDOW_SEC=-3600\n")))
        self.assertIsNone(storage.deployed_backup_window_sec(
            {"DEPLOY_ENV_FILE": str(self.path.parent / "absent.env")}))

    def test_scheduled_deadline_requires_configured_window(self):
        now = 1_800_000_000
        # P2-2：不再有 8 小时硬性下限，任何正整数窗口都由管理员配置后放行
        self.assertEqual(storage.scheduled_deadline(now, 12 * 3600), now + 12 * 3600)
        self.assertEqual(storage.scheduled_deadline(now, 3600), now + 3600)
        self.assertEqual(storage.scheduled_deadline(now, 1800), now + 1800)
        for bad in (None, 0, -1, True, "x"):
            with self.subTest(window=bad):
                self.assertIsNone(storage.scheduled_deadline(now, bad))

    def test_manual_first_backup_window_needs_admin_approval(self):
        now = 1_800_000_000
        self.assertEqual(storage.manual_deadline(now, 3 * 3600), now + 3 * 3600)
        for bad in (None, 0, -1, True, "x"):
            with self.subTest(window=bad):
                self.assertIsNone(storage.manual_deadline(now, bad))
        # 人工批准窗口按管理员给定的时长独立生效，不被定时窗口常量顶替
        self.assertEqual(storage.manual_deadline(now, 3600), now + 3600)
        self.assertEqual(storage.manual_deadline(now, 900), now + 900)


class StateStampClockTests(unittest.TestCase):
    """P2-5：状态时间戳用 Unix 纪元秒，单调时钟只用于耗时。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)

    def test_job_started_at_uses_unix_stamp_not_monotonic(self):
        class DualClock:
            def __init__(self):
                self.t = 0.0
                self.unix = 1_800_000_000

            def now(self):          # 单调时钟
                return self.t

            def unix_now(self):     # Unix 纪元秒
                return self.unix

            def sleep(self, seconds):
                self.t += float(seconds)

        running = [{"type": "database_compaction", "database": "vault1"}]
        http = FakeHttp([[]] + [running] * 20, active_bytes=100)
        result = storage.compact_vaults(self.db, ["vault1"], http, DualClock(),
                                        lambda: 10 * 1024**3, timeout_sec=4)
        self.assertEqual(result["status"], "still_running", result)
        row = self.db.execute(
            "SELECT active_job, job_started_at FROM maintenance_state WHERE id=1").fetchone()
        self.assertEqual(row[0], "compact")
        self.assertEqual(row[1], 1_800_000_000, "job_started_at 必须是 Unix 纪元秒")


class CompactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)

    def test_next_vault_only_after_previous_completion(self):
        running = [{"type": "database_compaction", "database": "vault1"}]
        # 预检空 -> 第 1 轮空（继续等）-> 第 2 轮运行中 -> 第 3 轮空且已结束
        http = FakeHttp([[], [], running, [], []])
        clock = FakeClock()
        result = storage.compact_vaults(self.db, ["vault1", "vault2"], http, clock,
                                        lambda: 10 * 1024**3)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["completed"], ["vault1", "vault2"])
        # 第一库 3 轮（空、运行中、已结束），第二库 2 轮
        self.assertEqual(clock.sleeps, [2, 2, 2, 2, 2])

        posts = [event for event in http.events if event[0] == "POST"]
        self.assertEqual(posts, [("POST", "/vault1/_compact"), ("POST", "/vault2/_compact")])
        # 第二库的 POST 必须发生在第一库的完成证据（空任务 + 库状态复查）之后
        done_index = http.events.index(("GET", "/vault1"))
        self.assertGreater(http.events.index(("POST", "/vault2/_compact")), done_index)
        self.assertEqual(
            self.db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    def test_timeout_reports_still_running_and_blocks_restore_verify(self):
        running = [{"type": "database_compaction", "database": "vault1"}]
        http = FakeHttp([[]] + [running] * 50)
        clock = FakeClock()
        result = storage.compact_vaults(self.db, ["vault1", "vault2"], http, clock,
                                        lambda: 10 * 1024**3, timeout_sec=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "still_running")
        self.assertEqual(result["stopped_at"], "vault1")
        self.assertNotIn(("POST", "/vault2/_compact"), http.events)
        self.assertEqual(
            self.db.execute("SELECT active_job, job_target FROM maintenance_state").fetchone(),
            ("compact", "vault1"))

        downloads = []

        def download():
            downloads.append("download")

        with self.assertRaises(RuntimeError):
            storage.begin_restore_verify(self.db, 500, "restore.after-timeout", 6000)
        self.assertEqual(downloads, [])

    def test_active_compaction_blocks_restore_verify(self):
        http = FakeHttp([[{"type": "database_compaction", "database": "vault1"}]])
        with self.assertRaises(RuntimeError):
            storage.begin_restore_verify(self.db, 500, "restore.x", 6001, http=http)
        self.assertEqual(
            self.db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    def test_insufficient_space_does_not_submit(self):
        http = FakeHttp([[]])
        clock = FakeClock()
        required = storage.compact_required_bytes(100)
        result = storage.compact_vaults(self.db, ["vault1"], http, clock,
                                        lambda: required + 5 * 1024**3 - 1)
        self.assertEqual(result["status"], "space_insufficient")
        self.assertEqual([event for event in http.events if event[0] == "POST"], [])

    def test_in_flight_compaction_blocks_new_round(self):
        http = FakeHttp([[{"type": "database_compaction", "database": "other"}]])
        clock = FakeClock()
        result = storage.compact_vaults(self.db, ["vault1"], http, clock,
                                        lambda: 10 * 1024**3)
        self.assertEqual(result["status"], "busy")
        self.assertEqual([event for event in http.events if event[0] == "POST"], [])


class ScriptedHttp:
    """记录调用顺序的假 HTTP：/_active_tasks 与 /<db> 的返回可分别脚本化。"""

    _UNSET = object()

    def __init__(self, tasks=(), db_info=None, tasks_error=None, tasks_raw=_UNSET):
        self.events = []
        self._tasks = list(tasks)
        self._db_info = {"sizes": {"active": 100}, "compact_running": False} \
            if db_info is None else db_info
        self._tasks_error = tasks_error
        self._tasks_raw = tasks_raw

    def get(self, path):
        self.events.append(("GET", path))
        if path == "/_active_tasks":
            if self._tasks_error is not None:
                raise self._tasks_error
            if self._tasks_raw is not self._UNSET:
                return self._tasks_raw
            if self._tasks:
                return self._tasks.pop(0)
            return []
        return self._db_info

    def post(self, path):
        self.events.append(("POST", path))
        return 202


class CompactGateTests(unittest.TestCase):
    """任务 3：在线门禁、sizes.active 缺失与压缩完成证据。"""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_state(Path(self.tmp.name) / "ops.db")
        self.addCleanup(self.db.close)

    def _posts(self, http):
        return [event for event in http.events if event[0] == "POST"]

    def _fresh_db(self):
        """每个反例用独立状态库，避免前一个反例的残留标记掩盖后一个。"""
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = open_state(Path(tmp.name) / "ops.db")
        self.addCleanup(db.close)
        return db

    # ---- 3.1 在线查询活动任务失败时不得进入恢复 ----
    def test_online_task_query_failure_blocks_restore_verify(self):
        cases = {
            "查询抛异常": dict(tasks_error=OSError("connection refused")),
            "返回非 list": dict(tasks_raw={"error": "unauthorized"}),
            "返回 None": dict(tasks_raw=None),
            "返回字符串": dict(tasks_raw="[]"),
        }
        for label, kwargs in cases.items():
            with self.subTest(label):
                db = self._fresh_db()
                http = ScriptedHttp(**kwargs)
                before = db.execute("SELECT * FROM maintenance_state").fetchone()
                with self.assertRaises(RuntimeError):
                    storage.begin_restore_verify(db, 500, "restore.blocked", 7001, http=http)
                self.assertEqual(
                    db.execute("SELECT * FROM maintenance_state").fetchone(), before,
                    "查询失败时不得写任何记录")

    def test_online_idle_list_allows_restore_verify(self):
        http = ScriptedHttp(tasks=[[]])
        target = storage.begin_restore_verify(self.db, 500, "restore.ok", 7002, http=http)
        self.assertEqual(target, "restore.ok")
        self.assertEqual(self.db.execute(
            "SELECT active_job, job_target FROM maintenance_state").fetchone(),
            ("restore_verify", "restore.ok"))
        self.assertEqual(http.events, [("GET", "/_active_tasks")])

    def test_offline_restore_verify_still_allowed(self):
        # http=None 表示合法停库：保持允许
        target = storage.begin_restore_verify(self.db, 500, "restore.offline", 7003, http=None)
        self.assertEqual(target, "restore.offline")
        self.assertEqual(self.db.execute(
            "SELECT active_job FROM maintenance_state").fetchone()[0], "restore_verify")

    def test_online_in_flight_compaction_still_blocks(self):
        http = ScriptedHttp(tasks=[[{"type": "view_compaction", "database": "vault1"}]])
        with self.assertRaises(RuntimeError):
            storage.begin_restore_verify(self.db, 500, "restore.x", 7004, http=http)
        self.assertEqual(self.db.execute(
            "SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    # ---- 3.2 缺 sizes.active 不得提交压缩 ----
    def test_missing_sizes_active_does_not_submit(self):
        cases = {
            "缺 sizes": {},
            "缺 active": {"sizes": {"file": 100}},
            "active 为 None": {"sizes": {"active": None}},
            "active 为字符串": {"sizes": {"active": "100"}},
            "active 为布尔": {"sizes": {"active": True}},
            "active 为浮点": {"sizes": {"active": 1.5}},
            "sizes 为 None": {"sizes": None},
        }
        for label, db_info in cases.items():
            with self.subTest(label):
                db = self._fresh_db()
                http = ScriptedHttp(db_info=db_info)
                clock = FakeClock()
                result = storage.compact_vaults(db, ["vault1", "vault2"], http, clock,
                                                lambda: 10 * 1024**3)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["reason"], "sizes_active_missing")
                self.assertEqual(result["stopped_at"], "vault1")
                self.assertEqual(self._posts(http), [], "不得调用 POST")
                self.assertEqual(db.execute(
                    "SELECT active_job FROM maintenance_state").fetchone()[0], "none")
                self.assertEqual(clock.sleeps, [])

    def test_negative_sizes_active_does_not_submit(self):
        db = self._fresh_db()
        http = ScriptedHttp(db_info={"sizes": {"active": -1}, "compact_running": False})
        clock = FakeClock()
        result = storage.compact_vaults(db, ["vault1"], http, clock, lambda: 10 * 1024**3)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "sizes_active_invalid")
        self.assertEqual(self._posts(http), [])
        self.assertEqual(db.execute(
            "SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    # ---- 3.3 缺少完成证据不得清标或提交第二库 ----
    def test_completion_requires_explicit_compact_running_evidence(self):
        cases = {
            "缺 compact_running 键": {"sizes": {"active": 100}},
            "compact_running 为 None": {"sizes": {"active": 100}, "compact_running": None},
            "compact_running 为字符串": {"sizes": {"active": 100}, "compact_running": "false"},
            "compact_running 为列表": {"sizes": {"active": 100}, "compact_running": []},
        }
        for label, db_info in cases.items():
            with self.subTest(label):
                db = self._fresh_db()
                http = ScriptedHttp(db_info=db_info)
                clock = FakeClock()
                result = storage.compact_vaults(db, ["vault1", "vault2"], http, clock,
                                                lambda: 10 * 1024**3, timeout_sec=10)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["stopped_at"], "vault1")
                self.assertEqual(self._posts(http), [("POST", "/vault1/_compact")])
                self.assertNotIn(("POST", "/vault2/_compact"), http.events)
                self.assertEqual(
                    db.execute("SELECT active_job, job_target FROM maintenance_state"
                               ).fetchone(), ("compact", "vault1"),
                    "无完成证据时必须保留 compact 标记")
                with self.assertRaises(RuntimeError):
                    storage.begin_restore_verify(db, 900, "restore.after", 8001)

    def test_db_info_query_failure_is_unknown(self):
        class BrokenInfo(ScriptedHttp):
            def get(self, path):
                if path != "/_active_tasks":
                    raise OSError("connection reset")
                return super().get(path)

        http = BrokenInfo()
        clock = FakeClock()
        result = storage.compact_vaults(self.db, ["vault1", "vault2"], http, clock,
                                        lambda: 10 * 1024**3)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "db_query_failed")
        self.assertEqual(self._posts(http), [])

    def test_explicit_idle_evidence_completes_and_clears(self):
        http = ScriptedHttp(tasks=[[], []])
        clock = FakeClock()
        result = storage.compact_vaults(self.db, ["vault1", "vault2"], http, clock,
                                        lambda: 10 * 1024**3)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["completed"], ["vault1", "vault2"])
        self.assertEqual(self._posts(http),
                         [("POST", "/vault1/_compact"), ("POST", "/vault2/_compact")])
        self.assertEqual(
            self.db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "none")
        # 第二库 POST 必须在第一库的完成证据之后
        self.assertGreater(http.events.index(("POST", "/vault2/_compact")),
                           http.events.index(("GET", "/vault1"), 1))


class ResticProcessTests(unittest.TestCase):
    def test_child_inherits_lock_and_blocks_other_acquirers(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            lock = base / "maintenance.lock"
            marker = base / "ready"
            script = (
                "import pathlib, sys, time\n"
                "pathlib.Path(sys.argv[1]).write_text('ready')\n"
                "time.sleep(1.5)\n"
                "print('{\"message_type\": \"summary\", \"snapshot_id\": \"aaaaaaaa\"}')\n"
            )
            fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            box = {}

            def run():
                box["result"] = storage.run_restic(
                    [sys.executable, "-c", script, str(marker)], fd)

            thread = threading.Thread(target=run)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "子进程未启动")
                os.close(fd)  # 父进程放手：锁只剩子进程继承的 fd 持有
                fd = None
                with self.assertRaises(BlockingIOError):
                    with maintenance_lock(lock):
                        self.fail("子进程读盘期间抢锁成功")
            finally:
                if fd is not None:
                    os.close(fd)
                thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            result = box["result"]
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.snapshot_id, "aaaaaaaa")
            with maintenance_lock(lock):
                pass  # 子进程退出后锁可重新取得

    def test_raw_output_never_leaves_the_module(self):
        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / "maintenance.lock"
            fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            script = (
                "import sys\n"
                "print('Fatal: wrong password for https://cos.example.com/bucket "
                "key=PLACEHOLDER_SECRET at /var/lib/obsidian-livesync/state')\n"
                "print('{\"message_type\": \"summary\", \"snapshot_id\": \"bbbbbbbb\"}')\n"
                "sys.exit(3)\n"
            )
            try:
                result = storage.run_restic([sys.executable, "-c", script], fd)
            finally:
                os.close(fd)
            self.assertEqual(result.exit_code, 3)
            self.assertEqual(result.snapshot_id, "bbbbbbbb")
            self.assertEqual(result.diagnostic, "stage=restic category=password_or_auth exit=3")
            for leak in ("cos.example.com", "PLACEHOLDER_SECRET", "/var/lib", "Fatal"):
                self.assertNotIn(leak, result.diagnostic)


class PauseReceiptTests(unittest.TestCase):
    """P1-2：本次生产挂起回执的生成与核验。"""

    OLD = "a" * 64   # 同仓较旧的合法完整快照
    NEW = "b" * 64   # 本次 pause-backup 应保护的最近完整成功快照
    NOW = 1_800_000_000

    def receipt(self, full_id=NEW, run_id=7, issued_at=None):
        return storage.build_pause_receipt(full_id, run_id,
                                           self.NOW if issued_at is None else issued_at)

    def test_receipt_is_desensitized_and_self_checking(self):
        receipt = self.receipt()
        self.assertEqual(set(receipt), set(storage.PAUSE_RECEIPT_FIELDS))
        self.assertEqual(receipt["full_id"], self.NEW)
        self.assertEqual(storage.parse_pause_receipt(storage.render_pause_receipt(receipt)), receipt)
        # 回执不含任何路径、凭据或环境值
        text = storage.render_pause_receipt(receipt)
        for leak in ("/", "=", "password", "secret"):
            self.assertNotIn(leak, text.lower())

    def test_old_id_cannot_replace_current_receipt(self):
        """反例：管理员误选旧合法快照 A，即使两个参数相同也不得通过。"""
        self.assertEqual(storage.verify_pause_receipt(self.receipt(self.NEW), self.OLD, self.NOW),
                         (False, "receipt_id_mismatch"))
        self.assertEqual(storage.verify_pause_receipt(self.receipt(self.OLD), self.OLD, self.NOW),
                         (True, ""))

    def test_missing_or_malformed_receipt_is_rejected(self):
        self.assertEqual(storage.verify_pause_receipt(None, self.NEW, self.NOW),
                         (False, "receipt_missing"))
        self.assertEqual(storage.verify_pause_receipt("  ", self.NEW, self.NOW),
                         (False, "receipt_missing"))
        for bad in ("{}", "not json", json.dumps({"kind": "x"}), 42,
                    json.dumps(dict(self.receipt(), extra="1"))):
            self.assertEqual(storage.verify_pause_receipt(bad, self.NEW, self.NOW),
                             (False, "receipt_malformed"))

    def test_tampered_receipt_is_rejected(self):
        tampered = dict(self.receipt(), issued_at=self.NOW - 5)
        self.assertEqual(storage.verify_pause_receipt(tampered, self.NEW, self.NOW),
                         (False, "receipt_digest_mismatch"))
        forged = dict(self.receipt(), digest="0" * 64)
        self.assertEqual(storage.verify_pause_receipt(forged, self.NEW, self.NOW),
                         (False, "receipt_digest_mismatch"))

    def test_receipt_expires_and_rejects_bad_clock(self):
        limit = storage.PAUSE_RECEIPT_MAX_AGE_SEC
        self.assertEqual(storage.verify_pause_receipt(self.receipt(), self.NEW,
                                                      self.NOW + limit), (True, ""))
        self.assertEqual(storage.verify_pause_receipt(self.receipt(), self.NEW,
                                                      self.NOW + limit + 1),
                         (False, "receipt_expired"))
        self.assertEqual(storage.verify_pause_receipt(self.receipt(), self.NEW, self.NOW - 1),
                         (False, "receipt_time_invalid"))
        self.assertEqual(storage.verify_pause_receipt(self.receipt(), self.NEW, "x"),
                         (False, "receipt_time_invalid"))

    def test_builder_rejects_invalid_input(self):
        with self.assertRaises(ValueError):
            storage.build_pause_receipt("short", 1, self.NOW)
        with self.assertRaises(ValueError):
            storage.build_pause_receipt(self.NEW, 0, self.NOW)
        with self.assertRaises(ValueError):
            storage.build_pause_receipt(self.NEW, 1, "soon")


class MaintenanceWindowTests(unittest.TestCase):
    """P2-5：维护截止时间必须来自明确配置，缺失或非法一律不得进入停库阶段。"""

    NOW = 1_800_000_000

    def test_manual_window_is_admin_approved(self):
        self.assertEqual(storage.validate_maintenance_window(self.NOW, self.NOW + 9 * 3600),
                         (True, ""))

    def test_missing_invalid_and_expired_windows(self):
        self.assertEqual(storage.validate_maintenance_window(self.NOW, None),
                         (False, "window_missing"))
        self.assertEqual(storage.validate_maintenance_window(self.NOW, "later"),
                         (False, "window_invalid"))
        self.assertEqual(storage.validate_maintenance_window(self.NOW, self.NOW),
                         (False, "window_expired"))
        self.assertEqual(storage.validate_maintenance_window(self.NOW, self.NOW - 1),
                         (False, "window_expired"))
        self.assertEqual(storage.validate_maintenance_window(self.NOW, True),
                         (False, "window_invalid"))

    def test_scheduled_window_has_no_hard_minimum(self):
        # P2-2：10GB / 3Mbps 的 7.4 小时只适用于首次接近满容量的全量传输估算，
        # 日常增量备份由管理员按实际情况配置窗口，不得强制 8 小时下限。
        self.assertIsNone(storage.scheduled_deadline(self.NOW, 0))
        self.assertIsNone(storage.scheduled_deadline(self.NOW, -1))
        self.assertIsNone(storage.scheduled_deadline(self.NOW, None))
        self.assertIsNone(storage.scheduled_deadline(self.NOW, True))
        self.assertIsNone(storage.scheduled_deadline(self.NOW, "x"))
        for window in (1800, 3600, 7 * 3600, 8 * 3600, 12 * 3600):
            with self.subTest(window=window):
                self.assertEqual(storage.scheduled_deadline(self.NOW, window), self.NOW + window)

    def test_begin_backup_accepts_short_cron_window(self):
        # 登记口径与 scheduled_deadline 一致：正整数窗口均可登记
        db = open_state(":memory:")
        self.addCleanup(db.close)
        run_id = storage.begin_backup(db, self.NOW, 1, self.NOW + 1800, 4242,
                                      trigger_source="cron")
        self.assertGreater(run_id, 0)
        self.assertEqual(
            db.execute("SELECT job_deadline_at FROM maintenance_state WHERE id=1").fetchone()[0],
            self.NOW + 1800)

    def test_begin_backup_refuses_without_valid_window(self):
        db = open_state(":memory:")
        self.addCleanup(db.close)
        for bad in (None, 0, -5, "later"):
            with self.assertRaises(RuntimeError):
                storage.begin_backup(db, self.NOW, 1, bad, 4242)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM backup_runs").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT active_job FROM maintenance_state WHERE id=1").fetchone()[0],
                "none")
        run_id = storage.begin_backup(db, self.NOW, 1, self.NOW + 9 * 3600, 4242,
                                      trigger_source="cron")
        self.assertGreater(run_id, 0)
        self.assertEqual(
            db.execute("SELECT trigger_source FROM backup_runs WHERE id=?",
                       (run_id,)).fetchone()[0], "cron")


class ManualStopAssociationTests(unittest.TestCase):
    """人工停机窗口归属：未闭合窗口必须能证明属于当前这一轮人工停机。"""

    NOW = 1_800_000_000

    def setUp(self):
        self.db = open_state(":memory:")
        self.addCleanup(self.db.close)

    def _ended_at(self, window_id):
        return self.db.execute("SELECT ended_at FROM maintenance_windows WHERE id=?",
                               (window_id,)).fetchone()[0]

    def _stop_mode(self):
        return self.db.execute("SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0]

    def test_new_round_invalidates_stale_association(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        stale = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        self.assertEqual(storage.current_manual_window_id(self.db), stale)

        storage.set_stop_mode(self.db, self.NOW + 120, "none")
        self.assertIsNone(storage.current_manual_window_id(self.db))

        storage.set_stop_mode(self.db, self.NOW + 210, "manual_stop")   # 新一轮，仅登记意图
        self.assertIsNone(storage.current_manual_window_id(self.db))

        current = storage.open_maintenance_window(self.db, self.NOW + 220, "manual_stop")
        self.assertEqual(storage.current_manual_window_id(self.db), current)
        self.assertNotEqual(current, stale)
        # 不得给历史残留窗口补写结束时间
        self.assertIsNone(self._ended_at(stale))

    def test_mode_switch_within_one_stop_keeps_association(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        storage.set_stop_mode(self.db, self.NOW + 30, "manual_stop_all")
        self.assertEqual(storage.current_manual_window_id(self.db), window_id)
        self.assertEqual(self._stop_mode(), "manual_stop_all")

    def test_finish_manual_stop_closes_window_and_clears_state(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        self.assertEqual(storage.finish_manual_stop(self.db, window_id, self.NOW + 90), window_id)
        self.assertEqual(self._ended_at(window_id), self.NOW + 90)
        self.assertIsNone(storage.current_manual_window_id(self.db))
        self.assertEqual(self._stop_mode(), "none")

    def test_finish_manual_stop_rejects_stale_or_foreign_window(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        stale = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        storage.set_stop_mode(self.db, self.NOW + 120, "none")
        storage.set_stop_mode(self.db, self.NOW + 210, "manual_stop")
        current = storage.open_maintenance_window(self.db, self.NOW + 220, "manual_stop")

        with self.assertRaises(ValueError):
            storage.finish_manual_stop(self.db, stale, self.NOW + 300)
        self.assertIsNone(self._ended_at(stale))          # 归属不明的历史窗口不得被补写结束时间
        self.assertIsNone(self._ended_at(current))
        self.assertEqual(storage.current_manual_window_id(self.db), current)
        self.assertEqual(self._stop_mode(), "manual_stop")

        backup_window = storage.open_maintenance_window(self.db, self.NOW + 230, "backup", run_id=1)
        for bad in (backup_window, current + 999, True, "1", None):
            with self.subTest(window=bad):
                with self.assertRaises(ValueError):
                    storage.finish_manual_stop(self.db, bad, self.NOW + 300)
        with self.assertRaises(ValueError):
            storage.finish_manual_stop(self.db, current, self.NOW + 100)   # 结束早于开始

        storage.finish_manual_stop(self.db, current, self.NOW + 300)
        with self.assertRaises(ValueError):
            storage.finish_manual_stop(self.db, current, self.NOW + 400)   # 已结束

    def test_backup_close_does_not_clear_manual_association(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        manual_id = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        backup_id = storage.open_maintenance_window(self.db, self.NOW + 40, "backup", run_id=7)
        storage.close_maintenance_window(self.db, backup_id, self.NOW + 100)
        self.assertEqual(storage.current_manual_window_id(self.db), manual_id)
        self.assertEqual(self._stop_mode(), "manual_stop")
        self.assertIsNone(self._ended_at(manual_id))

    def test_closing_current_manual_window_clears_association(self):
        storage.set_stop_mode(self.db, self.NOW, "manual_stop")
        window_id = storage.open_maintenance_window(self.db, self.NOW + 20, "manual_stop")
        storage.close_maintenance_window(self.db, window_id, self.NOW + 90)
        self.assertIsNone(storage.current_manual_window_id(self.db))
        self.assertEqual(self._stop_mode(), "manual_stop")   # 关闭区间不解除停机状态


class BackupAttemptRecordTests(unittest.TestCase):
    """P2-3：最近一次尝试与最近一次完整成功备份分开记录。"""

    NOW = 1_800_000_000

    def setUp(self):
        self.db = open_state(":memory:")
        self.addCleanup(self.db.close)

    def _run(self, now, exit_code, full_id, trigger="manual", restored=1):
        run_id = storage.begin_backup(self.db, now, 1, now + 3600, 5000, paths_verified=True,
                                      trigger_source=trigger)
        storage.set_stop_duration(self.db, run_id, 42, now + 1)
        storage.set_couchdb_restored(self.db, run_id, restored, now + 2)
        complete = storage.finish_backup(
            self.db, run_id, exit_code, full_id,
            json.dumps({"couchdb-data/a.couch": [1, "0" * 64]}),
            None if exit_code == 0 else storage.diagnostic("upload", "boom", exit_code),
            summary={"message_type": "summary", "snapshot_id": full_id[:8]} if full_id else None,
            now=now + 10)
        storage.clear_job(self.db, now + 11)
        return run_id, complete

    def test_attempt_and_complete_are_separate_records(self):
        first_run, complete = self._run(self.NOW, 0, "a" * 64, trigger="manual")
        self.assertTrue(complete)
        second_run, complete = self._run(self.NOW + 86400, 3, None, trigger="cron")
        self.assertFalse(complete)

        attempt = storage.latest_attempt(self.db)
        self.assertEqual(attempt["run_id"], second_run)
        self.assertEqual(attempt["trigger_source"], "cron")
        self.assertEqual(attempt["restic_exit_code"], 3)
        self.assertEqual(attempt["is_complete"], 0)
        self.assertIsNone(attempt["snapshot_id"])
        self.assertEqual(attempt["stop_duration_sec"], 42)
        self.assertEqual(attempt["couchdb_restored"], 1)
        self.assertRegex(attempt["error_summary"],
                         r"^stage=[a-z_]{1,32} category=[a-z_]{1,32} exit=-?\d{1,4}$")

        latest = storage.latest_complete(self.db)
        self.assertEqual(latest["id"], first_run)
        self.assertEqual(latest["snapshot_id"], "a" * 64)
        self.assertEqual(latest["trigger_source"], "manual")

    def test_restore_failure_is_recorded_separately(self):
        run_id, complete = self._run(self.NOW, 0, "b" * 64, restored=0)
        self.assertTrue(complete)
        attempt = storage.latest_attempt(self.db)
        self.assertEqual(attempt["is_complete"], 1)
        self.assertEqual(attempt["couchdb_restored"], 0)

    def test_short_backup_is_still_queryable(self):
        run_id = storage.begin_backup(self.db, self.NOW, 1, self.NOW + 3600, 5000,
                                      paths_verified=True)
        storage.set_stop_duration(self.db, run_id, 12, self.NOW + 13)
        storage.finish_backup(self.db, run_id, 0, "c" * 64,
                              json.dumps({"couchdb-data/a.couch": [1, "0" * 64]}), None,
                              summary={"message_type": "summary", "snapshot_id": "c" * 8},
                              now=self.NOW + 20)
        attempt = storage.latest_attempt(self.db)
        self.assertEqual(attempt["run_id"], run_id)
        self.assertEqual(attempt["started_at"], self.NOW)
        self.assertEqual(attempt["finished_at"], self.NOW + 20)
        self.assertEqual(attempt["stop_duration_sec"], 12)

    def test_attempt_never_leaks_raw_error_text(self):
        run_id = storage.begin_backup(self.db, self.NOW, 1, self.NOW + 3600, 5000)
        storage.finish_backup(self.db, run_id, 1, None, None,
                              "Fatal: wrong password for https://cos.example.com key=SECRET",
                              now=self.NOW + 5)
        attempt = storage.latest_attempt(self.db)
        for leak in ("cos.example.com", "SECRET", "Fatal"):
            self.assertNotIn(leak, attempt["error_summary"] or "")


if __name__ == "__main__":
    unittest.main()
