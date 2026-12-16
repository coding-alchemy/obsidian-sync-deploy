"""A4 离线测试：采集、日志窗口、告警矩阵、静态发布与飞书通知。

全部使用临时目录、临时 SQLite、合成日志与注入替身；不连接 SSH/Docker/云，不读取密钥，
不向真实飞书群发送消息。

运行：PYTHONPATH=scripts python3 -B -m unittest discover -s tests -p 'test_monitor.py' -v
"""
import base64
import calendar
import copy
import errno
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from opslib import monitor
from opslib.monitor import (RULES, apply_alert_states, apply_retention, build_status, classify_request,
                            evaluate, host_metrics, load_log_cursor, notification, publish,
                            read_log_window, read_published, record_notification, rollup_day,
                            sample_vaults, sanitize, send_feishu, write_samples)
from opslib.state import TABLES, open_state

NOW = 1_800_000_000
VAULTS = {"notes", "notes-work"}
GIB = 1024 ** 3
MIB = 1024 ** 2
ZERO = {"ok": 0, "auth": 0, "server": 0, "server_unexpected": 0}


def log_line(uri, method="GET", status=200, ts=None):
    record = {"request": {"method": method, "uri": uri}, "status": status}
    if ts is not None:
        record["ts"] = ts
    return json.dumps(record)


