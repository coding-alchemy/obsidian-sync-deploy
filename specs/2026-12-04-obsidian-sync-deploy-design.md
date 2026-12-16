# Obsidian 跨终端同步与运维部署系统技术方案设计

- **文档版本**：v1.4
- **文档状态**：负责人于 2026-12-05 批准 v1.2 并授权编写执行计划；v1.3、v1.4 为 2026-12-14 两轮复评缺陷修复的同步修订，未改变已批准基线。Gate 0 四项兼容性实测仍待完成。
- **创建日期**：2026-12-04
- **修订日期**：2026-12-14（v1.4：主机采样时间来源与历史值禁用、迁移事务原子性、维护区间持久化与查询、取消定时窗口 8 小时下限、清理回执在 forget/prune 前复核、ACL 映射冲突统一、容器健康检查与宿主机管理员就绪核验的职责划分、恢复来源拒绝越界符号链接、空值语义统一；v1.3：双根备份源与类型/可读性预检、本次挂起回执、主机指标独立缺测、通知冷却依据、序列基线、按事件时间的 5xx 维护判定、备份尝试与完整快照分列、维护截止时间来源、验收探测映射来源与 `_admin` 健康检查）；此前 2026-12-05 修订中断备份恢复顺序及清理保护快照来源
- **适用范围**：`obsidian-sync-deploy` 全仓工程设计（M1～M5）
- **上游依据**：`specs/2026-12-04-obsidian-sync-deploy-requirements.md`（v1.4）、`docs/obsidian-livesync-guide.md`、`AGENTS.md`
- **设计准则**：遵循 `karpathy-guidelines`（明确假设与取舍、零第三方运行时包依赖、剔除投机性双分支配置、定义可直接执行的验证判据）

---

## 1. 设计目标、收敛假设与方案选型

### 1.1 设计意图与唯一化收敛项

本设计沿用需求 §5.1 已确定的看板路由、通知渠道及宿主机部署方式。

1. **Web 看板路由唯一化**：固定采用**共用同步域名子路径 `/ops-status/`**，由现有 Caddy 通过不剥离前缀的互斥 `handle /ops-status/*` 挂载静态目录并强制 `basic_auth`。
2. **告警与摘要通道唯一化**：首版固定实现**飞书自定义群机器人（Webhook v2）**（同时承载实时异常/恢复告警与可选每日/每周健康巡检摘要推送；支持可选 HMAC-SHA256 签名校验，严格判定 HTTP `200` 且返回 JSON `code == 0`）。
3. **零常驻与零外部包依赖**：整机常驻业务容器仅保留 `livesync-couchdb` 与 `livesync-caddy`；宿主机控制、采集、看板渲染与告警全部基于系统自带 `bash` + `python3` 标准库（含内置 `sqlite3`）实现，**零 `pip install`、零前端构建工具链**。

### 1.2 上游技术约束与首传实测门禁

1. **Gate 0：免管理员首传兼容性实测（待验证）**
   - 源码核查已证实 `Self-hosted LiveSync 1.0.53` 的首次向导 `NewUser` 分支（`Restart and Initialise Server -> Overwrite Server`）会调用 `con.db.destroy()`，在 CouchDB `3.5` 下因非管理员无删库权而抛错。
   - **待验证候选路径（尚未实测，严禁直接当成既定结论跳过验证）**：通过插件 `Settings -> Remote Configuration` 先配置 E2EE，再在 `Saved connections` 添加并激活 CouchDB 连接后触发同步（源码显示该分支以 `mode="settings"` 探活并通过普通文档 `PUT obsydian_livesync_version` 协商版本）。
   - **执行顺序**：按负责人本次授权先编写执行计划。计划获批后，在单独授权的隔离环境中先执行 §4.5，将四项实测证据回填于此，再固化首传路径并进入后续工程实施。顺序及责任人见[执行路线图](plans/obsidian-sync-deploy/README.md)。
2. **CouchDB 官方镜像入口权限改写与内置 `curl` 事实（核查自 `apache/couchdb-docker` `3.5.1` 与 `couchdb-pkg`）**
   - **`curl` 可用性**：官方 `Dockerfile` 虽在导入 GPG 阶段卸载过临时 `curl`，但后续安装的 `couchdb` deb 包声明了硬依赖 `Depends: curl`，最终镜像内自带 `/usr/bin/curl`。因此生产 `healthcheck` 与隔离恢复容器 `docker exec` 均直接使用容器内置 `curl`（并在 `deploy` 时通过 `docker run --rm <couchdb_image> curl --version` 做前置断言）。
   - **挂载目录权限被入口脚本重置为 `0755`**：官方 `docker-entrypoint.sh` 每次以 root 启动时均强制执行 `find /opt/couchdb/data -type d ! -perm 0755 -exec chmod -f 0755` 及文件 `0644`（`/opt/couchdb/etc` 同理），且 `livesync.ini` 挂载至 `/opt/couchdb/etc/local.ini` 不能加 `:ro`。因此仅在部署前将 `couchdb-data` 设为 `0750` 会在容器启动瞬间被改回 `0755`——**本设计改为对未挂入容器的宿主机父目录 `/var/lib/obsidian-livesync` 强制设置 `root:5984` `0750`**，利用 Linux VFS 父目录遍历权限彻底阻断宿主机其他非特权账号（如 `ops-agent`）访问子目录内的数据与 `docker.ini`。
3. **日志源头禁写与 CORS 归属约束**
   - `livesync.ini` 固定 `[log] level = warning`（关闭 CouchDB `[notice]` HTTP 访问日志），常驻容器统一配置 `json-file` 日志轮转上限（`max-size: "10m"`, `max-file: "3"`）；
   - `Caddyfile` 保持由 CouchDB 独占处理 CORS 与 `OPTIONS` 预检，并在站点访问日志和全局错误日志双通道剔除全部请求头、响应头（防 CouchDB `201` `Location` 头回显文档 ID）及非白名单路径。
4. **`restic` 快照不可变性与 64 位完整 ID 约束**
   - 生产机备份不执行 `restic tag`（保持生产 COS 子账号无需 `snapshots/*` 与 `data/*` 删除权限）；鉴于不同版本 `restic`（如 `0.14`）在 `backup --json` 与人工输入中可能使用 8 位短 ID，所有持久化与清理保护比对统一通过 `restic snapshots <id> --json` 唯一解析为 **64 位完整十六进制 ID**。

### 1.3 工程实现栈选型对比（Approaches）

