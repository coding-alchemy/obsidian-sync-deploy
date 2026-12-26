"""监控采集、告警判定、静态发布与飞书通知（A4，纯判定逻辑 + 少量本地 IO）。

本模块只使用 Python 标准库，不连接 SSH / Docker / 云，也不读取任何密钥文件：
- 采集侧通过注入的 ``fetch`` / ``opener`` 取得数据，测试用合成响应或本机替身；
- 告警侧是纯函数 ``evaluate(snapshot, now)``，阈值与回差直接取设计 §4.3；
- 发布侧只输出脱敏字段，写文件使用同目录唯一临时文件 + ``os.replace``；
- 通知侧仅在 HTTP 200 且返回 JSON ``code == 0`` 时记投递成功，异常字符串不带出 URL。

数据库连接由 ``opslib.state.open_state`` 提供；日志游标用既有 ``opslib.state.set_kv`` /
``get_kv`` 写入 ``system_kv``（``caddy_log_inode`` / ``caddy_log_offset``），与采样同一事务提交。
本模块不新增 state.py 接口。
"""
import base64
import calendar
import datetime
import hashlib
import hmac
import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from opslib.state import get_kv, set_kv

# ---------------------------------------------------------------- 常量与阈值

GIB = 1024 ** 3
MIB = 1024 ** 2

# 维护期间预期会出现的反代 5xx（设计 §4.3 vault_5xx 抑制条件）；其余 5xx 仍需告警。
EXPECTED_SERVER_ERR = (502, 503)

AUTH_ERR_THRESHOLD = 10
AUTH_ERR_WINDOW_SEC = 900
INACTIVE_DAYS = 30
ACTIVE_MONITOR_VAULTS = frozenset()
BACKUP_STALE_SEC = 93600  # 26 小时
DETAIL_RETENTION_DAYS = 30
ROLLUP_RETENTION_DAYS = 365
DEFAULT_COOLDOWN_SEC = 3600

# 设计 §4.3 完整矩阵：14 条规则。threshold / recover_threshold 为数值阈值（无则 None）。
RULES = (
    {"rule_id": "caddy_down", "severity": "CRITICAL", "target": "caddy",
     "trigger": "caddy 容器未运行或本地 443 探活失败",
     "suppress": "stop_mode == 'manual_stop_all'",
     "recover": "caddy 运行且本地 443 响应预期状态码",
     "threshold": None, "recover_threshold": None},
    {"rule_id": "couchdb_down", "severity": "CRITICAL", "target": "couchdb",
     "trigger": "couchdb 容器未运行或带鉴权 /_up != 200",
     "suppress": "stop_mode != 'none' 或合法未超时 active_job == 'backup'",
     "recover": "couchdb 运行且带鉴权 /_up == 200",
     "threshold": None, "recover_threshold": None},
    {"rule_id": "backup_aborted", "severity": "CRITICAL", "target": "backup",
     "trigger": "collect 获 flock 后见残留 active_job != 'none'",
     "suppress": "不抑制",
     "recover": "下一次完整备份成功或管理员/自愈确认服务恢复健康",
     "threshold": None, "recover_threshold": None},
    {"rule_id": "backup_window_exceeded", "severity": "CRITICAL", "target": "backup",
     "trigger": "active_job == 'backup' 且 now > job_deadline_at",
     "suppress": "不抑制",
     "recover": "备份结束且 couchdb /_up == 200（或维持原人工停机态）",
     "threshold": None, "recover_threshold": None},
    {"rule_id": "backup_failed", "severity": "CRITICAL", "target": "backup",
     "trigger": "最新一条已结束 backup_runs.is_complete == 0",
     "suppress": "不抑制",
     "recover": "后续产生新的 is_complete == 1 快照",
     "threshold": None, "recover_threshold": None},
    {"rule_id": "backup_stale_26h", "severity": "CRITICAL", "target": "backup",
     "trigger": "backup_schedule_enabled == '1' 且 backup_paused == '0' 且距最近完整成功 > 93600 秒",
     "suppress": "backup_paused == '1' 期间抑制",
     "recover": "新产生 is_complete == 1 快照使间隔 <= 93600s",
     "threshold": BACKUP_STALE_SEC, "recover_threshold": BACKUP_STALE_SEC},
    {"rule_id": "disk_crit_85", "severity": "CRITICAL", "target": "disk",
     "trigger": "host_samples.disk_used_pct >= 85.0",
     "suppress": "不抑制",
     "recover": "disk_used_pct < 82.0（3% 回差）",
     "threshold": 85.0, "recover_threshold": 82.0},
    {"rule_id": "disk_warn_70", "severity": "WARNING", "target": "disk",
     "trigger": "70.0 <= disk_used_pct < 85.0",
     "suppress": "disk_crit_85 已激活则合并抑制",
     "recover": "disk_used_pct < 68.0",
     "threshold": 70.0, "recover_threshold": 68.0},
    {"rule_id": "cos_dedup_warn_40g", "severity": "WARNING", "target": "cos",
     "trigger": "cos_ref_dedup_bytes >= 40 GiB",
     "suppress": "不抑制",
     "recover": "新刷新 cos_ref_dedup_bytes < 38 GiB 且 stale == '0'",
     "threshold": 40 * GIB, "recover_threshold": 38 * GIB},
    {"rule_id": "cert_expiring_14d", "severity": "WARNING", "target": "cert",
     "trigger": "域名 <14 天，IPv4 <48 小时预警、<24 小时严重",
     "suppress": "stop_mode == 'manual_stop_all' 抑制",
     "recover": "同模式有效样本恢复到预警线及以上",
     "threshold": 14, "recover_threshold": 14},
    {"rule_id": "vault_5xx", "severity": "WARNING", "target": "<db>",
     "trigger": "单库 log_window_status == 'ok' 且 win_server_err_reqs > 0",
     "suppress": "active_job == 'backup' 或 stop_mode != 'none' 期间产生的预期 502/503 抑制",
     "recover": "连续一个完整正常采样窗口 log_window_status == 'ok' 且 win_server_err_reqs == 0",
     "threshold": 0, "recover_threshold": 0},
    {"rule_id": "vault_auth_err_spike", "severity": "WARNING", "target": "<db>",
     "trigger": "单库最近 15 分钟 SUM(win_auth_err_reqs) >= AUTH_ERR_THRESHOLD",
     "suppress": "不抑制",
     "recover": "最近 15 分钟 log_window_status == 'ok' 且 SUM(win_auth_err_reqs) == 0",
     "threshold": AUTH_ERR_THRESHOLD, "recover_threshold": 0},
    {"rule_id": "vault_frag_high", "severity": "WARNING", "target": "<db>",
     "trigger": "单库 db_status == 'ok' 且 est_frag_bytes >= 512 MiB 且 est_frag_bytes / file_bytes >= 0.30",
     "suppress": "不抑制",
     "recover": "压缩后采到 db_status == 'ok' 且低于上述阈值",
     "threshold": 512 * MIB, "recover_threshold": 0.30},
    {"rule_id": "vault_inactive", "severity": "WARNING", "target": "<db>",
     "trigger": "ACTIVE_MONITOR_VAULTS 内的库 now - max(last_ok_req_at, last_seq_change_at) > INACTIVE_DAYS * 86400",
     "suppress": "stop_mode != 'none' 抑制",
     "recover": "观察到该库新的成功请求或序列推进",
     "threshold": INACTIVE_DAYS * 86400, "recover_threshold": INACTIVE_DAYS * 86400},
)

RULE_BY_ID = {rule["rule_id"]: rule for rule in RULES}

# 发布时允许输出的脱敏字段白名单（不含任何凭据、URL、路径、进程号与错误原文）。
PUBLIC_HOST_KEYS = ("sampled_at", "caddy_up", "couchdb_up", "cert_days_left", "disk_used_pct",
                    "disk_free_bytes", "mem_avail_bytes", "swap_used_bytes",
                    "cert_mode", "cert_hours_left")
PUBLIC_VAULT_KEYS = ("db_status", "log_window_status", "file_bytes", "active_bytes", "external_bytes",
                     "est_frag_bytes", "doc_count", "doc_del_count", "last_ok_req_at", "last_seq_change_at",
                     "seq_baseline_at", "win_ok_reqs", "win_auth_err_reqs", "win_server_err_reqs",
                     "win_server_err_unexpected", "win_server_err_expected")
ALERT_CONTINUITY_LABELS = {
    "awaiting_evidence": "缺测，告警待确认",
    "suppressed_existing": "已抑制，待恢复证据",
    "resolution_pending": "已恢复，通知待重试",
}
COUCHDB_RECOVERY_LABELS = {"confirmed": "已确认恢复，待新采样", "awaiting_sample": "待采样"}
PUBLIC_ALERT_KEYS = ("rule_id", "target", "severity", "state")

# 备份状态的脱敏字段（最近一次尝试与最近一次完整成功备份分别输出）
PUBLIC_BACKUP_ATTEMPT_KEYS = ("run_id", "trigger_source", "started_at", "finished_at",
                              "stop_duration_sec", "paths_verified", "restic_exit_code",
                              "is_complete", "snapshot_id", "couchdb_restored", "couchdb_restored_at", "error_summary")
PUBLIC_BACKUP_COMPLETE_KEYS = ("run_id", "trigger_source", "started_at", "finished_at",
                               "snapshot_id", "couchdb_restored")
PUBLIC_MAINTENANCE_KEYS = ("stop_mode", "active_job", "job_started_at", "job_deadline_at")

# 错误摘要只允许固定格式（阶段 / 类别 / 退出码）进入公开输出
_SAFE_DIAGNOSTIC_RE = r"^stage=[a-z_]{1,32} category=[a-z_]{1,32} exit=-?\d{1,4}$"

# 飞书投递失败时写入的固定故障类别（不得包含 URL 或异常原文）。
FAILURE_CATEGORIES = ("network", "http_status", "feishu_code", "bad_response")


class VaultStopped(Exception):
    """库所在服务不可达（连接被拒 / 停库）。"""


class VaultAuthError(Exception):
    """带鉴权查询被拒绝（401/403）。"""


# ---------------------------------------------------------------- 计划规定的纯函数

def classify_request(segment, method, status, vaults):
    if segment not in vaults or method == "OPTIONS":
        return None
    if 200 <= status < 300 or status == 304:
        return "ok"
    if status in (401, 403):
        return "auth"
    if 500 <= status < 600:
        return "server"
    return None