def write_lines(path, lines, mode="a"):
    with open(path, mode, encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")


def merge(base, overrides):
    out = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def healthy_vault(now=NOW, name="notes"):
    return {"db_status": "ok", "log_window_status": "ok", "win_ok_reqs": 3, "win_auth_err_reqs": 0,
            "win_server_err_reqs": 0, "win_server_err_unexpected": 0, "win_server_err_expected": 0,
            "auth_err_15m": 0, "auth_window_ok": True,
            "est_frag_bytes": 0, "file_bytes": GIB, "active_bytes": GIB, "external_bytes": 0,
            "doc_count": 10, "doc_del_count": 0, "last_ok_req_at": now - 100,
            "last_seq_change_at": now - 200, "seq_baseline_at": now - 400,
            "active_monitor": False}


def base_snapshot(now=NOW):
    return {
        "sampled_at": now,
        "maintenance": {"stop_mode": "none", "active_job": "none", "job_deadline_at": None,
                        "residual_job": "none"},
        "backup": {"schedule_enabled": "0", "paused": "0", "last_complete_at": now - 3600,
                   "latest": {"finished_at": now - 3600, "is_complete": 1, "restic_exit_code": 0,
                              "snapshot_id": "a" * 64}},
        "host": {"caddy_up": True, "couchdb_up": True, "cert_days_left": 30, "disk_used_pct": 50.0,
                 "disk_free_bytes": 10 * GIB, "mem_avail_bytes": 4 * GIB, "swap_used_bytes": 0},
        "cos": {"ref_dedup_bytes": 1024, "stale": "0"},
        "vaults": {"notes": healthy_vault(now)},
        "active_alerts": {},
    }


def state_of(snapshot, rule_id, target=None, now=NOW):
    for item in evaluate(snapshot, now):
        if item["rule_id"] == rule_id and (target is None or item["target"] == target):
            return item["state"]
    return None


# ------------------------------------------------------------------ 计划规定的纯函数样例

class MonitorTests(unittest.TestCase):
    def test_exact_database_and_method(self):
        vaults = {"notes", "notes-work"}
        self.assertEqual(classify_request("notes-work", "GET", 304, vaults), "ok")
        self.assertEqual(classify_request("notes", "GET", 403, vaults), "auth")
        self.assertEqual(classify_request("notes", "GET", 502, vaults), "server")
        self.assertIsNone(classify_request("notes", "OPTIONS", 200, vaults))
        self.assertIsNone(classify_request("ops-status", "GET", 401, vaults))
        self.assertIsNone(classify_request("notes-old", "GET", 200, vaults))

    def test_recovery_needs_evidence(self):
        self.assertIsNone(notification("unknown", True, True))
        self.assertIsNone(notification("suppressed", True, True))
        self.assertEqual(notification("healthy", True, False), "RESOLVED")
        self.assertIsNone(notification("firing", True, False))
        self.assertEqual(notification("firing", False, False), "ALERT")


# ------------------------------------------------------------------ 日志窗口

class LogWindowTests(unittest.TestCase):
    def test_prefix_isolation_and_options(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            # 首次采集之前就存在的历史：不得计入任何窗口
            write_lines(path, [log_line("/notes/_local/history"),
                               log_line("/notes-work/_local/history", status=500)], mode="w")
            window = read_log_window(path, {"inode": None, "offset": None}, VAULTS)
            self.assertEqual(window["status"], "unknown")
            self.assertIsNone(window["counts"])
            # 首次无参照：游标锚到当前文件末尾
            self.assertEqual(window["cursor"], {"inode": path.stat().st_ino,
                                                "offset": path.stat().st_size})
            # 未追加内容的下一窗口：ok 且每库计数为 0
            quiet = read_log_window(path, window["cursor"], VAULTS)
            self.assertEqual(quiet["status"], "ok")
            self.assertEqual(quiet["counts"]["notes"], dict(ZERO))
            self.assertEqual(quiet["counts"]["notes-work"], dict(ZERO))
            # 之后只计新追加内容
            write_lines(path, [
                log_line("/notes/_local/x"),
                log_line("/notes-work/_local/x", status=401),
                log_line("/notes-work", status=503),
                log_line("/notes-old/_local/x", status=200),   # 未知库：不计
                log_line("/ops-status", status=401),           # 未知库：不计
                log_line("/notes/_local/x", method="OPTIONS"),  # OPTIONS：不计
                log_line("/notes/_local/x?since=1", status=304),
            ])
            window = read_log_window(path, quiet["cursor"], VAULTS)
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"],
                             {"ok": 2, "auth": 0, "server": 0, "server_unexpected": 0})
            # 该 503 没有事件时间戳：无法确认维护归属，必须计入非预期（不得静默抑制）
            self.assertEqual(window["counts"]["notes-work"],
                             {"ok": 0, "auth": 1, "server": 1, "server_unexpected": 1})
            self.assertEqual(window["expected"]["notes-work"], 0)

    def test_expected_and_unexpected_server_errors_are_split(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a", status=502),
                               log_line("/notes/a", status=503),
                               log_line("/notes/a", status=500),
                               log_line("/notes/a", status=504)], mode="w")
            window = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(window["status"], "ok")
            # 未提供任何维护区间：全部 5xx 都必须告警
            self.assertEqual(window["counts"]["notes"],
                             {"ok": 0, "auth": 0, "server": 4, "server_unexpected": 4})
            self.assertEqual(window["expected"]["notes"], 0)

    def test_maintenance_window_classifies_by_event_time(self):
        """P2-2：按请求发生时间与维护起止区间分类，与采集时刻的维护状态无关。"""
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            start, end = NOW - 300, NOW - 200
            write_lines(path, [
                log_line("/notes/before", status=502, ts=start - 10),   # 维护前：告警
                log_line("/notes/during", status=502, ts=start + 10),   # 维护中：预期
                log_line("/notes/during2", status=503, ts=end),         # 维护结束瞬间：预期
                log_line("/notes/after", status=503, ts=end + 10),      # 维护后：告警
                log_line("/notes/other", status=500, ts=start + 10),    # 维护中非预期 5xx：告警
                log_line("/notes/no_ts", status=502),                   # 时间不可确认：告警
            ], mode="w")
            cursor = {"inode": path.stat().st_ino, "offset": 0}
            window = read_log_window(path, cursor, VAULTS, [(start, end)])
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"]["server"], 6)
            self.assertEqual(window["counts"]["notes"]["server_unexpected"], 4)
            self.assertEqual(window["expected"]["notes"], 2)

            # 仍在进行的维护窗口（end=None）：只覆盖起点之后
            window = read_log_window(path, cursor, VAULTS, [(start, None)])
            self.assertEqual(window["expected"]["notes"], 3)
            self.assertEqual(window["counts"]["notes"]["server_unexpected"], 3)

            # 窗口完全在请求之前：任何 5xx 都不得被抑制
            window = read_log_window(path, cursor, VAULTS, [(NOW - 9999, NOW - 9000)])
            self.assertEqual(window["expected"]["notes"], 0)
            self.assertEqual(window["counts"]["notes"]["server_unexpected"], 6)

    def test_repeat_collect_does_not_double_count(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a"), log_line("/notes-work/a", status=403)], mode="w")
            cursor = {"inode": path.stat().st_ino, "offset": 0}
            first = read_log_window(path, cursor, VAULTS)
            self.assertEqual(first["counts"]["notes"]["ok"], 1)
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"], dict(ZERO))
            self.assertEqual(second["counts"]["notes-work"], dict(ZERO))
            self.assertEqual(second["cursor"], first["cursor"])

    def test_append_and_rotation(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a")], mode="w")
            first = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(first["counts"]["notes"]["ok"], 1)
            write_lines(path, [log_line("/notes/b")])  # 追加
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["counts"]["notes"]["ok"], 1)
            write_lines(path, [log_line("/notes/c")])  # 轮转前写入旧 inode 的剩余内容
            os.rename(path, path.with_name("access.log.1"))
            write_lines(path, [log_line("/notes/d", status=500)], mode="w")
            third = read_log_window(path, second["cursor"], VAULTS)
            self.assertEqual(third["status"], "ok")
            self.assertEqual(third["counts"]["notes"],
                             {"ok": 1, "auth": 0, "server": 1, "server_unexpected": 1})
            self.assertEqual(third["cursor"]["inode"], path.stat().st_ino)

    def test_truncation_is_unknown(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a"), log_line("/notes/b")], mode="w")
            first = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(first["status"], "ok")
            write_lines(path, [log_line("/notes/c")], mode="w")  # 原地截断，inode 不变
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["status"], "unknown")
            self.assertIsNone(second["counts"])
            self.assertEqual(second["reason"], "truncated")
            self.assertEqual(second["cursor"]["offset"], 0)

    def test_history_lost_is_unknown(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a")], mode="w")
            first = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            os.rename(path, path.with_name("access.log.1"))
            write_lines(path, [log_line("/notes/b")], mode="w")
            os.unlink(path.with_name("access.log.1"))
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["status"], "unknown")
            self.assertIsNone(second["counts"])
            self.assertEqual(second["reason"], "history_lost")

    def test_permission_error_is_unknown_and_keeps_cursor(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a")], mode="w")
            cursor = {"inode": path.stat().st_ino, "offset": 0}
            with mock.patch("builtins.open", side_effect=PermissionError("denied")):
                window = read_log_window(path, cursor, VAULTS)
            self.assertEqual(window["status"], "unknown")
            self.assertIsNone(window["counts"])
            self.assertEqual(window["reason"], "permission")
            self.assertEqual(window["cursor"], cursor)

    def test_missing_log_and_first_no_reference(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            missing = read_log_window(path, {"inode": 1, "offset": 0}, VAULTS)
            self.assertEqual(missing["status"], "unknown")
            self.assertIsNone(missing["counts"])
            self.assertEqual(missing["reason"], "missing")
            write_lines(path, [log_line("/notes/a"), log_line("/notes/b", status=500)], mode="w")
            first = read_log_window(path, {}, VAULTS)
            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertEqual(first["reason"], "no_reference")
            self.assertEqual(first["cursor"], {"inode": path.stat().st_ino,
                                               "offset": path.stat().st_size})
            # 既有历史不重复计入
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"], dict(ZERO))
            self.assertEqual(second["counts"]["notes-work"], dict(ZERO))

    def test_partial_line_is_not_consumed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(log_line("/notes/a") + "\n")
                handle.write(log_line("/notes/b"))  # 无换行：未完成
            first = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(first["counts"]["notes"]["ok"], 1)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write("\n")
            second = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(second["counts"]["notes"]["ok"], 1)

    def test_fully_covered_empty_window_records_zero(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [], mode="w")
            window = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"], dict(ZERO))


class LogWindowStrictnessTests(unittest.TestCase):
    """任务 5.2：窗口内任何完整行无法解析为可用记录，整窗 unknown。"""

    BAD_LINES = {
        "json_decode": "not-json-at-all",
        "not_object": json.dumps([1, 2, 3]),
        "request_missing": json.dumps({"status": 200}),
        "request_not_object": json.dumps({"request": "GET /notes", "status": 200}),
        "method_missing": json.dumps({"request": {"uri": "/notes/a"}, "status": 200}),
        "method_not_string": json.dumps({"request": {"method": 1, "uri": "/notes/a"}, "status": 200}),
        "uri_missing": json.dumps({"request": {"method": "GET"}, "status": 200}),
        "uri_not_string": json.dumps({"request": {"method": "GET", "uri": 7}, "status": 200}),
        "status_not_int": json.dumps({"request": {"method": "GET", "uri": "/notes/a"},
                                      "status": "200"}),
        "status_float": json.dumps({"request": {"method": "GET", "uri": "/notes/a"},
                                    "status": 200.5}),
        "status_missing": json.dumps({"request": {"method": "GET", "uri": "/notes/a"}}),
    }

    def test_bad_line_makes_whole_window_unknown_and_cursor_advances(self):
        for name, bad in self.BAD_LINES.items():
            with self.subTest(case=name), TemporaryDirectory() as tmp:
                path = Path(tmp) / "access.log"
                write_lines(path, [log_line("/notes/a"), bad, log_line("/notes/b")], mode="w")
                window = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
                self.assertEqual(window["status"], "unknown")
                self.assertIsNone(window["counts"])
                self.assertEqual(window["reason"], "unparsable")
                # 游标推进到已消费的完整行末尾，避免永久卡在 unknown
                self.assertEqual(window["cursor"], {"inode": path.stat().st_ino,
                                                    "offset": path.stat().st_size})
                # 下一窗口只计新追加内容
                write_lines(path, [log_line("/notes/c", status=403)])
                nxt = read_log_window(path, window["cursor"], VAULTS)
                self.assertEqual(nxt["status"], "ok")
                self.assertEqual(nxt["counts"]["notes"],
                                 {"ok": 0, "auth": 1, "server": 0, "server_unexpected": 0})

    def test_legal_but_uncounted_records_stay_ok(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/unknown-db/a", status=500),
                               log_line("/notes/a", method="OPTIONS", status=500),
                               log_line("/notes/a", status=418)], mode="w")
            window = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"], dict(ZERO))

    def test_boolean_status_is_parsable(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [json.dumps({"request": {"method": "GET", "uri": "/notes/a"},
                                           "status": True})], mode="w")
            window = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            # 布尔 status 可解析（不算解析失败），但不属于任何计数类别
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"], dict(ZERO))

    def test_bad_line_in_rotated_tail_is_unknown(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a")], mode="w")
            first = read_log_window(path, {"inode": path.stat().st_ino, "offset": 0}, VAULTS)
            write_lines(path, ["{broken"])
            os.rename(path, path.with_name("access.log.1"))
            write_lines(path, [log_line("/notes/b")], mode="w")
            window = read_log_window(path, first["cursor"], VAULTS)
            self.assertEqual(window["status"], "unknown")
            self.assertIsNone(window["counts"])
            self.assertEqual(window["reason"], "unparsable")
            self.assertEqual(window["cursor"], {"inode": path.stat().st_ino,
                                                "offset": path.stat().st_size})


class _FailingEntry:
    """代理 DirEntry：对指定名称的 stat() 抛出注入的一次性错误。"""

    def __init__(self, entry, fail_name, error):
        self._entry = entry
        self._fail_name = fail_name
        self._error = error
        self.name = entry.name
        self.path = entry.path

    def is_file(self, *args, **kwargs):
        return self._entry.is_file(*args, **kwargs)

    def stat(self, *args, **kwargs):
        if self.name == self._fail_name:
            raise self._error
        return self._entry.stat(*args, **kwargs)


class _FailingEntries:
    def __init__(self, entries, fail_name, error):
        self._entries = list(entries)
        self._fail_name = fail_name
        self._error = error

    def __iter__(self):
        for entry in self._entries:
            yield _FailingEntry(entry, self._fail_name, self._error)


class LogRotationChainTests(unittest.TestCase):
    """采样间连续两次轮转：能确认覆盖则计中间段，无法确认则 unknown/NULL，绝不 ok/0。"""

    BASE_NS = 1_700_000_000_000_000_000

    def rotate(self, path, name, ns):
        target = path.with_name(name)
        os.rename(path, target)
        os.utime(target, ns=(ns, ns))
        return target

    def build_double_rotation(self, tmp, middle):
        """返回 (当前日志路径, 采样游标)；中间段含给定的 10 条 403。"""
        path = Path(tmp) / "access.log"
        write_lines(path, [log_line("/notes/old")], mode="w")
        cursor = {"inode": path.stat().st_ino, "offset": path.stat().st_size}
        os.utime(path, ns=(self.BASE_NS, self.BASE_NS))
        self.rotate(path, "access.log.2", self.BASE_NS)              # 第 1 次轮转
        write_lines(path, middle, mode="w")                          # 新的当前文件
        os.utime(path, ns=(self.BASE_NS + 10 ** 9,) * 2)
        self.rotate(path, "access.log.1", self.BASE_NS + 10 ** 9)    # 第 2 次轮转
        write_lines(path, [log_line("/notes/new")], mode="w")
        os.utime(path, ns=(self.BASE_NS + 2 * 10 ** 9,) * 2)
        return path, cursor

    def middle(self):
        return [log_line("/notes/doc", status=403) for _ in range(10)]

    def test_two_rotations_with_readable_middle_counts_ten(self):
        with TemporaryDirectory() as tmp:
            path, cursor = self.build_double_rotation(tmp, self.middle())
            window = read_log_window(path, cursor, VAULTS)
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"]["auth"], 10)
            self.assertEqual(window["counts"]["notes"]["ok"], 1)  # 当前段
            self.assertEqual(window["cursor"]["inode"], path.stat().st_ino)

    def test_two_rotations_with_unreadable_middle_is_unknown(self):
        with TemporaryDirectory() as tmp:
            path, cursor = self.build_double_rotation(tmp, self.middle())
            middle = path.with_name("access.log.1")
            os.chmod(middle, 0)
            try:
                window = read_log_window(path, cursor, VAULTS)
            finally:
                os.chmod(middle, 0o600)
            self.assertEqual(window["status"], "unknown")
            self.assertIsNone(window["counts"])
            self.assertFalse(window["status"] == "ok" and window["counts"] is not None)

    def test_two_rotations_with_broken_middle_is_unknown(self):
        with TemporaryDirectory() as tmp:
            path, cursor = self.build_double_rotation(tmp, self.middle() + ["{broken"])
            window = read_log_window(path, cursor, VAULTS)
            self.assertEqual(window["status"], "unknown")
            self.assertIsNone(window["counts"])
            self.assertEqual(window["reason"], "unparsable")

    def test_unknown_rotation_window_is_null_and_never_resolves(self):
        with TemporaryDirectory() as tmp:
            path, cursor = self.build_double_rotation(tmp, self.middle())
            middle = path.with_name("access.log.1")
            os.chmod(middle, 0)
            try:
                window = read_log_window(path, cursor, VAULTS)
            finally:
                os.chmod(middle, 0o600)
            self.assertEqual(window["status"], "unknown")
            conn = open_state(Path(tmp) / "ops.db")
            self.addCleanup(conn.close)
            rows = sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW, log=window)
            write_samples(conn, rows, None, log_cursor=window["cursor"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs, win_ok_reqs FROM vault_samples").fetchone(),
                ("unknown", None, None))
            apply_alert_states(conn, [{"rule_id": "vault_auth_err_spike", "target": "notes",
                                       "severity": "WARNING", "state": "firing"}], NOW)
            status = build_status(conn, NOW + 60)
            state = next(item for item in status["alerts"]
                         if item["rule_id"] == "vault_auth_err_spike")
            self.assertEqual(state["state"], "unknown")
            pending = apply_alert_states(conn, status["alerts"], NOW + 60)
            self.assertFalse(any(item["rule_id"] == "vault_auth_err_spike" and item["action"] == "RESOLVED"
                                 for item in pending))

    def test_two_rotations_with_equal_middle_mtime_is_unknown_or_counts_ten(self):
        with TemporaryDirectory() as tmp:
            path, cursor = self.build_double_rotation(tmp, self.middle())
            os.utime(path.with_name("access.log.1"), ns=(self.BASE_NS, self.BASE_NS))  # 与旧段同时间戳
            window = read_log_window(path, cursor, VAULTS)
            if window["status"] == "ok":
                self.assertEqual(window["counts"]["notes"]["auth"], 10)
            else:
                self.assertEqual(window["status"], "unknown")
                self.assertIsNone(window["counts"])
            self.assertFalse(
                window["status"] == "ok" and window["counts"]["notes"]["auth"] == 0,
                "同时间戳的中间段不得被静默跳过并发布 ok/0")
            if window["status"] == "unknown":
                conn = open_state(Path(tmp) / "ops.db")
                self.addCleanup(conn.close)
                rows = sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW, log=window)
                write_samples(conn, rows, None, log_cursor=window["cursor"])
                self.assertEqual(conn.execute(
                    "SELECT log_window_status, win_auth_err_reqs FROM vault_samples").fetchone(),
                    ("unknown", None))
                apply_alert_states(conn, [{"rule_id": "vault_auth_err_spike", "target": "notes",
                                           "severity": "WARNING", "state": "firing"}], NOW)
                status = build_status(conn, NOW + 60)
                state = next(item for item in status["alerts"]
                             if item["rule_id"] == "vault_auth_err_spike")
                self.assertEqual(state["state"], "unknown")
                pending = apply_alert_states(conn, status["alerts"], NOW + 60)
                self.assertFalse(any(item["rule_id"] == "vault_auth_err_spike"
                                     and item["action"] == "RESOLVED" for item in pending))

    def test_unconfirmed_rotation_advances_cursor_for_later_windows(self):
        """连续三轮：首轮 unknown 后必须换用当前文件游标，后续窗口仍能统计新 403。"""
        with TemporaryDirectory() as tmp:
            path, pre_cursor = self.build_double_rotation(tmp, self.middle())
            os.utime(path.with_name("access.log.1"), ns=(self.BASE_NS, self.BASE_NS))
            conn = open_state(Path(tmp) / "ops.db")
            self.addCleanup(conn.close)

            def collect(now):
                window = read_log_window(path, load_log_cursor(conn), VAULTS)
                rows = sample_vaults(conn, ["notes"], lambda name: couch_body(), now, log=window)
                write_samples(conn, rows, None, log_cursor=window["cursor"])
                return window

            # 用轮转前的读取边界作为初始游标（之后每轮都经 SQLite 读回）。
            write_samples(conn, [], None, log_cursor=pre_cursor)

            # 第一轮：中间段与旧段 mtime 相同 → 顺序无法确认，unknown/NULL。
            first = collect(NOW)
            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertEqual(first["reason"], "rotation_unconfirmed")
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("unknown", None))
            apply_alert_states(conn, [{"rule_id": "vault_auth_err_spike", "target": "notes",
                                       "severity": "WARNING", "state": "firing"}], NOW)
            status = build_status(conn, NOW + 60)
            self.assertEqual(next(item["state"] for item in status["alerts"]
                                  if item["rule_id"] == "vault_auth_err_spike"), "unknown")
            self.assertFalse(any(item["rule_id"] == "vault_auth_err_spike" and item["action"] == "RESOLVED"
                                 for item in apply_alert_states(conn, status["alerts"], NOW + 60)))
            # 第二轮：只向当前 access.log 追加 10 条完整 403；归档文件不再变化。
            write_lines(path, [log_line("/notes/doc", status=403) for _ in range(10)])
            second = collect(NOW + 300)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"]["auth"], 10)
            self.assertEqual(second["counts"]["notes"]["ok"], 0)
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 10))
            # 首轮游标必须换成当前活动文件，而不是继续指向旧段。
            self.assertEqual(load_log_cursor(conn)["inode"], path.stat().st_ino)

            # 第三轮：不追加日志 → 计数 0，证明第二轮没有重复计入。
            third = collect(NOW + 600)
            self.assertEqual(third["status"], "ok")
            self.assertEqual(third["counts"]["notes"]["auth"], 0)
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 0))

    def test_retryable_metadata_error_keeps_old_cursor_and_recovers(self):
        """归档段 stat() 的临时 I/O 故障不得推进游标；故障消失后仍要补上被跳过的 403。"""
        with TemporaryDirectory() as tmp:
            path, pre_cursor = self.build_double_rotation(tmp, self.middle())
            conn = open_state(Path(tmp) / "ops.db")
            self.addCleanup(conn.close)
            write_samples(conn, [], None, log_cursor=pre_cursor)

            real_scandir = os.scandir
            calls = {"count": 0}

            def flaky_scandir(directory):
                calls["count"] += 1
                if calls["count"] == 2:  # _rotated_segments() 的目录枚举
                    return _FailingEntries(real_scandir(directory), "access.log.1",
                                           OSError(errno.EIO, "injected metadata failure"))
                return real_scandir(directory)

            # 第一轮：只在检查中间归档段元数据时注入一次 EIO，当前文件仍可读。
            with mock.patch("opslib.monitor.os.scandir", flaky_scandir):
                first = read_log_window(path, load_log_cursor(conn), VAULTS)
                write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW,
                                                  log=first), None, log_cursor=first["cursor"])

            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("unknown", None))
            self.assertEqual(load_log_cursor(conn), pre_cursor,
                             "可重试的元数据读取失败必须保留原 inode 与 offset")

            # 第二轮：撤销故障，不追加日志，归档不变；原游标应恢复采集并补上中间段 10 条 403。
            second = read_log_window(path, load_log_cursor(conn), VAULTS)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"]["auth"], 10)
            write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW + 300,
                                              log=second), None, log_cursor=second["cursor"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 10))

            # 第三轮：仍不追加 → 0，证明第二轮没有重复计数。
            third = read_log_window(path, load_log_cursor(conn), VAULTS)
            self.assertEqual(third["status"], "ok")
            self.assertEqual(third["counts"]["notes"]["auth"], 0)
            write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW + 600,
                                              log=third), None, log_cursor=third["cursor"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 0))

    def test_directory_enumeration_error_keeps_old_cursor(self):
        with TemporaryDirectory() as tmp:
            path, pre_cursor = self.build_double_rotation(tmp, self.middle())
            conn = open_state(Path(tmp) / "ops.db")
            self.addCleanup(conn.close)
            write_samples(conn, [], None, log_cursor=pre_cursor)

            real_scandir = os.scandir
            calls = {"count": 0}

            def flaky_scandir(directory):
                calls["count"] += 1
                if calls["count"] == 2:  # _rotated_segments() 的目录枚举
                    raise OSError(errno.EIO, "injected directory enumeration failure")
                return real_scandir(directory)

            with mock.patch("opslib.monitor.os.scandir", flaky_scandir):
                first = read_log_window(path, load_log_cursor(conn), VAULTS)
                write_samples(conn, [], None, log_cursor=first["cursor"])
            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertEqual(load_log_cursor(conn), pre_cursor)

    def _seed_rotation_cursor(self, tmp):
        path, pre_cursor = self.build_double_rotation(tmp, self.middle())
        conn = open_state(Path(tmp) / "ops.db")
        self.addCleanup(conn.close)
        write_samples(conn, [], None, log_cursor=pre_cursor)
        return path, pre_cursor, conn

    def test_find_inode_scan_error_keeps_cursor_and_recovers(self):
        """第一次目录扫描临时失败时不得判定 history_lost，也不得切换游标。"""
        with TemporaryDirectory() as tmp:
            path, pre_cursor, conn = self._seed_rotation_cursor(tmp)
            real_scandir = os.scandir
            calls = {"count": 0}

            def flaky_scandir(directory):
                calls["count"] += 1
                if calls["count"] == 1:  # _find_inode() 的第一次目录扫描
                    raise OSError(errno.EIO, "injected find-inode scan failure")
                return real_scandir(directory)

            with mock.patch("opslib.monitor.os.scandir", flaky_scandir):
                first = read_log_window(path, load_log_cursor(conn), VAULTS)
                write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW,
                                                  log=first), None, log_cursor=first["cursor"])

            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertNotEqual(first["reason"], "history_lost")
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("unknown", None))
            self.assertEqual(load_log_cursor(conn), pre_cursor,
                             "扫描失败时必须保留原 inode 与 offset")

            # 第二轮：撤销故障、不追加、归档不变；原游标应补计中间段 10 条 403。
            second = read_log_window(path, load_log_cursor(conn), VAULTS)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"]["auth"], 10)
            write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW + 300,
                                              log=second), None, log_cursor=second["cursor"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 10))

            third = read_log_window(path, load_log_cursor(conn), VAULTS)
            self.assertEqual(third["status"], "ok")
            self.assertEqual(third["counts"]["notes"]["auth"], 0)
            write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW + 600,
                                              log=third), None, log_cursor=third["cursor"])
            self.assertEqual(conn.execute(
                "SELECT log_window_status, win_auth_err_reqs FROM vault_samples ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("ok", 0))

    def test_find_inode_entry_stat_error_is_not_history_lost(self):
        """旧 inode 条目的 stat() 临时失败时不能当作文件已删除。"""
        with TemporaryDirectory() as tmp:
            path, pre_cursor, conn = self._seed_rotation_cursor(tmp)
            real_scandir = os.scandir
            calls = {"count": 0}

            def flaky_scandir(directory):
                calls["count"] += 1
                if calls["count"] == 1:  # _find_inode() 的第一次目录扫描
                    entries = sorted(real_scandir(directory), key=lambda entry: entry.name)
                    return _FailingEntries(entries, "access.log.2",
                                           OSError(errno.EIO, "injected stat failure"))
                return real_scandir(directory)

            with mock.patch("opslib.monitor.os.scandir", flaky_scandir):
                first = read_log_window(path, load_log_cursor(conn), VAULTS)
                write_samples(conn, sample_vaults(conn, ["notes"], lambda name: couch_body(), NOW,
                                                  log=first), None, log_cursor=first["cursor"])

            self.assertEqual(first["status"], "unknown")
            self.assertIsNone(first["counts"])
            self.assertNotEqual(first["reason"], "history_lost")
            self.assertEqual(load_log_cursor(conn), pre_cursor)

            second = read_log_window(path, load_log_cursor(conn), VAULTS)
            self.assertEqual(second["status"], "ok")
            self.assertEqual(second["counts"]["notes"]["auth"], 10)

    def test_find_inode_skips_unreadable_entry_when_target_found(self):
        """跳过暂时不可读的非目标条目后若找到目标，仍按正常流程采集。"""
        with TemporaryDirectory() as tmp:
            path, pre_cursor, conn = self._seed_rotation_cursor(tmp)
            real_scandir = os.scandir
            calls = {"count": 0}

            def flaky_scandir(directory):
                calls["count"] += 1
                if calls["count"] == 1:  # 第一次扫描：中间的 access.log.1 元数据不可读
                    entries = sorted(real_scandir(directory), key=lambda entry: entry.name)
                    return _FailingEntries(entries, "access.log.1",
                                           OSError(errno.EIO, "injected stat failure"))
                return real_scandir(directory)

            with mock.patch("opslib.monitor.os.scandir", flaky_scandir):
                window = read_log_window(path, load_log_cursor(conn), VAULTS)

            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"]["auth"], 10)
            self.assertNotEqual(window["cursor"], pre_cursor)

    def test_single_rotation_still_works(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "access.log"
            write_lines(path, [log_line("/notes/a")], mode="w")
            cursor = {"inode": path.stat().st_ino, "offset": path.stat().st_size}
            os.utime(path, ns=(self.BASE_NS, self.BASE_NS))
            self.rotate(path, "access.log.1", self.BASE_NS)
            write_lines(path, [log_line("/notes/b", status=403)], mode="w")
            os.utime(path, ns=(self.BASE_NS + 10 ** 9,) * 2)
            window = read_log_window(path, cursor, VAULTS)
            self.assertEqual(window["status"], "ok")
            self.assertEqual(window["counts"]["notes"]["auth"], 1)


# ------------------------------------------------------------------ 容量与活动采样

def couch_body(update_seq="1-abc", file_bytes=2 * GIB, active_bytes=GIB):
    return {"sizes": {"file": file_bytes, "active": active_bytes, "external": 1024},
            "doc_count": 42, "doc_del_count": 7, "update_seq": update_seq}


class SampleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn = open_state(Path(self._tmp.name) / "ops.db")
        self.addCleanup(self.conn.close)

    def rows(self, name="notes"):
        return self.conn.execute(
            "SELECT db_status, log_window_status, file_bytes, active_bytes, external_bytes, "
            "est_frag_bytes, doc_count, doc_del_count, update_seq_digest, last_seq_change_at, "
            "last_ok_req_at, win_ok_reqs, win_auth_err_reqs, win_server_err_reqs, "
            "win_server_err_unexpected, seq_baseline_at, win_server_err_expected "
            "FROM vault_samples WHERE db_name=? ORDER BY id", (name,)).fetchall()

    def test_same_sequence_does_not_advance_and_change_advances(self):
        log = {"status": "ok", "counts": {"notes": {"ok": 0, "auth": 0, "server": 0}}}
        first = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW, log=log)
        write_samples(self.conn, first, None)
        second = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 300, log=log)
        write_samples(self.conn, second, None)
        # 首次仅建立基线：不算序列推进
        self.assertIsNone(self.rows()[0][9])
        self.assertEqual(self.rows()[0][15], NOW)
        # 相同摘要不推进，基线保持首次观察时间
        self.assertIsNone(self.rows()[1][9])
        self.assertEqual(self.rows()[1][15], NOW)
        third = sample_vaults(self.conn, ["notes"], lambda name: couch_body("2-def"), NOW + 600, log=log)
        write_samples(self.conn, third, None)
        self.assertEqual(self.rows()[2][9], NOW + 600)  # 摘要变化才推进
        digest = self.rows()[2][8]
        expected = hashlib.sha256(json.dumps("2-def", sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(digest, expected)

    def test_long_silence_survives_failed_sample_and_identical_sequence(self):
        """连续静默 31 天 → 采集失败 → 相同序列恢复 → 仍不活跃 → 序列变化 → 恢复。"""
        log = {"status": "ok",
               "counts": {"notes": {"ok": 0, "auth": 0, "server": 0, "server_unexpected": 0}},
               "expected": {"notes": 0}}
        day = 86400
        t0 = NOW
        write_samples(self.conn,
                      sample_vaults(self.conn, ["notes"], lambda name: couch_body("1-abc"), t0, log=log),
                      None)

        def stopped(name):
            raise monitor.VaultStopped("停库")

        t1 = t0 + 31 * day
        write_samples(self.conn, sample_vaults(self.conn, ["notes"], stopped, t1, log=log), None)

        t2 = t1 + 300
        write_samples(self.conn,
                      sample_vaults(self.conn, ["notes"], lambda name: couch_body("1-abc"), t2, log=log),
                      None)
        with mock.patch.object(monitor, "ACTIVE_MONITOR_VAULTS", frozenset({"notes"})):
            states = {item["rule_id"]: item["state"] for item in build_status(self.conn, t2)["alerts"]}
        self.assertEqual(states["vault_inactive"], "firing")
        latest = self.rows()[-1]
        self.assertIsNone(latest[9], "相同摘要不得刷新序列变化时间")
        self.assertEqual(latest[15], t0, "基线仍是首次观察时间")

        t3 = t2 + 300
        write_samples(self.conn,
                      sample_vaults(self.conn, ["notes"], lambda name: couch_body("2-def"), t3, log=log),
                      None)
        with mock.patch.object(monitor, "ACTIVE_MONITOR_VAULTS", frozenset({"notes"})):
            states = {item["rule_id"]: item["state"] for item in build_status(self.conn, t3)["alerts"]}
        self.assertEqual(states["vault_inactive"], "healthy")
        self.assertEqual(self.rows()[-1][9], t3)

    def test_failure_does_not_lose_valid_sequence_baseline(self):
        """P2-1：停库/查询失败不得丢失对照依据，恢复后相同摘要不刷新变化时间。"""
        log = {"status": "ok", "counts": {"notes": {"ok": 0, "auth": 0, "server": 0}}}
        write_samples(self.conn, sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW,
                                               log=log), None)

        def stopped(name):
            raise monitor.VaultStopped("refused")

        write_samples(self.conn, sample_vaults(self.conn, ["notes"], stopped, NOW + 300, log=log), None)
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 600, log=log)
        self.assertIsNone(rows[0]["last_seq_change_at"])
        self.assertEqual(rows[0]["seq_baseline_at"], NOW)
        write_samples(self.conn, rows, None)
        self.assertIsNone(self.rows()[2][9])

    def test_auth_failure_keeps_previous_state(self):
        log = {"status": "ok", "counts": {"notes": {"ok": 1, "auth": 0, "server": 0}}}
        write_samples(self.conn, sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW, log=log), None)
        self.assertEqual(self.rows()[0][10], NOW)

        quiet = {"status": "ok", "counts": {"notes": {"ok": 0, "auth": 0, "server": 0}}}

        def deny(name):
            raise monitor.VaultAuthError("401")

        row = sample_vaults(self.conn, ["notes"], deny, NOW + 300, log=quiet)[0]
        self.assertEqual(row["db_status"], "error")
        self.assertIsNone(row["file_bytes"])
        self.assertIsNone(row["last_seq_change_at"])
        self.assertEqual(row["seq_baseline_at"], NOW)
        self.assertEqual(row["last_ok_req_at"], NOW)
        write_samples(self.conn, [row], None)
        self.assertEqual(self.rows()[1][0], "error")

    def test_stopped_and_unknown_statuses(self):
        def stopped(name):
            raise monitor.VaultStopped("refused")

        rows = sample_vaults(self.conn, ["notes"], stopped, NOW)
        self.assertEqual(rows[0]["db_status"], "stopped")
        rows = sample_vaults(self.conn, ["notes"], lambda name: None, NOW)
        self.assertEqual(rows[0]["db_status"], "unknown")

    def test_frag_is_clamped_and_ratio_unknown_when_empty(self):
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(file_bytes=10, active_bytes=99), NOW)
        self.assertEqual(rows[0]["est_frag_bytes"], 0)
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(file_bytes=0, active_bytes=0), NOW)
        self.assertEqual(rows[0]["est_frag_bytes"], 0)
        snapshot = base_snapshot()
        snapshot["vaults"]["notes"].update({"file_bytes": 0, "est_frag_bytes": 0})
        self.assertEqual(state_of(snapshot, "vault_frag_high", "notes"), "unknown")

    def test_missing_log_window_writes_null_not_zero(self):
        log = {"status": "unknown", "counts": None, "reason": "missing"}
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW, log=log)
        write_samples(self.conn, rows, None)
        row = self.rows()[0]
        self.assertEqual(row[1], "unknown")
        self.assertIsNone(row[11])
        self.assertIsNone(row[12])
        self.assertIsNone(row[13])
        self.assertEqual(row[0], "ok")  # 数据库指标保持独立

    def test_write_samples_is_single_transaction_and_host_row(self):
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW)
        host = {"sampled_at": NOW, "couchdb_up": 1, "caddy_up": 1, "cert_days_left": 20,
                "disk_used_pct": 55.0, "disk_free_bytes": 5, "mem_avail_bytes": 6, "swap_used_bytes": 0}
        write_samples(self.conn, rows, host)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vault_samples").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT cert_days_left FROM host_samples").fetchone()[0], 20)
        # P1-3：单项缺测不再丢弃整行，缺测项写 NULL，绝不伪造 0 或沿用上一轮值
        write_samples(self.conn, [], dict(host, sampled_at=NOW + 300, disk_used_pct=None,
                                          couchdb_up=None))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 2)
        latest = self.conn.execute(
            "SELECT couchdb_up, disk_used_pct, caddy_up FROM host_samples "
            "ORDER BY sampled_at DESC LIMIT 1").fetchone()
        self.assertEqual(latest, (None, None, 1))

    def test_rollup_and_retention(self):
        day = "2026-12-01"
        start = calendar.timegm(time.strptime(day + " 00:00:00", "%Y-%m-%d %H:%M:%S"))
        for offset, ok in ((100, 2), (200, 3)):
            log = {"status": "ok", "counts": {"notes": {"ok": ok, "auth": 1, "server": 0}}}
            rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), start + offset, log=log)
            write_samples(self.conn, rows, None)
        self.assertEqual(rollup_day(self.conn, day, now=start + 400), 0)  # 未结束的自然日不聚合
        self.assertEqual(rollup_day(self.conn, day, now=start + 86400), 1)
        row = self.conn.execute(
            "SELECT max_file_bytes, end_doc_count, total_ok_reqs, total_auth_err_reqs "
            "FROM vault_daily_rollup WHERE day=? AND db_name='notes'", (day,)).fetchone()
        self.assertEqual(row, (2 * GIB, 42, 5, 2))
        apply_retention(self.conn, start + 86400 + 40 * 86400)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vault_samples").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vault_daily_rollup").fetchone()[0], 1)