| 候选方案 | 核心构成 | 优势 | 劣势与取舍 | 选型结论 |
| --- | --- | --- | --- | --- |
| **方案 A：薄 Bash + Python 标准库 + JSON/JSONL 文件** | Bash 包装容器/备份命令，Python 标准库读写散碎 JSON 文件与按日 JSONL | 无建表逻辑 | 多维历史聚合与扩展新指标能力弱；散碎状态文件缺乏跨表事务一致性 | 未采用（扩展性不足） |
| **方案 B：纯 Bash + `jq` + `awk` 全脚本栈** | 全部逻辑使用 Shell 配合 `jq`、`curl`、`openssl` 编写 | 纯 Shell 依赖 | 多库五字段 ACL 比对、日志游标、飞书签名与 HTML 转义在 Shell 中冗长脆弱 | 未采用（违背最少代码与稳健性原则） |
| **方案 C：薄 Bash + Python 3 标准库 + 单文件 `SQLite`** | 薄 `ops.sh` 负责入口转发，Python 3 标准库（`sqlite3`、`fcntl`、`urllib`、`hmac`、`hashlib`、`html`）统一承载继承锁、抗掉电 ACID 存储、时序指标、告警状态机与静态 SVG 看板导出 | **零第三方依赖与零常驻内存**；单库事务保证状态一致；原生支持多维 SQL 聚合与后续指标扩展 | 需维护一份清晰的轻量 Schema 初始化逻辑 | **已选定** |

---

## 2. 仓库目录与宿主机存储布局

### 2.1 仓库目录树（默认部署至 `/opt/obsidian-sync-deploy`）

```text
obsidian-sync-deploy/
├── DEPLOYED_COMMIT                  # 部署时写入当前 Git HEAD 提交号（纳入 restic 7 项必备备份）
├── docker/
│   ├── docker-compose.yml           # 固定镜像版本与 digest（couchdb / couchdb-init / caddy）
│   ├── .env.example                 # 环境变量占位符模板（注明 bcrypt 哈希使用单引号包裹）
│   ├── DEPLOYED_IMAGES.txt          # 部署时导出的实际运行镜像与 digest 清单（纳入 restic 7 项必备备份）
│   ├── config/
│   │   ├── Caddyfile                # /ops-status/* 鉴权静态托管 + 原样反代 + 严格白名单脱敏日志
│   │   └── livesync.ini             # CouchDB 本地基础配置（[log] level = warning，非只读挂载）
│   └── scripts/
│       └── couchdb-init.sh          # 容器内一次性初始化单节点、认证挑战头、CORS 与大小限制
├── scripts/
│   ├── ops.sh                       # 唯一薄 Bash 入口（身份识别、参数预检与转发）
│   ├── ops_engine.py                # Python 3 标准库核心引擎（或按子模块拆分为 scripts/opslib/*.py）
│   └── prune-remote.sh              # 受控维护环境人工执行的 forget/prune/check 脚本
├── skills/
│   └── obsidian-sync-ops/
│       └── SKILL.md                 # Agent 运维 Skill（L1 直查 / L2 精确范围代办 / L3 禁入）
├── docs/
│   └── obsidian-livesync-guide.md   # 面向用户的单一操作手册（Gate 0 与实现完成后同步对齐）
└── specs/
```

### 2.2 宿主机运行态路径与真实权限模型

| 宿主机路径 | 属主与持久权限 | 容器启动后行为与挂载关系 | 安全隔离说明 |
| --- | --- | --- | --- |
| `/opt/obsidian-sync-deploy` | `root:root` `0755` | 子配置文件按需挂载 | 受 `root` 保护，低权限账号不可篡改脚本 |
| `/opt/obsidian-sync-deploy/docker/.env` | `root:root` `0600` | 不整文件挂入容器（按服务最小注入变量） | 存管理员密码、单引号包裹的看板 bcrypt 哈希、飞书凭据 |
| `/etc/obsidian-backup/`（含 `restic.env`、`password`、`initial-vault-passwords.txt`） | 目录 `root:root` `0700`<br/>文件 `root:root` `0600` | 不挂入任何容器 | 隔离 COS 密钥、`restic` 口令与一次性初始同步密码文件 |
| **`/var/lib/obsidian-livesync`**（顶层数据根） | **`root:5984` `0750`** | **不整目录挂入容器**（因此不受容器入口 `chmod` 影响） | **核心权限屏障**：阻断宿主机 `other` 用户（含 `ops-agent`）进入任何子目录；Docker root 守护进程仍可正常将子目录 bind-mount 给各容器 |
| `/var/lib/obsidian-livesync/couchdb-data` | 初始 `5984:5984`，启动后容器入口设为 `5984:5984` `0755`（文件 `0644`） | `couchdb:/opt/couchdb/data` | 虽内部被官方 `docker-entrypoint.sh` 设为 `0755`，但受父目录 `/var/lib/obsidian-livesync` `0750` 保护，宿主机非特权用户返回 `EACCES` |
| `/var/lib/obsidian-livesync/couchdb-config` | 同上，启动后为 `5984:5984` `0755`（`docker.ini` `0644`） | `couchdb:/opt/couchdb/etc/local.d` | 同上，受父目录 `0750` 严格保护 |
| `/var/lib/obsidian-livesync/caddy-logs` | 容器 Caddy UID 可写 `0750` | `caddy:/var/log/caddy` | 存放源头白名单脱敏且非压缩轮转的 `access.log` |
| `/var/lib/obsidian-livesync/dashboard` | `root:root` `0755`（文件 `0644`） | `caddy:/srv/www/ops-status:ro` | 仅存脱敏静态 `index.html` 与 `status.json` |
| `/var/lib/obsidian-livesync/state` | `root:root` `0700` | 不挂入任何容器 | 存放 `maintenance.lock` 与单文件抗掉电 SQLite `ops.db` |

---

## 3. 核心数据存储、继承锁与抗掉电状态机（SQLite + `flock`）

### 3.1 跨子进程继承锁（防父进程强杀孤儿 `restic` 读盘）与无竞态自愈

1. **`restic` 子进程继承 `flock` 文件描述符**：
   - Python `subprocess` 默认 `close_fds=True` 会在子进程中关闭锁描述符，导致仅强杀 Python 父进程时 `flock` 提前释放而孤儿 `restic` 仍在后台读盘。
   - **硬性实现规则**：`ops_engine.py` 打开 `/var/lib/obsidian-livesync/state/maintenance.lock` 获取 `fcntl.flock(lock_fd, LOCK_EX | LOCK_NB)` 后，在启动 `restic` 子进程时显式设置 `os.set_inheritable(lock_fd, True)` 并传入 **`subprocess.run(..., pass_fds=(lock_fd,))`**。由 Linux 内核 `struct file` 引用计数保证：**只要 `restic` 子进程尚未退出，内核绝不释放 `maintenance.lock`**，任何外部进程（含 `collect` 自愈或手动 `start`）均无法在 `restic` 读盘结束前提前拉起 `couchdb`。