def notification(observed, active, cooldown_elapsed):
    if observed == "healthy" and active:
        return "RESOLVED"
    if observed == "firing" and (not active or cooldown_elapsed):
        return "ALERT"
    return None


# ---------------------------------------------------------------- 日志窗口

def _empty_counts(vaults):
    return {name: {"ok": 0, "auth": 0, "server": 0, "server_unexpected": 0} for name in vaults}


def _empty_expected(vaults):
    return {name: 0 for name in vaults}


def _unknown_window(cursor, reason):
    return {"status": "unknown", "counts": None, "expected": None, "cursor": dict(cursor), "reason": reason}


def _event_time(record):
    """取出 Caddy 访问日志的事件时间戳（Unix 秒）；无法确认时返回 None。

    不猜测、不回退到采集时刻：时间不可确认的 5xx 一律按必须告警处理。
    """
    value = record.get("ts")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        stamp = float(value)
    elif isinstance(value, str):
        try:
            stamp = float(value)
        except ValueError:
            return None
    else:
        return None
    return stamp if math.isfinite(stamp) and stamp > 0 else None


def _within_windows(ts, windows):
    """事件时间是否落在某个已确认的维护区间内；end 为 None 表示维护仍在进行。"""
    if ts is None or not windows:
        return False
    for window in windows:
        try:
            start, end = window
        except (TypeError, ValueError):
            continue
        if not isinstance(start, (int, float)) or isinstance(start, bool):
            continue
        if ts < start:
            continue
        if end is None:
            return True
        if isinstance(end, (int, float)) and not isinstance(end, bool) and ts <= end:
            return True
    return False


def _find_inode(directory, inode):
    """查找旧游标对应的文件，区分「找到」「确认不存在」「无法确认」三种结果。

    目录枚举失败直接向上抛出；单个条目的元数据读取失败先记下，若随后找到目标仍正常返回，
    否则在无法确认文件是否已删除时抛出原错误。调用方据此保留旧游标重试，而不是误判
    history_lost 并切换到当前文件。
    """
    entries = list(os.scandir(directory))
    pending_error = None
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_ino == inode:
                return Path(entry.path)
        except OSError as exc:
            pending_error = exc
            continue
    if pending_error is not None:
        raise pending_error
    return None


def _is_rotated_name(name, path):
    """判断文件名是否是 path 的轮转段（兼容 access.log.1 与 lumberjack 的 access-<ts>.log）。"""
    if name == path.name:
        return False
    if name.startswith(path.name + "."):
        return True
    stem, ext = path.stem, path.suffix
    return bool(ext and stem and name.startswith(stem + "-") and name.endswith(ext))


def _rotated_segments(path, old_path, old_mtime_ns, current_mtime_ns):
    """返回已读文件与当前文件之间的轮转段；仅顺序确实无法确认时返回 None。

    采样间可能连续发生多次轮转：只读旧 inode 与当前文件会把中间段整段漏计，从而错误地
    发布 ok/0。这里按 mtime 收集比旧文件新、比当前文件旧的同日志轮转段，顺序读取；任何
    候选段无法排序（mtime 不早于当前文件）都视为无法确认，调用方记 unknown/NULL。

    目录枚举或候选文件元数据读取失败的 OSError/PermissionError 属于可重试故障，必须向外
    传递，由 :func:`read_log_window` 保留旧游标；不得伪装成「顺序无法确认」，否则下一轮
    会从当前文件重新锚定，永久跳过尚未读取的归档段。
    """
    segments = []
    entries = list(os.scandir(path.parent))
    for entry in entries:
        if not entry.is_file(follow_symlinks=False):
            continue
        candidate = Path(entry.path)
        if candidate == path or candidate == old_path:
            continue
        if not _is_rotated_name(entry.name, path):
            continue
        st = entry.stat(follow_symlinks=False)
        if st.st_mtime_ns < old_mtime_ns:
            continue  # 更早的轮转段已在先前窗口读过
        if st.st_mtime_ns == old_mtime_ns:
            return None  # 同时间戳无法确认是已读旧段还是中间段，不得静默跳过
        if st.st_mtime_ns >= current_mtime_ns:
            return None  # 先后顺序无法确认
        segments.append((st.st_mtime_ns, entry.name, candidate))
    segments.sort()
    return [item[2] for item in segments]


def _read_complete_lines(path, offset):
    """返回 (counts 累加器所需行列表, 新偏移)。只消费以换行结束的完整行。"""
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read()
    if not data:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset  # 只有半行：留给下一次采集
    lines = data[: end + 1].split(b"\n")[:-1]
    return lines, offset + end + 1


def _parse_record(raw):
    """把一条完整行解析为 (method, uri, status, event_ts)；不可用时返回 None。

    ``event_ts`` 为 Caddy 访问日志记录的事件时间（Unix 秒），缺失或不可确认时为 None；
    时间不可确认的 5xx 一律按必须告警处理，不做静默抑制。
    """
    try:
        record = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    request = record.get("request")
    if not isinstance(request, dict):
        return None
    method = request.get("method")
    uri = request.get("uri")
    status = record.get("status")
    if not isinstance(method, str) or not isinstance(uri, str):
        return None
    if not isinstance(status, int):  # bool 是 int 子类，视为可解析
        return None
    return method, uri, status, _event_time(record)


def _tally(lines, vaults, counts, expected=None, windows=(), observations=None):
    """累计计数；窗口内任何完整行无法解析为可用记录时返回 False（整窗 unknown）。

    502/503 只有在「事件时间已确认」且「落在某个维护区间内」时才记入 ``expected``；
    其余（含时间不可确认、状态不在预期集合）一律记入 ``server_unexpected``，即必须告警。
    """
    for raw in lines:
        parsed = _parse_record(raw)
        if parsed is None:
            return False
        method, uri, status, event_ts = parsed
        if observations is not None:
            observations.append({"ts": event_ts, "status": status})
        segment = uri.split("?", 1)[0].lstrip("/").split("/", 1)[0]
        kind = classify_request(segment, method, status, vaults)
        if kind is not None:
            counts[segment][kind] += 1
            if kind == "server":
                if (status in EXPECTED_SERVER_ERR and expected is not None
                        and _within_windows(event_ts, windows)):
                    expected[segment] = expected.get(segment, 0) + 1
                else:
                    counts[segment]["server_unexpected"] += 1
    return True


def read_log_window(path, cursor, vaults, windows=()):
    """按 inode + 字节偏移续读 access.log 的完整 JSON 行。

    返回 ``{"status", "counts", "expected", "cursor", "reason"}``：
    - ``status == 'ok'`` 时 ``counts`` 为每库 {ok, auth, server, server_unexpected}，
      已完整覆盖但无请求的窗口记 0；``expected`` 为每库「已确认发生在维护区间内」的
      502/503 数量，用于判定 vault_5xx 是否可抑制。
    - ``windows`` 为 ``[(start_ts, end_ts|None), ...]`` 的维护区间（Unix 秒）；缺省为空，
      即任何 502/503 都不算预期停库。
    - 历史段丢失、首次无参照、权限错误、文件缺失、窗口内存在无法解析的完整行，返回
      ``status == 'unknown'`` 且 ``counts is None``（调用方必须把计数写成 NULL，不得记成 0）。
    - 首次无参照时游标锚到当前文件末尾，既有历史不会被下一窗口重复计入。
    """
    path = Path(path)
    vaults = set(vaults)
    cursor = dict(cursor or {})
    inode, offset = cursor.get("inode"), cursor.get("offset")
    windows = tuple(windows or ())

    try:
        stat = path.stat()
    except FileNotFoundError:
        return _unknown_window(cursor, "missing")
    except PermissionError:
        return _unknown_window(cursor, "permission")
    except OSError:
        return _unknown_window(cursor, "unreadable")

    if inode is None or offset is None:
        # 首次无参照：本窗口未知，游标锚到当前文件末尾，下一窗口只计新追加内容。
        return {"status": "unknown", "counts": None, "expected": None, "reason": "no_reference",
                "cursor": {"inode": stat.st_ino, "offset": stat.st_size}}

    counts = _empty_counts(vaults)
    expected = _empty_expected(vaults)
    observations = []
    if stat.st_ino == inode:
        if stat.st_size < offset:
            # 原地截断：已读过的历史段不可信，本窗口未知并从起点重新覆盖。
            return {"status": "unknown", "counts": None, "expected": None, "reason": "truncated",
                    "cursor": {"inode": stat.st_ino, "offset": 0}}
        try:
            lines, new_offset = _read_complete_lines(path, offset)
        except PermissionError:
            return _unknown_window(cursor, "permission")
        except OSError:
            return _unknown_window(cursor, "unreadable")
        if not _tally(lines, vaults, counts, expected, windows, observations):
            # 游标仍推进到已消费的完整行末尾，避免永久卡在 unknown。
            return {"status": "unknown", "counts": None, "expected": None, "reason": "unparsable",
                    "cursor": {"inode": stat.st_ino, "offset": new_offset}}
        return {"status": "ok", "counts": counts, "expected": expected, "reason": None,
            "summary": summarize_records("caddy", observations),
                "cursor": {"inode": stat.st_ino, "offset": new_offset}}

    # 轮转：先读完原 inode 的剩余内容，再按顺序读中间轮转段，最后从新文件起点读。
    # 旧 inode 的查找放在 try 内：目录枚举或条目元数据失败属于可重试故障，必须由下面的
    # 异常处理保留旧游标；只有确实找不到旧文件时才按 history_lost 切换到当前文件。
    try:
        old = _find_inode(path.parent, inode)
        if old is None:
            return {"status": "unknown", "counts": None, "expected": None, "reason": "history_lost",
                    "cursor": {"inode": stat.st_ino, "offset": 0}}
        old_stat = old.stat()
        segments = _rotated_segments(path, old, old_stat.st_mtime_ns, stat.st_mtime_ns)
        if segments is None:
            # 顺序无法确认：本轮保留 unknown/NULL，但不得沿用旧游标，否则下一轮仍从旧段
            # 出发反复得到同一结论、当前日志的新请求永远不计数。当前日志可读时，以当前
            # 活动文件的 inode 与本轮观察到的读取边界建立游标（不回填历史），随样本提交；
            # 权限/不可读等可重试失败仍保留旧游标。
            try:
                with open(path, "rb"):
                    pass
            except PermissionError:
                return _unknown_window(cursor, "permission")
            except OSError:
                return _unknown_window(cursor, "unreadable")
            return {"status": "unknown", "counts": None, "expected": None,
                    "reason": "rotation_unconfirmed",
                    "cursor": {"inode": stat.st_ino, "offset": stat.st_size}}
        old_lines, _ = _read_complete_lines(old, offset)
        middle_lines = []
        for segment in segments:
            lines, _ = _read_complete_lines(segment, 0)
            middle_lines.extend(lines)
        new_lines, new_offset = _read_complete_lines(path, 0)
    except PermissionError:
        return _unknown_window(cursor, "permission")
    except OSError:
        return _unknown_window(cursor, "unreadable")
    if not (_tally(old_lines, vaults, counts, expected, windows, observations)
            and _tally(middle_lines, vaults, counts, expected, windows, observations)
            and _tally(new_lines, vaults, counts, expected, windows, observations)):
        return {"status": "unknown", "counts": None, "expected": None, "reason": "unparsable",
                "cursor": {"inode": stat.st_ino, "offset": new_offset}}
    return {"status": "ok", "counts": counts, "expected": expected, "reason": None,
            "summary": summarize_records("caddy", observations),
            "cursor": {"inode": stat.st_ino, "offset": new_offset}}