class CursorPersistenceTests(unittest.TestCase):
    """任务 5.3：采样与日志游标同事务落库（system_kv caddy_log_inode / caddy_log_offset）。"""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db_path = self.base / "ops.db"
        self.log_path = self.base / "access.log"
        self.conn = open_state(self.db_path)
        self.addCleanup(self.conn.close)

    def collect(self, conn, now):
        window = read_log_window(self.log_path, load_log_cursor(conn), VAULTS)
        rows = sample_vaults(conn, ["notes"], lambda name: couch_body(), now, log=window)
        write_samples(conn, rows, None, log_cursor=window["cursor"])
        return window

    def samples(self, conn):
        return conn.execute(
            "SELECT log_window_status, win_ok_reqs, win_auth_err_reqs, win_server_err_reqs, "
            "win_server_err_unexpected FROM vault_samples ORDER BY id").fetchall()

    def test_cursor_survives_reopen_without_double_or_missing_counts(self):
        write_lines(self.log_path, [log_line("/notes/a"), log_line("/notes/a", status=500)], mode="w")
        first = self.collect(self.conn, NOW)
        self.assertEqual(first["status"], "unknown")          # 首次无参照
        self.assertEqual(load_log_cursor(self.conn),
                         {"inode": self.log_path.stat().st_ino,
                          "offset": self.log_path.stat().st_size})
        self.conn.close()

        # 重开数据库继续采集：既有历史不重复计入
        self.conn = open_state(self.db_path)
        self.addCleanup(self.conn.close)
        write_lines(self.log_path, [log_line("/notes/b"), log_line("/notes/c", status=403)])
        second = self.collect(self.conn, NOW + 300)
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["counts"]["notes"],
                         {"ok": 1, "auth": 1, "server": 0, "server_unexpected": 0})
        self.conn.close()

        # 再次重开：无新增内容时计零
        self.conn = open_state(self.db_path)
        self.addCleanup(self.conn.close)
        third = self.collect(self.conn, NOW + 600)
        self.assertEqual(third["status"], "ok")
        self.assertEqual(third["counts"]["notes"], dict(ZERO))
        self.assertEqual(self.samples(self.conn), [
            ("unknown", None, None, None, None),
            ("ok", 1, 1, 0, 0),
            ("ok", 0, 0, 0, 0),
        ])

    def test_failed_transaction_keeps_samples_and_cursor(self):
        write_lines(self.log_path, [log_line("/notes/a")], mode="w")
        first = self.collect(self.conn, NOW)
        before_samples = self.samples(self.conn)
        before_cursor = load_log_cursor(self.conn)

        write_lines(self.log_path, [log_line("/notes/b", status=500)])
        window = read_log_window(self.log_path, before_cursor, VAULTS)
        self.assertEqual(window["status"], "ok")
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 300, log=window)
        broken = dict(rows[0], db_name=None)  # NOT NULL 违例：事务中途失败
        with self.assertRaises(sqlite3.IntegrityError):
            write_samples(self.conn, [rows[0], broken], None, log_cursor=window["cursor"])

        # 样本与游标都不前进
        self.assertEqual(self.samples(self.conn), before_samples)
        self.assertEqual(load_log_cursor(self.conn), before_cursor)

        # 重跑同一窗口：不重复、不漏计
        rerun = read_log_window(self.log_path, load_log_cursor(self.conn), VAULTS)
        self.assertEqual(rerun["counts"]["notes"],
                         {"ok": 0, "auth": 0, "server": 1, "server_unexpected": 1})
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 300, log=rerun)
        write_samples(self.conn, rows, None, log_cursor=rerun["cursor"])
        self.assertEqual(self.samples(self.conn), before_samples + [("ok", 0, 0, 1, 1)])
        self.assertEqual(load_log_cursor(self.conn), rerun["cursor"])
        # 落库后不再重复
        again = read_log_window(self.log_path, load_log_cursor(self.conn), VAULTS)
        self.assertEqual(again["counts"]["notes"], dict(ZERO))

    def test_unknown_window_still_stores_cursor(self):
        write_lines(self.log_path, [log_line("/notes/a")], mode="w")
        window = self.collect(self.conn, NOW)
        self.assertEqual(window["status"], "unknown")
        stored = load_log_cursor(self.conn)
        self.assertEqual(stored, {"inode": self.log_path.stat().st_ino,
                                  "offset": self.log_path.stat().st_size})
        # 坏行窗口同样落库游标，避免永久卡在 unknown
        write_lines(self.log_path, ["{broken"])
        bad = self.collect(self.conn, NOW + 300)
        self.assertEqual(bad["status"], "unknown")
        self.assertEqual(bad["reason"], "unparsable")
        self.assertEqual(load_log_cursor(self.conn), {"inode": self.log_path.stat().st_ino,
                                                      "offset": self.log_path.stat().st_size})
        write_lines(self.log_path, [log_line("/notes/b")])
        good = self.collect(self.conn, NOW + 600)
        self.assertEqual(good["status"], "ok")
        self.assertEqual(good["counts"]["notes"]["ok"], 1)

    def test_cursor_is_written_with_samples_in_one_transaction(self):
        write_lines(self.log_path, [log_line("/notes/a")], mode="w")
        window = read_log_window(self.log_path, {}, VAULTS)
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW, log=window)
        broken = dict(rows[0], db_name=None)
        with self.assertRaises(sqlite3.IntegrityError):
            write_samples(self.conn, [broken], None, log_cursor=window["cursor"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vault_samples").fetchone()[0], 0)
        self.assertEqual(load_log_cursor(self.conn), {"inode": None, "offset": None})


class HostMetricTests(unittest.TestCase):
    def test_missing_inputs_are_none(self):
        with TemporaryDirectory() as tmp:
            metrics = host_metrics(disk_path=Path(tmp) / "nope", meminfo_path=Path(tmp) / "nope",
                                   cert_days_left=None, couchdb_up=None, caddy_up=None)
            self.assertIsNone(metrics["disk_used_pct"])
            self.assertIsNone(metrics["disk_free_bytes"])
            self.assertIsNone(metrics["mem_avail_bytes"])
            self.assertIsNone(metrics["swap_used_bytes"])
            self.assertIsNone(metrics["cert_days_left"])

    def test_disk_and_meminfo_are_read(self):
        with TemporaryDirectory() as tmp:
            meminfo = Path(tmp) / "meminfo"
            meminfo.write_text("MemTotal: 1000 kB\nMemAvailable: 500 kB\n"
                               "SwapTotal: 200 kB\nSwapFree: 150 kB\n", encoding="utf-8")
            metrics = host_metrics(disk_path=tmp, meminfo_path=meminfo, cert_days_left=13,
                                   couchdb_up=True, caddy_up=False)
            self.assertEqual(metrics["mem_avail_bytes"], 500 * 1024)
            self.assertEqual(metrics["swap_used_bytes"], 50 * 1024)
            self.assertEqual(metrics["cert_days_left"], 13)
            self.assertIs(metrics["couchdb_up"], True)
            self.assertIs(metrics["caddy_up"], False)
            self.assertGreater(metrics["disk_used_pct"], 0.0)


# ------------------------------------------------------------------ 14 条告警规则

def cases():
    base = base_snapshot()
    return {
        "caddy_down": [
            (merge(base, {"host": {"caddy_up": False}}), "firing"),
            (merge(base, {"host": {"caddy_up": False},
                          "maintenance": {"stop_mode": "manual_stop"}}), "firing"),
            (merge(base, {"host": {"caddy_up": False},
                          "maintenance": {"active_job": "backup", "job_deadline_at": NOW + 60}}),
             "firing"),
            (merge(base, {"host": {"caddy_up": False},
                          "maintenance": {"stop_mode": "manual_stop_all"}}), "suppressed"),
            (merge(base, {"host": {"caddy_up": True}}), "healthy"),
            (merge(base, {"host": {"caddy_up": None}}), "unknown"),
        ],
        "couchdb_down": [
            (merge(base, {"host": {"couchdb_up": False}}), "firing"),
            (merge(base, {"host": {"couchdb_up": False},
                          "maintenance": {"stop_mode": "manual_stop"}}), "suppressed"),
            (merge(base, {"host": {"couchdb_up": False},
                          "maintenance": {"active_job": "backup", "job_deadline_at": NOW + 60}}),
             "suppressed"),
            # P2-5：截止时间缺失或非法时不得抑制，否则会形成无限期抑制
            (merge(base, {"host": {"couchdb_up": False},
                          "maintenance": {"active_job": "backup", "job_deadline_at": None}}),
             "firing"),
            (merge(base, {"host": {"couchdb_up": False},
                          "maintenance": {"active_job": "backup", "job_deadline_at": 0}}),
             "firing"),
            (merge(base, {"host": {"couchdb_up": False},
                          "maintenance": {"active_job": "backup", "job_deadline_at": NOW - 1}}),
             "firing"),
            (merge(base, {"host": {"couchdb_up": True}}), "healthy"),
            (merge(base, {"host": {"couchdb_up": None}}), "unknown"),
        ],
        "backup_aborted": [
            (merge(base, {"maintenance": {"residual_job": "backup"}}), "firing"),
            (merge(base, {"maintenance": {"residual_job": "none"}}), "healthy"),
            (merge(base, {"maintenance": {"residual_job": None}}), "unknown"),
        ],
        "backup_window_exceeded": [
            (merge(base, {"maintenance": {"active_job": "backup", "job_deadline_at": NOW - 1}}),
             "firing"),
            (merge(base, {"maintenance": {"active_job": "backup", "job_deadline_at": NOW + 1}}),
             "healthy"),
            # 截止时间缺失/非法：无法证明窗口合法，按超时告警（不得 unknown 静默）
            (merge(base, {"maintenance": {"active_job": "backup", "job_deadline_at": None}}),
             "firing"),
            (merge(base, {"maintenance": {"active_job": "backup", "job_deadline_at": 0}}),
             "firing"),
            (merge(base, {"maintenance": {"active_job": "none"}, "host": {"couchdb_up": True}}),
             "healthy"),
        ],
        "backup_failed": [
            (merge(base, {"backup": {"latest": {"finished_at": NOW - 60, "is_complete": 0,
                                                "restic_exit_code": 3, "snapshot_id": None}}}),
             "firing"),
            (merge(base, {"backup": {"latest": {"finished_at": NOW - 60, "is_complete": 1,
                                                "restic_exit_code": 0, "snapshot_id": "b" * 64}}}),
             "healthy"),
            (merge(base, {"backup": {"latest": None}}), "unknown"),
        ],
        "backup_stale_26h": [
            # 启用且未挂起：最近完整成功超过 93,600 秒即触发，即便末次退出码为 0
            (merge(base, {"backup": {"schedule_enabled": "1", "paused": "0",
                                     "last_complete_at": NOW - 93601,
                                     "latest": {"finished_at": NOW - 93601, "is_complete": 1,
                                                "restic_exit_code": 0, "snapshot_id": "c" * 64}}}),
             "firing"),
            (merge(base, {"backup": {"schedule_enabled": "1", "paused": "0",
                                     "last_complete_at": NOW - 93600}}), "healthy"),
            (merge(base, {"backup": {"schedule_enabled": "1", "paused": "1",
                                     "last_complete_at": NOW - 200000}}), "suppressed"),
            (merge(base, {"backup": {"schedule_enabled": "1", "paused": "0",
                                     "last_complete_at": None}}), "unknown"),
            (merge(base, {"backup": {"schedule_enabled": "0", "last_complete_at": NOW - 200000}}),
             "healthy"),
        ],
        "disk_crit_85": [
            (merge(base, {"host": {"disk_used_pct": 85.0}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 86.5}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 83.0},
                          "active_alerts": {"disk_crit_85|disk": True}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 81.9},
                          "active_alerts": {"disk_crit_85|disk": True}}), "healthy"),
            (merge(base, {"host": {"disk_used_pct": 83.0}}), "healthy"),
            (merge(base, {"host": {"disk_used_pct": None}}), "unknown"),
            # 维护期间继续检查
            (merge(base, {"host": {"disk_used_pct": 90.0},
                          "maintenance": {"stop_mode": "manual_stop", "active_job": "backup"}}),
             "firing"),
        ],
        "disk_warn_70": [
            (merge(base, {"host": {"disk_used_pct": 70.0}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 84.9}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 85.0}}), "suppressed"),
            (merge(base, {"host": {"disk_used_pct": 69.0},
                          "active_alerts": {"disk_warn_70|disk": True}}), "firing"),
            (merge(base, {"host": {"disk_used_pct": 67.9},
                          "active_alerts": {"disk_warn_70|disk": True}}), "healthy"),
            (merge(base, {"host": {"disk_used_pct": 69.0}}), "healthy"),
            (merge(base, {"host": {"disk_used_pct": None}}), "unknown"),
        ],
        "cos_dedup_warn_40g": [
            (merge(base, {"cos": {"ref_dedup_bytes": 40 * GIB, "stale": "0"}}), "firing"),
            (merge(base, {"cos": {"ref_dedup_bytes": 39 * GIB, "stale": "1"},
                          "active_alerts": {"cos_dedup_warn_40g|cos": True}}), "firing"),
            (merge(base, {"cos": {"ref_dedup_bytes": 37 * GIB, "stale": "0"}}), "healthy"),
            (merge(base, {"cos": {"ref_dedup_bytes": 37 * GIB, "stale": "1"}}), "unknown"),
            (merge(base, {"cos": {"ref_dedup_bytes": None, "stale": None}}), "unknown"),
        ],
        "cert_expiring_14d": [
            (merge(base, {"host": {"cert_days_left": 13}}), "firing"),
            (merge(base, {"host": {"cert_days_left": 14}}), "healthy"),
            (merge(base, {"host": {"cert_days_left": None}}), "unknown"),
            (merge(base, {"host": {"cert_days_left": 5},
                          "maintenance": {"stop_mode": "manual_stop_all"}}), "suppressed"),
        ],
        "vault_5xx": [
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 2,
                                               "win_server_err_unexpected": 2,
                                               "win_server_err_expected": 0}}}), "firing"),
            # 全部 5xx 已确认发生在维护区间内：抑制（与采集时刻的维护状态无关）
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 2,
                                               "win_server_err_unexpected": 0,
                                               "win_server_err_expected": 2}},
                          "maintenance": {"active_job": "backup"}}), "suppressed"),
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 2,
                                               "win_server_err_unexpected": 0,
                                               "win_server_err_expected": 2}},
                          "maintenance": {"stop_mode": "manual_stop"}}), "suppressed"),
            # 采集时维护已结束，但请求确认发生在维护中：仍抑制
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 2,
                                               "win_server_err_unexpected": 0,
                                               "win_server_err_expected": 2}}}), "suppressed"),
            # 采集时正在备份，但请求发生在维护之前：告警
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 2,
                                               "win_server_err_unexpected": 2,
                                               "win_server_err_expected": 0}},
                          "maintenance": {"active_job": "backup"}}), "firing"),
            # 维护期只有预期 502/503 受抑制，其他 5xx 仍告警
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 3,
                                               "win_server_err_unexpected": 1,
                                               "win_server_err_expected": 2}},
                          "maintenance": {"active_job": "backup"}}), "firing"),
            # 缺 expected 计数：无法证明属于预期停库，必须告警
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 1,
                                               "win_server_err_unexpected": 0}},
                          "maintenance": {"stop_mode": "manual_stop"}}), "firing"),
            # 维护期窗口内没有任何 5xx：可解除
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 0,
                                               "win_server_err_unexpected": 0,
                                               "win_server_err_expected": 0}},
                          "maintenance": {"active_job": "backup"}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"win_server_err_reqs": 0,
                                               "win_server_err_unexpected": 0,
                                               "win_server_err_expected": 0}}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"log_window_status": "unknown",
                                               "win_server_err_reqs": None,
                                               "win_server_err_unexpected": None}}}), "unknown"),
            (merge(base, {"vaults": {"notes": {"log_window_status": "unknown",
                                               "win_server_err_reqs": None,
                                               "win_server_err_unexpected": None}},
                          "maintenance": {"active_job": "backup"}}), "unknown"),
        ],
        "vault_auth_err_spike": [
            (merge(base, {"vaults": {"notes": {"auth_err_15m": 10, "auth_window_ok": True}}}),
             "firing"),
            (merge(base, {"vaults": {"notes": {"auth_err_15m": 9, "auth_window_ok": True}}}),
             "healthy"),
            (merge(base, {"vaults": {"notes": {"auth_err_15m": 0, "auth_window_ok": True}}}),
             "healthy"),
            (merge(base, {"vaults": {"notes": {"auth_err_15m": 10, "auth_window_ok": False}}}),
             "unknown"),
            (merge(base, {"vaults": {"notes": {"auth_err_15m": 4, "auth_window_ok": True}},
                          "active_alerts": {"vault_auth_err_spike|notes": True}}), "firing"),
        ],
        "vault_frag_high": [
            (merge(base, {"vaults": {"notes": {"est_frag_bytes": 512 * MIB,
                                               "file_bytes": GIB}}}), "firing"),
            (merge(base, {"vaults": {"notes": {"est_frag_bytes": 512 * MIB,
                                               "file_bytes": 4 * GIB}}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"est_frag_bytes": 511 * MIB,
                                               "file_bytes": GIB}}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"est_frag_bytes": 512 * MIB, "file_bytes": 0}}}),
             "unknown"),
            (merge(base, {"vaults": {"notes": {"db_status": "stopped", "est_frag_bytes": None,
                                               "file_bytes": None}}}), "unknown"),
        ],
        "vault_inactive": [
            (merge(base, {"vaults": {"notes": {"active_monitor": True, "last_ok_req_at": None,
                                               "last_seq_change_at": NOW - 40 * 86400,
                                               "seq_baseline_at": None}}}), "firing"),
            (merge(base, {"vaults": {"notes": {"active_monitor": True, "last_ok_req_at": NOW - 100,
                                               "last_seq_change_at": NOW - 100,
                                               "seq_baseline_at": None}}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"active_monitor": True, "last_ok_req_at": None,
                                               "last_seq_change_at": None,
                                               "seq_baseline_at": None}}}), "unknown"),
            # 仅建立过基线、序列从未推进：按首次观察时间判断超期，避免永远无法触发
            (merge(base, {"vaults": {"notes": {"active_monitor": True, "last_ok_req_at": None,
                                               "last_seq_change_at": None,
                                               "seq_baseline_at": NOW - 40 * 86400}}}), "firing"),
            (merge(base, {"vaults": {"notes": {"active_monitor": True, "last_ok_req_at": None,
                                               "last_seq_change_at": None,
                                               "seq_baseline_at": NOW - 100}}}), "healthy"),
            (merge(base, {"vaults": {"notes": {"active_monitor": True,
                                               "last_seq_change_at": NOW - 40 * 86400,
                                               "seq_baseline_at": None}},
                          "maintenance": {"stop_mode": "manual_stop"}}), "suppressed"),
            (merge(base, {"vaults": {"notes": {"active_monitor": False,
                                               "last_seq_change_at": NOW - 40 * 86400,
                                               "seq_baseline_at": None}}}), None),
        ],
    }