2. **正交维护状态与无 TOCTOU 竞态的 `SIGKILL` 检测**：
   - 将**期望停机模式（`stop_mode`: `'none' | 'manual_stop' | 'manual_stop_all'`）**与**当前在途任务（`active_job`: `'none' | 'backup' | 'compact' | 'restore_verify'`）**正交分列。人工 `stop` 期间运行 `backup` 仅修改 `active_job`，退出时不会冲掉 `stop_mode`。
   - **维护入口**在持有排他锁后先读取 `maintenance_state`，尚未处置的任务记录须保留。若发现上次备份的 `active_job == 'backup'`，本次操作直接退出，保留原标记和 `job_prev_couchdb_up`，交由巡检恢复。手动与定时备份遵循同一规则。
   - **巡检**尝试非阻塞获取同一把锁。锁被占用时跳过自愈，继续核对维护截止时间，按 §4.3 采集 Caddy、磁盘等独立指标并告警。
   - 巡检获锁并发现中断的备份后，按原记录恢复。若备份前在线且 `stop_mode == 'none'`，检查并按需启动 CouchDB，带鉴权的 `/_up` 返回 `200` 后才清标。若备份前已停机，则保持原态。恢复失败保留标记，下一轮巡检重试；中断及恢复结果按 §4.3 通知。

### 3.2 抗掉电 SQLite 配置与表结构（`ops.db`）

由于运维状态与 5 分钟采样写入频率极低（< 0.01 次/秒），连接统一强制启用 **`PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;`**（确保每次 `COMMIT` 均完成 WAL `fsync` 落盘，宿主机掉电不回滚已确认的 `backup_paused` 或 `stop_mode`；`pause-backup`、`stop` 等关键控制命令返回成功前额外执行 `PRAGMA wal_checkpoint(TRUNCATE);`）：

```sql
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
    last_seq_change_at    INTEGER,       -- 仅在摘要与最近一次有效摘要不同时刷新
    last_ok_req_at        INTEGER,
    seq_baseline_at       INTEGER,       -- 首次取得摘要的观察时间（只建基线，不算序列推进）
    win_ok_reqs           INTEGER,       -- log_window_status='unknown' 时为 NULL
    win_auth_err_reqs     INTEGER,
    win_server_err_reqs   INTEGER,
    win_server_err_unexpected INTEGER,   -- 未能确认发生在合法维护区间内的 5xx
    win_server_err_expected   INTEGER    -- 已按事件时间确认发生在维护区间内的 502/503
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
CREATE TABLE IF NOT EXISTS host_samples (
    sampled_at            INTEGER PRIMARY KEY,
    couchdb_up            INTEGER,       -- 本轮缺测写 NULL，不得用历史健康值冒充
    caddy_up              INTEGER,
    cert_days_left        INTEGER,
    disk_used_pct         REAL,
    disk_free_bytes       INTEGER,
    mem_avail_bytes       INTEGER,
    swap_used_bytes       INTEGER
);
-- 主机指标允许独立缺测：本轮有效指标照常写入并参与告警，缺测项写 NULL。
-- 旧库列带 NOT NULL 时由 state.py 在 open_state() 内幂等重建一次并逐行复制历史。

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
    error_summary           TEXT
);
CREATE INDEX IF NOT EXISTS idx_backup_runs_complete ON backup_runs(is_complete, id);

-- 7. 告警状态机与冷却去重表
CREATE TABLE IF NOT EXISTS alert_states (
    alert_key             TEXT PRIMARY KEY,
    rule_id               TEXT NOT NULL,
    target                TEXT NOT NULL,
    severity              TEXT NOT NULL,
    is_active             INTEGER NOT NULL DEFAULT 0,
    first_triggered_at    INTEGER,
    last_notified_at      INTEGER,       -- 最近一次成功投递的通知时间
    last_alert_at         INTEGER,       -- 本次故障最近一次成功投递的 ALERT 时间（冷却唯一依据）
    last_summary          TEXT
);

-- 8. 实际停库维护区间表（任务起止 ≠ CouchDB 实际停库起止，故独立记录）
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,          -- 'backup' | 'manual_stop' | 'compact' | 'restore_verify'
    run_id      INTEGER,                -- 关联 backup_runs.id（人工停库为 NULL）
    started_at  INTEGER NOT NULL,       -- CouchDB 实际停止时刻
    ended_at    INTEGER,                -- 实际恢复时刻；NULL 表示维护仍在进行
    deadline_at INTEGER,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_maintenance_windows_time ON maintenance_windows(started_at, ended_at);
```

- **维护区间记录与查询（`opslib/storage.py`）**：`open_maintenance_window()` / `close_maintenance_window()` 按 `id` 精确开启与关闭，区间独立于 `maintenance_state` 的清标，`clear_job` 后巡检仍可查到历史区间；`trusted_maintenance_windows(db, since, now)` 只把「已闭合且 `ended_at >= started_at`」或「未闭合但 `maintenance_state` 仍显示维护且截止时间未过期」的区间作为可抑制依据，其余（时间戳非法、状态已清标、截止已过期）一律不可信，不得静默抑制。人工停机期间再次执行备份只结束备份自己的区间，不会提前结束人工维护区间。
- **迁移原子性（`opslib/state.py`）**：`open_state()` 在 `executescript(schema)` 之后显式 `BEGIN IMMEDIATE`，把 `_migrate()` 与维护状态初始化放在同一事务内提交；失败即 `ROLLBACK`，原表、历史数据、告警与维护状态保持不变，撤销故障后可正常重试。对旧实现可能遗留的 `host_samples_migrated`：仅当其为同名**表**且列集合与 `HOST_SAMPLE_COLUMNS` 完全一致时才安全重建；结构不明或非表对象一律拒绝自动处置，绝不无条件删除。

---

## 4. 五大模块详细技术设计

### 4.1 模块 M1：同步核心服务（Compose、Caddy 全通道白名单脱敏与五字段 ACL 核验）

