"""宿主机备份 / 隔离恢复 / 逐库压缩 / 快照保护的判定逻辑（A3）。

本模块只做判定与状态记录，不连接 SSH、Docker 守护进程或云服务，也不执行任何破坏性
命令（forget / prune / GC / 覆盖恢复）。所有外部交互都通过注入的命令、HTTP、时钟和
文件对象完成；默认实现才使用 subprocess / os。

诊断信息只保留「阶段 / 类别 / 退出码」，原始报错、URL、路径和环境值不进入返回值、
数据库或日志。
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from collections import namedtuple
from pathlib import Path

from opslib.state import checkpoint, get_kv, set_kv

GIB = 1024 ** 3
MARGIN_BYTES = 5 * GIB

# 备份来源模型（需求 §4.2、设计 §2.2）：正式部署使用两棵不同的目录树，
#   数据根 /var/lib/obsidian-livesync 与工程根 /opt/obsidian-sync-deploy。
# 下面每一项都写成 (所属根, 相对名, 类型)，生产备份预检与隔离恢复核验共用同一份定义。
DATA_ROOT_DEFAULT = Path("/var/lib/obsidian-livesync")
PROJECT_ROOT_DEFAULT = Path("/opt/obsidian-sync-deploy")

DATA_SOURCES = (
    ("couchdb-data", "dir"),
    ("couchdb-config", "dir"),
)
PROJECT_SOURCES = (
    ("docker/docker-compose.yml", "file"),
    ("docker/.env", "file"),
    ("docker/config/livesync.ini", "file"),
    ("DEPLOYED_COMMIT", "file"),
    ("docker/DEPLOYED_IMAGES.txt", "file"),
)
# 设计规定的附加必备项（Caddyfile）
ADDITIONAL_PROJECT_SOURCES = (("docker/config/Caddyfile", "file"),)

# 兼容既有引用的相对名元组：七项必备 + 一项附加
REQUIRED_SOURCES = tuple(name for name, _ in DATA_SOURCES + PROJECT_SOURCES)
ADDITIONAL_SOURCES = tuple(name for name, _ in ADDITIONAL_PROJECT_SOURCES)

# restic 还原绝对路径后的目录树（隔离恢复目录内）
RESTORED_DATA_ROOT = "var/lib/obsidian-livesync"
RESTORED_PROJECT_ROOT = "opt/obsidian-sync-deploy"

_FULL_ID_RE = re.compile(r"[0-9a-f]{64}")
_SHORT_ID_RE = re.compile(r"[0-9a-f]{8,64}")
_HEX64_ANY_RE = re.compile(r"[0-9a-fA-F]{64}")

# 固定诊断类别：只允许这些值出现在记录里
DIAGNOSTIC_CATEGORIES = ("password_or_auth", "repo_lock", "network", "source_read", "unknown")
_SAFE_DIAGNOSTIC_RE = re.compile(r"stage=[a-z_]{1,32} category=[a-z_]{1,32} exit=-?\d{1,4}")

REUSE_RECORD_KEY = "restore_verify_reuse"


# --------------------------------------------------------------------------- #
# 纯判定函数
# --------------------------------------------------------------------------- #
def require_idle(db: sqlite3.Connection) -> None:
    """maintenance_state 缺失或仍有在途任务时拒绝新操作，且不修改任何记录。"""
    row = db.execute("SELECT active_job FROM maintenance_state WHERE id=1").fetchone()
    if row is None or row[0] != "none":
        raise RuntimeError("维护记录待处置")


def _resolved(path):
    """解析符号链接后的真实路径；无法解析时返回 None（调用方一律按不合格处理）。"""
    try:
        return Path(path).resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def _within(root_resolved: Path, path) -> bool:
    """path 解析后的真实归属是否仍在 root_resolved 之内（含 root 自身）。"""
    resolved = _resolved(path)
    if resolved is None:
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def manifest(root: Path) -> dict:
    """停库静止后、restic 读取前采集的数据/配置文件清单。

    返回 {相对 root 的 posix 路径: [size, sha256hex]}。遍历或读取失败必须抛出，
    调用方据此进入退出恢复流程；不得静默跳过任何文件。

    任何指向 root 之外的符号链接（含中间目录）都必须抛出，不得跟随读取树外内容。
    """
    root = Path(root)
    files = {}
    root_resolved = _resolved(root)
    if root_resolved is None:
        raise ValueError("清单根目录无法解析")

    def raise_walk_error(error):
        raise error

    for directory in ("couchdb-data", "couchdb-config"):
        base = root / directory
        if not base.is_dir():
            raise FileNotFoundError(f"必备数据目录缺失: {directory}")
        if not _within(root_resolved, base):
            raise ValueError(f"必备数据目录越出根目录: {directory}")
        for folder, dirnames, names in os.walk(base, onerror=raise_walk_error):
            for name in dirnames:
                path = Path(folder, name)
                if not _within(root_resolved, path):
                    raise ValueError(
                        f"清单条目越出根目录: {path.relative_to(root).as_posix()}")
            for name in names:
                path = Path(folder, name)
                if not _within(root_resolved, path):
                    raise ValueError(
                        f"清单条目越出根目录: {path.relative_to(root).as_posix()}")
                with path.open("rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    digest = hashlib.sha256()
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(block)
                files[path.relative_to(root).as_posix()] = [size, digest.hexdigest()]
    return files


def compare_manifests(before: dict, after: dict) -> bool:
    """路径集合、大小或 SHA-256 任一差异即失败；完全相等返回 True。"""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if set(before) != set(after):
        return False
    for path, entry in before.items():
        other = after[path]
        if not isinstance(entry, (list, tuple)) or not isinstance(other, (list, tuple)):
            return False
        if len(entry) != 2 or len(other) != 2:
            return False
        if int(entry[0]) != int(other[0]) or str(entry[1]) != str(other[1]):
            return False
    return True


def enough_space(free_bytes: int, required_bytes: int) -> bool:
    return free_bytes >= required_bytes + MARGIN_BYTES


def compact_required_bytes(active_bytes: int) -> int:
    """ceil(active * 1.2)，整数运算避免浮点误差。"""
    return (6 * int(active_bytes) + 4) // 5


def restore_required_bytes(restore_bytes: int) -> int:
    return int(restore_bytes) + MARGIN_BYTES


def restore_space_ok(free_bytes: int, restore_bytes: int) -> bool:
    return int(free_bytes) >= restore_required_bytes(restore_bytes)


def free_bytes(path) -> int:
    """目标目录所在文件系统的可用字节（os.statvfs 的 f_bavail * f_frsize）。"""
    stat = os.statvfs(str(path))
    return stat.f_bavail * stat.f_frsize


def source_specs(include_additional: bool = True) -> tuple:
    """统一来源定义：[(根类别, 相对名, 类型)]，顺序即 REQUIRED_SOURCES + ADDITIONAL_SOURCES。"""
    specs = [("data", name, kind) for name, kind in DATA_SOURCES]
    specs += [("project", name, kind) for name, kind in PROJECT_SOURCES]
    if include_additional:
        specs += [("project", name, kind) for name, kind in ADDITIONAL_PROJECT_SOURCES]
    return tuple(specs)


def source_paths(data_root, project_root, include_additional: bool = True) -> list:
    """按统一来源定义生成绝对路径列表（数据根与工程根各自拼接）。"""
    data_root, project_root = Path(data_root), Path(project_root)
    paths = []
    for root_kind, name, _ in source_specs(include_additional):
        base = data_root if root_kind == "data" else project_root
        paths.append(base / name)
    return paths


def _source_problem(path: Path, kind: str, root=None):
    """返回 None（合格）或固定问题类别。

    类别：missing / not_a_directory / not_a_file / unreadable / outside_root。
    传入 root 时，先按解析后的真实归属判断是否越出该根：必备来源不得通过指向树外的
    符号链接（含中间目录）绕过类型与隔离检查。
    """
    if root is not None:
        root_resolved = _resolved(root)
        if root_resolved is None or not _within(root_resolved, path):
            return "outside_root"
    try:
        exists = path.exists()
    except OSError:
        return "missing"
    if not exists:
        return "missing"
    if kind == "dir" and not path.is_dir():
        return "not_a_directory"
    if kind == "file" and not path.is_file():
        return "not_a_file"
    if not os.access(path, os.R_OK):
        return "unreadable"
    if kind == "dir" and not os.access(path, os.X_OK):
        return "unreadable"
    return None


def source_problems(data_root, project_root, include_additional: bool = True) -> dict:
    """{相对名: 问题类别}；全部合格返回空字典。只含相对名与固定类别，不含绝对路径。"""
    problems = {}
    for (root_kind, name, kind), path in zip(
            source_specs(include_additional),
            source_paths(data_root, project_root, include_additional)):
        base = data_root if root_kind == "data" else project_root
        problem = _source_problem(path, kind, root=base)
        if problem is not None:
            problems[name] = problem
    return problems


def missing_sources(data_root, project_root) -> list:
    """返回不合格的必备来源相对名列表（七项 + Caddyfile）；全部齐备返回空列表。

    两个根必须显式传入：数据根与工程根是两棵不同的目录树，不得合并为同一 root。
    类型错误、不可读、缺失以及解析后越出所属根目录（符号链接）一样算不合格。
    """
    return list(source_problems(data_root, project_root))


def restored_roots(restore_dir):
    """restic 还原绝对路径后的两棵目录树：(数据根, 工程根)。

    只做路径拼接，不做任何校验：现有调用方会在目录尚未创建时用它取得路径。
    需要校验恢复上下文时必须使用 check_restored_roots() / missing_restored_sources()。
    """
    base = Path(restore_dir)
    return base / RESTORED_DATA_ROOT, base / RESTORED_PROJECT_ROOT


def check_restored_roots(restore_dir):
    """恢复上下文的可信边界校验，返回 (数据根, 工程根)。

    可信边界是**解析后的 RESTORE_DIR 本身**。数据根与工程根解析后的真实路径必须仍位于
    该边界之内；上层目录（如 $RESTORE_DIR/var、$RESTORE_DIR/opt）或根本身被符号链接
    重定向到隔离恢复目录之外时一律抛错，绝不把重定向后的派生根当作可信根。

    无法可靠解析边界或根目录时同样拒绝。该检查必须先于任何读取树外文件内容、生成恢复
    清单或把路径交给后续验证容器的动作。
    """
    boundary = _resolved(Path(restore_dir))
    if boundary is None:
        raise ValueError("隔离恢复目录无法解析")
    data_root, project_root = restored_roots(restore_dir)
    for label, root in ((RESTORED_DATA_ROOT, data_root), (RESTORED_PROJECT_ROOT, project_root)):
        if not _within(boundary, root):
            raise ValueError(f"恢复根目录越出隔离恢复目录: {label}")
    return data_root, project_root


def missing_restored_sources(restore_dir) -> list:
    """隔离恢复核验复用同一来源定义；还原目录内保持 var/lib/... 与 opt/... 两棵树。

    先按解析后的 RESTORE_DIR 校验两棵树的真实归属（见 check_restored_roots），越界即
    抛错拒绝整个恢复核验；随后才做必备来源的存在性、类型、可读性与逐项归属检查。
    """
    data_root, project_root = check_restored_roots(restore_dir)
    return missing_sources(data_root, project_root)


def restored_manifest(restore_dir) -> dict:
    """隔离恢复上下文的数据清单：先校验恢复边界，再复用生产 manifest() 的扫描规则。"""
    data_root, _ = check_restored_roots(restore_dir)
    return manifest(data_root)


def _is_full_id(value) -> bool:
    return isinstance(value, str) and bool(_FULL_ID_RE.fullmatch(value))


def resolve_full_id(candidates, wanted: str) -> str:
    """把 restic `snapshots --json` 的候选唯一解析为 64 位十六进制全 ID。

    wanted 可以是 8 位短 ID 或完整 ID。歧义（多个不同全 ID 命中）或找不到均抛 ValueError。
    """
    if not isinstance(wanted, str):
        raise ValueError("目标快照 ID 无效")
    wanted = wanted.strip().lower()
    if not _SHORT_ID_RE.fullmatch(wanted):
        raise ValueError("目标快照 ID 无效")
    matches = set()
    for item in candidates or []:
        if not isinstance(item, dict):
            continue
        full = item.get("id")
        if not _is_full_id(full):
            continue
        full = full.lower()
        short = item.get("short_id")
        short = short.lower() if isinstance(short, str) else None
        if wanted == full or (short is not None and wanted == short):
            matches.add(full)
        elif len(wanted) < 64 and full.startswith(wanted):
            matches.add(full)
    if len(matches) != 1:
        raise ValueError("快照 ID 无法唯一解析")
    return matches.pop()


def _valid_removal_groups(groups) -> bool:
    """``forget --dry-run --json`` 必须是分组数组：每组为对象，``remove`` 缺省或为对象数组，
    每个对象必须带字符串 ``id``。``{}`` / ``null`` / ``[1]`` 等一律不是合法结构。"""
    if not isinstance(groups, list):
        return False
    for group in groups:
        if not isinstance(group, dict):
            return False
        items = group.get("remove")
        if items is None:  # 缺省或 null：本组没有待删项（restic 保留组的正常形态）
            continue
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                return False
    return True


def removals(groups: list, protected: str, confirmed: str) -> list:
    if protected != confirmed or not re.fullmatch(r"[0-9a-f]{64}", protected):
        raise ValueError("保护快照与本次生产记录不符")
    if not _valid_removal_groups(groups):
        raise ValueError("预演结果不是 restic 分组结构")
    ids = {item["id"] for group in groups for item in (group.get("remove") or [])}
    if not all(re.fullmatch(r"[0-9a-f]{64}", item) for item in ids):
        raise ValueError("预演未返回有效全 ID")
    return sorted(ids - {protected})


_ERROR_RULES = (
    ("password_or_auth", (
        "wrong password", "invalid password", "no password", "unable to read password",
        "unauthorized", "access denied", "accessdenied", "invalidaccesskeyid",
        "signature does not match", "forbidden", "authentication failed", "invalid credentials",
    )),
    ("repo_lock", (
        "already locked", "unable to create lock", "lock file", "repository lock",
        "failed to lock", "stale lock",
    )),
    ("network", (
        "connection refused", "no such host", "name resolution", "network is unreachable",
        "timed out", "timeout", "dial tcp", "tls handshake", "certificate",
        "temporary failure", "connection reset", "eof",
    )),
    ("source_read", (
        "permission denied", "no such file or directory", "input/output error",
        "failed to read", "unable to read", "read-only file system", "is a directory",
    )),
)


def classify_restic_error(text) -> str:
    """把任意诊断文本映射为固定类别；绝不回显原文、URL、路径或凭据。"""
    if not isinstance(text, str) or not text.strip():
        return "unknown"
    lowered = text.lower()
    for category, keywords in _ERROR_RULES:
        for keyword in keywords:
            if keyword in lowered:
                return category
    return "unknown"


def diagnostic(stage: str, text, exit_code) -> str:
    """生成可入库的脱敏诊断：只含阶段、类别、退出码。"""
    stage_token = re.sub(r"[^a-z_]", "_", str(stage).lower())[:32] or "unknown"
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = -1
    return f"stage={stage_token} category={classify_restic_error(text)} exit={code}"


def sanitize_diagnostic(text, exit_code=None) -> str:
    """只接受符合脱敏格式的诊断；其余一律降级为 unknown，绝不原样落库。"""
    if isinstance(text, str) and _SAFE_DIAGNOSTIC_RE.fullmatch(text.strip()):
        return text.strip()
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = -1
    return f"stage=unknown category=unknown exit={code}"


def _load_summary(summary):
    if isinstance(summary, str):
        try:
            summary = json.loads(summary)
        except (TypeError, ValueError):
            return None
    return summary if isinstance(summary, dict) else None


def _summary_id_matches_full_id(summary_id, full_id) -> bool:
    """summary 的 snapshot_id 必须唯一对应传入的 64 位全 ID。

    复用 resolve_full_id 做唯一性校验：短 ID（>=8 位）或完整 ID 均可，长度不足、
    非法字符、指向另一快照或无法唯一解析一律为假。
    """
    if not _is_full_id(full_id):
        return False
    try:
        return resolve_full_id([{"id": full_id}], summary_id) == full_id
    except ValueError:
        return False


def manifest_valid(manifest_json) -> bool:
    """静止清单是否有效。

    必须是合法 JSON 对象且非空；每个键为非空相对路径字符串；每个值为长度 2 的列表
    ``[size, sha256hex]``，size 为非负整数（布尔不算），sha256hex 为 64 位十六进制。
    入库前必须传入 JSON 文本（finish_backup 只接受字符串，避免把 Python repr 写进
    quiesced_manifest_json）。
    """
    data = manifest_json
    if isinstance(data, (str, bytes, bytearray)):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return False
    if not isinstance(data, dict) or not data:
        return False
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip() or key.startswith("/"):
            return False
        if not isinstance(value, list) or len(value) != 2:
            return False
        size, digest = value
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return False
        if not isinstance(digest, str) or not _HEX64_ANY_RE.fullmatch(digest):
            return False
    return True


def judge_backup(exit_code, summary, full_id) -> bool:
    """是否可标记 is_complete=1。

    退出码必须为 0、summary 必须含有效 snapshot_id、已唯一解析出 64 位全 ID，且
    summary 的 snapshot_id 必须唯一对应该全 ID。退出码 3 或缺少有效 summary 时返回
    False，调用方据此维持上次完整记录。
    """
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        return False
    if code != 0:
        return False
    data = _load_summary(summary)
    if data is None:
        return False
    snapshot_id = data.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        return False
    return _summary_id_matches_full_id(snapshot_id, full_id)


# --------------------------------------------------------------------------- #
# 状态记录
# --------------------------------------------------------------------------- #
def _set_job(db, now, active_job, target=None, prev_couchdb_up=None,
             deadline_at=None, job_pid=None) -> None:
    db.execute(
        "UPDATE maintenance_state SET active_job=?, job_target=?, job_prev_couchdb_up=?,"
        " job_started_at=?, job_deadline_at=?, job_pid=?, job_container_id=NULL, updated_at=? WHERE id=1",
        (active_job, target,
         1 if prev_couchdb_up is None else int(bool(prev_couchdb_up)),
         now if active_job != "none" else None,
         deadline_at, job_pid, now),
    )


def _clear_job_sql(db: sqlite3.Connection, now: int) -> None:
    db.execute(
        "UPDATE maintenance_state SET active_job='none', job_target=NULL,"
        " job_started_at=NULL, job_deadline_at=NULL, job_pid=NULL, job_container_id=NULL, updated_at=?"
        " WHERE id=1",
        (now,),
    )


def clear_job(db: sqlite3.Connection, now: int) -> None:
    """任务正常收尾后清标（保留 stop_mode 不变）。"""
    with db:
        _clear_job_sql(db, now)


# --------------------------------------------------------------------------- #
# 实际停库维护区间（P2-1）
# --------------------------------------------------------------------------- #
MAINTENANCE_KINDS = ("backup", "manual_stop", "compact", "restore_verify")
STOP_MODES = ("none", "manual_stop", "manual_stop_all")
MANUAL_MODES = ("manual_stop", "manual_stop_all")

# 当前这一轮人工停机所关联的实际停库窗口 id（system_kv）。
# 仅凭全局 stop_mode 无法区分「同一次停机」与「上一轮遗留的未闭合窗口」，因此在开启
# 实际人工停机窗口时建立关联，在解除人工停机或开始新一轮人工停机时作废关联。
MANUAL_WINDOW_KEY = "manual_stop_window_id"


def current_manual_window_id(db):
    """当前这一轮人工停机关联的实际停库窗口 id；无有效关联时返回 None。"""
    raw = get_kv(db, MANUAL_WINDOW_KEY)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _set_manual_window_id(db, window_id, now):
    set_kv(db, MANUAL_WINDOW_KEY, int(window_id), now)


def _clear_manual_window_id(db):
    db.execute("DELETE FROM system_kv WHERE key=?", (MANUAL_WINDOW_KEY,))


def set_stop_mode(db, now, mode):
    """登记人工停机状态（stop_mode），与 active_job 正交；供生产处理器直接调用。

    解除人工停机（mode='none'）或从 none 进入新一轮人工停机时，作废上一轮的窗口关联：
    历史遗留的未闭合窗口不得被新一轮人工停机重新激活。同一次实际停机内在两种有效模式
    之间切换时保留当前关联，不丢失当前可信区间。
    """
    if mode not in STOP_MODES:
        raise ValueError("停机状态无效")
    _require_stamp(now, "状态时间")
    with db:
        row = db.execute("SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()
        previous = "none" if row is None else row[0]
        db.execute("UPDATE maintenance_state SET stop_mode=?, updated_at=? WHERE id=1", (mode, now))
        if mode == "none" or (previous == "none" and mode in MANUAL_MODES):
            _clear_manual_window_id(db)



def _require_stamp(value, label):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是 Unix 纪元秒整数")
    return value


def open_maintenance_window(db, now, kind, run_id=None, deadline_at=None, note=None):
    """记录 CouchDB 实际停止的时间点，返回区间 id。

    任务起止时间不等于实际停库起止时间：本函数只登记「服务真正停了」的那一刻，
    由后续生产处理器在确认容器 exited 后调用。

    kind='manual_stop' 时同时把该窗口登记为当前这一轮人工停机的关联窗口（同一事务），
    使未闭合窗口的归属可核验；上一轮遗留的关联在此被新窗口取代。
    """
    if kind not in MAINTENANCE_KINDS:
        raise ValueError("维护区间类型无效")
    _require_stamp(now, "维护区间开始时间")
    with db:
        cursor = db.execute(
            "INSERT INTO maintenance_windows(kind, run_id, started_at, ended_at, deadline_at, note)"
            " VALUES(?,?,?,NULL,?,?)", (kind, run_id, now, deadline_at, note))
        window_id = int(cursor.lastrowid)
        if kind == "manual_stop":
            _set_manual_window_id(db, window_id, now)
        return window_id


def close_maintenance_window(db, window_id, now):
    """按 id 精确结束一个区间；不会结束其他区间（例如人工停机）。

    人工停机期间执行备份时，备份只关闭自己开启的区间，人工维护区间保持未闭合。
    关闭的若正是当前关联的人工停机窗口，则同时解除关联（同一事务）。
    """
    _require_stamp(now, "维护区间结束时间")
    with db:
        row = db.execute("SELECT started_at, ended_at FROM maintenance_windows WHERE id=?",
                         (window_id,)).fetchone()
        if row is None:
            raise ValueError("维护区间不存在")
        if row[1] is not None:
            raise ValueError("维护区间已结束")
        if now < row[0]:
            raise ValueError("维护区间结束时间早于开始时间")
        db.execute("UPDATE maintenance_windows SET ended_at=? WHERE id=?", (now, window_id))
        if current_manual_window_id(db) == window_id:
            _clear_manual_window_id(db)


def finish_manual_stop(db, window_id, now):
    """正常恢复 CouchDB 并确认服务健康后，在同一事务内结束本次人工停机。

    精确闭合本次窗口、解除当前人工停机窗口关联、把 stop_mode 恢复为 none；任一步失败
    整体回滚，不留下「只闭合窗口」「只清 stop_mode」的半提交状态。只能结束当前关联的
    那一个窗口：归属不明确时拒绝，避免给历史残留窗口补写结束时间。
    供后续生产 start/stop 处理器直接调用；本函数不执行任何真实容器启停。
    """
    _require_stamp(now, "维护区间结束时间")
    if isinstance(window_id, bool) or not isinstance(window_id, int):
        raise ValueError("维护区间 id 无效")
    with db:
        row = db.execute("SELECT kind, started_at, ended_at FROM maintenance_windows WHERE id=?",
                         (window_id,)).fetchone()
        if row is None:
            raise ValueError("维护区间不存在")
        kind, started_at, ended_at = row
        if kind != "manual_stop":
            raise ValueError("不是人工停机维护区间")
        if ended_at is not None:
            raise ValueError("维护区间已结束")
        if now < started_at:
            raise ValueError("维护区间结束时间早于开始时间")
        if current_manual_window_id(db) != window_id:
            raise ValueError("该区间不是当前人工停机关联的窗口，拒绝结束")
        db.execute("UPDATE maintenance_windows SET ended_at=? WHERE id=?", (now, window_id))
        _clear_manual_window_id(db)
        db.execute("UPDATE maintenance_state SET stop_mode='none', updated_at=? WHERE id=1", (now,))
    return window_id



def maintenance_windows(db, since=None, until=None):
    """返回与 [since, until] 有交集的全部区间（按 id 升序的 dict 列表）。

    区间独立于 maintenance_state 清标而保留，任务清标后巡检仍能取得历史区间。
    """
    rows = db.execute(
        "SELECT id, kind, run_id, started_at, ended_at, deadline_at, note"
        " FROM maintenance_windows ORDER BY id").fetchall()
    result = []
    for row in rows:
        item = dict(zip(("id", "kind", "run_id", "started_at", "ended_at", "deadline_at", "note"), row))
        if since is not None and item["ended_at"] is not None and item["ended_at"] < since:
            continue
        if until is not None and item["started_at"] > until:
            continue
        result.append(item)
    return result


def _valid_stamp(value):
    """Unix 纪元秒整数（布尔值一律视为非法）。"""
    return not isinstance(value, bool) and isinstance(value, int)


def _current_maintenance_state(db):
    row = db.execute(
        "SELECT stop_mode, active_job, job_started_at, job_deadline_at"
        " FROM maintenance_state WHERE id=1").fetchone()
    if row is None:
        return {"stop_mode": "none", "active_job": "none",
                "job_started_at": None, "job_deadline_at": None}
    return dict(zip(("stop_mode", "active_job", "job_started_at", "job_deadline_at"), row))


def _backup_run_row(db, run_id):
    if not _valid_stamp(run_id):
        return None
    return db.execute("SELECT id, started_at, finished_at FROM backup_runs WHERE id=?",
                      (run_id,)).fetchone()


def _unclosed_window_trusted(db, item, state, now):
    """未闭合区间是否可信：必须能够归属于当前确实仍在运行的那一次维护。

    仅凭「全局维护状态非空」不足以重新信任上一轮遗留的未闭合窗口——两次维护之间发生的
    真实 502/503 会被错误抑制。归属判断依据：
    - 人工停库区间：只看 stop_mode 是否为 manual_stop / manual_stop_all，不受任何
      active_job 影响（人工停机期间执行备份不得提前结束人工区间，也不得被备份激活）。
    - 备份区间：必须 kind=backup、active_job='backup'、窗口 run_id 对应的 backup_runs
      记录仍存在且 finished_at IS NULL、该运行的 started_at 与 maintenance_state 的
      job_started_at 一致（确认关联的是当前未结束的那一次运行），且窗口开始时间不早于
      该运行的开始时间；任务自身的 job_deadline_at 必须有效且未过期；窗口自带的
      deadline_at 只能缩短、不能延长任务允许的维护期限。
    - 其他类型：必须 active_job 与窗口 kind 一致、job_started_at 有效且窗口不早于它；
      若任务带截止时间则必须仍然有效。
    """
    start = item["started_at"]
    if not _valid_stamp(start) or start > now:
        return False
    deadline = item["deadline_at"]
    if deadline is not None and (not _valid_stamp(deadline) or deadline <= now):
        return False
    kind = item["kind"]

    if kind == "manual_stop":
        # 人工停库区间：必须同时满足「当前仍处于人工停机状态」与「该窗口正是本轮人工
        # 停机关联的窗口」。仅凭 stop_mode 会让上一轮遗留的未闭合窗口在新一轮人工停机
        # 开始后重新可信，把两次停机之间的真实 502/503 错误抑制掉。
        if state["stop_mode"] not in MANUAL_MODES:
            return False
        current = current_manual_window_id(db)
        return current is not None and current == item["id"]

    job_started = state["job_started_at"]
    job_deadline = state["job_deadline_at"]

    if kind == "backup":
        if state["active_job"] != "backup":
            return False
        run = _backup_run_row(db, item["run_id"])
        if run is None:
            return False
        _, run_started, run_finished = run
        if run_finished is not None:
            return False                      # 该运行已结束：遗留窗口不再可信
        if not _valid_stamp(run_started) or run_started != job_started:
            return False                      # 归属不明确
        if start < run_started:
            return False
        # 任务自身的截止时间必须有效；窗口自带的 deadline_at 不得延长任务期限
        if not _valid_stamp(job_deadline) or job_deadline <= now:
            return False
        return True

    if state["active_job"] != kind:
        return False
    if not _valid_stamp(job_started) or start < job_started:
        return False
    if job_deadline is not None and (not _valid_stamp(job_deadline) or job_deadline <= now):
        return False
    return True


def trusted_maintenance_windows(db, since, now):
    """返回 (可信区间列表, 不可信区间列表)，供日志 502/503 归类使用。

    可信区间可以抑制预期 502/503：
    - 已闭合且结束时间不早于开始时间 → (started_at, ended_at)；
    - 未闭合（ended_at IS NULL）→ 仅当该窗口能够归属于当前确实仍在运行的维护
      （见 _unclosed_window_trusted）时，才按 (started_at, now) 生效。

    其余一律不可信：时间戳非法、归属不明确、任务已结束或已过截止时间、维护状态已清标
    （维护未正常结束）。不可信区间不得静默抑制真实故障。
    """
    _require_stamp(since, "查询起点")
    _require_stamp(now, "当前时间")
    state = _current_maintenance_state(db)
    trusted, untrusted = [], []
    for item in maintenance_windows(db, since, now):
        start, end = item["started_at"], item["ended_at"]
        if end is not None:
            if not _valid_stamp(start) or not _valid_stamp(end) or end < start:
                untrusted.append(item)
            else:
                trusted.append((start, end))
            continue
        if _unclosed_window_trusted(db, item, state, now):
            trusted.append((start, now))
        else:
            untrusted.append(item)
    return trusted, untrusted


TRIGGER_SOURCES = ("manual", "cron")

# 维护窗口（设计 §3.2 job_deadline_at）：统一使用 Unix 纪元秒。
# 人工首次备份的窗口由管理员结合数据量单独批准；日常定时备份使用管理员结合实际增量
# 情况配置的 BACKUP_WINDOW_SEC。不设硬性最短窗口：10GB 在 3Mbps 下约 7.4 小时只适用于
# 首次接近满容量的全量传输估算，日常增量备份耗时取决于实际变化量与网络状况。


def validate_maintenance_window(now, deadline_at):
    """返回 (是否有效, 固定原因码)。时间基准统一为 Unix 纪元秒。

    只校验截止时间本身：缺失、类型非法、布尔值与已过期一律拒绝；不设最短窗口下限。
    """
    try:
        current = int(now)
    except (TypeError, ValueError):
        return False, "window_invalid"
    if deadline_at is None:
        return False, "window_missing"
    if isinstance(deadline_at, bool):
        return False, "window_invalid"
    if not isinstance(deadline_at, int):
        try:
            deadline_at = int(deadline_at)
        except (TypeError, ValueError):
            return False, "window_invalid"
    if deadline_at <= current:
        return False, "window_expired"
    return True, ""


BACKUP_WINDOW_KEY = "BACKUP_WINDOW_SEC"


def deployed_backup_window_sec(environ=None):
    """定时备份允许窗口（秒）来自受控部署 .env 的 BACKUP_WINDOW_SEC。

    来源不可读、缺键、非法或非正一律返回 None：调用方不得进入实际停库阶段。
    取值由管理员结合实际增量情况配置；人工首次备份不使用本键。
    """
    from opslib import deploy
    env = os.environ if environ is None else environ
    path = env.get(deploy.DEPLOY_ENV_FILE_KEY) or deploy.DEPLOY_ENV_FILE
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    raw = deploy.read_env_value(text, BACKUP_WINDOW_KEY)
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def manual_deadline(now, approved_window_sec):
    """人工首次备份的维护截止时间 = 现在 + 管理员批准的窗口（秒）。

    没有批准值、非正或非法一律返回 None；不得用定时窗口常量替代人工批准。
    """
    if approved_window_sec is None or isinstance(approved_window_sec, bool):
        return None
    try:
        window = int(approved_window_sec)
    except (TypeError, ValueError):
        return None
    if window <= 0:
        return None
    return int(now) + window


def scheduled_deadline(now, window_sec):
    """定时备份允许窗口 → 截止时间；窗口缺失、非法或非正一律返回 None（不得进入停库）。

    不设最短窗口下限：任何正整数秒数都由管理员结合实际增量情况配置后放行。
    """
    if window_sec is None or isinstance(window_sec, bool):
        return None
    try:
        window = int(window_sec)
    except (TypeError, ValueError):
        return None
    if window <= 0:
        return None
    return int(now) + window


def begin_backup(db, now, prev_couchdb_up, deadline_at, job_pid, paths_verified=False,
                 trigger_source="manual"):
    """在同一事务内登记本次备份尝试。

    先 require_idle：存在残留记录时抛 RuntimeError 且不覆盖原运行状态。
    未提供有效维护截止时间（缺失、无效或已过期）时抛 RuntimeError，且不写任何记录，
    调用方据此在任何实际停库动作之前退出。
    paths_verified 默认未核验；只有在本次尝试内完成必备来源核验后才可置真
    （也可事后在 finish_backup 之前调用 verify_backup_paths）。历史记录的值不会
    被本次尝试沿用。trigger_source 区分人工与 cron。返回本次 backup_runs 的 run_id。
    """
    if trigger_source not in TRIGGER_SOURCES:
        raise RuntimeError("备份启动来源无效")
    ok, reason = validate_maintenance_window(now, deadline_at)
    if not ok:
        raise RuntimeError(f"维护窗口无效: {reason}")
    with db:
        require_idle(db)
        if str(get_kv(db, "backup_paused", "0")) == "1":
            raise RuntimeError("备份已挂起")
        cursor = db.execute(
            "INSERT INTO backup_runs(started_at, trigger_source, paths_verified, is_complete)"
            " VALUES(?,?,?,0)",
            (int(now), trigger_source, 1 if paths_verified else 0),
        )
        run_id = cursor.lastrowid
        _set_job(db, int(now), "backup", str(run_id), prev_couchdb_up, int(deadline_at), job_pid)
    return run_id


def record_backup_preflight_failure(db, started_at, now, trigger_source, error):
    with db:
        db.execute(
            "INSERT INTO backup_runs(started_at,finished_at,trigger_source,restic_exit_code,"
            " error_summary) VALUES(?,?,?,1,?)",
            (started_at, now, trigger_source, sanitize_diagnostic(error, 1)))


def cancel_unstarted_backup(db, run_id, now):
    """截止后原子结束本次尝试；本轮从未发出停库或上传。"""
    with db:
        marker = db.execute(
            "SELECT active_job,job_target FROM maintenance_state WHERE id=1").fetchone()
        if marker != ("backup", str(run_id)):
            raise RuntimeError("备份任务归属无法确认")
        changed = db.execute(
            "UPDATE backup_runs SET finished_at=?,restic_exit_code=1,"
            " error_summary='stage=window category=unknown exit=1'"
            " WHERE id=? AND finished_at IS NULL", (now, run_id))
        if changed.rowcount != 1:
            raise RuntimeError("本次备份尝试不存在或已结案")
        _clear_job_sql(db, now)


def finalize_backup_service(db, run_id, now, *, recovery, interrupted=False):
    """原子提交恢复证据、维护结束时间并清除任务。快照证据已单独提交。"""
    probe_started_at, restored_at = recovery
    with db:
        marker = db.execute(
            "SELECT active_job, job_target FROM maintenance_state WHERE id=1").fetchone()
        if marker != ("backup", str(run_id)):
            raise RuntimeError("备份任务归属无法确认")
        changed = db.execute(
            "UPDATE backup_runs SET couchdb_restored=1, couchdb_restored_at=?,"
            " couchdb_recovery_probe_started_at=? WHERE id=?",
            (restored_at, probe_started_at, run_id))
        if changed.rowcount != 1:
            raise RuntimeError("本次备份尝试不存在")
        windows = db.execute(
            "SELECT id, started_at FROM maintenance_windows WHERE kind='backup'"
            " AND run_id=? AND ended_at IS NULL", (run_id,)).fetchall()
        if len(windows) > 1:
            raise RuntimeError("备份停库区间归属无法确认")
        if windows:
            window_id, stopped_at = windows[0]
            db.execute("UPDATE maintenance_windows SET ended_at=? WHERE id=?",
                       (now, window_id))
            db.execute("UPDATE backup_runs SET stop_duration_sec=? WHERE id=?",
                       (max(0, now - stopped_at), run_id))
        if interrupted:
            db.execute(
                "UPDATE backup_runs SET finished_at=?, restic_exit_code=1, is_complete=0,"
                " snapshot_id=NULL, error_summary='stage=interrupted category=unknown exit=1'"
                " WHERE id=? AND finished_at IS NULL", (now, run_id))
        _clear_job_sql(db, now)


def set_couchdb_restored(db, run_id, restored, now):
    """登记本次运行的服务恢复结果（与完整快照标记相互独立）。"""
    with db:
        cursor = db.execute(
            "UPDATE backup_runs SET couchdb_restored=? WHERE id=?",
            (1 if restored else 0, run_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("本次备份尝试不存在")
        db.execute("UPDATE maintenance_state SET updated_at=? WHERE id=1", (int(now),))
    return True


def set_stop_duration(db, run_id, seconds, now):
    """登记本次运行的停库耗时（秒），供短于采样周期的备份事后查询。"""
    with db:
        cursor = db.execute(
            "UPDATE backup_runs SET stop_duration_sec=? WHERE id=?",
            (int(seconds), run_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("本次备份尝试不存在")
        db.execute("UPDATE maintenance_state SET updated_at=? WHERE id=1", (int(now),))
    return True


def verify_backup_paths(db, run_id, now):
    """显式登记「本次尝试的必备来源已核验」，只影响该 run 且不得在结束后补写。"""
    with db:
        cursor = db.execute(
            "UPDATE backup_runs SET paths_verified=1 WHERE id=? AND finished_at IS NULL",
            (run_id,),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("本次备份尝试不存在或已结束")
        db.execute("UPDATE maintenance_state SET updated_at=? WHERE id=1", (int(now),))
    return True


def finish_backup(db, run_id, exit_code, full_id, manifest_json, error_summary,
                  summary=None, now=None):
    """回写本次备份结果。

    只有同时满足四条才写 is_complete=1 与快照全 ID：本次 run 的 paths_verified 已核验
    （从库中读取，绝不自行置 1）、清单有效、退出码 0、summary 的 snapshot_id 唯一对应
    解析出的全 ID。否则只记录脱敏诊断，绝不改动上一次完整快照记录。
    """
    row = db.execute("SELECT paths_verified FROM backup_runs WHERE id=?", (run_id,)).fetchone()
    verified = row is not None and row[0] == 1
    complete = (verified and judge_backup(exit_code, summary, full_id)
                and isinstance(manifest_json, str) and manifest_valid(manifest_json))
    safe_error = None if complete else sanitize_diagnostic(error_summary, exit_code)
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = None
    params = [
        int(now) if now is not None else None,
        code,
        full_id if complete else None,
        manifest_json if complete else None,
        1 if complete else 0,
        safe_error,
        run_id,
    ]
    with db:
        db.execute(
            "UPDATE backup_runs SET finished_at=COALESCE(?, CAST(strftime('%s','now') AS INTEGER)),"
            " restic_exit_code=?, snapshot_id=?, quiesced_manifest_json=?, is_complete=?,"
            " error_summary=? WHERE id=?",
            params,
        )
    return complete


def latest_complete(db):
    """最近一次 is_complete=1 的记录（dict）或 None。"""
    row = db.execute(
        "SELECT id, trigger_source, started_at, finished_at, snapshot_id,"
        " quiesced_manifest_json, couchdb_restored FROM backup_runs"
        " WHERE is_complete=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    keys = ("id", "trigger_source", "started_at", "finished_at", "snapshot_id",
            "quiesced_manifest_json", "couchdb_restored")
    return dict(zip(keys, row))


ATTEMPT_FIELDS = ("id", "trigger_source", "started_at", "finished_at", "stop_duration_sec",
                  "paths_verified", "restic_exit_code", "is_complete", "snapshot_id",
                  "couchdb_restored", "error_summary")


def latest_attempt(db):
    """最近一次备份尝试（无论成败）的脱敏记录或 None。

    与 latest_complete 相互独立：最新尝试退出码 3 或失败时，最近完整快照记录不受影响。
    error_summary 只可能是 sanitize_diagnostic 生成的固定格式（阶段/类别/退出码）。
    """
    columns = ", ".join(ATTEMPT_FIELDS)
    row = db.execute(
        f"SELECT {columns} FROM backup_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    record = dict(zip(ATTEMPT_FIELDS, row))
    record["run_id"] = record["id"]
    record["error_summary"] = sanitize_diagnostic(record["error_summary"], record["restic_exit_code"]) \
        if record["error_summary"] else None
    return record


def protected_snapshot_id(db):
    """本次生产挂起所保护的完整快照全 ID；没有完整记录返回 None。"""
    record = latest_complete(db)
    if record is None:
        return None
    snapshot_id = record.get("snapshot_id")
    return snapshot_id if _is_full_id(snapshot_id) else None


def set_backup_paused(db, now, paused):
    """持锁提交 backup_paused 并执行 WAL checkpoint；返回最近完整全 ID（可能为 None）。

    挂起时在同一事务内签发本次挂起回执（PAUSE_RECEIPT_KEY）；恢复时清空回执，
    使任何旧回执在恢复后立即失效。
    """
    with db:
        require_idle(db)
        set_kv(db, "backup_paused", "1" if paused else "0", int(now))
        if paused:
            record = latest_complete(db)
            snapshot_id = (record or {}).get("snapshot_id")
            if record is not None and _is_full_id(snapshot_id):
                receipt = build_pause_receipt(snapshot_id, record["id"], int(now))
                set_kv(db, PAUSE_RECEIPT_KEY, json.dumps(receipt, sort_keys=True), int(now))
            else:
                set_kv(db, PAUSE_RECEIPT_KEY, "", int(now))
        else:
            set_kv(db, PAUSE_RECEIPT_KEY, "", int(now))
        db.execute("UPDATE maintenance_state SET updated_at=? WHERE id=1", (int(now),))
    checkpoint(db)
    return protected_snapshot_id(db)


# --------------------------------------------------------------------------- #
# 生产挂起回执（P1-2）
# --------------------------------------------------------------------------- #
# 回执能证明的范围：生产端在 issued_at 时刻处于挂起态，且该 64 位全 ID 是当时最近的
# 完整成功快照。回执不能证明此后未产生更新的完整快照，也不能替代管理员对时效性的判断：
# 维护端必须核对 now - issued_at <= PAUSE_RECEIPT_MAX_AGE_SEC，并在两次人工确认时
# 复核本次挂起输出。回执不含任何凭据、路径或环境值。
PAUSE_RECEIPT_KEY = "pause_receipt"
PAUSE_RECEIPT_KIND = "obsidian-pause-receipt"
PAUSE_RECEIPT_VERSION = 1
PAUSE_RECEIPT_MAX_AGE_SEC = 24 * 3600
PAUSE_RECEIPT_FIELDS = ("kind", "version", "full_id", "run_id", "issued_at", "digest")


def _receipt_digest(full_id: str, run_id: int, issued_at: int) -> str:
    payload = f"{PAUSE_RECEIPT_KIND}|{PAUSE_RECEIPT_VERSION}|{full_id}|{int(run_id)}|{int(issued_at)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_pause_receipt(full_id, run_id, issued_at) -> dict:
    """生成本次挂起回执（脱敏：全 ID、运行 ID、签发时间与自校验摘要）。"""
    if not _is_full_id(full_id):
        raise ValueError("回执快照 ID 无效")
    try:
        run = int(run_id)
        issued = int(issued_at)
    except (TypeError, ValueError):
        raise ValueError("回执字段无效") from None
    if run <= 0:
        raise ValueError("回执字段无效")
    return {
        "kind": PAUSE_RECEIPT_KIND,
        "version": PAUSE_RECEIPT_VERSION,
        "full_id": full_id,
        "run_id": run,
        "issued_at": issued,
        "digest": _receipt_digest(full_id, run, issued),
    }


def render_pause_receipt(receipt: dict) -> str:
    """回执的单行文本形式（供生产端 pause-backup 输出并由管理员转交维护端）。"""
    return json.dumps(receipt, sort_keys=True, separators=(",", ":"))


def parse_pause_receipt(text) -> dict:
    """解析回执文本；格式错误一律抛 ValueError，绝不猜测内容。"""
    if isinstance(text, dict):
        data = dict(text)
    elif isinstance(text, (str, bytes, bytearray)):
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            raise ValueError("回执格式错误") from None
    else:
        raise ValueError("回执格式错误")
    if not isinstance(data, dict) or set(data) != set(PAUSE_RECEIPT_FIELDS):
        raise ValueError("回执格式错误")
    if data.get("kind") != PAUSE_RECEIPT_KIND or data.get("version") != PAUSE_RECEIPT_VERSION:
        raise ValueError("回执格式错误")
    if not _is_full_id(data.get("full_id")):
        raise ValueError("回执格式错误")
    run_id, issued_at = data.get("run_id"), data.get("issued_at")
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
        raise ValueError("回执格式错误")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise ValueError("回执格式错误")
    if not isinstance(data.get("digest"), str):
        raise ValueError("回执格式错误")
    return data


def verify_pause_receipt(receipt, protect_id, now, max_age_sec=PAUSE_RECEIPT_MAX_AGE_SEC):
    """核对回执与本次清理保护 ID。返回 (是否通过, 固定原因码)。

    任何缺失、格式错误、摘要不符、ID 不一致或超出时效都必须在真实删除前拒绝。
    """
    if receipt is None or (isinstance(receipt, str) and not receipt.strip()):
        return False, "receipt_missing"
    try:
        data = parse_pause_receipt(receipt)
    except ValueError:
        return False, "receipt_malformed"
    if data["digest"] != _receipt_digest(data["full_id"], data["run_id"], data["issued_at"]):
        return False, "receipt_digest_mismatch"
    if not isinstance(protect_id, str) or protect_id.strip().lower() != data["full_id"]:
        return False, "receipt_id_mismatch"
    try:
        current = int(now)
        age = current - int(data["issued_at"])
    except (TypeError, ValueError):
        return False, "receipt_time_invalid"
    if age < 0:
        return False, "receipt_time_invalid"
    try:
        limit = int(max_age_sec)
    except (TypeError, ValueError):
        return False, "receipt_time_invalid"
    if age > limit:
        return False, "receipt_expired"
    return True, ""


def pause_receipt(db):
    """从生产状态库读取当前挂起回执（dict）或 None。"""
    raw = get_kv(db, PAUSE_RECEIPT_KEY, "")
    if not raw:
        return None
    try:
        return parse_pause_receipt(raw)
    except ValueError:
        return None


def begin_restore_verify(db, now, target_dir, job_pid, http=None):
    """下载前在锁内提交 active_job='restore_verify'。

    存在残留任务（含仍在压缩的 compact）时抛 RuntimeError。提供了 http（即在线）时，
    只有明确拿到活动任务列表且无在途数据库/视图压缩才允许继续；查询抛异常、返回非
    list 或 None 一律抛 RuntimeError。http=None 表示合法停库，保持允许。
    任何拒绝都不写记录——调用方必须在下载前退出。
    """
    with db:
        require_idle(db)
        if http is not None:
            tasks = _require_task_list(http)
            if _any_compaction_task(tasks):
                raise RuntimeError("存在在途压缩任务")
        _set_job(db, int(now), "restore_verify", str(target_dir), None, None, job_pid)
    return str(target_dir)


def record_restore_container(db, target_dir, container_id):
    if not _is_full_id(container_id):
        raise ValueError("恢复实例 ID 无效")
    with db:
        changed = db.execute(
            "UPDATE maintenance_state SET job_container_id=? WHERE id=1"
            " AND active_job='restore_verify' AND job_target=? AND job_container_id IS NULL",
            (container_id, str(target_dir)))
        if changed.rowcount != 1:
            raise RuntimeError("恢复实例任务归属不明")


def finish_restore_verify(db, now, full_id, target_dir, dir_digest, image_digest, ok,
                          detail=None, *, cleanup_confirmed=True):
    """清标，并在完整验证通过后保存可复用记录（仅 root 可写的本机 state）。"""
    record = None
    if cleanup_confirmed and ok and _is_full_id(full_id) and dir_digest and image_digest:
        record = {
            "full_id": full_id,
            "target_dir": str(target_dir),
            "dir_digest": str(dir_digest),
            "image_digest": str(image_digest),
            "verified": True,
            "recorded_at": int(now),
        }
    with db:
        if record is not None:
            set_kv(db, REUSE_RECORD_KEY, json.dumps(record, sort_keys=True), int(now))
        else:
            set_kv(db, REUSE_RECORD_KEY, "", int(now))
        if cleanup_confirmed:
            _clear_job_sql(db, int(now))
    return record


def reuse_allowed(record, full_id, dir_digest, image_digest) -> bool:
    """摘要全部匹配才允许复用隔离副本；记录异常、缺项或被篡改一律拒绝。"""
    data = record
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return False
    if not isinstance(data, dict) or data.get("verified") is not True:
        return False
    if not _is_full_id(full_id) or not isinstance(dir_digest, str) or not isinstance(image_digest, str):
        return False
    if not dir_digest or not image_digest:
        return False
    return (data.get("full_id") == full_id
            and data.get("dir_digest") == dir_digest
            and data.get("image_digest") == image_digest)


# --------------------------------------------------------------------------- #
# restic 子进程（继承维护锁 fd）
# --------------------------------------------------------------------------- #
ResticResult = namedtuple("ResticResult", "exit_code summary snapshot_id diagnostic process_state")
ResticResult.__new__.__defaults__ = ("exited",)

# run_restic 的 process_state：
#   "not_started" — 子进程尚未创建（Popen 失败），未占用任何读盘资源；
#   "exited"      — 已确认子进程退出（拿到 wait 状态）；
#   "unknown"     — 读输出途中异常且无法确认进程是否仍在读取：调用方不得当作已退出，
#                   必须保留维护标记交给巡检确认，绝不可启动服务或清标。
RESTIC_NOT_STARTED = "not_started"
RESTIC_EXITED = "exited"
RESTIC_STATE_UNKNOWN = "unknown"


def run_restic(argv, lock_fd, popen=None, stage="restic", env=None):
    """以 argv 列表启动 restic，子进程继承维护锁 fd。

    持续消费合并输出，只提取 summary 的 snapshot_id；原始输出不写日志、不返回，
    仅用于映射为固定诊断类别。env 由调用方以受控方式构造（不得带入诊断）。

    读输出异常不代表子进程已退出：此时用 poll() 查证，仍无退出证据就返回
    process_state="unknown"（调用方必须保留 active_job，交巡检再确认）。
    """
    popen = subprocess.Popen if popen is None else popen
    try:
        os.set_inheritable(lock_fd, True)
        process = popen(
            list(argv),
            pass_fds=(lock_fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env=env,
        )
    except OSError:
        return ResticResult(1, None, None, diagnostic(stage, "", 1), RESTIC_NOT_STARTED)
    except Exception:
        return ResticResult(1, None, None, diagnostic(stage, "", 1), RESTIC_STATE_UNKNOWN)

    summary = None
    tail = []
    exit_code = None
    state = RESTIC_STATE_UNKNOWN
    try:
        try:
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except ValueError:
                    tail.append(line)
                    del tail[:-20]
                    continue
                if isinstance(payload, dict) and payload.get("message_type") == "summary":
                    summary = payload
            exit_code = process.wait()
            state = RESTIC_EXITED
        except Exception:
            # 输出读取异常（如 OSError）：先 poll() 查证是否已退出，不能把关闭管道
            # 当作退出证明；poll() 无结果时保留 unknown 交巡检确认。
            try:
                polled = process.poll()
            except Exception:
                polled = None
            if polled is not None:
                exit_code = polled
                state = RESTIC_EXITED
    finally:
        try:
            if process.stdout is not None:
                process.stdout.close()
        except Exception:
            pass
    if exit_code is None:
        exit_code = 1 if state != RESTIC_EXITED else 0
    snapshot_id = None
    if isinstance(summary, dict):
        candidate = summary.get("snapshot_id")
        snapshot_id = candidate if isinstance(candidate, str) else None
    return ResticResult(exit_code, summary, snapshot_id,
                        diagnostic(stage, " ".join(tail), exit_code), state)


# --------------------------------------------------------------------------- #
# 逐库压缩
# --------------------------------------------------------------------------- #
class SystemClock:
    """默认时钟；测试注入替身。

    now() 是单调时钟，只能用于计算耗时与超时；
    unix_now() 是 Unix 纪元秒，用于写入 job_started_at 等会被监控比较的时间戳。
    两者基准不同，绝不能互相比较或混用（设计 §3.2）。
    """

    def now(self) -> float:
        return time.monotonic()

    def unix_now(self) -> int:
        return int(time.time())

    def sleep(self, seconds) -> None:
        time.sleep(seconds)


def _state_stamp(clock):
    """状态时间戳统一取 Unix 纪元秒；注入时钟未提供 unix_now() 时退化为 now()。"""
    getter = getattr(clock, "unix_now", None)
    return int(getter() if callable(getter) else clock.now())


def _safe_get_tasks(http):
    try:
        tasks = http.get("/_active_tasks")
    except Exception:
        return None
    return tasks if isinstance(tasks, list) else None


def _require_task_list(http):
    """在线查询活动任务：查询失败或返回非 list 一律视为无法确认，不得当作空闲。"""
    try:
        tasks = http.get("/_active_tasks")
    except Exception:
        raise RuntimeError("活动任务查询失败") from None
    if not isinstance(tasks, list):
        raise RuntimeError("活动任务查询结果无效")
    return tasks


def _task_type(task) -> str:
    if not isinstance(task, dict):
        return ""
    return str(task.get("type") or "").lower()


def _is_compaction(task) -> bool:
    return "compact" in _task_type(task)


def _task_targets(task, vault) -> bool:
    return _is_compaction(task) and str(task.get("database") or "") == str(vault)


def _any_compaction_task(tasks) -> bool:
    return bool(tasks) and any(_is_compaction(task) for task in tasks)


def _compaction_evidence(info) -> str:
    """目标库信息是否构成明确的压缩完成证据。

    返回 'completed'（可读 dict、compact_running 键存在且为 False/0）、
    'running'（键存在且为真）或 'unknown'（缺键、值为 None、类型不符或不可读）。
    """
    if not isinstance(info, dict) or "compact_running" not in info:
        return "unknown"
    flag = info["compact_running"]
    if isinstance(flag, bool):
        return "completed" if flag is False else "running"
    if isinstance(flag, int):
        return "completed" if flag == 0 else "running"
    return "unknown"


def _await_compaction(http, clock, vault, timeout_sec):
    """接受 202 后每 2 秒复查；首轮空列表继续等；确认完成返回 'completed'。

    完成必须有明确证据：库信息可读且 compact_running 键存在并为假。缺证据一律返回
    'unknown'，调用方据此保留 active_job='compact'，不清标、不提交下一库。
    """
    started = clock.now()
    rounds = 0
    saw_running = False
    while True:
        clock.sleep(2)
        rounds += 1
        tasks = _safe_get_tasks(http)
        if tasks is None:
            return "unknown"
        running = [task for task in tasks if _task_targets(task, vault)]
        if running:
            saw_running = True
        elif rounds > 1:
            # 首轮空列表继续等；第二轮起，空列表 + 目标库明确不再 compact_running 才算完成
            try:
                info = http.get(f"/{vault}")
            except Exception:
                return "unknown"
            evidence = _compaction_evidence(info)
            if evidence == "unknown":
                return "unknown"
            if evidence == "completed":
                return "completed"
        if clock.now() - started >= timeout_sec:
            return "still_running" if saw_running else "unknown"


def compact_vaults(db, vaults, http, clock, free_bytes_fn, timeout_sec=600):
    """持锁逐库压缩；确认目标库压缩完成才提交下一库。

    http 需实现 get(path) -> 解析后的 JSON、post(path) -> 状态码；
    clock 需实现 now()（耗时）与 sleep(秒)，可选 unix_now()（状态时间戳，Unix 纪元秒）。
    超时后保留 active_job='compact' 标记交巡检处置。
    """
    result = {"ok": False, "completed": [], "stopped_at": None,
              "status": "not_started", "reason": ""}
    for vault in vaults:
        with db:
            require_idle(db)
        try:
            info = http.get(f"/{vault}")
        except Exception:
            result.update(stopped_at=vault, status="unknown", reason="db_query_failed")
            return result
        sizes = info.get("sizes") if isinstance(info, dict) else None
        active = sizes.get("active") if isinstance(sizes, dict) else None
        if isinstance(active, bool) or not isinstance(active, int):
            # 缺 sizes.active、None 或非整数（布尔不算）：不得估算为 0，不得提交压缩
            result.update(stopped_at=vault, status="unknown", reason="sizes_active_missing")
            return result
        if active < 0:
            result.update(stopped_at=vault, status="unknown", reason="sizes_active_invalid")
            return result
        required = compact_required_bytes(active)
        if not enough_space(int(free_bytes_fn()), required):
            result.update(stopped_at=vault, status="space_insufficient",
                          reason="insufficient_free_bytes")
            return result
        tasks = _safe_get_tasks(http)
        if tasks is None:
            result.update(stopped_at=vault, status="unknown", reason="active_tasks_failed")
            return result
        if _any_compaction_task(tasks):
            result.update(stopped_at=vault, status="busy", reason="active_task_present")
            return result
        with db:
            _set_job(db, _state_stamp(clock), "compact", vault, None, None, None)
        try:
            code = http.post(f"/{vault}/_compact")
        except Exception:
            result.update(stopped_at=vault, status="unknown", reason="post_failed")
            return result
        if code != 202:
            with db:
                clear_job(db, _state_stamp(clock))
            result.update(stopped_at=vault, status="rejected", reason=f"http_{code}")
            return result
        outcome = _await_compaction(http, clock, vault, timeout_sec)
        if outcome != "completed":
            result.update(stopped_at=vault, status=outcome, reason="compaction_not_finished")
            return result
        with db:
            clear_job(db, _state_stamp(clock))
        result["completed"].append(vault)
    result.update(ok=True, status="completed", reason="")
    return result