class AlertRuleTests(unittest.TestCase):
    def test_matrix_has_fourteen_rules(self):
        self.assertEqual(len(RULES), 14)
        self.assertEqual({rule["rule_id"] for rule in RULES}, set(cases()))
        for rule in RULES:
            self.assertIn(rule["severity"], ("CRITICAL", "WARNING"))
            self.assertTrue(rule["trigger"] and rule["suppress"] and rule["recover"])

    def test_every_rule_case(self):
        table = cases()
        for rule in RULES:
            rule_id = rule["rule_id"]
            for index, (snapshot, expected) in enumerate(table[rule_id]):
                with self.subTest(rule_id=rule_id, case=index, expected=expected):
                    target = "notes" if rule["target"] == "<db>" else None
                    self.assertEqual(state_of(snapshot, rule_id, target), expected)

    def test_per_vault_targets_are_independent(self):
        snapshot = base_snapshot()
        snapshot["vaults"]["notes-work"] = healthy_vault(name="notes-work")
        snapshot["vaults"]["notes"]["win_server_err_reqs"] = 5
        snapshot["vaults"]["notes"]["win_server_err_unexpected"] = 5
        results = {(item["rule_id"], item["target"]): item["state"] for item in evaluate(snapshot, NOW)}
        self.assertEqual(results[("vault_5xx", "notes")], "firing")
        self.assertEqual(results[("vault_5xx", "notes-work")], "healthy")

    def test_sqlite_integer_health_values_are_truthy(self):
        """任务 6.2：真实 SQLite 读出的 1/0 整数按真值处理，缺测 None 仍为 unknown。"""
        snapshot = base_snapshot()
        snapshot["host"]["couchdb_up"] = 1
        snapshot["host"]["caddy_up"] = 1
        self.assertEqual(state_of(snapshot, "backup_window_exceeded", "backup"), "healthy")
        self.assertEqual(state_of(snapshot, "couchdb_down", "couchdb"), "healthy")
        self.assertEqual(state_of(snapshot, "caddy_down", "caddy"), "healthy")
        snapshot["host"]["couchdb_up"] = 0
        snapshot["host"]["caddy_up"] = 0
        self.assertEqual(state_of(snapshot, "couchdb_down", "couchdb"), "firing")
        self.assertEqual(state_of(snapshot, "caddy_down", "caddy"), "firing")
        snapshot["host"]["couchdb_up"] = None
        self.assertEqual(state_of(snapshot, "backup_window_exceeded", "backup"), "unknown")
        self.assertEqual(state_of(snapshot, "couchdb_down", "couchdb"), "unknown")

    def test_inactive_days_threshold_comes_from_module(self):
        snapshot = base_snapshot()
        snapshot["vaults"]["notes"].update({"active_monitor": True, "last_ok_req_at": None,
                                            "last_seq_change_at": NOW - 8 * 86400,
                                            "seq_baseline_at": None})
        with mock.patch.object(monitor, "INACTIVE_DAYS", 7):
            self.assertEqual(state_of(snapshot, "vault_inactive", "notes"), "firing")
        with mock.patch.object(monitor, "INACTIVE_DAYS", 30):
            self.assertEqual(state_of(snapshot, "vault_inactive", "notes"), "healthy")

    def test_healthy_snapshot_has_no_firing(self):
        for item in evaluate(base_snapshot(), NOW):
            self.assertIn(item["state"], ("healthy", "unknown", "suppressed"), item)