def log_maintenance_windows(conn, since, now):
    """从状态库取得本次日志窗口对应的可信维护区间。

    维护区间由生产处理器在 CouchDB 真正停止/恢复时记录（storage.open_maintenance_window /
    close_maintenance_window），不依赖 maintenance_state 的任务起止时间，也不依赖巡检
    时刻的维护状态。返回 (可信区间列表, 不可信区间列表)：可信列表可直接作为
    read_log_window(..., windows=...) 的入参；不可信区间不得用于抑制任何 5xx。
    """
    from opslib import storage
    return storage.trusted_maintenance_windows(conn, since, now)


# ---------------------------------------------------------------- 库容量与活动采样

def _seq_digest(update_seq):
    payload = json.dumps(update_seq, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _prev_vault_state(conn, db_name):
    """最近一行样本的时间状态（失败行也保留继承值，可直接沿用）。"""
    row = conn.execute(
        "SELECT last_seq_change_at, last_ok_req_at, seq_baseline_at FROM vault_samples "
        "WHERE db_name=? ORDER BY sampled_at DESC, id DESC LIMIT 1", (db_name,)).fetchone()
    if row is None:
        return None, None, None
    return row[0], row[1], row[2]


def _last_valid_digest(conn, db_name):
    """最近一次**有效**的 update_seq 摘要。

    停库、缺测、查询失败的行没有摘要，不能作为对照依据；因此只在带有摘要的行里取最新
    一条，保证一次异常采集不会让「序列是否推进」的比较基准丢失。
    """
    row = conn.execute(
        "SELECT update_seq_digest FROM vault_samples "
        "WHERE db_name=? AND update_seq_digest IS NOT NULL "
        "ORDER BY sampled_at DESC, id DESC LIMIT 1", (db_name,)).fetchone()
    return None if row is None else row[0]


def sample_vaults(db, vaults, fetch, now, log=None):
    """逐库取容量与活动指标，返回可直接交给 :func:`write_samples` 的行列表。

    ``fetch(name)`` 返回 CouchDB ``GET /<db>`` 的 JSON 字典；抛出 :class:`VaultStopped`
    记 ``stopped``，抛出 :class:`VaultAuthError` 或其他异常记 ``error``，返回 ``None`` 记
    ``unknown``。失败时保留上一次的 ``last_seq_change_at`` / ``last_ok_req_at`` / 基线时间。
    ``log`` 为 :func:`read_log_window` 的结果，用于填充窗口计数与 ``last_ok_req_at``。

    序列语义：首次取得摘要只建立基线（``seq_baseline_at``），不算序列推进；此后只有摘要
    与最近一次有效摘要**不同**才刷新 ``last_seq_change_at``。停库或查询失败不得丢失对照依据。
    """
    rows = []
    log_counts = (log or {}).get("counts")
    log_expected = (log or {}).get("expected")
    log_ok = (log or {}).get("status") == "ok"
    for name in vaults:
        prev_seq_at, prev_ok_at, prev_baseline_at = _prev_vault_state(db, name)
        prev_digest = _last_valid_digest(db, name)
        row = {
            "sampled_at": now, "db_name": name, "db_status": "unknown",
            "log_window_status": "ok" if log_ok else "unknown",
            "file_bytes": None, "active_bytes": None, "external_bytes": None,
            "est_frag_bytes": None, "doc_count": None, "doc_del_count": None,
            "update_seq_digest": None,
            "last_seq_change_at": prev_seq_at, "last_ok_req_at": prev_ok_at,
            "seq_baseline_at": prev_baseline_at,
            "win_ok_reqs": None, "win_auth_err_reqs": None, "win_server_err_reqs": None,
            "win_server_err_unexpected": None, "win_server_err_expected": None,
        }
        if log_ok and log_counts is not None:
            counts = log_counts.get(name, _empty_counts(vaults)[name])
            row["win_ok_reqs"] = counts["ok"]
            row["win_auth_err_reqs"] = counts["auth"]
            row["win_server_err_reqs"] = counts["server"]
            row["win_server_err_unexpected"] = counts.get("server_unexpected", 0)
            if isinstance(log_expected, dict):
                row["win_server_err_expected"] = log_expected.get(name, 0)
            if counts["ok"] > 0:
                row["last_ok_req_at"] = now
        try:
            body = fetch(name)
        except VaultStopped:
            row["db_status"] = "stopped"
            rows.append(row)
            continue
        except Exception:
            row["db_status"] = "error"
            rows.append(row)
            continue
        if body is None:
            rows.append(row)
            continue
        row["db_status"] = "ok"
        sizes = body.get("sizes") or {}
        file_bytes = sizes.get("file")
        active_bytes = sizes.get("active")
        row["file_bytes"] = file_bytes
        row["active_bytes"] = active_bytes
        row["external_bytes"] = sizes.get("external")
        if isinstance(file_bytes, int) and isinstance(active_bytes, int):
            row["est_frag_bytes"] = max(0, file_bytes - active_bytes)
        row["doc_count"] = body.get("doc_count")
        row["doc_del_count"] = body.get("doc_del_count")
        if "update_seq" in body:
            digest = _seq_digest(body["update_seq"])
            row["update_seq_digest"] = digest
            if prev_digest is None:
                # 首次建立基线：只记首次观察时间，不伪造序列推进。
                if row["seq_baseline_at"] is None:
                    row["seq_baseline_at"] = now
            elif prev_digest != digest:
                # 摘要真正变化：记录序列推进（不透明摘要比较，不做数值相减）。
                row["last_seq_change_at"] = now
        rows.append(row)
    return rows


VAULT_COLUMNS = ("sampled_at", "db_name", "db_status", "log_window_status", "file_bytes", "active_bytes",
                 "external_bytes", "est_frag_bytes", "doc_count", "doc_del_count", "update_seq_digest",
                 "last_seq_change_at", "last_ok_req_at", "win_ok_reqs", "win_auth_err_reqs",
                 "win_server_err_reqs", "win_server_err_unexpected", "seq_baseline_at",
                 "win_server_err_expected")
HOST_COLUMNS = ("sampled_at", "couchdb_up", "caddy_up", "cert_days_left", "disk_used_pct",
                "disk_free_bytes", "mem_avail_bytes", "swap_used_bytes")
HOST_NOT_NULL = ("couchdb_up", "caddy_up", "disk_used_pct", "disk_free_bytes",
                 "mem_avail_bytes", "swap_used_bytes")


def write_samples(conn, vault_rows, host_row, log_cursor=None, *, collect_context=None):
    """同一事务写入 vault_samples、host_samples、巡检观测时间与日志游标。

    ``log_cursor`` 为 :func:`read_log_window` 返回的游标；两个字段都存在时用
    ``opslib.state.set_kv`` 写入 ``caddy_log_inode`` / ``caddy_log_offset``，因此样本与游标
    要么一起提交、要么一起回滚（写入失败后重跑同一窗口不重复、不漏计）。

    主机指标允许独立缺测：只要提供了 ``sampled_at``，本轮就写入一行，缺测项写 NULL，
    不再因为单项缺测而整行丢弃（整行丢弃会让下一轮读取上一轮的健康值冒充本轮结果）。

    ``host_row`` 为 ``None`` 表示本轮明确不产生主机采样（例如备份起止时只刷新看板）；
    非 ``None`` 但缺少 ``sampled_at`` 属于采集流程缺陷，直接抛错而不是静默丢弃本轮样本。
    """
    if host_row is not None and host_row.get("sampled_at") is None:
        raise ValueError("主机样本缺少 sampled_at：本轮采样时间必须由采集流程提供")
    with conn:
        for row in vault_rows:
            conn.execute(
                "INSERT INTO vault_samples({}) VALUES({})".format(
                    ",".join(VAULT_COLUMNS), ",".join("?" * len(VAULT_COLUMNS))),
                tuple(row.get(column) for column in VAULT_COLUMNS))
        if host_row is not None and host_row.get("sampled_at") is not None:
            conn.execute(
                "INSERT OR REPLACE INTO host_samples({}) VALUES({})".format(
                    ",".join(HOST_COLUMNS), ",".join("?" * len(HOST_COLUMNS))),
                tuple(host_row.get(column) for column in HOST_COLUMNS))
            if collect_context is not None:
                set_kv(conn, "collect_recovery", json.dumps(collect_context), host_row["sampled_at"])
        if log_cursor is not None:
            inode, offset = log_cursor.get("inode"), log_cursor.get("offset")
            if inode is not None and offset is not None:
                stamps = [row.get("sampled_at") for row in vault_rows
                          if row.get("sampled_at") is not None]
                if host_row is not None and host_row.get("sampled_at") is not None:
                    stamps.append(host_row["sampled_at"])
                now = max(stamps) if stamps else int(time.time())
                set_kv(conn, "caddy_log_inode", int(inode), now)
                set_kv(conn, "caddy_log_offset", int(offset), now)


def load_log_cursor(conn):
    """读取已持久化的日志游标；缺失或非法时对应字段为 None（视为首次无参照）。"""
    def _int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    return {"inode": _int(get_kv(conn, "caddy_log_inode")),
            "offset": _int(get_kv(conn, "caddy_log_offset"))}


def rollup_day(conn, day, now=None):
    """按 vault_daily_rollup 聚合一个完整自然日（UTC）。``now`` 给定时拒绝未结束的当天。"""
    start = calendar.timegm(time.strptime(day + " 00:00:00", "%Y-%m-%d %H:%M:%S"))
    end = start + 86400
    if now is not None and end > now:
        return 0
    with conn:
        rows = conn.execute(
            "SELECT db_name, MAX(file_bytes), MAX(active_bytes), MAX(est_frag_bytes) "
            "FROM vault_samples WHERE sampled_at >= ? AND sampled_at < ? GROUP BY db_name",
            (start, end)).fetchall()
        written = 0
        for db_name, max_file, max_active, max_frag in rows:
            last = conn.execute(
                "SELECT doc_count, doc_del_count FROM vault_samples WHERE db_name=? "
                "AND sampled_at >= ? AND sampled_at < ? ORDER BY sampled_at DESC, id DESC LIMIT 1",
                (db_name, start, end)).fetchone()
            totals = conn.execute(
                "SELECT SUM(win_ok_reqs), SUM(win_auth_err_reqs), SUM(win_server_err_reqs) "
                "FROM vault_samples WHERE db_name=? AND sampled_at >= ? AND sampled_at < ? "
                "AND log_window_status='ok'",
                (db_name, start, end)).fetchone()
            conn.execute(
                "INSERT INTO vault_daily_rollup(day,db_name,max_file_bytes,max_active_bytes,"
                "max_est_frag_bytes,end_doc_count,end_doc_del_count,total_ok_reqs,"
                "total_auth_err_reqs,total_server_err_reqs) VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(day,db_name) DO UPDATE SET max_file_bytes=excluded.max_file_bytes,"
                "max_active_bytes=excluded.max_active_bytes,max_est_frag_bytes=excluded.max_est_frag_bytes,"
                "end_doc_count=excluded.end_doc_count,end_doc_del_count=excluded.end_doc_del_count,"
                "total_ok_reqs=excluded.total_ok_reqs,total_auth_err_reqs=excluded.total_auth_err_reqs,"
                "total_server_err_reqs=excluded.total_server_err_reqs",
                (day, db_name, max_file, max_active, max_frag, last[0], last[1],
                 totals[0], totals[1], totals[2]))
            written += 1
    return written


def apply_retention(conn, now, detail_days=DETAIL_RETENTION_DAYS, rollup_days=ROLLUP_RETENTION_DAYS):
    """明细保留 30 天、日数据保留 365 天。"""
    detail_cut = now - detail_days * 86400
    rollup_cut = time.strftime("%Y-%m-%d", time.gmtime(now - rollup_days * 86400))
    with conn:
        conn.execute("DELETE FROM vault_samples WHERE sampled_at < ?", (detail_cut,))
        conn.execute("DELETE FROM host_samples WHERE sampled_at < ?", (detail_cut,))
        conn.execute("DELETE FROM vault_daily_rollup WHERE day < ?", (rollup_cut,))


def maintain_history(conn, now):
    """先归档所有尚未聚合的完整 UTC 自然日，再裁剪数据。"""
    day = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    today = calendar.timegm(day.timetuple())
    first = int(get_kv(conn, "rollup_before_at", "0"))
    if first >= today:
        apply_retention(conn, now)
        return
    days = conn.execute(
        "SELECT DISTINCT date(sampled_at,'unixepoch') FROM vault_samples"
        " WHERE sampled_at>=? AND sampled_at<? ORDER BY 1", (first, today)).fetchall()
    for (complete_day,) in days:
        if complete_day is not None:
            rollup_day(conn, complete_day, now)
    with conn:
        set_kv(conn, "rollup_before_at", today, now)
    apply_retention(conn, now)


def pending_period_summary(conn, now, period):
    """只为最近结束的完整 UTC 日/周生成已落库摘要。"""
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    if period == "daily":
        end = today
        start = end - datetime.timedelta(days=1)
    elif period == "weekly":
        end = today - datetime.timedelta(days=today.weekday())
        start = end - datetime.timedelta(days=7)
    else:
        return None
    key = f"{period}:{start.isoformat()}"
    if get_kv(conn, "last_summary_push_period") == key:
        return None
    rows = conn.execute(
        "SELECT COUNT(DISTINCT db_name), SUM(total_ok_reqs), SUM(total_auth_err_reqs),"
        " SUM(total_server_err_reqs) FROM vault_daily_rollup WHERE day>=? AND day<?",
        (start.isoformat(), end.isoformat())).fetchone()
    if not rows[0]:
        return None
    values = ["未知" if value is None else value for value in rows]
    last = end - datetime.timedelta(days=1)
    return key, (f"巡检摘要（UTC {start} 至 {last}）\n"
                 f"库数 {values[0]}，成功 {values[1]}，鉴权失败 {values[2]}，服务错误 {values[3]}")


def read_trends(conn):
    rows = conn.execute(
        "SELECT day,db_name,max_file_bytes,max_est_frag_bytes FROM vault_daily_rollup"
        " WHERE day IN (SELECT DISTINCT day FROM vault_daily_rollup ORDER BY day DESC LIMIT 30)"
        " ORDER BY day").fetchall()
    trends = {}
    for day, name, capacity, fragments in rows:
        trends.setdefault(name, []).append((day, capacity, fragments))
    return trends


# ---------------------------------------------------------------- 宿主机指标

def host_metrics(disk_path="/", meminfo_path="/proc/meminfo", cert_days_left=None,
                 couchdb_up=None, caddy_up=None, sampled_at=None):
    """磁盘、内存、证书天数等；任何缺测项为 None（不伪造 0）。

    返回值包含本轮统一采样时间 ``sampled_at``，可直接交给 :func:`write_samples`。
    采集流程应把同一轮的时间戳显式传给本函数；缺省时取当前 Unix 秒。
    """
    if sampled_at is None:
        sampled_at = int(time.time())
    if isinstance(sampled_at, bool) or not isinstance(sampled_at, int) or sampled_at <= 0:
        raise ValueError("sampled_at 必须是正整数 Unix 秒")
    metrics = {"sampled_at": sampled_at, "couchdb_up": couchdb_up, "caddy_up": caddy_up,
               "cert_days_left": cert_days_left,
               "disk_used_pct": None, "disk_free_bytes": None,
               "mem_avail_bytes": None, "swap_used_bytes": None}
    try:
        usage = os.statvfs(disk_path)
        total = usage.f_blocks * usage.f_frsize
        free = usage.f_bavail * usage.f_frsize
        if total > 0:
            metrics["disk_free_bytes"] = free
            metrics["disk_used_pct"] = round((total - free) * 100.0 / total, 2)
    except OSError:
        pass
    try:
        with open(meminfo_path, "r", encoding="utf-8") as handle:
            values = {}
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    values[key] = int(parts[0]) * 1024
        metrics["mem_avail_bytes"] = values.get("MemAvailable")
        swap_total = values.get("SwapTotal")
        swap_free = values.get("SwapFree")
        if swap_total is not None and swap_free is not None:
            metrics["swap_used_bytes"] = max(0, swap_total - swap_free)
    except OSError:
        pass
    return metrics


# ---------------------------------------------------------------- 告警判定

def alert_key(rule_id, target):
    return "{}|{}".format(rule_id, target)


def _hysteresis(value, trigger, recover, active):
    """触发阈值与独立恢复阈值之间按“已激活则保持”处理，避免抖动。"""
    if value is None:
        return "unknown"
    if value >= trigger:
        return "firing"
    if value < recover:
        return "healthy"
    return "firing" if active else "healthy"


def _flag(value):
    """SQLite 读出的 0/1 整数与布尔按同一真值处理；缺测 None 保持 unknown。"""
    return None if value is None else bool(value)


def evaluate(snapshot, now):
    """按设计 §4.3 生成 [{rule_id, target, severity, state}]，state ∈ firing/healthy/unknown/suppressed。"""
    cfg = snapshot.get("configuration") or {}
    auth_threshold = cfg.get("auth_threshold", RULE_BY_ID["vault_auth_err_spike"]["threshold"])
    inactivity = cfg.get("inactive_days", INACTIVE_DAYS) * 86400
    maintenance = snapshot.get("maintenance") or {}
    stop_mode = maintenance.get("stop_mode") or "none"
    active_job = maintenance.get("active_job") or "none"
    deadline = maintenance.get("job_deadline_at")
    host = snapshot.get("host") or {}
    backup = snapshot.get("backup") or {}
    cos = snapshot.get("cos") or {}
    active = snapshot.get("active_alerts") or {}
    vaults = snapshot.get("vaults") or {}
    results = []

    def was_active(rule_id, target):
        return bool(active.get(alert_key(rule_id, target)))

    def emit(rule_id, target, state, severity=None):
        result = {"rule_id": rule_id, "target": target,
                  "severity": severity or RULE_BY_ID[rule_id]["severity"], "state": state}
        if state == "unknown" and was_active(rule_id, target):
            result["continuity"] = "awaiting_evidence"
        elif state == "suppressed" and was_active(rule_id, target):
            result["continuity"] = "suppressed_existing"
        elif state != "firing" and alert_key(rule_id, target) in snapshot.get("pending_resolutions", ()):
            result["continuity"] = "resolution_pending"
        results.append(result)

    # 合法备份窗口必须同时具备「正在备份」「有效截止时间」「未超时」三项证据；截止时间缺失
    # 或非法时不得抑制任何告警，避免无限期抑制（设计 §4.3、P2-5）。
    deadline_valid = (isinstance(deadline, (int, float)) and not isinstance(deadline, bool)
                      and deadline > 0)
    legal_backup = active_job == "backup" and deadline_valid and now <= deadline

    # caddy_down：只有显式全停可抑制
    caddy_up = _flag(host.get("caddy_up"))
    if stop_mode == "manual_stop_all":
        emit("caddy_down", "caddy", "suppressed")
    elif caddy_up is None:
        emit("caddy_down", "caddy", "unknown")
    else:
        emit("caddy_down", "caddy", "healthy" if caddy_up else "firing")

    # couchdb_down：停库态与合法备份期间抑制
    couchdb_up = _flag(host.get("couchdb_up"))
    if host.get("couchdb_recovery") == "confirmed":
        couchdb_up = True
    elif host.get("couchdb_recovery") == "awaiting_sample":
        couchdb_up = None
    if stop_mode != "none" or legal_backup:
        emit("couchdb_down", "couchdb", "suppressed")
    elif couchdb_up is None:
        emit("couchdb_down", "couchdb", "unknown")
    else:
        emit("couchdb_down", "couchdb", "healthy" if couchdb_up else "firing")

    # backup_aborted：只有获锁后才有证据
    residual = maintenance.get("residual_job")
    if residual is None:
        emit("backup_aborted", "backup", "unknown")
    elif residual != "none":
        emit("backup_aborted", "backup", "firing")
    else:
        emit("backup_aborted", "backup", "healthy")

    # backup_window_exceeded：截止时间缺失或非法同样按超时告警，绝不静默
    if maintenance.get("recovery_outcome") == "backup_timeout":
        emit("backup_window_exceeded", "backup", "firing")
    elif active_job == "backup":
        if not deadline_valid:
            emit("backup_window_exceeded", "backup", "firing")
        elif now > deadline:
            emit("backup_window_exceeded", "backup", "firing")
        else:
            emit("backup_window_exceeded", "backup", "healthy")
    elif couchdb_up is True or stop_mode != "none":
        emit("backup_window_exceeded", "backup", "healthy")
    else:
        emit("backup_window_exceeded", "backup", "unknown")

    # backup_failed：最新一条已结束记录
    latest = backup.get("latest")
    if not latest:
        emit("backup_failed", "backup", "unknown")
    elif latest.get("is_complete") == 0:
        emit("backup_failed", "backup", "firing")
    else:
        emit("backup_failed", "backup", "healthy")

    # backup_stale_26h
    if backup.get("paused") == "1":
        emit("backup_stale_26h", "backup", "suppressed")
    elif backup.get("schedule_enabled") != "1":
        emit("backup_stale_26h", "backup", "healthy")
    else:
        last_complete = backup.get("last_complete_at")
        if last_complete is None:
            emit("backup_stale_26h", "backup", "unknown")
        elif now - last_complete > BACKUP_STALE_SEC:
            emit("backup_stale_26h", "backup", "firing")
        else:
            emit("backup_stale_26h", "backup", "healthy")

    # disk_crit_85 / disk_warn_70（维护期间继续检查）
    pct = host.get("disk_used_pct")
    crit_state = _hysteresis(pct, RULE_BY_ID["disk_crit_85"]["threshold"],
                             RULE_BY_ID["disk_crit_85"]["recover_threshold"],
                             was_active("disk_crit_85", "disk"))
    emit("disk_crit_85", "disk", crit_state)
    if pct is None:
        emit("disk_warn_70", "disk", "unknown")
    elif crit_state == "firing":
        emit("disk_warn_70", "disk", "suppressed")
    elif pct >= RULE_BY_ID["disk_warn_70"]["threshold"]:
        emit("disk_warn_70", "disk", "firing")
    else:
        emit("disk_warn_70", "disk",
             _hysteresis(pct, RULE_BY_ID["disk_warn_70"]["threshold"],
                         RULE_BY_ID["disk_warn_70"]["recover_threshold"],
                         was_active("disk_warn_70", "disk")))

    # cos_dedup_warn_40g：旧数据（stale != '0'）不能解除
    dedup = cos.get("ref_dedup_bytes")
    cos_active = was_active("cos_dedup_warn_40g", "cos")
    if dedup is None:
        emit("cos_dedup_warn_40g", "cos", "unknown")
    elif dedup >= RULE_BY_ID["cos_dedup_warn_40g"]["threshold"]:
        emit("cos_dedup_warn_40g", "cos", "firing")
    elif dedup < RULE_BY_ID["cos_dedup_warn_40g"]["recover_threshold"] and cos.get("stale") == "0":
        emit("cos_dedup_warn_40g", "cos", "healthy")
    else:
        emit("cos_dedup_warn_40g", "cos", "firing" if cos_active else "unknown")

    # cert_expiring_14d
    ip = host.get("cert_mode") == "ipv4"
    left = host.get("cert_hours_left" if ip else "cert_days_left")
    limit = 48 if ip else RULE_BY_ID["cert_expiring_14d"]["threshold"]
    if stop_mode == "manual_stop_all":
        emit("cert_expiring_14d", "cert", "suppressed")
    elif left is None:
        emit("cert_expiring_14d", "cert", "unknown")
    elif left < limit:
        emit("cert_expiring_14d", "cert", "firing",
             "CRITICAL" if ip and left < 24 else "WARNING")
    else:
        emit("cert_expiring_14d", "cert", "healthy")

    for name in sorted(vaults):
        vault = vaults[name]
        log_status = vault.get("log_window_status")

        # vault_5xx：只有「事件时间已确认落在维护区间内」的 502/503 可抑制；判定依据是请求
        # 发生时间与维护起止区间，而不是采集时刻的维护状态（设计 §4.3、P2-2）。
        total_5xx = vault.get("win_server_err_reqs")
        unexpected_5xx = vault.get("win_server_err_unexpected")
        expected_5xx = vault.get("win_server_err_expected")
        if log_status != "ok" or total_5xx is None:
            emit("vault_5xx", name, "unknown")
        elif total_5xx == 0:
            emit("vault_5xx", name, "healthy")
        elif (unexpected_5xx == 0 and expected_5xx is not None
                and expected_5xx == total_5xx):
            emit("vault_5xx", name, "suppressed")
        else:
            # 缺计数、时间不可确认或存在非预期 5xx：宁可告警也不静默真实错误
            emit("vault_5xx", name, "firing")

        # vault_auth_err_spike：窗口不全保持 unknown
        auth_total = vault.get("auth_err_15m")
        if not vault.get("auth_window_ok") or auth_total is None:
            emit("vault_auth_err_spike", name, "unknown")
        elif auth_total >= auth_threshold:
            emit("vault_auth_err_spike", name, "firing")
        elif auth_total == 0:
            emit("vault_auth_err_spike", name, "healthy")
        else:
            emit("vault_auth_err_spike", name,
                 "firing" if was_active("vault_auth_err_spike", name) else "healthy")

        # vault_frag_high
        frag = vault.get("est_frag_bytes")
        file_bytes = vault.get("file_bytes")
        if vault.get("db_status") != "ok" or frag is None or file_bytes is None:
            emit("vault_frag_high", name, "unknown")
        elif file_bytes == 0:
            emit("vault_frag_high", name, "unknown")  # 比例未知
        elif frag >= 512 * MIB and frag / file_bytes >= 0.30:
            emit("vault_frag_high", name, "firing")
        else:
            emit("vault_frag_high", name, "healthy")

        # vault_inactive：仅配置启用活跃监测的库。基线时间（首次观察）同样参与超期判断，
        # 避免首次建立基线后长期无变化时永远无法触发不活跃告警。
        if vault.get("active_monitor"):
            stamps = [v for v in (vault.get("last_ok_req_at"), vault.get("last_seq_change_at"),
                                  vault.get("seq_baseline_at")) if v is not None]
            baseline = max(stamps) if stamps else None
            if stop_mode != "none":
                emit("vault_inactive", name, "suppressed")
            elif baseline is None:
                emit("vault_inactive", name, "unknown")
            elif now - baseline > inactivity:
                emit("vault_inactive", name, "firing")
            else:
                emit("vault_inactive", name, "healthy")
    return results


# ---------------------------------------------------------------- 告警状态机与冷却

def apply_alert_states(conn, results, now, cooldown_sec=DEFAULT_COOLDOWN_SEC, *, notify=True):
    """落盘本地告警回差和独立的通知周期。缺测或抑制不解除已触发的告警。"""
    pending = []
    with conn:
        for result in results:
            key = alert_key(result["rule_id"], result["target"])
            row = conn.execute(
                "SELECT is_active, COALESCE(is_firing,is_active), first_triggered_at,"
                " last_notified_at, last_summary, last_alert_at, severity FROM alert_states WHERE alert_key=?",
                (key,)).fetchone()
            was_active, was_firing, first_triggered, last_notified, summary, last_alert, previous_severity = (
                row if row else (0, 0, None, None, None, None, None))
            observed = result["state"]
            is_firing = int(observed == "firing" or (was_firing and observed in ("unknown", "suppressed")))
            if is_firing and not was_firing:
                first_triggered = now
                last_alert = None
            if result["rule_id"] == "cert_expiring_14d" and was_firing:
                if observed in ("unknown", "suppressed") and previous_severity:
                    result["severity"] = previous_severity
                elif observed == "firing" and previous_severity == "WARNING" and result["severity"] == "CRITICAL":
                    last_alert = None
            action = None
            if notify:
                cooldown_elapsed = last_alert is None or now - last_alert >= cooldown_sec
                action = notification(observed, was_active, cooldown_elapsed)
                is_active = int(was_active or observed == "firing")
            else:
                is_active = 0
                last_alert = None
            if action == "ALERT":
                summary = "firing"
            elif action == "RESOLVED":
                summary = "resolved"
            conn.execute(
                "INSERT INTO alert_states(alert_key,rule_id,target,severity,is_active,is_firing,"
                "first_triggered_at,last_notified_at,last_alert_at,last_summary) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(alert_key) DO UPDATE SET severity=excluded.severity,"
                "is_active=excluded.is_active,is_firing=excluded.is_firing,"
                "first_triggered_at=excluded.first_triggered_at,last_alert_at=excluded.last_alert_at,"
                "last_summary=excluded.last_summary",
                (key, result["rule_id"], result["target"], result["severity"], is_active, is_firing,
                 first_triggered, last_notified, last_alert, summary))
            if action:
                pending.append({"alert_key": key, "rule_id": result["rule_id"],
                                "target": result["target"], "severity": result["severity"],
                                "action": action, "state": observed})
    return pending


def record_notification(conn, alert_key_value, ok, now, failure_category=None, action=None):
    """记录投递结果：仅成功才推进 ``last_notified_at``；失败写固定故障类别并保留待通知状态。

    ``action`` 为本轮动作（``ALERT`` / ``RESOLVED``）。RESOLVED 只有在投递成功时才清除
    ``is_active`` 并清空 ``last_alert_at``（本轮故障结束，冷却依据作废）；ALERT 成功投递
    才推进 ``last_alert_at``，即本轮故障冷却的唯一依据。``action`` 缺省时按当前激活状态
    推断为 ALERT 投递。失败一律不推进任何冷却依据，下一轮可重试。
    """
    if ok:
        summary = "notified"
    else:
        category = failure_category if failure_category in FAILURE_CATEGORIES else "bad_response"
        summary = "deliver_failed:" + category
    with conn:
        conn.execute("UPDATE alert_states SET last_summary=?, last_notified_at="
                     "CASE WHEN ? THEN ? ELSE last_notified_at END WHERE alert_key=?",
                     (summary, 1 if ok else 0, now, alert_key_value))
        if not ok:
            return
        if action == "RESOLVED":
            conn.execute("UPDATE alert_states SET is_active=0, last_alert_at=NULL WHERE alert_key=?",
                         (alert_key_value,))
            return
        if action is None:
            active = conn.execute("SELECT is_active FROM alert_states WHERE alert_key=?",
                                  (alert_key_value,)).fetchone()
            if not active or not active[0]:
                return
        conn.execute("UPDATE alert_states SET last_alert_at=? WHERE alert_key=?",
                     (now, alert_key_value))


# ---------------------------------------------------------------- 快照构造

def _auth_window(conn, db_name, now):
    rows = conn.execute(
        "SELECT log_window_status, win_auth_err_reqs FROM vault_samples "
        "WHERE db_name=? AND sampled_at > ? AND sampled_at <= ? ORDER BY sampled_at",
        (db_name, now - AUTH_ERR_WINDOW_SEC, now)).fetchall()
    if not rows:
        return None, False
    complete = all(status == "ok" and count is not None for status, count in rows)
    covered = conn.execute(
        "SELECT 1 FROM vault_samples WHERE db_name=? AND sampled_at <= ? LIMIT 1",
        (db_name, now - AUTH_ERR_WINDOW_SEC)).fetchone() is not None
    if not complete or not covered:
        return None, False
    return sum(count for _, count in rows), True


def _safe_diagnostic(value):
    """错误摘要只有符合固定格式（阶段/类别/退出码）时才输出，否则一律 redacted。"""
    if isinstance(value, str) and re.fullmatch(_SAFE_DIAGNOSTIC_RE, value):
        return value
    return None if value is None else "redacted"


def _published_couchdb_recovery(conn, host, maintenance, context):
    """用同一备份窗口内的真实观测判定后续恢复，保留原样本。"""
    if (host.get("couchdb_up") != 0 or maintenance.get("stop_mode") != "none"
            or maintenance.get("active_job") != "none"):
        return
    sampled_at = host["sampled_at"]
    started = context.get("couchdb_probe_started_at")
    observed = context.get("couchdb_observed_at")
    timed = type(started) is int and type(observed) is int and sampled_at <= started <= observed
    # 旧快照没有实测时间。采样轮次起点只能识别可能重叠，不能证明服务恢复在后。
    recovery = conn.execute(
        "SELECT w.started_at,w.ended_at,b.couchdb_restored,"
        " b.couchdb_recovery_probe_started_at,b.couchdb_restored_at"
        " FROM maintenance_windows w JOIN backup_runs b ON w.run_id=b.id"
        " WHERE w.kind='backup' AND w.started_at<=? AND w.ended_at>=?"
        " ORDER BY w.id DESC LIMIT 1",
        (observed, started) if timed else (sampled_at, sampled_at)).fetchone()
    if recovery is not None:
        window_start, window_end, restored, probe_start, restored_at = recovery
        has_probe = (restored == 1 and type(probe_start) is int and type(restored_at) is int
                     and window_start <= probe_start <= restored_at <= window_end)
        if timed and has_probe and restored_at < started:
            # 探活虽在维护结案前，但故障观测明确晚于该探活。
            return
        confirmed = timed and has_probe and window_start <= started and observed < probe_start
        host["couchdb_recovery"] = "confirmed" if confirmed else "awaiting_sample"


def build_status(conn, now, host_sampled_at=None, configuration=None):
    """从已提交记录构造 CLI 与 Web 共用的同一份快照（只读，不写库、不发网络请求）。

    ``host_sampled_at`` 是本轮主机采样的时间戳。给出时只有该时刻的样本才算本轮证据：
    最近一次样本属于更早的轮次时，主机块按缺测处理（全部 unknown），绝不拿上一轮的健康值
    生成新的健康判定。历史样本仍保留在库里，只是不再冒充本轮结果。
    ``host_sampled_at`` 为 ``None`` 表示只读展示路径，沿用最近一次已提交样本。
    """
    row = conn.execute(
        "SELECT stop_mode, active_job, job_started_at, job_deadline_at "
        "FROM maintenance_state WHERE id=1").fetchone()
    maintenance = ({"stop_mode": row[0], "active_job": row[1], "job_started_at": row[2],
                    "job_deadline_at": row[3]} if row else {})

    def kv(key, default=None):
        got = conn.execute("SELECT value FROM system_kv WHERE key=?", (key,)).fetchone()
        return default if got is None else got[0]

    last_complete_at = conn.execute(
        "SELECT MAX(finished_at) FROM backup_runs WHERE is_complete=1").fetchone()[0]
    latest = conn.execute(
        "SELECT finished_at, is_complete, restic_exit_code, snapshot_id FROM backup_runs "
        "WHERE finished_at IS NOT NULL ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
    attempt = conn.execute(
        "SELECT id, trigger_source, started_at, finished_at, stop_duration_sec, paths_verified, "
        "restic_exit_code, is_complete, snapshot_id, couchdb_restored, error_summary, couchdb_restored_at "
        "FROM backup_runs ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1").fetchone()
    complete = conn.execute(
        "SELECT id, trigger_source, started_at, finished_at, snapshot_id, couchdb_restored "
        "FROM backup_runs WHERE is_complete=1 ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
    backup = {
        "schedule_enabled": kv("backup_schedule_enabled", "0"),
        "paused": kv("backup_paused", "0"),
        "last_complete_at": last_complete_at,
        "latest": None if latest is None else {
            "finished_at": latest[0], "is_complete": latest[1],
            "restic_exit_code": latest[2], "snapshot_id": latest[3]},
        # 最近一次尝试（含尚未结束的运行）与最近一次完整成功备份分别记录
        "attempt": None if attempt is None else {
            "run_id": attempt[0], "trigger_source": attempt[1], "started_at": attempt[2],
            "finished_at": attempt[3], "stop_duration_sec": attempt[4],
            "paths_verified": attempt[5], "restic_exit_code": attempt[6],
            "is_complete": attempt[7], "snapshot_id": attempt[8],
            "couchdb_restored": attempt[9], "error_summary": _safe_diagnostic(attempt[10]),
            "couchdb_restored_at": attempt[11]},
        "latest_complete": None if complete is None else {
            "run_id": complete[0], "trigger_source": complete[1], "started_at": complete[2],
            "finished_at": complete[3], "snapshot_id": complete[4],
            "couchdb_restored": complete[5]},
    }

    host_row = conn.execute(
        "SELECT sampled_at, caddy_up, couchdb_up, cert_days_left, disk_used_pct, disk_free_bytes, "
        "mem_avail_bytes, swap_used_bytes FROM host_samples ORDER BY sampled_at DESC LIMIT 1").fetchone()
    # 本轮缺测项保持 NULL（unknown），绝不回填上一轮健康值；只有本轮样本才参与告警判定。
    host_current = host_row is not None and (host_sampled_at is None or host_row[0] == host_sampled_at)
    host = dict(zip(PUBLIC_HOST_KEYS, host_row)) if host_current else {}
    context = {}
    if host_current:
        try:
            saved = json.loads(kv("collect_recovery", "null"))
        except (TypeError, ValueError):
            saved = None
        if isinstance(saved, dict) and saved.get("sampled_at") == host["sampled_at"]:
            context = saved
            maintenance.update(residual_job=context.get("residual"), recovery_outcome=context.get("outcome"))
    mode = context.get("cert_mode")
    hours = context.get("cert_hours_left")
    host["cert_mode"] = mode if mode in ("domain", "ipv4") else None
    host["cert_hours_left"] = hours if mode == "ipv4" and type(hours) is int else None
    _published_couchdb_recovery(conn, host, maintenance, context)

    dedup_raw = kv("cos_ref_dedup_bytes")
    cos = {"ref_dedup_bytes": None if dedup_raw is None else int(dedup_raw),
           "stale": kv("cos_stats_stale")}

    config = configuration or {}
    enabled = config.get("active_vaults", ACTIVE_MONITOR_VAULTS)
    vaults = {}
    latest_rows = conn.execute(
        "SELECT s.db_name, s.db_status, s.log_window_status, s.file_bytes, s.active_bytes, "
        "s.external_bytes, s.est_frag_bytes, s.doc_count, s.doc_del_count, s.last_ok_req_at, "
        "s.last_seq_change_at, s.seq_baseline_at, s.win_ok_reqs, s.win_auth_err_reqs, "
        "s.win_server_err_reqs, s.win_server_err_unexpected, s.win_server_err_expected, s.id "
        "FROM vault_samples s JOIN (SELECT db_name, MAX(sampled_at) AS m FROM vault_samples "
        "GROUP BY db_name) t ON s.db_name=t.db_name AND s.sampled_at=t.m "
        "ORDER BY s.db_name, s.id DESC").fetchall()
    for item in latest_rows:
        name = item[0]
        if name in vaults:
            continue
        total, window_ok = _auth_window(conn, name, now)
        vaults[name] = {
            "db_status": item[1], "log_window_status": item[2], "file_bytes": item[3],
            "active_bytes": item[4], "external_bytes": item[5], "est_frag_bytes": item[6],
            "doc_count": item[7], "doc_del_count": item[8], "last_ok_req_at": item[9],
            "last_seq_change_at": item[10], "seq_baseline_at": item[11],
            "win_ok_reqs": item[12], "win_auth_err_reqs": item[13],
            "win_server_err_reqs": item[14], "win_server_err_unexpected": item[15],
            "win_server_err_expected": item[16],
            "auth_err_15m": total, "auth_window_ok": window_ok,
            "active_monitor": name in enabled,
        }

    alert_rows = conn.execute(
        "SELECT alert_key,is_active,COALESCE(is_firing,is_active),severity FROM alert_states"
        " WHERE is_active=1 OR is_firing=1").fetchall()
    active_alerts = {key: True for key, _, firing, _ in alert_rows if firing}
    pending_resolutions = {key for key, active, firing, _ in alert_rows if active and not firing}
    cert_key = alert_key("cert_expiring_14d", "cert")
    cert_prior_sev = next((sev for key, _, firing, sev in alert_rows
                           if firing and key == cert_key), None)

    status = {"sampled_at": now, "maintenance": maintenance, "backup": backup, "host": host,
              "cos": cos, "vaults": vaults, "active_alerts": active_alerts, "configuration": config,
              "pending_resolutions": pending_resolutions}
    status["alerts"] = evaluate(status, now)
    if cert_prior_sev in ("WARNING", "CRITICAL"):
        for item in status["alerts"]:
            if (item["rule_id"] == "cert_expiring_14d"
                    and item.get("continuity") in ("awaiting_evidence", "suppressed_existing")):
                item["severity"] = cert_prior_sev
    return status


def refresh_status(conn, now):
    """备份起止等主动刷新看板：只读重建快照，不产生新的主机采样，也不改写告警状态。

    主机块沿用最近一次已提交样本并保留其原始 ``sampled_at``，不冒充本轮新采样；
    调用方不得再调用 :func:`write_samples` 写入主机行，也不得调用 :func:`apply_alert_states`，
    因此不会伪造一次健康采样，也不会破坏已发布的有效状态。
    """
    return build_status(conn, now)


def summarize_records(source, records):
    """把原始记录压成允许字段的摘要：只保留计数与时间，不透传原日志、异常或命令行。"""
    counts = {"total": 0, "ok": 0, "auth_err": 0, "server_err": 0, "other": 0}
    first_ts = last_ts = None
    for row in records or ():
        if not isinstance(row, dict):
            continue
        counts["total"] += 1
        status = row.get("status")
        if isinstance(status, int) and not isinstance(status, bool):
            if 200 <= status < 300 or status == 304:
                counts["ok"] += 1
            elif status in (401, 403):
                counts["auth_err"] += 1
            elif 500 <= status < 600:
                counts["server_err"] += 1
            else:
                counts["other"] += 1
        else:
            counts["other"] += 1
        ts = row.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            first_ts = ts if first_ts is None else min(first_ts, ts)
            last_ts = ts if last_ts is None else max(last_ts, ts)
    return {"source": source, "counts": counts, "first_ts": first_ts, "last_ts": last_ts}



def public_log_summary(source, data=None):
    """对发布与 L1 读取共用同一白名单，原始日志字段永远不输出。"""
    data = data if isinstance(data, dict) else {}
    counts = data.get("counts")
    keys = ("total", "ok", "auth_err", "server_err", "other")
    if not isinstance(counts, dict) or not all(type(counts.get(k)) is int and counts[k] >= 0 for k in keys):
        counts = None
    return {"source": source, "counts": None if counts is None else {k: counts[k] for k in keys},
            **{k: data[k] if type(data.get(k)) in (int, float) and math.isfinite(data[k]) else None
               for k in ("first_ts", "last_ts", "sampled_at")}}


def summarize_couchdb(log_result, now):
    if not log_result.ok:
        return public_log_summary("couchdb", {"sampled_at": now})
    events = []
    for line in log_result.stdout.splitlines():
        stamp, _, rest = line.partition(" ")
        level = re.match(r"\[([a-z]+)\]", rest)
        try:
            when = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if when.tzinfo is None or not level:
                raise ValueError
        except ValueError:
            return public_log_summary("couchdb", {"sampled_at": now})
        status = {"error": 500, "critical": 500, "alert": 500, "emergency": 500,
                  "info": 200, "notice": 200, "debug": 200}.get(level[1])
        events.append({"ts": int(when.timestamp()), "status": status})
    return dict(summarize_records("couchdb", events), sampled_at=now)


def read_log_summaries(conn, now, sampled_at):
    summaries = {}
    for source in ("caddy", "couchdb"):
        try:
            data = json.loads(get_kv(conn, "log_summary_" + source, "null"))
        except ValueError:
            data = None
        summaries[source] = public_log_summary(source, data)
    backup = conn.execute(
        "SELECT COALESCE(finished_at,started_at), finished_at, is_complete FROM backup_runs"
        " WHERE COALESCE(finished_at,started_at)>? AND COALESCE(finished_at,started_at)<=?",
        (now - 86400, now)).fetchall()
    summaries["backup"] = dict(summarize_records("backup", (
        {"ts": stamp, "status": None if end is None else (200 if complete else 500)}
        for stamp, end, complete in backup)), sampled_at=now)
    samples = [] if sampled_at is None else conn.execute(
        "SELECT sampled_at,couchdb_up,caddy_up FROM host_samples"
        " WHERE sampled_at>? AND sampled_at<=?", (sampled_at - 900, sampled_at)).fetchall()
    data = dict(summarize_records("monitor", (
        {"ts": stamp, "status": 500 if 0 in (db, caddy) else 200 if db == caddy == 1 else None}
        for stamp, db, caddy in samples)), sampled_at=sampled_at)
    summaries["monitor"] = public_log_summary("monitor", data if samples else None)
    return summaries


# ---------------------------------------------------------------- 静态发布

def sanitize(status):
    """只输出脱敏字段：不含凭据、URL、路径、进程号与错误原文。"""
    backup = status.get("backup") or {}
    attempt = backup.get("attempt")
    complete = backup.get("latest_complete")
    public = {
        "sampled_at": status.get("sampled_at"),
        "maintenance": {key: (status.get("maintenance") or {}).get(key)
                        for key in PUBLIC_MAINTENANCE_KEYS},
        "backup": {
            "schedule_enabled": backup.get("schedule_enabled"),
            "paused": backup.get("paused"),
            "last_complete_at": backup.get("last_complete_at"),
            "attempt": None if not attempt else {key: attempt.get(key)
                                                 for key in PUBLIC_BACKUP_ATTEMPT_KEYS},
            "latest_complete": None if not complete else {key: complete.get(key)
                                                          for key in PUBLIC_BACKUP_COMPLETE_KEYS},
        },
        "host": {key: (status.get("host") or {}).get(key) for key in PUBLIC_HOST_KEYS},
        "cos": {key: (status.get("cos") or {}).get(key) for key in ("ref_dedup_bytes", "stale")},
        "vaults": {name: {key: vault.get(key) for key in PUBLIC_VAULT_KEYS}
                   for name, vault in sorted((status.get("vaults") or {}).items())},
        "alerts": [public_alert(item) for item in (status.get("alerts") or [])],
    }
    recovery = (status.get("host") or {}).get("couchdb_recovery")
    if isinstance(recovery, str) and recovery in COUCHDB_RECOVERY_LABELS:
        public["host"]["couchdb_recovery"] = recovery
    return public


def public_alert(item):
    item = item if isinstance(item, dict) else {}
    result = {key: item.get(key) for key in PUBLIC_ALERT_KEYS}
    continuity = item.get("continuity")
    if isinstance(continuity, str) and continuity in ALERT_CONTINUITY_LABELS:
        result["continuity"] = continuity
    return result


def _atomic_write(path, text):
    path = Path(path)
    tmp = path.with_name(".{}.{}.{}.tmp".format(path.name, os.getpid(), uuid.uuid4().hex))
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def _render_html(public, *, trends=None):
    def esc(value):
        return html.escape("未知" if value is None else str(value))

    def stamp(value):
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(value)) if value else "未知"

    def size(value):
        if value is None:
            return "未知"
        if value < MIB:
            return f"{value / 1024:.1f} KiB"
        if value < GIB:
            return f"{value / MIB:.1f} MiB"
        return f"{value / GIB:.2f} GiB"

    def metrics(title, entries):
        rows = "".join(f"<div><dt>{esc(key)}</dt><dd>{esc(value)}</dd></div>" for key, value in entries)
        return f"<section><h2>{esc(title)}</h2><dl>{rows}</dl></section>"

    def trend(points):
        measured = [(day, file, frag) for day, file, frag in points if file is not None]
        if len(measured) < 2:
            return "<p>趋势需要至少两个有容量采样的自然日。</p>"
        first, last = (datetime.date.fromisoformat(p[0]) for p in (measured[0], measured[-1]))
        span = max(1, (last - first).days)
        scale = max(1, max(max(file, frag or 0) for _, file, frag in measured))
        series = []
        for index, color in ((1, "#15615b"), (2, "#ad511a")):
            segments = []
            segment = []
            for row in points:
                if row[index] is None:
                    if segment:
                        segments.append(segment)
                        segment = []
                    continue
                day = (datetime.date.fromisoformat(row[0]) - first).days
                x = 12 + 296 * day / span
                y = 88 - 72 * row[index] / scale
                segment.append((x, y))
            if segment:
                segments.append(segment)
            for segment in segments:
                if len(segment) == 1:
                    x, y = segment[0]
                    series.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="2.5" fill="{color}"/>')
                else:
                    xy = " ".join(f"{x:.2f},{y:.2f}" for x, y in segment)
                    series.append(f'<polyline points="{xy}" fill="none" stroke="{color}" stroke-width="2.5"/>')
        return (f'<figure><svg role="img" aria-label="每日库文件与碎片变化" viewBox="0 0 320 100">'
                f'<path d="M12 88H308" stroke="#a9beb7"/>{"".join(series)}</svg>'
                f'<figcaption>{first} 至 {last} · <span class="capacity">库文件</span> · '
                f'<span class="fragment">碎片</span> · 纵轴 0 至 {size(scale)}</figcaption></figure>')

    host, backup, maintenance, cos = (public[key] for key in ("host", "backup", "maintenance", "cos"))
    active = [item for item in public["alerts"] if item["state"] == "firing"]
    visible = [item for item in public["alerts"] if item["state"] == "firing" or item.get("continuity")]
    pending_evidence = any(item.get("continuity") == "awaiting_evidence" for item in visible)
    recovery = host.get("couchdb_recovery")
    couchdb_state = {"confirmed": 1, "awaiting_sample": None}.get(recovery, host.get("couchdb_up"))
    stopping = maintenance.get("stop_mode") not in (None, "none") or maintenance.get("active_job") not in (None, "none")
    status, mood = "运行正常", "healthy"
    if active:
        status, mood = ("存在故障", "fault") if any(a["severity"] == "CRITICAL" for a in active) else ("存在告警", "warn")
    elif stopping:
        status, mood = "维护中", "warn"
    elif host.get("caddy_up") == 0 or couchdb_state == 0:
        status, mood = "存在故障", "fault"
    elif pending_evidence:
        status, mood = "告警待确认", "unknown"
    elif not host.get("caddy_up") or not couchdb_state:
        status, mood = "状态未知", "unknown"

    labels = {
        "caddy_down": "HTTPS 入口不可用", "couchdb_down": "CouchDB 不可用",
        "backup_aborted": "发现中断的维护任务", "backup_window_exceeded": "备份超出维护窗口",
        "backup_failed": "最近备份失败", "backup_stale_26h": "完整备份超过 26 小时",
        "disk_crit_85": "磁盘用量达到 85%", "disk_warn_70": "磁盘用量达到 70%",
        "cos_dedup_warn_40g": "快照引用量达到 40 GiB", "cert_expiring_14d": "TLS 证书临近到期",
        "vault_5xx": "同步服务错误", "vault_auth_err_spike": "同步鉴权失败增多",
        "vault_frag_high": "库文件碎片偏高", "vault_inactive": "库长期无活动",
    }
    def alert_line(item):
        title = labels.get(item["rule_id"], item["rule_id"])
        suffix = ALERT_CONTINUITY_LABELS.get(item.get("continuity"))
        parts = (title, item["target"], suffix) if suffix else (title, item["target"])
        return "<li>" + " · ".join(esc(part) for part in parts) + "</li>"

    alert_list = "".join(alert_line(item) for item in visible)
    if not alert_list:
        alert_list = "<li>无活动告警</li>"
    attempt = backup.get("attempt") or {}
    complete = backup.get("latest_complete") or {}
    sampled = public["sampled_at"]
    parts = ["""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>同步与备份状态</title>
<style>
:root{color-scheme:light;font-family:system-ui,sans-serif;background:#eef4f0;color:#172c26}
*{box-sizing:border-box}
body{margin:0}
main{width:min(70rem,100%);margin:auto;padding:clamp(1rem,4vw,3.5rem)}
h1{margin:.1rem 0 .6rem;font-size:clamp(1.75rem,4vw,3rem);letter-spacing:-.035em}
h2{margin:0 0 1rem;font-size:1.08rem}
p{margin:.5rem 0;color:#425d54}
header{margin-bottom:1.25rem}
.lead{display:flex;align-items:center;gap:.75rem;flex-wrap:wrap}
.state{border-radius:2rem;padding:.3rem .75rem;background:#d7eae1;color:#135646;font-weight:700}
.state.warn{background:#fcebcf;color:#754700}
.state.fault{background:#fae4df;color:#8c2822}
.state.unknown{background:#e6ecea;color:#465c55}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
section,article{background:#fff;border:1px solid #d3e3db;border-radius:.85rem;padding:1.15rem;min-width:0}
dl{margin:0}dl div{display:grid;grid-template-columns:minmax(6rem,1fr) minmax(0,1.4fr);gap:.6rem;padding:.47rem 0;border-top:1px solid #e9f0eb}
dt{color:#37554a}dd{margin:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
ul{padding-left:1.2rem;margin:0}li+li{margin-top:.4rem}
.vaults{margin-top:1.45rem}figure{margin:1rem 0 0}svg{display:block;width:100%;max-height:10rem;background:#f4f8f5;border-radius:.4rem}
figcaption{padding-top:.45rem;font-size:.82rem;color:#425d54}.capacity{color:#15615b}.fragment{color:#8e4216}
@media(max-width:38rem){.grid{grid-template-columns:minmax(0,1fr)}section,article{padding:1rem}dl div{grid-template-columns:minmax(5.6rem,1fr) minmax(0,1.3fr)}}
</style></head><body><main>""",
             f'<header><h1>同步与备份状态</h1><div class="lead"><span class="state {mood}">{status}</span>'
             f'<p>采样于 <time id="sample" data-epoch="{esc(sampled)}">{esc(stamp(sampled))}</time>'
             '<strong id="stale" hidden> · 采样已过期</strong></p></div></header><div class="grid">',
             f'<section><h2>告警</h2><ul>{alert_list}</ul></section>']
    parts.append(metrics("服务与磁盘", [
        ("CouchDB", COUCHDB_RECOVERY_LABELS.get(recovery, {1: "正常", 0: "不可用"}.get(couchdb_state))),
        ("Caddy", {1: "正常", 0: "不可用"}.get(host.get("caddy_up"))),
        ("维护任务", {"none": "空闲", "backup": "备份", "compact": "压缩",
                      "restore_verify": "隔离恢复"}.get(maintenance.get("active_job"))),
        (("证书剩余小时", host.get("cert_hours_left")) if host.get("cert_mode") == "ipv4"
         else ("证书剩余天数", host.get("cert_days_left"))),
        ("磁盘用量", None if host.get("disk_used_pct") is None else f'{host["disk_used_pct"]}%'),
        ("磁盘可用", size(host.get("disk_free_bytes"))),
        ("可用内存", size(host.get("mem_avail_bytes"))),
    ]))
    parts.append(metrics("最近一次备份尝试", [
        ("结果", "无记录" if not attempt else "进行中" if attempt["finished_at"] is None
         else "完整" if attempt["is_complete"] else "失败"),
        ("开始", stamp(attempt.get("started_at"))),
        ("结束", stamp(attempt.get("finished_at"))),
        ("停库秒数", attempt.get("stop_duration_sec")),
        ("CouchDB 原态", {1: "已确认", 0: "未恢复"}.get(attempt.get("couchdb_restored"))),
        ("恢复确认", stamp(attempt.get("couchdb_restored_at"))),
    ]))
    parts.append(metrics("最近完整快照", [
        ("完成时间", stamp(complete.get("finished_at")) if complete else "无记录"),
        ("快照 ID", complete.get("snapshot_id")),
        ("COS 快照引用量", size(cos.get("ref_dedup_bytes"))),
        ("引用量状态", {"1": "过期", "0": "已刷新"}.get(cos.get("stale"))),
        ("COS 计费用量", "以腾讯云控制台为准"),
    ]))
    parts.append('</div><div class="vaults"><h2>分库</h2><div class="grid">')
    if not public["vaults"]:
        parts.append("<p>暂无分库采样。</p>")
    for name, vault in public["vaults"].items():
        block = metrics(name, [
            ("库状态", {"ok": "正常", "stopped": "停库", "error": "故障"}.get(vault["db_status"])),
            ("库文件", size(vault["file_bytes"])),
            ("碎片", size(vault["est_frag_bytes"])),
            ("删除墓碑", vault["doc_del_count"]),
            ("最近成功请求", stamp(vault["last_ok_req_at"])),
            ("最近序列推进", stamp(vault["last_seq_change_at"])),
            ("鉴权失败", vault["win_auth_err_reqs"]),
            ("服务错误", vault["win_server_err_reqs"]),
        ])
        parts.append(block.removesuffix("</section>") + trend((trends or {}).get(name, [])) + "</section>")
    parts.append("""</div></div></main><script>
const observed = Number(document.getElementById("sample").dataset.epoch);
function updateFreshness() {
  document.getElementById("stale").hidden = !(observed > 0 && Date.now() / 1000 - observed > 900);
}
updateFreshness();
setInterval(updateFreshness, 60000);
</script></body></html>""")
    return "\n".join(parts) + "\n"

def publish(status, out_dir, *, summaries=None, trends=None):
    """生成 status.json 与 index.html；同目录唯一临时文件 + os.replace 原子替换。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    public = sanitize(status)
    _atomic_write(out_dir / "status.json",
                  json.dumps(public, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    _atomic_write(out_dir / "index.html", _render_html(public, trends=trends))
    if summaries is not None:
        logs = out_dir / "logs"
        logs.mkdir(exist_ok=True)
        for source, summary in summaries.items():
            _atomic_write(logs / (source + ".json"),
                          json.dumps(public_log_summary(source, summary), ensure_ascii=False) + "\n")
    return {"status_json": out_dir / "status.json", "index_html": out_dir / "index.html"}


def read_published(out_dir):
    """只读已发布的 status.json；未发布时返回 None。无任何写文件或网络副作用。"""
    path = Path(out_dir) / "status.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None


# ---------------------------------------------------------------- 飞书通知

def _sign(timestamp, secret):
    return base64.b64encode(hmac.digest("{}".format(timestamp).encode() + b"\n" + secret.encode(),
                                       b"", "sha256")).decode()


def send_feishu(webhook, secret, text, opener=None, now=None):
    """发送 Webhook v2 文本消息。仅 HTTP 200 且 JSON ``code == 0`` 记投递成功。

    返回 ``{"ok", "category", "code"}``；``category`` 取自固定集合，异常字符串与完整 URL
    都不进入返回值。``opener`` 可注入（测试用模拟响应或本机回环）。
    """
    if opener is None:
        opener = urllib.request.urlopen
    timestamp = int(time.time() if now is None else now)
    payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        payload["timestamp"] = str(timestamp)
        payload["sign"] = _sign(timestamp, secret)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(webhook, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        response = opener(request, timeout=10)
        status = getattr(response, "status", None)
        if status is None and hasattr(response, "getcode"):
            status = response.getcode()
        raw = response.read()
    except (urllib.error.URLError, OSError, ValueError):
        return {"ok": False, "category": "network", "code": None}
    try:
        if hasattr(response, "close"):
            response.close()
    except Exception:
        pass
    if status != 200:
        return {"ok": False, "category": "http_status", "code": None}
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "category": "bad_response", "code": None}
    if not isinstance(data, dict):
        return {"ok": False, "category": "bad_response", "code": None}
    code = data.get("code")
    # 必须存在真正的 int（bool 是 int 子类，同样拒绝），不得用 StatusCode 兜底。
    if type(code) is not int:
        return {"ok": False, "category": "bad_response", "code": None}
    if code != 0:
        return {"ok": False, "category": "feishu_code", "code": code}
    return {"ok": True, "category": None, "code": 0}
