-- ops.db 初始化脚本（设计 §3.2）。全部使用 IF NOT EXISTS，重复打开不重置既有状态。
-- 连接统一由 opslib.state.open_state() 设置 journal_mode=WAL、synchronous=FULL、busy_timeout=5000。

-- 1. 元数据、游标、备份开关与摘要推送记录
CREATE TABLE IF NOT EXISTS system_kv (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);
-- 关键键：schema_version('1'), backup_schedule_enabled('0'|'1'), backup_paused('0'|'1'),
--        caddy_log_inode, caddy_log_offset,
--        cos_ref_dedup_bytes, cos_stats_sampled_at, cos_stats_stale('0'|'1'),
--        last_summary_push_period

-- 2. 单行正交维护状态表（仅在持有 maintenance.lock 时写入）
CREATE TABLE IF NOT EXISTS maintenance_state (
    id                    INTEGER PRIMARY KEY CHECK (id = 1),
    stop_mode             TEXT NOT NULL DEFAULT 'none', -- 'none' | 'manual_stop' | 'manual_stop_all'
    active_job            TEXT NOT NULL DEFAULT 'none', -- 'none' | 'backup' | 'compact' | 'restore_verify'
    job_target            TEXT,
    job_prev_couchdb_up   INTEGER NOT NULL DEFAULT 1,
    job_started_at        INTEGER,
    job_deadline_at       INTEGER,
    job_container_id      TEXT,                          -- 恢复实例的完整 Docker ID
    job_pid               INTEGER,                       -- 状态回执标记启动进程；锁与原运行状态决定自愈
    updated_at            INTEGER NOT NULL
);

-- 3. 分库 5 分钟细粒度采样表（保留最近 30 天明细；数据库指标与日志窗口状态独立记录）
CREATE TABLE IF NOT EXISTS vault_samples (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at            INTEGER NOT NULL,
    db_name               TEXT NOT NULL,
    db_status             TEXT NOT NULL, -- 'ok' | 'stopped' | 'unknown' | 'error'
    log_window_status     TEXT NOT NULL, -- 'ok' | 'unknown'（当 access.log 缺失/不可读时独立标 unknown）
    file_bytes            INTEGER,
    active_bytes          INTEGER,
    external_bytes        INTEGER,
    est_frag_bytes        INTEGER,       -- max(0, file_bytes - active_bytes)
    doc_count             INTEGER,
    doc_del_count         INTEGER,
    update_seq_digest     TEXT,          -- 不透明 update_seq 的 SHA-256 摘要
    last_seq_change_at    INTEGER,
    last_ok_req_at        INTEGER,
    win_ok_reqs           INTEGER,       -- log_window_status='unknown' 时为 NULL
    win_auth_err_reqs     INTEGER,
    win_server_err_reqs   INTEGER,       -- 窗口内 5xx 总数
    win_server_err_unexpected INTEGER,   -- 其中必须告警的 5xx 数（含时间不可确认的 502/503）
    win_server_err_expected INTEGER,     -- 其中已确认发生在维护区间内的预期 502/503 数
    seq_baseline_at       INTEGER        -- 首次取得 update_seq 摘要的观察时间（仅建立基线，不算推进）
);
CREATE INDEX IF NOT EXISTS idx_vault_samples_db_time ON vault_samples(db_name, sampled_at);

-- 4. 分库按日聚合归档表（保留 365 天）
CREATE TABLE IF NOT EXISTS vault_daily_rollup (
    day                   TEXT NOT NULL,
    db_name               TEXT NOT NULL,
    max_file_bytes        INTEGER,
    max_active_bytes      INTEGER,
    max_est_frag_bytes    INTEGER,
    end_doc_count         INTEGER,
    end_doc_del_count     INTEGER,
    total_ok_reqs         INTEGER,
    total_auth_err_reqs   INTEGER,
    total_server_err_reqs INTEGER,
    PRIMARY KEY (day, db_name)
);