1. **Docker Compose 镜像固定与生产健康检查（`docker/docker-compose.yml`）**
   - 仅保留 `couchdb`、`couchdb-init`、`caddy` 三个服务，所有镜像固定为 `镜像名:版本号@sha256:<digest>`；`deploy` 前置检查拒绝 `:latest`、校验 `DASHBOARD_PASSWORD_HASH` 符合完整 bcrypt 格式，并执行一次 `docker run --rm <couchdb_image> curl --version` 锁死内置 `curl` 探活前提。
   - `couchdb` 的 `healthcheck` 使用镜像内置 `curl` 请求 `127.0.0.1:5984/_session`，并**同时核验预期管理员用户名与响应中的 `_admin` 角色**：仅 HTTP 成功、普通成员账号或错误用户名一律判失败；响应缺字段、格式异常或 `curl` 失败同样判失败。只使用已证明存在于官方镜像内的 `curl` 与 POSIX shell，不依赖 `python`/`jq`，不回显凭据与响应正文。端口绑定 `127.0.0.1:5984:5984`，`livesync.ini` 非只读挂载。
   - **职责划分（不得把容器健康检查单独作为管理员就绪验收依据）**：容器内只能用 POSIX shell 做**结构化预检**（要求响应为完整 JSON 对象、`ok` 为真、存在 `userCtx`，且 `userCtx` 内的用户名与 `roles` 中的 `_admin` 相互归属一致；截断、跨对象字段、缺字段一律失败）。**管理员就绪的权威核验在宿主机侧**：由 `opslib.deploy.admin_session_ok()` 用标准库严格解析 `/_session`，并通过 `tests/check_site.py --admin-session` 暴露为独立命令。初始化（`couchdb-init`）与部署门禁必须实际依赖该宿主机核验结果，不得仅凭容器 `healthy` 判定管理员就绪。
2. **全通道白名单脱敏与非剥离路由（`docker/config/Caddyfile`）**
   - **修复响应头 `Location` 与反代 `502` 错误日志泄露**：
     1. 站点访问日志直接整块删除 `request>headers` 与 `resp_headers`（彻底消除 `Authorization`、`Cookie` 及 CouchDB `201 Created` 在 `resp_headers.Location` 中回显未混淆文档 ID/笔记名的漏洞）；
     2. 访问日志只记录时间、Host、方法、状态码和路径首段分类。`deploy` 根据实际配置的库名生成匹配式，首段必须在 `/`、`?` 或 URI 末尾结束。未知路径统一记为 `/`，反代仍使用原 URI。
     3. 在顶部全局块配置 `log default` 错误日志过滤器，删除反代失败（如停库维护期 `502`）时错误日志附带的 `request>uri`、`request>headers` 与 `resp_headers`：

   ```caddyfile
   {
       email {$ACME_EMAIL}
       log default {
           output stderr
           level ERROR
           format filter {
               wrap json
               fields {
                   request>uri delete
                   request>headers delete
                   resp_headers delete
               }
           }
       }
   }

   {$COUCHDB_DOMAIN} {
       @ops_root path /ops-status
       redir @ops_root /ops-status/ 308

       handle /ops-status/* {
           basic_auth {
               {$DASHBOARD_USER} {$DASHBOARD_PASSWORD_HASH}
           }
           header Cache-Control "no-store, max-age=0"
           root * /srv/www
           file_server
       }

       handle {
           reverse_proxy couchdb:5984 {
               header_up Host {host}
               header_up X-Forwarded-For {remote_host}
               header_up X-Forwarded-Proto {scheme}
           }
       }

       log {
           output file /var/log/caddy/access.log {
               roll_size 10MiB
               roll_keep 3
               roll_uncompressed
           }
           level INFO
           format filter {
               wrap json {
                   level_key ""
                   name_key ""
                   message_key ""
               }
               fields {
                   request>remote_ip delete
                   request>remote_port delete
                   request>client_ip delete
                   request>proto delete
                   request>tls delete
                   request>transfer_encoding delete
                   request>headers delete
                   resp_headers delete
                   bytes_read delete
                   user_id delete
                   duration delete
                   size delete
                   request>uri regexp "^(?:/(<VAULT_ALT>|ops-status|_up|_session|_cluster_setup|_users|_active_tasks)(?:[/?].*)?|.*)$" "/${1}"
               }
           }
       }
   }
   ```

   `ops_engine.py` 对校验通过的每个库名按正则字面值转义，再用 `|` 拼成 `<VAULT_ALT>`，渲染至 `/var/lib/obsidian-livesync/caddy-logs/Caddyfile.rendered` 并只读挂入 Caddy。

3. **双唯一预检与五字段完整 ACL 核验（`ops_engine.py init-vaults`）**
   - **配置预检**：1～5 组映射中的库名和同步用户名分别唯一。写入前拒绝与服务器管理员重名的同步用户，以及非法、以 `_` 开头或占用 `ops-status` 的库名。
   - 库和账号均不存在时按需求 §4.1 初始化。两者均存在时只读核验。只存在一方、查询失败或 ACL 不符时停止并保留现场。
   - **已有库五字段精确核验**：当库与账号均已存在（`200`）时，必须同时满足以下 **5 项精确相等断言**才判定“完整就绪”，缺一或多任何额外角色/管理员均立即报错中止并保留原 ACL：
     1. `user_doc.get("roles", []) == []`
     2. `sec_obj.get("admins", {}).get("names", []) == []`
     3. `sec_obj.get("admins", {}).get("roles", []) == []`
     4. `sec_obj.get("members", {}).get("names", []) == [user_name]`
     5. `sec_obj.get("members", {}).get("roles", []) == []`
   - **上线验收探测（`tests/check_site.py`）**：公开入口模式只接受合法 HTTP/HTTPS 站点源地址（允许根路径 `/`，拒绝业务子路径、用户名、密码、查询串与 fragment），**不跟随 HTTP 重定向**，并对 `/`、`/ops-status/`、`/ops-status/status.json` 三个目标分别要求直接返回 `401`。`--acl` 模式的库映射只来自受控部署映射来源（`/opt/obsidian-sync-deploy/docker/.env` 中的 `VAULT_MAPPINGS`，可用 `DEPLOY_ENV_FILE` 覆盖），不依赖管理员导出整份 `.env`，也不允许进程环境中的旧单库映射覆盖实际部署配置；来源缺失、非法或与环境不一致时明确失败，且不向交互 Agent 暴露管理员口令。
    - **映射冲突判断唯一化**：部署映射读取与「进程环境 `VAULT_MAPPINGS` 是否与实际部署一致」的判断统一收敛到 `opslib.deploy.load_effective_mappings()`，`ops_engine.configured_vaults()`（compact 等范围绑定）与 `tests/check_site.py --acl` 共用同一实现，不再维护两套规则。冲突、缺失、不可读、非法或管理员身份冲突时，**在询问口令与发出任何 HTTP 请求之前**失败。`docker/.env` 为 `root:root 0600` 时，独立管理员终端必须具备实际读取该文件的权限才能完成核验。
    - **管理员会话核验（`tests/check_site.py --admin-session`）**：从同一受控来源只读 `COUCHDB_USER`，用标准库严格解析 `/_session` 判定管理员就绪；来源缺失时在询问口令前失败，不回显口令与响应正文。

### 4.2 模块 M2：备份与隔离恢复（静止清单绑定、64 位 ID 保护与内置 `curl` 验证）