# ------------------------------------------------------------------ 状态机、冷却与去重

class AlertStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn = open_state(Path(self._tmp.name) / "ops.db")
        self.addCleanup(self.conn.close)

    def states(self):
        return {row[0]: row[1:] for row in self.conn.execute(
            "SELECT alert_key, is_active, first_triggered_at, last_notified_at, last_summary "
            "FROM alert_states")}

    def result(self, state, rule_id="disk_crit_85", target="disk", severity="CRITICAL"):
        return {"rule_id": rule_id, "target": target, "severity": severity, "state": state}

    def test_unknown_never_resolves(self):
        pending = apply_alert_states(self.conn, [self.result("firing")], NOW)
        self.assertEqual([item["action"] for item in pending], ["ALERT"])
        pending = apply_alert_states(self.conn, [self.result("unknown")], NOW + 60)
        self.assertEqual(pending, [])
        row = self.states()["disk_crit_85|disk"]
        self.assertEqual(row[0], 1)          # 仍激活
        self.assertEqual(row[1], NOW)        # 首次触发时间保留
        pending = apply_alert_states(self.conn, [self.result("healthy")], NOW + 120)
        self.assertEqual([item["action"] for item in pending], ["RESOLVED"])
        # RESOLVED 未成功投递前保持激活标记
        self.assertEqual(self.states()["disk_crit_85|disk"][0], 1)
        record_notification(self.conn, pending[0]["alert_key"], True, NOW + 121,
                            action=pending[0]["action"])
        self.assertEqual(self.states()["disk_crit_85|disk"][0], 0)

    def test_suppressed_keeps_active_without_resolving(self):
        apply_alert_states(self.conn, [self.result("firing")], NOW)
        pending = apply_alert_states(self.conn, [self.result("suppressed")], NOW + 60)
        self.assertEqual(pending, [])
        self.assertEqual(self.states()["disk_crit_85|disk"][0], 1)

    def test_cooldown_dedupes_and_only_success_advances_it(self):
        pending = apply_alert_states(self.conn, [self.result("firing")], NOW)
        self.assertEqual(len(pending), 1)
        key = pending[0]["alert_key"]
        # 投递失败：保留待通知状态，不推进 last_notified_at
        record_notification(self.conn, key, False, NOW + 1, "network")
        self.assertEqual(self.states()[key][3], "deliver_failed:network")
        self.assertIsNone(self.states()[key][2])
        again = apply_alert_states(self.conn, [self.result("firing")], NOW + 2)
        self.assertEqual([item["action"] for item in again], ["ALERT"])  # 失败后仍可重试
        record_notification(self.conn, key, True, NOW + 3)
        self.assertEqual(self.states()[key][2], NOW + 3)
        cooled = apply_alert_states(self.conn, [self.result("firing")], NOW + 3 + 3599)
        self.assertEqual(cooled, [])
        elapsed = apply_alert_states(self.conn, [self.result("firing")], NOW + 3 + 3600)
        self.assertEqual([item["action"] for item in elapsed], ["ALERT"])

    def test_resolved_retries_until_delivered_then_stops(self):
        """任务 6.1：RESOLVED 投递失败后下一轮重试，成功后不再重复发送。"""
        apply_alert_states(self.conn, [self.result("firing")], NOW)
        pending = apply_alert_states(self.conn, [self.result("healthy")], NOW + 10)
        self.assertEqual([item["action"] for item in pending], ["RESOLVED"])
        key = pending[0]["alert_key"]
        self.assertEqual(self.states()[key][0], 1)          # 未投递成功前保持激活
        record_notification(self.conn, key, False, NOW + 11, "network",
                            action=pending[0]["action"])
        self.assertEqual(self.states()[key][0], 1)
        self.assertEqual(self.states()[key][3], "deliver_failed:network")
        # 下一轮仍重试 RESOLVED
        retry = apply_alert_states(self.conn, [self.result("healthy")], NOW + 20)
        self.assertEqual([item["action"] for item in retry], ["RESOLVED"])
        record_notification(self.conn, key, True, NOW + 21, action=retry[0]["action"])
        self.assertEqual(self.states()[key][0], 0)
        # 成功后不再重复发送
        self.assertEqual(apply_alert_states(self.conn, [self.result("healthy")], NOW + 30), [])

    def test_resolved_only_once(self):
        apply_alert_states(self.conn, [self.result("firing")], NOW)
        pending = apply_alert_states(self.conn, [self.result("healthy")], NOW + 10)
        self.assertEqual(len(pending), 1)
        record_notification(self.conn, pending[0]["alert_key"], True, NOW + 11,
                            action=pending[0]["action"])
        self.assertEqual(apply_alert_states(self.conn, [self.result("healthy")], NOW + 20), [])

    def test_recurrence_first_alert_is_not_blocked_by_previous_resolved_cooldown(self):
        """故障 → 恢复 → 再次故障 → 首次投递失败 → 下一轮重试成功 → 持续冷却 → 再次恢复。"""
        firing = self.result("firing", "caddy_down", "caddy", "CRITICAL")
        healthy = self.result("healthy", "caddy_down", "caddy", "CRITICAL")

        # 10:00 故障，ALERT 成功
        pending = apply_alert_states(self.conn, [firing], NOW)
        self.assertEqual([item["action"] for item in pending], ["ALERT"])
        key = pending[0]["alert_key"]
        record_notification(self.conn, key, True, NOW + 1, action="ALERT")

        # 10:05 恢复，RESOLVED 成功
        pending = apply_alert_states(self.conn, [healthy], NOW + 300)
        self.assertEqual([item["action"] for item in pending], ["RESOLVED"])
        record_notification(self.conn, key, True, NOW + 301, action=pending[0]["action"])
        self.assertEqual(self.states()[key][0], 0)

        # 10:10 再次故障：首次通知不受上一轮恢复通知冷却影响；本次投递失败
        pending = apply_alert_states(self.conn, [firing], NOW + 600)
        self.assertEqual([item["action"] for item in pending], ["ALERT"])
        record_notification(self.conn, key, False, NOW + 601, "network", action="ALERT")

        # 10:15 故障持续：投递失败后下一轮正常采集允许重试
        pending = apply_alert_states(self.conn, [firing], NOW + 900)
        self.assertEqual([item["action"] for item in pending], ["ALERT"])
        record_notification(self.conn, key, True, NOW + 901, action="ALERT")

        # 持续故障进入冷却，冷却结束后才再次通知
        self.assertEqual(apply_alert_states(self.conn, [firing], NOW + 901 + 3599), [])
        self.assertEqual([item["action"] for item in
                          apply_alert_states(self.conn, [firing], NOW + 901 + 3600)], ["ALERT"])

        # 再次恢复
        pending = apply_alert_states(self.conn, [healthy], NOW + 901 + 3700)
        self.assertEqual([item["action"] for item in pending], ["RESOLVED"])
        record_notification(self.conn, key, True, NOW + 901 + 3701, action=pending[0]["action"])
        self.assertEqual(self.states()[key][0], 0)

    def test_failed_alert_delivery_keeps_active_and_retries(self):
        pending = apply_alert_states(self.conn, [self.result("firing")], NOW)
        record_notification(self.conn, pending[0]["alert_key"], False, NOW + 1, "http_status",
                            action=pending[0]["action"])
        self.assertEqual(self.states()[pending[0]["alert_key"]][0], 1)
        again = apply_alert_states(self.conn, [self.result("firing")], NOW + 2)
        self.assertEqual([item["action"] for item in again], ["ALERT"])