-- 5. 宿主机基础设施采样表（保留最近 30 天）
-- 各指标允许独立缺测：本轮缺测项写 NULL，由查询方按 unknown 处理，绝不回填历史健康值。
CREATE TABLE IF NOT EXISTS host_samples (
    sampled_at            INTEGER PRIMARY KEY,
    couchdb_up            INTEGER,       -- NULL = 本轮缺测
    caddy_up              INTEGER,       -- NULL = 本轮缺测
    cert_days_left        INTEGER,
    disk_used_pct         REAL,          -- NULL = 本轮缺测
    disk_free_bytes       INTEGER,
    mem_avail_bytes       INTEGER,
    swap_used_bytes       INTEGER
);

-- 6. 备份运行历史表（存储 64 位完整 snapshot_id 与停库静止文件校验清单）
CREATE TABLE IF NOT EXISTS backup_runs (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at              INTEGER NOT NULL,
    trigger_source          TEXT NOT NULL DEFAULT 'manual', -- 'manual' | 'cron'
    finished_at             INTEGER,
    stop_duration_sec       INTEGER,
    paths_verified          INTEGER NOT NULL DEFAULT 0,
    restic_exit_code        INTEGER,
    is_complete             INTEGER NOT NULL DEFAULT 0, -- 必备源、清单、退出码 0 和完整快照 ID 均已核对
    snapshot_id             TEXT,                       -- 唯一解析后的 64 位完整十六进制快照 ID
    quiesced_manifest_json  TEXT,                       -- 停库静止后、restic 读取前采集的数据文件相对路径+大小+SHA256 清单
    couchdb_restored        INTEGER,                    -- 1 表示本次备份后服务确认在线健康（或维持原人工停机态）
    couchdb_restored_at     INTEGER,                    -- 原状态确认时间，在线时为鉴权 200 返回时间
    couchdb_recovery_probe_started_at INTEGER,          -- 成功探活的发起时间，旧记录和人工停机态为空
    error_summary           TEXT
);
CREATE INDEX IF NOT EXISTS idx_backup_runs_complete ON backup_runs(is_complete, id);

-- 7. 告警状态机与冷却去重表
CREATE TABLE IF NOT EXISTS alert_states (
    alert_key             TEXT PRIMARY KEY,
    rule_id               TEXT NOT NULL,
    target                TEXT NOT NULL,
    severity              TEXT NOT NULL,
    is_active             INTEGER NOT NULL DEFAULT 0, -- 告警投递周期，含待发送的恢复通知
    is_firing             INTEGER,                    -- 本地故障；NULL 兼容旧状态行
    first_triggered_at    INTEGER,
    last_notified_at      INTEGER,
    last_alert_at         INTEGER,                    -- 本次故障最近一次成功投递的 ALERT 时间（冷却唯一依据）
    last_summary          TEXT
);

-- 8. 实际停库维护区间表（P2-1）：记录 CouchDB 真正停止/恢复的时间，用于日志 502/503 归类。
-- 与 maintenance_state 的任务起止不同：任务起止不等于实际停库起止。
-- ended_at 为 NULL 表示该区间尚未闭合；区间独立于 maintenance_state 清标而保留，
-- 巡检在任务清标后仍能取得历史区间。关闭窗口必须按 id 精确结束，
-- 人工停机期间执行备份不会提前结束人工维护区间。
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,          -- 'backup' | 'manual_stop' | 'compact' | 'restore_verify'
    run_id      INTEGER,                -- 关联 backup_runs.id（人工停库为 NULL）
    started_at  INTEGER NOT NULL,       -- CouchDB 实际停止时间（Unix 纪元秒）
    ended_at    INTEGER,                -- CouchDB 实际恢复时间；NULL = 仍在进行
    deadline_at INTEGER,                -- 该次维护的合法截止时间（仅用于未闭合区间的可信判定）
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_maintenance_windows_time ON maintenance_windows(started_at, ended_at);