1. **停库直读备份与同一静止时点清单采集（`ops_engine.py backup`）**
   - **停库前预检**：获取 `maintenance.lock`，按 §3.1 检查残留备份 → 检查 `backup_paused != '1'` → 校验 `restic.env`/`password` 为 `0600` → 校验 **7 项必备源**（数据根 `/var/lib/obsidian-livesync` 下的 `couchdb-data`、`couchdb-config` 两个目录；工程根 `/opt/obsidian-sync-deploy` 下的 `docker/docker-compose.yml`、`docker/.env`、`docker/config/livesync.ini`、`DEPLOYED_COMMIT`、`docker/DEPLOYED_IMAGES.txt` 五个文件）及附加 `docker/config/Caddyfile` 的**存在性、类型、可读性与解析后的真实归属**（目录与普通文件分别判定；指向所属根目录之外的符号链接，含中间目录，一律判不合格）→ `restic -o s3.bucket-lookup=dns cat config` 验仓。**预检任一项失败即拒绝，不得调用任何停库操作**；两个根必须是两棵真实目录树，不得合并、符号链接或复制生产数据绕过。生产备份预检与隔离恢复核验复用同一份来源定义，清单扫描同样不得跟随越出根目录的链接。
   - **维护截止时间来源**：`job_deadline_at` 必须由真实窗口换算。人工首次备份的窗口由管理员结合实测数据量批准后传入（不得用定时窗口常量替代）；日常定时备份窗口取受控部署 `.env` 的 `BACKUP_WINDOW_SEC`，由管理员结合实际增量、文件扫描与网络情况配置，**不设硬性最短下限**（`10GB @ 3Mbps` 约 7.4 小时只是首次接近满容量全量传输的估算，不作为定时窗口依据）。缺失、非法、非正或已过期的窗口一律拒绝进入停库阶段；异常记录丢失截止时间时不得无限期抑制故障告警，超时后正常触发紧急告警，不自动强杀 `restic`、不擅自启动仍在被读取的 CouchDB。时间基准统一使用 Unix 纪元秒，`monotonic` 时间只用于耗时计算。
   - **停库 → 采集静止文件清单 → 继承锁上传**：
     1. 在同一事务中记录 `job_prev_couchdb_up = was_up`、`active_job = 'backup'`、开始时间及截止时间，提交后刷新静态看板；
     2. 若 `was_up == 1`，执行 `docker compose stop --timeout 60 couchdb` 并确认容器状态为 `exited`（若已在 `manual_stop` 态，同样确认容器为 `exited`）；
     3. 遍历已静止的 `couchdb-data` 和 `couchdb-config`。记录相对于共同父目录的文件路径、字节数及 SHA-256，生成 `quiesced_manifest_json`。读取失败即走退出恢复流程；
     4. 通过 `pass_fds=(lock_fd,)` 让 `restic` 子进程继承 `maintenance.lock`，执行 `restic -o s3.bucket-lookup=dns backup <7项必备路径及Caddyfile> --tag obsidian-livesync --json`；
     5. **仅当退出码为 `0` 时**：调用 `restic -o s3.bucket-lookup=dns snapshots <raw_id> --json` 唯一解析出 **64 位完整 `id`**，连同 `quiesced_manifest_json` 写入 `backup_runs`（`is_complete = 1`）；
     6. `finally` 中按 §3.1 恢复备份前的状态。确认恢复后记录 `couchdb_restored = 1` 并清标；应当在线但探活失败时记录失败并保留原维护标记。更新备份状态、刷新看板并释放锁，供巡检接手。按原计划低频刷新 `cos_ref_dedup_bytes`。

2. **隔离恢复验证（`ops_engine.py restore-verify [--snapshot ID]`）**
   - 获取 `maintenance.lock` → 若生产 `couchdb` 在线，查 `/_active_tasks` 拒绝任何在途压缩 → 解析目标快照为唯一 **64 位完整 `full_id`**（未传参取最新 `is_complete = 1` 记录）并查询 `backup_runs` 对应的 `quiesced_manifest_json` → `restic stats <full_id> --mode restore-size` 预检磁盘余量 `>= restore_bytes + 5 GiB`；
   - 还原至 `0700` 隔离目录 `$RESTORE_DIR` 后执行双重验证：
     1. **文件核验**：检查 7 项必备路径，再按 `full_id` 对比备份和恢复两侧的数据与配置文件清单。路径集合、大小或 SHA-256 有任一差异即判失败。显式指定无本地清单的旧快照时，单列“文件基线未核验”；
     2. **引擎可读性核验**：按恢复树中的 `DEPLOYED_IMAGES.txt` 启动固定 CouchDB 镜像，使用 `--network none`，仅挂载 `$RESTORE_DIR` 内路径。通过容器内 `curl` 分别读取每个配置库的 `/<db>` 和 `/<db>/_security`，核对可读性及预期 ACL。只有引擎核验成功的无清单旧快照才报告 `restored_ok_unverified_baseline`。最后在 `finally` 中销毁临时容器。

3. **本次挂起回执 + 64 位完整 ID 精确保护清理（`scripts/prune-remote.sh --protect-snapshot <ID> --pause-receipt <回执>`）**
   - 管理员先在生产端运行 `ops.sh pause-backup`。该命令获锁并通过 §3.1 的检查后，在同一事务内提交 `backup_paused = '1'` 并**签发本次挂起回执**：`{"kind":"obsidian-pause-receipt","version":1,"full_id":<最近一次 is_complete=1 的 64 位全 ID>,"run_id":<运行 ID>,"issued_at":<签发时刻>,"digest":<脱敏自校验摘要>}`。没有完整快照记录时不签发回执并中止远端清理。
   - 在受控维护环境中，以该全 ID 作为 `--protect-snapshot` 参数，并以 `--pause-receipt` 或 `--pause-receipt-file` **成对**传入本次回执。维护端独立解析回执并核对：格式、摘要、**保护 ID 与回执 `full_id` 一致**、时效（默认 24 小时）。缺失、格式错误、摘要不符、ID 不一致或超时效时，**在任何真实删除操作之前**拒绝。**仅靠两个同来源命令行参数相等（甚至传入同一个旧合法 ID）不能证明本次挂起结果。** 回执只能证明签发时刻生产处于挂起态且该 ID 是当时最近的完整成功快照；时效与「此刻仍挂起」仍需管理员在两次人工确认时复核。
   - **时效在每个破坏性动作前重新核验**（时钟可注入）：预演前核验一次；**第一次人工确认之后、实际 `forget` 之前**重新取当前时间核验；**第二次人工确认之后、实际 `prune` 之前**再次核验（待删集合为空、仅执行 `prune/check` 时同样核验）。任一次核验失败立即终止后续破坏性操作；若 `forget` 已完成而 `prune` 前回执失效，必须明确报告已完成阶段并保持生产挂起，由管理员重新取得本次挂起回执。SHA-256 自校验摘要只用于发现复制或传输错误，不能证明签发者身份，也不引入密钥签名、在线回执服务或跨主机分布式锁。
   - 通过 `restic -o s3.bucket-lookup=dns snapshots <ID> --json` 唯一解析出 `protected_full_id`，并要求其等于回执 `full_id`；查不到、有歧义或不一致时退出。
   - 执行 `restic -o s3.bucket-lookup=dns forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --dry-run --json`，收集所有 `remove` 项的 **64 位 `item["id"]`**，从中剔除 `protected_full_id` 得到 `final_remove_full_ids`；
   - 预演显示保护全 ID 和最终待删全 ID。管理员对照**本次生产挂起输出**核对保护 ID，脚本断言它仍在保留集合中；任一核对失败即退出。确认删除目标及影响后，仅对非空的最终待删集合执行 `forget <final_remove_full_ids...>`。随后人工确认 `prune` 的目标及影响，再执行 `prune` 和 `check`。失败时保持生产端挂起；重试时待删集合为空也可继续 `prune/check`，核验成功后由管理员执行 `resume-backup`。