# ------------------------------------------------------------------ 静态发布与只读查询

class RealStateSnapshotTests(unittest.TestCase):
    """任务 6.2 / 6.3：从真实临时 SQLite 构造快照，验证整数健康值与 5xx 分类。"""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "ops.db"
        self.conn = open_state(self.db_path)
        self.addCleanup(self.conn.close)

    def host_row(self, couchdb_up=1, caddy_up=1, at=NOW):
        return {"sampled_at": at, "couchdb_up": couchdb_up, "caddy_up": caddy_up,
                "cert_days_left": 30, "disk_used_pct": 40.0, "disk_free_bytes": 5,
                "mem_avail_bytes": 6, "swap_used_bytes": 0}

    def maintenance(self, stop_mode="none", active_job="none", deadline=None):
        with self.conn:
            self.conn.execute(
                "UPDATE maintenance_state SET stop_mode=?, active_job=?, job_deadline_at=?, "
                "updated_at=? WHERE id=1", (stop_mode, active_job, deadline, NOW))

    def backup_run(self, finished_at=NOW - 3600, is_complete=1):
        with self.conn:
            self.conn.execute(
                "INSERT INTO backup_runs(started_at, finished_at, is_complete, restic_exit_code, "
                "snapshot_id) VALUES(?,?,?,0,?)",
                (finished_at - 600, finished_at, is_complete, "a" * 64))

    def states(self, status):
        return {(item["rule_id"], item["target"]): item["state"] for item in status["alerts"]}

    def test_backup_window_exceeded_resolves_from_real_sqlite(self):
        self.maintenance()
        self.backup_run()
        write_samples(self.conn, [], self.host_row(couchdb_up=1))
        status = build_status(self.conn, NOW)
        self.assertEqual(self.states(status)[("backup_window_exceeded", "backup")], "healthy")
        self.assertEqual(self.states(status)[("couchdb_down", "couchdb")], "healthy")
        self.assertEqual(self.states(status)[("caddy_down", "caddy")], "healthy")

    def test_backup_window_exceeded_firing_and_unknown_from_real_sqlite(self):
        self.maintenance(active_job="backup", deadline=NOW - 1)
        self.backup_run()
        write_samples(self.conn, [], self.host_row(couchdb_up=1))
        status = build_status(self.conn, NOW)
        self.assertEqual(self.states(status)[("backup_window_exceeded", "backup")], "firing")

        # 缺测：没有任何 host_samples 行 → unknown
        empty = open_state(Path(self._tmp.name) / "empty.db")
        self.addCleanup(empty.close)
        self.maintenance_on(empty)
        empty_status = build_status(empty, NOW)
        self.assertEqual(self.states(empty_status)[("backup_window_exceeded", "backup")], "unknown")

    def maintenance_on(self, conn, stop_mode="none", active_job="none", deadline=None):
        with conn:
            conn.execute("UPDATE maintenance_state SET stop_mode=?, active_job=?, "
                         "job_deadline_at=?, updated_at=? WHERE id=1",
                         (stop_mode, active_job, deadline, NOW))

    def test_maintenance_5xx_classification_from_real_sqlite(self):
        def log(server, unexpected, expected):
            return {"status": "ok",
                    "counts": {"notes": {"ok": 0, "auth": 0, "server": server,
                                         "server_unexpected": unexpected}},
                    "expected": {"notes": expected}}

        # 维护中：全部 5xx 已确认发生在维护区间内 → 抑制
        self.maintenance(active_job="backup")
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW,
                             log=log(2, 0, 2))
        write_samples(self.conn, rows, self.host_row())
        status = build_status(self.conn, NOW)
        self.assertEqual(self.states(status)[("vault_5xx", "notes")], "suppressed")
        self.assertEqual(status["vaults"]["notes"]["win_server_err_reqs"], 2)
        self.assertEqual(status["vaults"]["notes"]["win_server_err_unexpected"], 0)
        self.assertEqual(status["vaults"]["notes"]["win_server_err_expected"], 2)

        # 维护中但存在非预期 5xx → 告警
        self.maintenance(active_job="backup")
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 300,
                             log=log(3, 1, 2))
        write_samples(self.conn, rows, self.host_row(at=NOW + 300))
        status = build_status(self.conn, NOW + 300)
        self.assertEqual(self.states(status)[("vault_5xx", "notes")], "firing")

        # 采集时维护已结束，但请求确认发生在维护中 → 仍抑制（按事件时间判定）
        self.maintenance()
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 600,
                             log=log(2, 0, 2))
        write_samples(self.conn, rows, self.host_row(at=NOW + 600))
        status = build_status(self.conn, NOW + 600)
        self.assertEqual(self.states(status)[("vault_5xx", "notes")], "suppressed")

        # 正常运行期间发生的 502/503 → 告警（不因后续进入维护而抑制）
        self.maintenance()
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 900,
                             log=log(2, 2, 0))
        write_samples(self.conn, rows, self.host_row(at=NOW + 900))
        status = build_status(self.conn, NOW + 900)
        self.assertEqual(self.states(status)[("vault_5xx", "notes")], "firing")

        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW + 1200,
                             log=log(0, 0, 0))
        write_samples(self.conn, rows, self.host_row(at=NOW + 1200))
        status = build_status(self.conn, NOW + 1200)
        self.assertEqual(self.states(status)[("vault_5xx", "notes")], "healthy")

    def test_partial_host_sample_still_alerts_on_valid_metrics(self):
        """P1-3 反例：CouchDB 缺测时，Caddy 故障与磁盘紧急告警必须同时触发。"""
        self.maintenance()
        self.backup_run()
        write_samples(self.conn, [], self.host_row(couchdb_up=1, caddy_up=1, at=NOW - 300))
        current = self.host_row(couchdb_up=None, caddy_up=0, at=NOW)
        current["disk_used_pct"] = 89.0
        write_samples(self.conn, [], current)

        status = build_status(self.conn, NOW)
        states = self.states(status)
        self.assertEqual(states[("caddy_down", "caddy")], "firing")
        self.assertEqual(states[("disk_crit_85", "disk")], "firing")
        self.assertEqual(states[("couchdb_down", "couchdb")], "unknown")
        self.assertIsNone(status["host"]["couchdb_up"], "缺测项不得用历史健康值冒充")
        self.assertEqual(status["host"]["sampled_at"], NOW, "快照时间必须是本轮采样时间")
        self.assertEqual(status["host"]["caddy_up"], 0)

    def test_all_metrics_missing_is_never_reported_healthy(self):
        self.maintenance()
        self.backup_run()
        write_samples(self.conn, [], {"sampled_at": NOW, "couchdb_up": None, "caddy_up": None,
                                      "cert_days_left": None, "disk_used_pct": None,
                                      "disk_free_bytes": None, "mem_avail_bytes": None,
                                      "swap_used_bytes": None})
        states = self.states(build_status(self.conn, NOW))
        for key in (("caddy_down", "caddy"), ("couchdb_down", "couchdb"),
                    ("disk_crit_85", "disk"), ("disk_warn_70", "disk")):
            with self.subTest(rule=key):
                self.assertEqual(states[key], "unknown")

    def test_missing_metric_does_not_resolve_active_alert(self):
        self.maintenance()
        self.backup_run()
        write_samples(self.conn, [], self.host_row(caddy_up=0, at=NOW - 300))
        status = build_status(self.conn, NOW - 300)
        apply_alert_states(self.conn, status["alerts"], NOW - 300)
        self.assertEqual(self.conn.execute(
            "SELECT is_active FROM alert_states WHERE alert_key='caddy_down|caddy'").fetchone()[0], 1)

        current = self.host_row(caddy_up=None, at=NOW)
        write_samples(self.conn, [], current)
        status = build_status(self.conn, NOW)
        self.assertEqual(self.states(status)[("caddy_down", "caddy")], "unknown")
        self.assertEqual(apply_alert_states(self.conn, status["alerts"], NOW), [])
        self.assertEqual(self.conn.execute(
            "SELECT is_active FROM alert_states WHERE alert_key='caddy_down|caddy'").fetchone()[0], 1,
            "缺测不得解除已激活告警")

    def test_rollup_keeps_total_server_errors(self):
        day = "2026-12-01"
        start = calendar.timegm(time.strptime(day + " 00:00:00", "%Y-%m-%d %H:%M:%S"))
        for offset, server, unexpected in ((100, 2, 0), (200, 3, 1)):
            log = {"status": "ok", "counts": {"notes": {"ok": 1, "auth": 0, "server": server,
                                                        "server_unexpected": unexpected}}}
            rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), start + offset,
                                 log=log)
            write_samples(self.conn, rows, None)
        self.assertEqual(rollup_day(self.conn, day, now=start + 86400), 1)
        total = self.conn.execute(
            "SELECT total_server_err_reqs FROM vault_daily_rollup WHERE day=? AND db_name='notes'",
            (day,)).fetchone()[0]
        self.assertEqual(total, 5)

    def test_existing_database_gets_new_column_on_open(self):
        schema = Path(monitor.__file__).with_name("schema.sql").read_text(encoding="utf-8")
        legacy = "\n".join(line for line in schema.splitlines()
                           if "win_server_err_unexpected" not in line)
        legacy = re.sub(r",(\s*(?:--[^\n]*)?\n\s*\))", r"\1", legacy)  # 去掉被删列留下的尾逗号
        legacy_path = Path(self._tmp.name) / "legacy.db"
        raw = sqlite3.connect(legacy_path)
        raw.executescript(legacy)
        raw.execute("INSERT INTO vault_samples(sampled_at, db_name, db_status, log_window_status, "
                    "win_server_err_reqs) VALUES(1,'notes','ok','ok',4)")
        raw.commit()
        raw.close()
        self.assertNotIn("win_server_err_unexpected", {
            row[1] for row in sqlite3.connect(legacy_path).execute("PRAGMA table_info(vault_samples)")})

        migrated = open_state(legacy_path)
        self.addCleanup(migrated.close)
        columns = {row[1] for row in migrated.execute("PRAGMA table_info(vault_samples)")}
        self.assertIn("win_server_err_unexpected", columns)
        self.assertEqual(len(TABLES), 8)
        for table in TABLES:
            self.assertIsNotNone(migrated.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())
        # 既有行保留，新列可写
        self.assertEqual(migrated.execute(
            "SELECT win_server_err_reqs, win_server_err_unexpected FROM vault_samples").fetchone(),
            (4, None))
        with migrated:
            migrated.execute("UPDATE vault_samples SET win_server_err_unexpected=1")
        self.assertEqual(migrated.execute(
            "SELECT win_server_err_unexpected FROM vault_samples").fetchone()[0], 1)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.conn = open_state(self.base / "ops.db")
        self.addCleanup(self.conn.close)
        log = {"status": "ok", "counts": {"notes": {"ok": 4, "auth": 0, "server": 0}}}
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body(), NOW - 1000, log=log)
        write_samples(self.conn, rows, {"sampled_at": NOW - 1000, "couchdb_up": 1, "caddy_up": 1,
                                        "cert_days_left": 20, "disk_used_pct": 55.0,
                                        "disk_free_bytes": 5, "mem_avail_bytes": 6,
                                        "swap_used_bytes": 0})
        rows = sample_vaults(self.conn, ["notes"], lambda name: couch_body("2-x"), NOW, log=log)
        write_samples(self.conn, rows, {"sampled_at": NOW, "couchdb_up": 1, "caddy_up": 1,
                                        "cert_days_left": 20, "disk_used_pct": 55.0,
                                        "disk_free_bytes": 5, "mem_avail_bytes": 6,
                                        "swap_used_bytes": 0})
        self.out = self.base / "www"

    def test_atomic_replace_uses_same_dir_temp_file(self):
        calls = []
        real_replace = os.replace

        def spy(src, dst):
            calls.append((Path(src), Path(dst)))
            real_replace(src, dst)

        with mock.patch.object(monitor.os, "replace", side_effect=spy):
            publish(build_status(self.conn, NOW), self.out)
        self.assertEqual(len(calls), 2)
        for src, dst in calls:
            self.assertEqual(src.parent, self.out)
            self.assertNotEqual(src, dst)
            self.assertTrue(src.name.startswith("."))
            self.assertNotIn(src.name, {p.name for p in self.out.iterdir()})
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["index.html", "status.json"])

    def test_unpublished_is_none_and_read_has_no_side_effects(self):
        self.assertIsNone(read_published(self.out))
        publish(build_status(self.conn, NOW), self.out)
        before_files = sorted(p.name for p in self.out.iterdir())
        before_rows = self.conn.execute("SELECT COUNT(*) FROM vault_samples").fetchone()[0]
        before_host = self.conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0]
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=AssertionError("只读查询不得发起网络调用")):
            for _ in range(2):
                status = build_status(self.conn, NOW)
                self.assertIsNotNone(read_published(self.out))
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), before_files)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM vault_samples").fetchone()[0], before_rows)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], before_host)
        self.assertIsNotNone(status)

    def test_cli_and_web_share_the_same_snapshot(self):
        status = build_status(self.conn, NOW)
        publish(status, self.out)
        web = read_published(self.out)
        self.assertEqual(web, sanitize(status))
        self.assertEqual(web["sampled_at"], NOW)
        self.assertEqual(web["vaults"]["notes"]["win_ok_reqs"], 4)
        self.assertEqual(web["alerts"], [{"rule_id": item["rule_id"], "target": item["target"],
                                          "severity": item["severity"], "state": item["state"]}
                                         for item in status["alerts"]])

    def test_html_escapes_inserted_text(self):
        status = build_status(self.conn, NOW)
        status["vaults"]["<script>alert(1)</script>"] = healthy_vault(name="x")
        publish(status, self.out)
        page = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_published_fields_are_sanitized(self):
        status = build_status(self.conn, NOW)
        status["maintenance"]["job_pid"] = 4242
        status["secret"] = "S3cret-Value-XYZ"
        publish(status, self.out)
        raw = (self.out / "status.json").read_text(encoding="utf-8")
        self.assertNotIn("S3cret-Value-XYZ", raw)
        self.assertNotIn("4242", raw)
        self.assertNotIn("job_pid", raw)
        self.assertNotIn("snapshot_id", raw)


