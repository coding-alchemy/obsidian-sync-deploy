"""共享状态库与进程间维护锁（A2.2）。

生产数据库和锁位于仅 root 可写的 state 目录。只读 status 不调用本模块的初始化函数。

- open_state(path) 返回已初始化的 sqlite3.Connection：WAL、synchronous=FULL、busy_timeout=5000，
  并按 schema.sql 建表；重复打开不会重置既有状态。
- maintenance_lock(path) 是上下文管理器，上下文内返回持锁的整数 fd；抢锁失败抛
  BlockingIOError，且不写任何状态记录。
"""
import fcntl
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
TABLES = ("system_kv", "maintenance_state", "vault_samples", "vault_daily_rollup",
          "host_samples", "backup_runs", "alert_states", "maintenance_windows")
# 既有库缺列时按需补齐（CREATE TABLE IF NOT EXISTS 不会改动已存在的表）。
ADDED_COLUMNS = (
    ("maintenance_state", "job_container_id", "TEXT"),
    ("vault_samples", "win_server_err_unexpected", "INTEGER"),
    ("vault_samples", "win_server_err_expected", "INTEGER"),
    ("vault_samples", "seq_baseline_at", "INTEGER"),
    ("backup_runs", "trigger_source", "TEXT NOT NULL DEFAULT 'manual'"),
    ("backup_runs", "couchdb_restored_at", "INTEGER"),
    ("backup_runs", "couchdb_recovery_probe_started_at", "INTEGER"),
    ("alert_states", "last_alert_at", "INTEGER"),
    ("alert_states", "is_firing", "INTEGER"),
)

# host_samples 的各指标必须可空（本轮缺测写 NULL）。旧库列带 NOT NULL 时整体重建一次，
# 逐行复制既有历史；重建后列已可空，重复打开不再触发，告警与维护状态不受影响。
HOST_SAMPLE_COLUMNS = ("sampled_at", "couchdb_up", "caddy_up", "cert_days_left",
                       "disk_used_pct", "disk_free_bytes", "mem_avail_bytes",
                       "swap_used_bytes")


def _host_samples_needs_rebuild(conn: sqlite3.Connection) -> bool:
    info = conn.execute("PRAGMA table_info(host_samples)").fetchall()
    if not info:
        return False
    return any(row[3] == 1 and row[1] != "sampled_at" for row in info)


# 上一版重建流程使用的临时表名。若迁移在复制阶段中断，它可能遗留并阻塞下一次打开。
MIGRATION_TABLE = "host_samples_migrated"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT type FROM sqlite_master WHERE name=?", (name,)).fetchone()
    return row is not None and row[0] == "table"


def _stale_rows_missing_from_main(conn: sqlite3.Connection):
    """残留表中未能从主表完整重建的记录（按固定列顺序做集合差，NULL 按相等处理）。"""
    columns = ", ".join(HOST_SAMPLE_COLUMNS)
    return conn.execute(
        f"SELECT {columns} FROM {MIGRATION_TABLE}"
        f" EXCEPT SELECT {columns} FROM host_samples").fetchall()


def _drop_stale_migration_table(conn: sqlite3.Connection) -> None:
    """仅在确认该表可以由主表完整重建时才删除。

    删除条件（缺一不可）：
    - 名称对应的是表，且列集合与 host_samples 目标列集合一致（确认属于本模块的迁移流程）；
    - 主表 host_samples 存在（能够可靠完成内容一致性判断）；
    - 残留表为空，或残留表的全部记录及字段值均已完整存在于 host_samples
      （按固定列顺序使用 EXCEPT 逐字段比较，正确处理 NULL，不依据行数、最大时间戳或主键集合）。

    主表缺少对应记录、sampled_at 相同但其他字段值不同、结构或归属无法确认时，一律保留原表
    并报错，绝不静默丢失独有记录，也不自动合并或覆盖主表。
    """
    row = conn.execute("SELECT type FROM sqlite_master WHERE name=?", (MIGRATION_TABLE,)).fetchone()
    if row is None:
        return
    if row[0] != "table":
        raise RuntimeError("状态库中存在同名非表对象 {}，拒绝自动处置".format(MIGRATION_TABLE))
    columns = {info[1] for info in conn.execute("PRAGMA table_info({})".format(MIGRATION_TABLE))}
    if columns != set(HOST_SAMPLE_COLUMNS):
        raise RuntimeError("状态库中存在结构不明的 {}，拒绝自动处置".format(MIGRATION_TABLE))
    if not _table_exists(conn, "host_samples"):
        raise RuntimeError("状态库缺少 host_samples，无法确认 {} 的内容一致性，拒绝自动处置".format(MIGRATION_TABLE))
    missing = _stale_rows_missing_from_main(conn)
    if missing:
        raise RuntimeError(
            "状态库中的 {} 含有主表未包含的记录（{} 行），拒绝自动处置".format(MIGRATION_TABLE, len(missing)))
    conn.execute("DROP TABLE {}".format(MIGRATION_TABLE))


def _migrate_host_samples(conn: sqlite3.Connection) -> None:
    _drop_stale_migration_table(conn)
    if not _host_samples_needs_rebuild(conn):
        return
    columns = ", ".join(HOST_SAMPLE_COLUMNS)
    conn.execute(
        "CREATE TABLE host_samples_migrated ("
        " sampled_at INTEGER PRIMARY KEY,"
        " couchdb_up INTEGER,"
        " caddy_up INTEGER,"
        " cert_days_left INTEGER,"
        " disk_used_pct REAL,"
        " disk_free_bytes INTEGER,"
        " mem_avail_bytes INTEGER,"
        " swap_used_bytes INTEGER)"
    )
    conn.execute(f"INSERT INTO host_samples_migrated ({columns}) SELECT {columns} FROM host_samples")
    conn.execute("DROP TABLE host_samples")
    conn.execute("ALTER TABLE host_samples_migrated RENAME TO host_samples")


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in ADDED_COLUMNS:
        existing = {row[1] for row in conn.execute("PRAGMA table_info({})".format(table))}
        if column not in existing:
            conn.execute("ALTER TABLE {} ADD COLUMN {} {}".format(table, column, decl))
    _migrate_host_samples(conn)


def open_state(path: Path) -> sqlite3.Connection:
    path = Path(path)
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        # executescript() 会先隐式提交挂起事务，其自身 DDL 以自动提交执行；因此建表在迁移事务之外完成。
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        if conn.in_transaction:
            conn.commit()
        # DDL 不会触发 Python sqlite3 的隐式事务，必须显式开启才能让重建步骤原子生效。
        conn.execute("BEGIN IMMEDIATE")
        try:
            _migrate(conn)
            conn.execute("INSERT OR IGNORE INTO maintenance_state(id,updated_at) VALUES(1,0)")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return conn
    except Exception:
        conn.close()
        raise


def checkpoint(conn: sqlite3.Connection) -> None:
    """关键控制命令（pause-backup、stop 等）返回成功前执行 WAL checkpoint(TRUNCATE)。"""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def get_kv(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM system_kv WHERE key=?", (key,)).fetchone()
    return default if row is None else row[0]


def set_kv(conn: sqlite3.Connection, key: str, value, now: int) -> None:
    conn.execute("INSERT INTO system_kv(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, str(value), now))


@contextmanager
def maintenance_lock(path: Path, *, blocking=False):
    """非阻塞排他锁。fd 可经 os.set_inheritable + subprocess pass_fds 传给子进程。"""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)