### 4.3 模块 M3：监控采集、日志独立状态与完整告警规则矩阵

1. **数据库与日志窗口独立状态标记（`ops_engine.py collect`）**
   - 当 `access.log` 不存在、不可读或尚未产生样本时，即使 `127.0.0.1:5984/<db>` 容量采集正常（`db_status = 'ok'`），仍将该次采样的 `log_window_status` 独立置为 `'unknown'`（对应窗口请求计数字段存 `NULL`，看板与 CLI 显示日志统计 `unknown`，不伪造 `0` 错误，也不触发基于日志的 `RESOLVED`）。
2. **完整告警规则、抑制条件与恢复判据矩阵**

| 规则 ID | 级别 | 数据源与触发阈值 | 维护态抑制条件 | `RESOLVED` 恢复判据 |
| --- | --- | --- | --- | --- |
| `caddy_down` | CRITICAL | `caddy` 容器未运行或本地 `443` 探活失败 | 仅 `stop_mode == 'manual_stop_all'` 抑制（**`manual_stop` 与 `backup` 期间照常告警**） | `caddy` 运行且本地 `443` 响应预期状态码 |
| `couchdb_down` | CRITICAL | `couchdb` 容器未运行或带鉴权 `/_up != 200`；本轮缺测记 `unknown` | `stop_mode != 'none'`，或 `active_job == 'backup'` 且 `job_deadline_at` 有效且未超时；**截止时间缺失、非法或已过期一律不再抑制** | `couchdb` 运行且带鉴权 `/_up == 200` |
| `backup_aborted` | CRITICAL | `collect` 获 `flock` 后见残留 `active_job != 'none'` | 不抑制 | 下一次完整备份成功或管理员/自愈确认服务恢复健康 |
| `backup_window_exceeded` | CRITICAL | `active_job == 'backup'` 且（`now > job_deadline_at`，或 `job_deadline_at` 缺失/非法，防止无限期抑制） | 不抑制 | 备份结束且 `couchdb` `/_up == 200`（或维持原人工停机态） |
| `backup_failed` | CRITICAL | 最新一条已结束 `backup_runs.is_complete == 0` | 不抑制 | 后续产生新的 `is_complete == 1` 快照 |
| `backup_stale_26h` | CRITICAL | `backup_schedule_enabled == '1'` 且 `backup_paused == '0'` 且 `now - max(finished_at WHERE is_complete=1) > 93600`（覆盖 `cron` 静默停摆场景） | `backup_paused == '1'` 期间抑制 | 新产生 `is_complete == 1` 快照使间隔 `<= 93600s` |
| `disk_crit_85` | CRITICAL | `host_samples.disk_used_pct >= 85.0` | 不抑制 | `disk_used_pct < 82.0`（带 3% 回差防抖） |
| `disk_warn_70` | WARNING | `70.0 <= disk_used_pct < 85.0` | 若 `disk_crit_85` 已激活则合并抑制 | `disk_used_pct < 68.0` |
| `cos_dedup_warn_40g` | WARNING | `cos_ref_dedup_bytes >= 40 * 1024^3`（本地趋势辅助预警；物理桶上限由腾讯云控制台 40GB 告警承担） | 不抑制 | 清理后新刷新 `cos_ref_dedup_bytes < 38 * 1024^3` 且 `stale == '0'` |
| `cert_expiring_14d` | WARNING | `cert_days_left < 14` | `stop_mode == 'manual_stop_all'` 抑制 | 新采到有效 `cert_days_left >= 14` |
| `vault_5xx` | WARNING | 单库 `log_window_status == 'ok'` 且 `win_server_err_unexpected > 0`（按请求**事件时间**判定：只有确认落在维护起止区间内的 `502/503` 才计入 `win_server_err_expected`） | 已按事件时间确认发生在合法维护区间内的 `502/503` 抑制；时间不可确认或无法归属的 5xx **不抑制**；维护期间其他非预期 5xx 仍告警 | 连续一个完整正常采样窗口 `log_window_status == 'ok'` 且 `win_server_err_reqs == 0` |
| `vault_auth_err_spike` | WARNING | 单库最近 15 分钟 `SUM(win_auth_err_reqs) >= AUTH_ERR_THRESHOLD`（默认 `10`） | 不抑制 | 最近 15 分钟 `log_window_status == 'ok'` 且 `SUM(win_auth_err_reqs) == 0` |
| `vault_frag_high` | WARNING | 单库 `db_status == 'ok'` 且 `est_frag_bytes >= 512 MiB` 且 `est_frag_bytes / file_bytes >= 0.30` | 不抑制 | 压缩后采到 `db_status == 'ok'` 且低于上述阈值 |
| `vault_inactive` | WARNING | 对 `.env` 中列入 `ACTIVE_MONITOR_VAULTS` 的库，`now - max(last_ok_req_at, last_seq_change_at, seq_baseline_at) > INACTIVE_DAYS * 86400`（基线时间参与判断，避免首次建基线后永远不触发） | `stop_mode != 'none'` 抑制 | 观察到该库新的成功请求或真实序列推进 |