# ------------------------------------------------------------------ 飞书通知

class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def close(self):
        pass


class FeishuTests(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def opener(self, status=200, body=b'{"code":0,"msg":"success"}', error=None):
        def _opener(request, timeout=None):
            self.requests.append(request)
            if error is not None:
                raise error
            return FakeResponse(status, body)
        return _opener

    def test_success_requires_200_and_code_zero(self):
        result = send_feishu("https://example.invalid/hook", None, "hello", opener=self.opener())
        self.assertEqual(result, {"ok": True, "category": None, "code": 0})
        payload = json.loads(self.requests[0].data.decode("utf-8"))
        self.assertEqual(payload["msg_type"], "text")
        self.assertEqual(payload["content"]["text"], "hello")
        self.assertNotIn("sign", payload)

    def test_non_zero_code_is_failure(self):
        result = send_feishu("https://example.invalid/hook", None, "hi",
                             opener=self.opener(body=b'{"code":19021,"msg":"sign match fail"}'))
        self.assertEqual(result, {"ok": False, "category": "feishu_code", "code": 19021})

    def test_http_status_and_bad_body(self):
        result = send_feishu("https://example.invalid/hook", None, "hi", opener=self.opener(status=500))
        self.assertEqual(result, {"ok": False, "category": "http_status", "code": None})
        result = send_feishu("https://example.invalid/hook", None, "hi",
                             opener=self.opener(body=b"not-json"))
        self.assertEqual(result, {"ok": False, "category": "bad_response", "code": None})

    def test_network_failure_does_not_leak_url(self):
        error = urllib.error.URLError("failed to reach https://open.feishu.cn/hook/SECRET-TOKEN")
        result = send_feishu("https://open.feishu.cn/hook/SECRET-TOKEN", None, "hi",
                             opener=self.opener(error=error))
        self.assertEqual(result, {"ok": False, "category": "network", "code": None})
        self.assertNotIn("SECRET-TOKEN", json.dumps(result))
        self.assertNotIn("feishu", json.dumps(result))

    def test_signature_matches_spec(self):
        send_feishu("https://example.invalid/hook", "s3cr3t", "hi", opener=self.opener(), now=NOW)
        payload = json.loads(self.requests[0].data.decode("utf-8"))
        expected = base64.b64encode(
            hmac.digest("{}\n{}".format(NOW, "s3cr3t").encode(), b"", "sha256")).decode()
        self.assertEqual(payload["timestamp"], str(NOW))
        self.assertEqual(payload["sign"], expected)

    def test_injected_opener_means_no_real_request(self):
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=AssertionError("不得向真实飞书群发送")):
            result = send_feishu("https://example.invalid/hook", None, "hi", opener=self.opener())
        self.assertTrue(result["ok"])

    def test_dedupe_and_retry_end_to_end(self):
        with TemporaryDirectory() as tmp:
            conn = open_state(Path(tmp) / "ops.db")
            self.addCleanup(conn.close)
            result = {"rule_id": "caddy_down", "target": "caddy", "severity": "CRITICAL",
                      "state": "firing"}
            pending = apply_alert_states(conn, [result], NOW)
            self.assertEqual(len(pending), 1)
            failed = send_feishu("https://example.invalid/hook", None, "alert",
                                 opener=self.opener(error=urllib.error.URLError("boom")))
            record_notification(conn, pending[0]["alert_key"], failed["ok"], NOW + 1, failed["category"])
            self.assertEqual(conn.execute("SELECT last_summary FROM alert_states").fetchone()[0],
                             "deliver_failed:network")
            retry = apply_alert_states(conn, [result], NOW + 2)
            self.assertEqual(len(retry), 1)
            ok = send_feishu("https://example.invalid/hook", None, "alert", opener=self.opener())
            record_notification(conn, retry[0]["alert_key"], ok["ok"], NOW + 3, ok["category"])
            self.assertEqual(apply_alert_states(conn, [result], NOW + 4), [])

    def test_pure_query_does_not_send(self):
        with TemporaryDirectory() as tmp:
            with mock.patch.object(urllib.request, "urlopen",
                                   side_effect=AssertionError("纯查询不得发送")):
                self.assertIsNone(read_published(Path(tmp)))