3. **缺测、冷却与序列基线的补充约定**
   - **本轮主机采样时间来源**：`host_metrics()` 必须自行产生本轮采样时间 `sampled_at`（默认当前 Unix 秒，非法值直接抛错），返回结果可直接交给 `write_samples()`；非空但缺少 `sampled_at` 的主机样本必须抛错，不得静默丢弃。`build_status(conn, now, host_sampled_at=…)` 只有在最近一行 `host_samples.sampled_at` 等于本轮采样时间时才把它当作本轮证据，否则主机全部判 `unknown`（历史行留在库中但不再参与判定）。备份起止时的看板刷新使用 `refresh_status()`，只重建快照、不写主机行、不伪造新的健康采样。
   - **主机指标独立缺测**：任一必填主机指标缺测时不得丢弃整条采样，本轮有效指标照常写入并参与告警，缺测项写 `NULL`/显示 `unknown`，不得用上一轮健康值冒充本轮结果；缺测不产生 `RESOLVED`，也不解除已激活告警。合法备份期间仍只抑制 CouchDB 故障。
   - **维护区间的真实来源**：`vault_5xx` 的抑制依据来自 `maintenance_windows` 中记录的实际停库起止（`monitor.log_maintenance_windows()` → `read_log_window(..., windows=trusted)`），不得由测试或调用方手工构造区间；时间不可确认、缺乏可靠维护依据或区间未正常结束（未闭合且维护状态已清标）时不得抑制。
   - **通知冷却依据**：只有**本次故障**成功投递的 `ALERT`（`alert_states.last_alert_at`）才作为冷却依据。新故障（此前未激活）的首次通知不受上一轮恢复通知冷却影响；投递失败不推进任何冷却依据，下一次正常采集允许重试；`RESOLVED` 成功投递会清空该依据。不同目标独立去重。
   - **序列推进对照**：对比最近一次**有效** `update_seq_digest`（停库、缺测与查询失败的行不参与对照）。首次取得摘要只写 `seq_baseline_at`（首次观察时间），不刷新 `last_seq_change_at`；同一摘要不得刷新变化时间；只有摘要真正变化才记录序列推进，比较保持不透明摘要相等性，不做数值相减。成功请求活跃度口径不变。
   - **空值语义统一**：尚无任何备份记录时，`status.json`、`ops.sh status --json` 与 HTML 看板对 `backup.attempt` / `backup.latest_complete` 一律输出 `null`（CLI 不得展开为字段全为 `null` 的对象；文本输出显示「无记录」），字段白名单、L1 零副作用与 HTML 转义保持不变。

### 4.4 模块 M4：系统身份双层隔离、范围绑定与逐库压缩门禁

1. **消除 `isatty()` 伪终端绕过：基于 Linux 系统身份实现 L1 / L2 / L3 硬边界**
   - 部署提供两类专用系统入口，**Agent 通道（无论本地或远程 SSH，即便使用 `ssh -t` 分配伪终端）仅使用 `ops-agent` 账号，绝不使用服务器管理员账号**：
     - **后台无人值守巡检账号 `ops-probe`（L1 专属）**：`sudoers` 精确无通配符仅放行 `ops.sh status`、`ops.sh status --json`、`ops.sh logs couchdb|caddy|backup|monitor`。
     - **交互代办 Agent 账号 `ops-agent`（L1 + L2 受限）**：`sudoers` 仅放行调用受控包装器 `/opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh`，该包装器在代码层**写死仅允许转交 L1 与 L2 子命令，硬性拒绝一切 L3 子命令（`deploy`、`enable-backup-schedule`、`pause-backup`、`resume-backup`、`restore-drill`、`rotate-password`）及 `prune-remote.sh`**——因此即便 `ops-agent` 拥有 PTY 终端，也无法触碰任何 L3 操作或读取 `/etc/obsidian-backup/*`。
     - **人类管理员账号（如 `ubuntu`/`root`，L3 专属）**：必须同时满足 `SUDO_USER not in ('ops-agent', 'ops-probe')` 且 `sys.stdin.isatty() == True` 方可执行 L3 子命令。

2. **L2 当次授权精确范围绑定（`--confirm-action` + `--confirm-scope`）**
   - 交互 Agent 先用 L1 查询状态，说明本次动作、目标和影响，取得用户在当前会话的明确批准后再调用包装器。目标或范围变化时重新确认。后台巡检身份始终只使用 L1。
   - 通过 `ops-agent-exec.sh` 或非交互方式调用 L2 命令时，必须显式传入与实际动作和影响范围 1:1 绑定的确认参数（不匹配直接退出码 `2` 拒绝）：
     - `ops.sh test-alert` → `--confirm-action test-alert --confirm-scope feishu`
     - `ops.sh start` / `restart` → `--confirm-action start|restart --confirm-scope couchdb`
     - `ops.sh stop`（仅停 CouchDB） → `--confirm-action stop --confirm-scope couchdb-only`
     - `ops.sh stop --all`（连同 Caddy 看板全停） → `--confirm-action stop --confirm-scope all-services`（**`couchdb-only` 的批准参数无法用于执行 `--all`**）
     - `ops.sh backup` → `--confirm-action backup --confirm-scope all-vaults`
     - `ops.sh compact <vault|all>` → `--confirm-action compact --confirm-scope <exact_vault_or_all>`
     - `ops.sh restore-verify`（默认最新完整快照） → `--confirm-action restore-verify --confirm-scope latest-complete`；若指定 `--snapshot <ID>` 则 `--confirm-scope <ID>` 必须一致。

3. **逐库压缩（`compact <vault|all>`）与定时调度启用门禁（`enable-backup-schedule`）**
   - **逐库压缩**：持有 `maintenance.lock`，每库开始前查询 `/_active_tasks`，遇到在途数据库或视图压缩即停止提交。通过 `GET /<db>` 和数据目录所在分区的 `statvfs` 确认可用空间至少为 `sizes.active * 1.2 + 5 GiB` 后，提交 `POST /<db>/_compact`。返回 `202` 仅表示已受理，首次轮询为空时继续等待。每 2 秒检查，确认本次目标库压缩已完成才重读库信息并进入下一库。达到 `COMPACT_WAIT_TIMEOUT_SEC`（默认 `600s`）仍无法确认时，报告“仍在运行”或“完成状态未知”，结束本轮。
   - **`enable-backup-schedule` 硬性业务门禁**：执行前查询 `ops.db` 必须存在 `is_complete = 1 AND couchdb_restored = 1` 的备份记录，**且**实时请求带鉴权的 `127.0.0.1:5984/_up` 返回 `200`（若仅有完整快照但当前 `couchdb` 未恢复健康，直接拒绝写入每日停库 `cron`）。

### 4.5 模块 M5：Gate 0 最小兼容性验证规程

计划获批后，在用户授权的隔离测试环境（CouchDB 3.5.1 与两套测试 Obsidian Vault）执行以下验证。按实际结果勾选断言，并在本节记录客户端版本、成功路径或失败步骤及脱敏证据。