class HostSampleChainTests(unittest.TestCase):
    """P1-1：真实链路 host_metrics() → write_samples() → build_status() → evaluate() → apply_alert_states()。

    只用替身模拟磁盘状态（statvfs）与内存文件；host_metrics() 的返回值直接交给
    write_samples()，测试代码不得在返回之后手工补本应由采集流程提供的时间戳。
    """

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.conn = open_state(self.tmp / "ops.db")
        self.addCleanup(self.conn.close)
        self.meminfo = self.tmp / "meminfo"
        self.meminfo.write_text("MemTotal: 1000 kB\nMemAvailable: 500 kB\n"
                                "SwapTotal: 200 kB\nSwapFree: 150 kB\n", encoding="utf-8")
        with self.conn:
            self.conn.execute(
                "INSERT INTO backup_runs(started_at, finished_at, is_complete, restic_exit_code, "
                "snapshot_id) VALUES(?,?,1,0,?)", (NOW - 3600, NOW - 1800, "a" * 64))

    @staticmethod
    def usage(used_pct):
        total = 1000
        free = int(total * (100 - used_pct) / 100)

        class _Usage:
            f_blocks = total
            f_frsize = 1
            f_bavail = free

        return _Usage()

    def collect(self, at, *, caddy_up, couchdb_up, used_pct, disk=True, meminfo=True):
        """一次真实采集：host_metrics() 的输出原样交给 write_samples()。"""
        with mock.patch.object(monitor.os, "statvfs", return_value=self.usage(used_pct)):
            row = host_metrics(disk_path=self.tmp if disk else self.tmp / "nope",
                               meminfo_path=self.meminfo if meminfo else self.tmp / "nope",
                               cert_days_left=30, couchdb_up=couchdb_up, caddy_up=caddy_up,
                               sampled_at=at)
        write_samples(self.conn, [], row)
        return row

    def maintenance(self, stop_mode="none", active_job="none", deadline=None):
        with self.conn:
            self.conn.execute(
                "UPDATE maintenance_state SET stop_mode=?, active_job=?, job_deadline_at=?, "
                "updated_at=? WHERE id=1", (stop_mode, active_job, deadline, NOW))

    @staticmethod
    def states(status):
        return {(item["rule_id"], item["target"]): item["state"] for item in status["alerts"]}

    def actions(self, pending):
        return {(item["rule_id"], item["target"]): item["action"] for item in pending}

    def test_caddy_and_disk_alerts_from_real_collection_chain(self):
        """反例：上轮全健康 60%，本轮 Caddy 故障 + 磁盘 89% + CouchDB 缺测。"""
        self.collect(1000, caddy_up=1, couchdb_up=1, used_pct=60.0)
        self.collect(1300, caddy_up=0, couchdb_up=None, used_pct=89.0)

        status = build_status(self.conn, 1300, host_sampled_at=1300)
        states = self.states(status)
        self.assertEqual(status["host"]["sampled_at"], 1300, "必须是本轮采样时间")
        self.assertEqual(status["host"]["caddy_up"], 0)
        self.assertIsNone(status["host"]["couchdb_up"])
        self.assertEqual(status["host"]["disk_used_pct"], 89.0)
        self.assertEqual(states[("caddy_down", "caddy")], "firing")
        self.assertEqual(states[("disk_crit_85", "disk")], "firing")
        self.assertEqual(states[("couchdb_down", "couchdb")], "unknown")

        pending = apply_alert_states(self.conn, status["alerts"], 1300)
        actions = self.actions(pending)
        self.assertEqual(actions[("caddy_down", "caddy")], "ALERT")
        self.assertEqual(actions[("disk_crit_85", "disk")], "ALERT")

    def test_single_missing_metric_keeps_other_valid_metrics(self):
        self.collect(1300, caddy_up=0, couchdb_up=1, used_pct=89.0, meminfo=False)
        status = build_status(self.conn, 1300, host_sampled_at=1300)
        self.assertIsNone(status["host"]["mem_avail_bytes"])
        self.assertIsNone(status["host"]["swap_used_bytes"])
        states = self.states(status)
        self.assertEqual(states[("caddy_down", "caddy")], "firing")
        self.assertEqual(states[("disk_crit_85", "disk")], "firing")
        self.assertEqual(states[("couchdb_down", "couchdb")], "healthy")

    def test_whole_host_sample_failure_is_never_healthy(self):
        self.collect(1000, caddy_up=1, couchdb_up=1, used_pct=40.0)
        # 本轮主机采集整体失败：磁盘与内存都取不到，探针也缺测
        with mock.patch.object(monitor.os, "statvfs", side_effect=OSError("boom")):
            row = host_metrics(disk_path=self.tmp, meminfo_path=self.tmp / "nope",
                               cert_days_left=None, couchdb_up=None, caddy_up=None, sampled_at=1300)
        write_samples(self.conn, [], row)
        status = build_status(self.conn, 1300, host_sampled_at=1300)
        self.assertEqual(status["host"]["sampled_at"], 1300)
        for key in (("caddy_down", "caddy"), ("couchdb_down", "couchdb"),
                    ("disk_crit_85", "disk"), ("disk_warn_70", "disk")):
            with self.subTest(rule=key):
                self.assertEqual(self.states(status)[key], "unknown")

    def test_previous_healthy_sample_is_not_reused_without_current_evidence(self):
        self.collect(1000, caddy_up=1, couchdb_up=1, used_pct=40.0)
        # 本轮明确不产生主机采样（host_row=None）
        write_samples(self.conn, [], None)
        status = build_status(self.conn, 1300, host_sampled_at=1300)
        self.assertEqual(status["host"].get("sampled_at"), None, "不得用上一轮样本冒充本轮")
        self.assertEqual(self.states(status)[("caddy_down", "caddy")], "unknown")
        self.assertEqual(self.states(status)[("disk_crit_85", "disk")], "unknown")

    def test_missing_current_sample_does_not_resolve_active_alert(self):
        self.collect(1000, caddy_up=0, couchdb_up=1, used_pct=40.0)
        status = build_status(self.conn, 1000, host_sampled_at=1000)
        self.assertEqual(self.actions(apply_alert_states(self.conn, status["alerts"], 1000))[
            ("caddy_down", "caddy")], "ALERT")

        write_samples(self.conn, [], None)
        status = build_status(self.conn, 1300, host_sampled_at=1300)
        self.assertEqual(self.states(status)[("caddy_down", "caddy")], "unknown")
        self.assertEqual(apply_alert_states(self.conn, status["alerts"], 1300), [],
                         "缺测不得产生 RESOLVED")
        self.assertEqual(self.conn.execute(
            "SELECT is_active FROM alert_states WHERE alert_key='caddy_down|caddy'").fetchone()[0], 1)

    def test_legal_backup_window_does_not_suppress_caddy(self):
        self.maintenance(active_job="backup", deadline=NOW + 60)
        self.collect(NOW, caddy_up=0, couchdb_up=0, used_pct=40.0)
        states = self.states(build_status(self.conn, NOW, host_sampled_at=NOW))
        self.assertEqual(states[("caddy_down", "caddy")], "firing")
        self.assertEqual(states[("couchdb_down", "couchdb")], "suppressed")

    def test_explicit_recovery_resolves(self):
        self.collect(1000, caddy_up=0, couchdb_up=1, used_pct=40.0)
        status = build_status(self.conn, 1000, host_sampled_at=1000)
        apply_alert_states(self.conn, status["alerts"], 1000)

        self.collect(1300, caddy_up=1, couchdb_up=1, used_pct=40.0)
        status = build_status(self.conn, 1300, host_sampled_at=1300)
        self.assertEqual(self.states(status)[("caddy_down", "caddy")], "healthy")
        pending = apply_alert_states(self.conn, status["alerts"], 1300)
        self.assertEqual(self.actions(pending)[("caddy_down", "caddy")], "RESOLVED")

    def test_write_samples_refuses_host_row_without_timestamp(self):
        with self.assertRaises(ValueError):
            write_samples(self.conn, [], {"couchdb_up": 1, "caddy_up": 1})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 0,
                         "缺少采样时间的非空主机样本不得被静默丢弃")

    def test_refresh_status_does_not_fabricate_a_new_sample(self):
        self.collect(1000, caddy_up=1, couchdb_up=1, used_pct=40.0)
        status = monitor.refresh_status(self.conn, 1300)
        self.assertEqual(status["host"]["sampled_at"], 1000, "刷新看板不得冒充本轮新采样")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM host_samples").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