1. **隔离验证环境准备**：启动临时 `CouchDB 3.5.1`（绑定 `127.0.0.1:5984` 或受控测试 HTTPS 入口），用管理员完成单节点与 CORS 初始化，创建空库 `obsidian-gate0`、非管理员账号 `sync-gate0`（`roles: []`）及 `_security`（`admins: {names:[], roles:[]}`, `members: {names:["sync-gate0"], roles:[]}`），记录初始 `_security` JSON。
2. **首台设备候选路径操作**：在测试 Vault 1（含普通笔记与附件）启用 `Self-hosted LiveSync 1.0.53`，进入 `Settings -> Remote Configuration` 配置 E2EE 口令，在 `Saved connections` 新增并激活 `sync-gate0` 连接后触发同步上传（观察是否需要服务端在建库时预置空 `obsydian_livesync_version` 文档，若需要则并入 §4.1.3 建库步骤）。
3. **次台设备拉取与四项签核断言**：从测试 Vault 1 执行 `Copy settings as a new Setup URI`，在空测试 Vault 2 导入并执行 `Restart and Fetch Data`，核验：
   - [ ] 断言 1：Vault 1 笔记与附件成功上传，Vault 2 完整拉取且双向修改一致；
   - [ ] 断言 2：全程未在客户端填入管理员账号；
   - [ ] 断言 3：抓包或代理日志确认全程无 `DELETE /obsidian-gate0` 数据库级删除请求；
   - [ ] 断言 4：完成后查询 `GET /obsidian-gate0/_security`，与步骤 1 保存的初始 ACL 完全一致。

---

## 5. Karpathy 准则精简自检记录

1. **Think Before Coding**：核实并闭合了 `couchdb` deb 包自带 `curl`、`docker-entrypoint.sh` 启动重置子目录为 `0755`、Python `subprocess` 默认 `close_fds=True` 导致父进程被杀释放 `flock`、SQLite `NORMAL` 掉电回滚、`restic` 短/长快照 ID 差异、CouchDB `201 Location` 响应头与 Caddy `502` 错误日志泄露路径、在线读计数与停库间并发写差值等全部底层机制。
2. **Simplicity First**：用父目录 `/var/lib/obsidian-livesync` `0750` 一行权限解决容器入口 `chmod` 覆盖；用 `pass_fds=(lock_fd,)` 一行参数实现 `restic` 锁继承；用 `request>headers delete` + `resp_headers delete` 整块删除代替脆弱的逐字段清洗；直接使用 CouchDB 容器内置 `curl` 免去跨容器命名空间探活。
3. **Surgical Changes & Goal-Driven Execution**：所有约束均一对一映射至下节正反例验证矩阵。

---

## 6. 可直接验证的设计成功标准（Verification Matrix）

1. **Gate 0 首传兼容性实测** → 验证：§4.5 四项断言均有脱敏记录后，才将候选步骤写为正式接入路径。
2. **静态检查、内置 `curl` 与宿主机父目录 `0750` 隔离验证** → 验证：
   - `bash -n scripts/*.sh`、`python3 -m py_compile scripts/*.py`、占位配置 `docker compose config -q` 返回 `0`；
   - 容器启动并再执行一次 `ops.sh restart` 后，检查顶层 `/var/lib/obsidian-livesync` 仍为 `root:5984` `0750`，切换至 `ops-agent` 执行 `ls /var/lib/obsidian-livesync/couchdb-data` 与读取 `couchdb-config/docker.ini` 均因 `Permission denied` 被拒。
3. **Caddy 全通道白名单脱敏（含 `201 Location` 与维护期 `502`）验证** → 验证：
   - 未认证请求 `/`、`/ops-status/`、`/ops-status/status.json`、`/ops-status/obsidian-main` 均返回 `401` 且不增加 `obsidian-main` 的 `401` 计数。配置 `notes` 与 `notes-work` 后，`/notes-work/_changes` 只计入后者，未知的 `/notes-old` 记为 `/`。核对访问日志只含 §4.1 约定的五项信息；
   - 使用虚构未混淆文件名 `机密笔记_test.md` 完成一次正常 `PUT` 写入（触发 CouchDB `201` `Location` 响应头），再在 `ops.sh stop` 停库期间发起一次针对 `/obsidian-main/机密笔记_test.md?rev=1-abc` 的失败请求（触发反代 `502`），直接检查原始 `/var/log/caddy/access.log`、`docker compose logs caddy`、`docker compose logs couchdb` 与 `ops.sh logs`，均不含 `机密笔记_test`、`rev=1-abc`、`Authorization` 或 `Location`。
4. **双唯一预检与五字段 ACL 反例验证** → 验证：配置中构造两个库共用同一 `sync-*` 用户名时部署前被拒；在已有库的 `_security.members.roles` 人为多加一个角色 `["extra"]`（保留 `members.names` 正确）后重跑 `deploy`，脚本以非 `0` 报错拒绝且原 `_security` 未被修改。
5. **继承锁、抗掉电同步与静止清单绑定验证** → 验证：
   - 备份期间单独终止 Python 父进程，确认 `restic` 退出前保持锁、CouchDB 仍停机。随后让第二次备份先于巡检获锁，确认它退出且原记录未变。巡检按原状态恢复服务；探活失败时标记仍在并发出紧急告警；
   - 验证 `ops.db` `PRAGMA synchronous` 返回 `2`（`FULL`）；`pause-backup` 成功后模拟硬断电重启，`backup_paused == '1'` 依然保持；
   - 在线写入持续发生时触发 `backup`，确认 `quiesced_manifest_json` 在 `couchdb` 完全 `exited` 后采集，`restore-verify` 文件级 SHA-256 比对与引擎打开均 `100%` 通过；传入无本地清单记录的快照 ID 时，报告明确输出 `"restored_ok_unverified_baseline"`。
6. **64 位快照 ID 保护、逐库压缩与调度启用门禁验证** → 验证：
   - 在隔离仓库构造“同日先完整、后残缺”的快照。生产端挂起后记录其输出的最近完整全 ID，另取一个真实但较旧的 ID 预演，确认管理员核对发现不符时清理终止。用正确 ID 再预演，核对它仍在最终保留集合中。备份摘要中的短 ID 仍须能唯一解析为该全 ID；
   - 多库压缩模拟第 1 库仍在压缩或超时未完时，绝不提交第 2 库，且紧接运行 `restore-verify` 因 `/_active_tasks` 在途压缩被拒；
   - 在“虽有完整快照但当前 `couchdb` 处于停止态”下执行 `enable-backup-schedule` 被拒绝。
7. **完整告警矩阵与 L1 / L2 / L3 系统身份隔离验证** → 验证：
   - 模拟启用调度后超 26h 无新完整快照（最后一次退出码为 `0`）触发 `backup_stale_26h`；移走 `access.log` 时数据库容量正常显示而日志统计独立显示 `unknown` 且不误发 `RESOLVED`；
   - 传入 `--confirm-action stop --confirm-scope couchdb-only` 调用 `ops.sh stop --all` 被拒绝；使用 `ops-agent` 账号即使分配伪终端（`ssh -t`）调用 `rotate-password`、`deploy` 或 `prune-remote.sh` 均在系统权限/入口层被硬拒绝。
