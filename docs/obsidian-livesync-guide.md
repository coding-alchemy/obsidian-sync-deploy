# Obsidian + Self-hosted LiveSync：腾讯云实施方案

> 目标：约 5 个相互隔离的 Obsidian Vault，在电脑、手机和平板之间通过互联网同步；腾讯云 COS 只承担异地备份。<br>
> 版本基线：Self-hosted LiveSync 1.0.53、CouchDB 3.5 系列。部署时固定实际验证的版本，不跟随不受控的 `latest`。

## 1. 最终方案

### 1.1 资源结论：现有配置直接使用

| 项目 | 采用值 | 结论 |
| --- | --- | --- |
| 轻量服务器 | 4 核 CPU、4GB 内存 | 保留，不另购服务器 |
| 系统盘 | 40GB SSD，当前约 30GB 可用 | 同时放系统、Docker、CouchDB 数据和配置 |
| 数据库 | 不超过 5 个，总数据量不超过 10GB | CouchDB 运行在现有服务器，不另购数据库服务 |
| 数据盘 | 无 | **不需要新增** |
| 带宽与流量 | 3Mbps、300GB/月 | 先保留；日常增量同步可用，首次全量同步和恢复较慢 |
| 腾讯云 COS | 现有 50GB 免费额度 | 只存 restic 加密快照，设置约 40GB 容量告警 |

30GB 可用空间可以容纳不超过 10GB 的在线数据库，且备份不再需要本地整库中转空间。但 CouchDB 压缩时会短暂同时保留新旧文件，Docker 镜像和日志也占系统盘，因此仍须监控余量，不能等磁盘写满后再处理。

COS 的 50GB 不是“任何保留策略都永远够用”的保证：快照历史、变化量和仓库元数据都会占用空间。以腾讯云控制台实际额度和用量为准，接近 40GB 时先检查增长原因，再人工调整快照保留并回收空间。

### 1.2 架构与职责

| 位置 | 部署或安装内容 | 是否需要开发 | 职责 |
| --- | --- | --- | --- |
| 腾讯云轻量服务器 | Docker、CouchDB、Caddy、restic | 不需要，只需配置和执行命令 | 实时同步、HTTPS 接入、生成加密备份 |
| 腾讯云 COS | 私有 Bucket、专用子账号、restic 仓库 | 不需要 | 异地备份和按时间点恢复 |
| 各终端 Obsidian | Self-hosted LiveSync 插件 | 不需要开发插件 | 连接 CouchDB，同步各自 Vault |

```mermaid
flowchart LR
    subgraph Devices[你的终端]
        PC[电脑<br/>Obsidian + LiveSync]
        Mobile[手机 / 平板<br/>Obsidian + LiveSync]
    end

    subgraph VPS[腾讯云轻量应用服务器<br/>4 核 4GB]
        Caddy[Caddy<br/>公网仅 80/443]
        Couch[(CouchDB<br/>最多 5 库)]
        Disk[40GB 系统盘<br/>数据库总量 ≤ 10GB]
        Restic[restic<br/>停库后直接读取]
        Caddy -->|内部访问| Couch
        Couch --- Disk
        Disk -->|静态数据目录| Restic
    end

    COS[(腾讯云 COS<br/>私有 Bucket / 加密快照)]
    PC -->|HTTPS| Caddy
    Mobile -->|HTTPS| Caddy
    Restic -->|去重后的增量数据| COS
```

职责边界：

- 生产环境的 Obsidian 只连接 `https://同步域名`，**不直接连接 COS，也不保存 COS 密钥**。
- CouchDB 负责实时同步；COS 负责异地备份。同步不能替代备份。
- CouchDB 的 5984 端口仅供服务器内部或本机访问，不公网开放。
- 公网 HTTPS 入口支持「裸域名」或「公网 IPv4」二选一（由 `docker/.env` 的 `COUCHDB_DOMAIN` 决定，详见 §6），两种方案都由 Caddy 统一终止 TLS；CouchDB 的 5984 端口始终只绑定回环 `127.0.0.1:5984`。
- 一个 Vault 对应一个数据库、一个非管理员同步账号和一套 E2EE 配置。

### 1.3 五库隔离规划

以下名称可直接采用，也可整体替换，但不要跨 Vault 混用：

| Vault | CouchDB 数据库 | 非管理员同步账号 |
| --- | --- | --- |
| 主知识库 | `obsidian-main` | `sync-main` |
| 工作库 | `obsidian-work` | `sync-work` |
| 项目库 | `obsidian-projects` | `sync-projects` |
| 归档库 | `obsidian-archive` | `sync-archive` |
| 素材库 | `obsidian-media` | `sync-media` |

同一 Vault 的所有终端使用相同连接和 E2EE 配置；不同 Vault 使用不同数据库、账号和 E2EE 口令。数据库 `_security.members` 只允许对应账号访问。

## 2. 部署轻量服务器

### 2.1 前置准备

1. **方案 A（域名入口，与方案 B 二选一）**：准备裸域名，例如 `sync.example.com`，添加 A 记录指向服务器公网 IP；服务器位于中国内地时，须先完成域名 ICP 备案及腾讯云接入要求。
2. **方案 B（公网 IPv4 入口，与方案 A 二选一）**：服务器具备固定公网 IPv4，无需域名即可用 `https://<公网IPv4>` 接入，证书由 Let's Encrypt 公共 CA 签发，客户端无需安装私有根证书或自签名根证书。技术合规提示：IP 直连是否涉及当地法规或云厂商的接入备案要求，由你按所在地法规与腾讯云规则自行确认，本文不作法规保证。两种方案同一时刻只能选一种写入 `COUCHDB_DOMAIN`。
3. 在腾讯云轻量服务器防火墙与系统防火墙中开放 TCP 80、443——这对两种方案都是硬前置（IP 模式的 HTTP-01 证书申请与自动续期都依赖公网 TCP 80 持续可达）；TCP 22 仅允许管理 IP；**不要开放 TCP 5984**（CouchDB 5984 仅绑定回环 `127.0.0.1:5984`）。
4. 创建私有 COS Bucket，建议独立使用一个桶；创建仅限该桶所需权限的子账号，不使用主账号密钥。
5. 准备密码管理器，分类保存 CouchDB 管理员、五组同步账号、各库 E2EE 口令、Setup URI 口令、ID recovery code 和 restic 仓库口令。
6. 完整备份现有 Vault，包括 `.obsidian`；停用同一 Vault 上的 Obsidian Sync、iCloud、OneDrive、Syncthing 等其他同步写入链路。

以下命令以 Ubuntu/Debian 和新部署为例。`sync.example.com`、`ap-guangzhou`、Bucket 名称及所有尖括号占位符都必须替换为实际值。

### 2.2 安装环境

已有 Docker 时不要重复安装。

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-v2 git curl restic openssl
sudo systemctl enable --now docker

docker --version
docker compose version
restic version
```

如果软件源没有 `docker-compose-v2`，按 Docker 官方文档安装 Engine 和 Compose 插件。本文统一使用 `docker compose`。

### 2.3 受控交付与固定目录

本工程只通过仓库内的受控入口部署。先从经 A6 验收的源版本交付：把受测源 commit 写入 `DEPLOYED_COMMIT`（40 或 64 位十六进制），用 `docker compose config --images` 的输出核对并生成 `docker/DEPLOYED_IMAGES.txt`。镜像引用必须是 `name:tag@sha256:<64 位小写十六进制>` 的固定值，并与 `docker/docker-compose.yml` 的三个服务逐条一致；含 `__PENDING_HOST_DIGEST__`、`REPLACE_ME`、`CHANGE_ME` 等占位值或 `latest` 一律拒绝。当前 HEAD 不是受测版本，未经 A6 验收不得冒充。

设计 §2.2 的固定生产布局不得改名或搬到第二套目录：

| 路径 | 属主与权限 |
| --- | --- |
| `/opt/obsidian-sync-deploy` | `root:root 0755` |
| `/opt/obsidian-sync-deploy/docker/.env` | `root:root 0600` |
| `/var/lib/obsidian-livesync` | `root:5984 0750` |
| `/var/lib/obsidian-livesync/couchdb-data`、`couchdb-config` | `5984:5984 0755` |
| `/var/lib/obsidian-livesync/dashboard` | `root:root 0755` |
| `/var/lib/obsidian-livesync/state` | `root:root 0700` |
| `/var/lib/obsidian-livesync/caddy-logs` | Caddy 容器 UID `0750` |
| `/etc/obsidian-backup`（目录/文件） | `0700` / `0600` |

`DATA_ROOT`、`DASHBOARD_DIR`、`CADDY_LOG_DIR`、`STATE_DIR`、`OPS_PROJECT_ROOT` 等值必须与上述布局完全一致。任何偏离都会在触碰维护锁、状态库、发布文件或执行外部变更之前被拒绝；不得另建第二套状态库或维护锁，也不得自动迁移数据。

核对 Compose 镜像时，在 `/opt/obsidian-sync-deploy` 工作目录下以 `sudo docker compose -f docker/docker-compose.yml --env-file docker/.env config --images` 读取实际镜像；`docker/.env` 为 `root:root 0600`，须由管理员或获授权的主机管理员终端读取。首次运行 `deploy` 前，还须先按 §3.1 在 `/etc/obsidian-backup` 准备 `restic.env` 与 `password` 两个 `root:root 0600` 凭据文件；未准备不得启动部署。

### 2.4 配置模板与映射

复制 `docker/.env.example` 为 `docker/.env`（`root:root 0600`）后按占位符填写，不把 `.env` 挂入容器或提交 Git。必填项包括 `COUCHDB_USER`、`COUCHDB_PASSWORD`、`COUCHDB_DOMAIN`、`ACME_EMAIL`、`DASHBOARD_USER`、`DASHBOARD_PASSWORD_HASH` 与 `VAULT_MAPPINGS`。`DASHBOARD_PASSWORD_HASH` 用固定 Caddy 镜像的 `caddy hash-password` 在私有终端生成并加单引号保存。

其中 `COUCHDB_DOMAIN` 按方案二选一填写：**裸域名**（如 `sync.example.com`）或**规范公网 IPv4**（如 `<公网IPv4>`，文档示例 `203.0.113.10`）。值中不含 `https://` 协议头、`:443` 等端口或 `/` 路径，不含前导零（如 `192.0.2.01` 非法），也不能是私网（10/8、172.16/12、192.168/16）、回环（127/8）、链路本地（169.254/16）、CGNAT（100.64/10）、组播（224/4）、保留或未指定地址，不支持 IPv6，也不能填模板占位符 `sync.example.invalid`——`sync.example.invalid` 占位符必须替换。非法值在 `deploy` 读取到模板校验阶段即拒绝（返回非零，不建目录、不加锁、不碰任何容器和状态库）。`ACME_EMAIL` 等其余必填项保持不变。IP 模式下 `deploy` 生成的 Caddy 候选配置会包含全局 `default_sni <IP>` 与 Let's Encrypt `profile shortlived`，`tls` 块仅使用 HTTP-01 质询（`disable_tlsalpn_challenge` 关闭 TLS-ALPN-01，未配置 DNS 质询）；域名模式保持原有 Caddy 自动 HTTPS（默认 ACME profile）行为不变。Caddy 固定镜像为 `caddy:2.10.2`（支持 ACME `profile`），tag 与 digest 已按 §2.3 固定，不要手工升级。

`VAULT_MAPPINGS` 为 1～5 组 JSON 数组，每项只含 `db_name` 与 `user_name`：`db_name` 须匹配 `[a-z][a-z0-9_+-]{0,63}`，`user_name` 须匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`，不得重名或重复。`ops-status`、`_up`、`_session`、`_cluster_setup`、`_users`、`_active_tasks` 和 `all` 为保留库名（`all` 专用于全库压缩作用域，不得作为单库名）。每个 Vault 使用独立数据库、独立非管理员同步账号和独立 E2EE 配置；管理员账号不得进入 Obsidian、Setup URI、日志或截图。

### 2.5 首次部署与核验

在管理员交互终端运行 `cd /opt/obsidian-sync-deploy && sudo ./scripts/ops.sh deploy`。首次只在确认目标为全新空仓后才显式加 `--init-backup-repo`：部署程序用 `restic cat config` 区分空仓与访问失败，退出码不是“仓库不存在”的失败一律按失败停止，不得把鉴权失败、超时或网络错误当作空仓初始化。后续普通 `deploy` 不得带 `--init-backup-repo`。

部署按固定顺序进行：路径、权限、模板、镜像与镜像内 `curl --version` 能力探测 → 只启动 CouchDB → 宿主机严格核验管理员会话（`admin_session_ok`，不能只看容器 healthcheck）→ `couchdb-init` → 按 `VAULT_MAPPINGS` 逐库预检、创建并回读 `_security`（`admins.names=[]`、`admins.roles=[]`、`members.names=[该库同步账号]`、`members.roles=[]`、账号 `roles=[]`）→ 生成并校验 Caddy 候选 → 安装服务账号、sudoers、cron 与 logrotate。任一步失败都不得继续发起建库、建账号或改 ACL。

部署完成后，先在公开入口执行 `python3 tests/check_site.py https://sync.example.com`（IP 模式可写 `python3 tests/check_site.py https://<公网IPv4>`，尖括号替换为实际公网 IPv4、不加端口）做公开探测；`--acl` 与 `--admin-session` 只能在主机私有管理员终端运行，并须能读取受限配置（`docker/.env`，`root:root 0600`）。再用各同步账号确认只能读写本库。首次同步账号密码由部署写入 `root:root 0600` 的 `/etc/obsidian-backup/initial-vault-passwords.txt`，由管理员线下转入密码管理器后按流程删除，不在终端打印或留档。

### 2.6 扩库与重复部署

只增加库映射时，先修改 `docker/.env` 的 `VAULT_MAPPINGS`，再运行 `sudo ./scripts/ops.sh deploy`。注意 `deploy` 是 **L3 完整部署编排**（不是只操作 Caddy 的 L2 恢复命令）：它会先协调启动 CouchDB（`compose up -d --no-deps couchdb`）、做健康检查与管理员核验、运行一次 `couchdb-init`，逐库做映射与账号预检及必要的初始化，最后才进入 Caddy 应用阶段（候选经 `caddy validate` 校验并原子写入 `Caddyfile.rendered` 后，对 caddy 执行 `up -d --no-deps --force-recreate caddy` 以替换单文件挂载的旧 inode；Caddy 应用阶段本身不强重启 CouchDB）。幂等性的准确含义是：正常配置下不会重建配置未变的运行中 CouchDB、不会重复创建已存在的库和账号、不重置已有密码或 ACL；但**若 CouchDB 原本处于 `exited` 状态，`deploy` 会把它拉起**，且每次都会执行初始化与预检流程。无配置变化的重复部署不重建 Caddy（执行普通 `up -d --no-deps caddy`）；上次写盘成功但应用失败时，同配置重试会重新应用。候选校验失败或应用失败返回非零并保留可重试状态。

重复部署是幂等的；需改某个 Vault 的同步密码时运行 `sudo ./scripts/ops.sh rotate-password <vault>`，不要手工改 `_users`。部署还会复核版本记录、目录权限与全部映射。

## 3. 接入腾讯云 COS 备份

### 3.1 restic 仓库凭据

restic 仓库口令独立于 COS 密钥和 CouchDB 凭据。口令丢失后无法解密备份，须另存密码管理器或离线介质。`/etc/obsidian-backup` 目录为 `root:root 0700`，其中 `password` 与 `restic.env` 均为 `root:root 0600`：

```dotenv
AWS_ACCESS_KEY_ID=<腾讯云子账号 SecretId>
AWS_SECRET_ACCESS_KEY=<腾讯云子账号 SecretKey>
AWS_DEFAULT_REGION=ap-guangzhou
RESTIC_REPOSITORY=s3:https://cos.ap-guangzhou.myqcloud.com/<BucketName-APPID>/obsidian-livesync
RESTIC_PASSWORD_FILE=/etc/obsidian-backup/password
```

`RESTIC_REPOSITORY`、`AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` 为必填，缺键或占位值会被拒绝。restic 调用统一带 `-o s3.bucket-lookup=dns`（腾讯云 COS 的 virtual-hosted-style 访问），不要自行改成别的 lookup 方式。所有 restic 命令都由工程入口执行，不手工执行 `restic init`、`snapshots` 或手工拼接环境变量。

初始化仓库只在首次部署、管理员确认目标为全新空仓后显式执行 `sudo ./scripts/ops.sh deploy --init-backup-repo`。部署程序先以只读方式确认仓库不存在；鉴权失败、超时或网络异常必须按失败停止，不能当作空仓而初始化。不显式带该参数的普通 `deploy` 永不创建仓库。仓库口令和 COS 密钥不得打印、写日志或出现在命令行。

### 3.2 停库备份与定时调度

备份和调度只使用 `scripts/ops.sh` 的受控入口，不自制备份脚本、不手工执行 `docker compose stop` 或 `restic backup`。首次人工备份先暂停各端编辑，并由管理员批准本次实际停库窗口：

```bash
sudo ./scripts/ops.sh backup --window-minutes <批准分钟数> --confirm-action backup --confirm-scope all-vaults
```

`--window-minutes` 是必须由管理员按实测数据量批准的正整数；缺少、非正、非法或在实际发送停库命令前已到期都会被拒绝。一次备份会在同一维护锁内做预检、生成停止后的静止清单、停库、调用 restic 并以同一份清单核验；只在退出码 0、唯一 64 位快照 ID 与清单都成立时记录为完整成功，退出码 3 的尝试记为失败并继续保护上一次完整快照。失败时按原状态恢复 CouchDB，鉴权 `/_up` 返回 200 才算恢复。整个 `restic backup` 期间 CouchDB 停止、公网同步中断；10GB 在 3Mbps 下约 7.4 小时只是首次接近满容量传输的估算，定时窗口按 `BACKUP_WINDOW_SEC` 配置且没有硬性下限。

定时备份默认关闭。首次人工备份成功、完成恢复验证并确认服务恢复正常后，才可运行 `sudo ./scripts/ops.sh enable-backup-schedule`：命令要求已有 `is_complete=1` 且 `couchdb_restored=1` 的完整快照、现场 `/_up` 返回 200，并安装 `/etc/cron.d/obsidian-livesync` 的每日 03:20 任务。`sudo ./scripts/ops.sh pause-backup` 会挂起备份并给出保护快照的完整 ID 与本次挂起回执；`sudo ./scripts/ops.sh resume-backup` 解除挂起，并在由挂起转恢复时经同一维护锁刷新快照引用统计。

### 3.3 保留历史与受控清理

保留策略的起点是最近 **7 个日快照、4 个周快照、6 个月快照**，结合 COS 实际用量调整。日常备份用限定 Bucket 的子账号；`prune` 会真正删除数据，只能在独立维护端用单独的管理凭据和同一仓库口令操作，管理密钥不长期保存在生产服务器上。不得手工执行 `restic forget`、`restic prune`，也不得用 COS 生命周期规则删除仓库内部对象。

1. 在生产端运行 `sudo ./scripts/ops.sh pause-backup`，等在途备份退出，记下它给出的最近完整快照完整全 ID 与**本次挂起回执**（单行 JSON，含 `full_id`、`run_id`、`issued_at` 和脱敏摘要）。把回执保存为受限文件，优先用 `--pause-receipt-file <路径>` 传入；如用 `--pause-receipt '<回执>'` 内联，必须按 shell 规则用单引号正确引用整段 JSON。无法确认挂起状态、完整 ID 或回执时停止。
2. 独立维护端先通过受控环境设置 `RESTIC_REPOSITORY`、`RESTIC_PASSWORD_FILE`（同一仓库口令的本地只读路径）与独立管理凭据（`AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY`；该管理密钥只放在维护端，不长期保存在生产服务器上），并确保生产状态库不在本机。核对同一仓库确有该快照后，用 `scripts/prune-remote.sh --protect-snapshot <完整 ID> --pause-receipt-file <路径>` 预演、复核并执行。入口独立校验回执格式、摘要、保护 ID 与默认 24 小时时效，每一处不符都会在任何真实删除前拒绝；回执的「此刻仍挂起」仍由管理员在两次确认时复核。独立维护端的清理经逐次人工确认执行，不写生产状态。
3. 逐次确认前会重新核验时效（预演前、第一次确认后 forget 前、第二次确认后 prune 前）。待删集合为空时跳过 forget。`forget` 后若 `prune` 前回执失效，命令明确报告已完成阶段并保持生产挂起，此时不得继续，须回生产端重新取得挂起回执。中途失败继续保持挂起，可从失败步骤重试。
4. 只有维护端 check 成功、管理员确认后，才在生产端执行 `sudo ./scripts/ops.sh resume-backup` 并核对刷新后的快照引用统计。恢复调度前不得新建完整备份记录，也不得从维护端写生产状态；失败或未完成检查时保持挂起。

## 4. 接入 Obsidian 客户端

**第一次操作或复用本次测试环境，请打开 [M5 隔离测试逐步操作手册](obsidian-livesync-gate0.md)。** 手册按窗口列出如何重连隧道、填写四组口令、确认首传、接入空库和验证双向修改。2026-12-16 已在同一台 Mac 的两个测试库上通过手动同步验证。以下生产参数为示例，移动端、生产 HTTPS 和自动同步仍需单独验收。

**已经接入的电脑**可直接看[日常按钮、置顶命令与排障](#desktop-controls)。只想查状态时，先看日志，不用重新接入或发起同步。

### 4.1 第一台设备向预建空库上传

先完成 §2.5 的部署及权限核验，确认目标库为空、账号与 §1.3 一一对应，且已按 §5.1 获准试点。先备份源 Vault（含 `.obsidian`），停用其他写入型同步。远端已有数据时不要照此首传。禁止在 Obsidian 中使用管理员账号。

1. 在源 Vault 安装并启用官方 Self-hosted LiveSync 1.0.53，退出首次向导。**不要走 `Restart and Initialise Server → Overwrite Server`**，这条路径会尝试删除并重建远端库。
2. 打开「设置 → Self-hosted LiveSync → 远程配置 → 配置 E2EE → 配置」，启用端到端加密并保存该库独立口令。如生成了独立 ID 密钥，重新打开配置并保存对应的恢复码。
3. 在 `Saved connections` 点 `+`，命名后选 CouchDB。按下表填写，选 `Test connection and save`。确认目标连接标记为 `Active`。

| 字段 | 主知识库的生产示例 |
| --- | --- |
| URL | 域名模式填 `https://sync.example.com`（替换为实际域名）；IP 模式填 `https://<公网IPv4>`（替换为实际公网 IPv4，例如文档示例 `https://203.0.113.10`）。两种填法均不加 `:5984` 或数据库名 |
| Username | `sync-main`，仅本库成员 |
| Password | 对应同步账号的密码，和 E2EE 口令分开保管 |
| Database Name | `obsidian-main` |
| Use Internal API、JWT | 关闭，保持常规连接 |

IP 模式的 HTTPS 使用 Let's Encrypt 公共 CA 证书，桌面端和移动端都**不要安装自签名根证书**、**不要开 SSH 隧道**，URL 中也**不要加 `:5984`**。逐步点击配置见 §6.4。

4. 在设置搜索框输入「启用 LiveSync」。若按钮仍在，点击启用并正常重启应用。等本地文件扫描完成，在命令面板执行 `Self-hosted LiveSync: Sync now`。仅显示 `Active` 不能证明首传完成。
5. 确认同步完成，并核实服务端已接收数据后再接入第二端。隔离试验须在此时启动 `verify`。禁止在生产环境运行测试用 `init` 或套用测试口令。

### 4.2 其他设备从同一远端加入

1. 新设备建立空 Vault，安装相同版本的插件。确认库名、远端和目标目录。若已有文件，停止并先保存未同步修改、核实可恢复备份。
2. 在首端执行 `Copy settings as a new setup URI` 普通版，设置独立 URI 口令，优先选 `Time-bound`。将 URI 与口令分渠道传递。在新端执行 `Use the copied setup URI (Formerly Open setup URI)`，导入并用 URI 口令解锁。
3. 选 `Join this device`。**拉取会重建目标端的本地同步数据库，可能覆盖同名文件。** 明确确认仅操作指定空库后，才选 `Restart and Fetch Data`。依次选「全部用远程文件覆盖」和「即使远程不存在，也保留本地文件」。遇到要求用本设备覆盖服务器的提示立即停止。
4. 打开笔记和附件。两端依次编辑，每次先在修改端再在接收端执行 `Sync now`，核对双向结果后再按 §4.3 试用自动同步。移动端填写与桌面端一致的可验证公网 HTTPS 地址（`https://<实际域名>` 或 `https://<公网IPv4>`），不能复用 Mac 回环地址或私网地址。

Setup URI 含连接凭据。URI、URI 口令、E2EE 口令及 ID recovery code 应分类安全保管，禁止发送到聊天、截图或工单。

### 4.3 参数基线

桌面两端通过手动双向验证后，如需实时同步，在每端分别打开「设置 → Self-hosted LiveSync → 同步 → 同步设置」，在「同步预设」选「LiveSync 同步」并点「应用」。切回手动时选「禁用所有自动同步」并应用。两种预设都会重设定时、事件触发和批量更新选项，已有自定义设置时先记下原值。需要在桌面窗口失焦时继续同步，可开启「在后台保持复制运行」。

验证自动同步时保持两端在线，只在一个测试端添加新标记并保存，等另一端自动收到后再反向试一次。全程不点击手动同步。下方的批量更新参数在验证通过后再按需调整。

| 设置 | 建议起点 |
| --- | --- |
| 桌面同步 | LiveSync |
| 移动端同步 | 定期＋启动时，按需增加文件打开时 |
| Batch database updates in LiveSync mode | 高频编辑库先试点开启 |
| Minimum／Maximum delay | 10～15 秒安静期／60 秒最大延迟 |
| CouchDB Batch size | 默认 25 |
| Enhance chunk size | 新配置推荐值 0 |
| Fetch chunks on demand | 权威维护端和完整离线端关闭 |
| Data Compression | 初期关闭 |
| Hidden／Customisation Sync | 普通文件稳定一周后再按需开启 |

至少保留一台内容完整的权威维护设备。首次同步使用稳定网络、接通电源，并尽量保持 Obsidian 前台运行。

<a id="desktop-controls"></a>

### 4.4 桌面端日常按钮与排障

每台电脑、每个 Vault 单独设置。桌面端只用 Obsidian 的核心「命令面板」和 Self-hosted LiveSync 1.0.53。先看窗口标题，确认当前库和目标连接。

**用鼠标操作**　窗口最左侧的竖排按钮是「功能区」。悬停查看名称，点 **Show Log / 显示日志** 看日志，点 **打开命令面板** 看置顶项。电脑和云图标 **Replicate / 复制** 会立即双向同步，和下表的 `Sync now` 二选一。它会显示进度提示，不能当作复制到剪贴板或连通性测试。

| 想做什么 | 点命令面板顶部的 Self-hosted LiveSync 项 | 操作与边界 |
| --- | --- | --- |
| 查最近是否同步 | `Show log` | 看最近一次的时间、完成或错误信息。旧的 `Replication completed` 不能证明新修改已到另一端 |
| 核对某篇笔记的变化 | `Show history` | 先打开那篇笔记，再浏览可用修订。只查看时不要点 `Back to this revision`。历史可能不完整，不能替代备份 |
| 怀疑文件和本地同步库不一致 | `Inspect database integrity` | 先打开选项，不会立即扫描。保留 `Pseudonyms (recommended)`，取消默认勾选的 `Include remote database`，再点 `Begin inspection`。仅查本地，不自动修复 |
| 正常收发改动 | `Sync now` | 手动模式下，修改端保存并点一次，完成后接收端点一次。会收发修改和删除，可能没有弹窗 |

**怀疑误删、覆盖或连错库时**，先停下编辑，不要点同步。若已启用自动同步，先让受影响的设备离线并另存未同步的修改。按上表前三项排查，记录脱敏错误和检查范围。仅查本地无法判断远端是否一致。不要把日志、原始报告或连接信息贴到聊天里，也不要用重建、覆盖或重新拉取试错。

**在另一台电脑配置同样的入口**

1. 在已接入的库打开齿轮「设置 → 核心插件」，确认「命令面板」已启用。设置里搜索「显示功能区」并打开，在「外观 → 功能区」的设置中保留「打开命令面板」、`Show Log`、`Replicate`。名称可能随语言变化。
2. 进入「设置 → 命令面板 → 置顶命令 → 添加命令」，按上表顺序逐个选择带 `Self-hosted LiveSync` 前缀的项。已有置顶项可保留，用拖动调整顺序。取消置顶时，只在同一页移除对应条目。
3. 关闭设置，点左侧「打开命令面板」（Mac 也可按 `⌘P`，Windows / Linux 按 `Ctrl+P`）。不用输入文字，点置顶的 `Show log` 能打开日志即可。完整性检查要等本地数据库就绪才会出现在面板中。

**新库快捷配置**　也可在关闭该库后，将[置顶配置模板](assets/command-palette.json)放到该库的 `.obsidian/command-palette.json`，再打开该库。仅在使用默认配置目录且目标文件不存在时采用。已有文件请用上面的界面添加，避免覆盖其他置顶项。模板只保存四个命令 ID，不传递连接、口令或同步模式。不要整份复制 `.obsidian` 或插件的 `data.json`。

**看状态栏**　在设置里搜索「在状态栏上显示状态」，如更改此项，保存后普通重启 Obsidian。🛎 表示手动，🔗 表示已配置实时同步，⏰ 表示定时，✨ 表示事件触发。⚡ 表示已连接，✅ 表示本轮完成，⚠ 表示出错。最终以对端打开文件看到预期内容为准。

## 5. 上线、清理与恢复

### 5.1 先试点，再逐库迁移

1. **测试库**：用 100～300MB Vault 覆盖中文路径、图片、PDF、大附件、离线修改和冲突。
2. **一个真实库运行一周**：记录首次同步耗时、磁盘增长、内存、移动端耗电、备份停库时长和恢复结果。
3. **逐库迁移**：每次只迁移一个 Vault，大素材库最后处理。

正式验收至少确认：

- [ ] 公网无法访问 5984，移动端 HTTPS 无证书警告；
- [ ] 公开入口探测通过：`python3 tests/check_site.py https://sync.example.com` 只接受合法 HTTP/HTTPS 站点源地址（允许根路径 `/`，拒绝业务子路径、用户名、密码、查询串与 fragment），不跟随重定向，且 `/`、`/ops-status/`、`/ops-status/status.json` 三个目标**各自直接返回 401**；
- [ ] 权限复核 `python3 tests/check_site.py --acl` 在主机私有管理员终端执行，库映射来自受控部署映射来源（`docker/.env` 中的 `VAULT_MAPPINGS`，必要时用 `DEPLOY_ENV_FILE` 指向），无需导出整份 `.env`；它与 `ops.sh compact` 共用同一套读取与冲突判断（`opslib.deploy.load_effective_mappings()`），进程环境没有 `VAULT_MAPPINGS` 时正常使用部署配置，环境映射与实际部署不一致时在**询问口令与发出任何请求之前**返回 2。`docker/.env` 为 `root:root 0600`，独立管理员终端须具备实际读取该文件的权限（不得为此放宽权限）；
- [ ] 管理员就绪核验 `python3 tests/check_site.py --admin-session` 在主机私有管理员终端执行并通过（只读受控来源的 `COUCHDB_USER`，用标准库严格解析 `/_session`，要求预期管理员身份与同一 `userCtx.roles` 中的 `_admin`）；容器 `healthcheck` 只是容器内 POSIX shell 结构化预检，**不得单独作为管理员就绪验收依据**；
- [ ] 五个同步账号无法跨库读写；
- [ ] 双向创建、修改、重命名、移动和删除正常；
- [ ] 断网恢复、移动端切后台和重启后可以恢复同步；
- [ ] 大附件能正常打开；
- [ ] 备份已上传 COS，并完成一次隔离恢复测试。

### 5.2 手动清理同步历史

LiveSync 修订不是永久版本历史。COS 中的 restic 快照用于按时间点恢复整套服务，也不等同于 Obsidian 内逐笔记的历史浏览。高频编辑库先试点批量数据库更新，减少无效修订；空间已经增长后，再按目的选择操作：

| 操作 | 用途 | 注意事项 |
| --- | --- | --- |
| `Perform cleanup` | 压缩数据库，清理旧修订正文和空洞 | 正常情况下其他终端无需重置；压缩期间需要额外磁盘空间 |
| `Garbage Collection V3` | 回收无引用 Chunk | 当前为 Beta；可能使旧修订无法恢复；执行端关闭 `Fetch chunks on demand` |
| 权威 Vault 重建 | 以一台设备的当前文件重建远端 | 其他设备停止写入，随后逐台 Reset/Fetch |

每次只处理一个库。GC、权威重建等破坏性维护前必须：

1. 让所有设备先同步，分别保存未同步修改；
2. 停止其他设备写入；
3. 确认已有可恢复的最新备份，并备份权威 Vault；
4. 检查系统盘和 COS 余量；
5. 完成后抽样打开笔记与附件，并验证双向同步。

不要把调低 `_revs_limit`、手删 Chunk、直接 `_purge`、运行未经验证的清理脚本当作日常清理。GC、权威重建和 `prune` 均保持人工确认。

### 5.3 从 COS 隔离恢复

至少每季度演练一次。恢复只通过 `scripts/ops.sh` 的隔离验证入口，不从手工 `restic restore` 开始，也不覆盖唯一生产数据。`sudo ./scripts/ops.sh restore-verify` 默认验证最近完整快照；历史快照用 `sudo ./scripts/ops.sh restore-verify --snapshot <64 位完整 ID>`，先核对完整 ID。

验证先用 `/_active_tasks` 与压缩状态确认没有活动压缩，预估 restore-size 并确认可用空间至少达到加 5 GiB；空间不足或压缩在途即停止。恢复在数据根下的 0700 临时目录 `restore.XXXXXX` 进行，核对七项必备来源和附加 `Caddyfile`（旧快照没有本地清单时单列“文件基线未核验”），按恢复树的 `DEPLOYED_IMAGES.txt` 取固定镜像，用 `--network none`、无公网端口的临时容器逐库确认可读与 `_security`，并按容器 ID、标签、实际挂载确认归属后在 finally 清理。恢复副本始终按敏感数据保护，不写回生产。

`sudo ./scripts/ops.sh restore-drill --snapshot <64 位完整 ID>` 用于人工明文抽验：在 `127.0.0.1` 的临时随机端口打开隔离实例（显式 `--publish 127.0.0.1::5984` 仍可用），命令等待已授权的 SSH 隧道人工抽查笔记与附件，按回车结束，输入结束或 Ctrl-C 视为取消。仅摘要与固定镜像 digest 均匹配的隔离副本可复用，否则先做完整预检。恢复副本的容器或目录归属不明时保留任务等巡检复核；失败保持原状态。只有明确要把恢复副本作为新远端时，才另行安排生产切换（先保存各设备较新的本地工作，再按 LiveSync 要求逐台 Reset/Fetch）。
### 5.4 日常检查

| 周期 | 工作 |
| --- | --- |
| 每天自动 | 停库备份并上传 COS，记录日志 |
| 每周 | 检查容器、内存、系统盘和备份日志，确认停库后服务已恢复 |
| 每月 | 检查数据库增长、COS 用量与 40GB 告警、轻量服务器流量包 |
| 每季度 | 隔离恢复演练、账号与密钥权限复核 |
| 升级或批量导入前 | 额外备份，固定版本，先在测试库验证 |

```bash
cd /opt/obsidian-sync-deploy
sudo ./scripts/ops.sh status --json
sudo ./scripts/ops.sh cert-status
sudo ./scripts/ops.sh logs couchdb
sudo ./scripts/ops.sh logs caddy
sudo ./scripts/ops.sh logs backup
sudo ./scripts/ops.sh logs monitor
df -h /
free -h
```

注意：`cert-status` **直接输出单行扁平 JSON，不加 `--json`**（字段含义见 §6.5）。

访问同步域名或公网 IP 的 `/ops-status/`（即 `https://<实际域名>/ops-status/` 或 `https://<公网IPv4>/ops-status/`），使用独立看板账号登录后查看采样时间、告警、最近备份尝试和最近完整快照。看板按模式显示证书剩余时间：IPv4 模式显示「证书剩余小时」，域名模式显示「证书剩余天数」。证书告警阈值为：域名模式剩余 `< 14` 天触发 `WARNING`、`>= 14` 天恢复；IP 模式剩余 `< 48` 小时触发 `WARNING`、`< 24` 小时升级为 `CRITICAL`，**恢复到 `>= 48` 小时才视为恢复（发送 `RESOLVED`）**，24～47 小时仍处于 `WARNING` firing 状态。采样缺测（`null`/未知）时，已有证书告警保持 firing 并标记 `continuity=awaiting_evidence`（看板与 CLI 显示「待确认」），**绝不发送 `RESOLVED`**；真正恢复到阈值以上后只发送**一次** `RESOLVED`。`cert-status` 的 `sampled_at` 距现在超过 15 分钟时不作为当前健康证据（看板会标记过期），可运行 `cert-check` 实测（见 §6.5）。页面、JSON 和日志摘要资源均要求看板鉴权。日志命令读取脱敏计数与时间，缺测显示未知。明细保留 30 天，完整 UTC 日聚合保留 365 天。采样超过 15 分钟时页面标记过期。COS 快照引用数据量用于趋势观察，计费用量以腾讯云控制台为准。

巡检独立记录本地告警与投递状态。即使飞书 Webhook 为空，磁盘等指标仍按阈值和回差触发、降级及恢复。已有告警遇到缺测时标记为待确认，直到采到恢复证据。页面和 CLI 会标示已恢复、通知待重试的告警。启用通知后，冷却以成功投递时间为准，投递失败可重试。启用 `SUMMARY_PUSH_ENABLED=1` 后，`SUMMARY_PUSH_PERIOD=daily` 推送上一完整 UTC 日，`weekly` 推送上一完整 UTC 周（周一开始）。摘要默认关闭，按已落盘汇总生成，成功后当期去重。

根分区使用率达到 70% 时检查增长来源，达到 85% 时优先处理；不要等到写满后才压缩。清理时优先处理可确认的 Docker 无用缓存和旧日志，不动 CouchDB 数据文件及 restic 仓库对象。

## 5.5 生产处理器命令与角色权限

`scripts/ops.sh` 是唯一的受控入口，17 个默认业务命令均已接入处理器：`deploy`、`rotate-password`、`start`、`stop`、`restart`、`backup`、`scheduled-backup`、`enable-backup-schedule`、`pause-backup`、`resume-backup`、`test-alert`、`collect`、`compact`、`restore-verify`、`restore-drill`、`cert-check`、`cert-recover`；L1 只读命令 3 个：`status`、`logs`、`cert-status`，不写任何状态。

- **L1（只读）**：`status [--json]`、`logs <couchdb|caddy|backup|monitor>`、`cert-status`。由 `ops-probe` 经 sudoers 白名单直接调用（`SUDOERS_L1` 白名单含 `status`、`logs`、`cert-status`），`ops-agent` 也可经 `ops-agent-exec.sh` 包装器读取，只能读已发布数据，不读部署密钥、不写状态、不触发告警。其中 `cert-status` 只读已发布的脱敏 `status.json` 快照，**直接输出单行扁平 JSON（不接受也不需加 `--json`）**，不访问 Docker、不读 `docker/.env`、不创建 `ops.db` 状态库、不发起网络探测；无快照时正常返回 0 且字段为 `null`。
- **L2（逐次批准）**：`test-alert`、`start [--all]`、`restart [--all]`、`stop [--all]`、`backup --window-minutes <分钟>`、`compact <库名|all>`、`restore-verify [--snapshot 64位ID]`、`cert-check`、`cert-recover`。经 `scripts/ops-agent-exec.sh` 的受控包装器调用（包装器内部会自动附加 `--agent` 标志，调用者**不要**再手工传 `--agent`，否则因参数重复返回 2），必须逐次确认。确认必须精确匹配实际范围：test-alert→feishu，start/restart→couchdb（带 `--all` 为 all-services），stop→couchdb-only（带 `--all` 为 all-services），backup→all-vaults，compact→库名或 all，restore-verify→latest-complete 或 64 位 ID，cert-check→caddy-only，cert-recover→caddy-only。`--confirm-action` 必须等于命令名，`--confirm-scope` 必须等于上述实际范围，不一致即拒绝（返回 2）。特别注意：**`cert-check` 与 `cert-recover` 的作用域固定为 `caddy-only`，且即使在管理员交互终端直接运行 `ops.sh` 也必须显式携带 `--confirm-action <命令名> --confirm-scope caddy-only`**（缺参、动作名或 scope 不符、重复传参均返回 2）；其余 L2 的交互终端免确认行为不变（按原有规则执行）。`ops-agent` 必须经 `ops-agent-exec.sh` 调用（绕过包装器直接 sudo 返回 4），`cert-recover` 须当前用户本次明确同意后逐次执行一次；`ops-probe` 只能执行 L1（含 `cert-status`），执行 `cert-check` 或 `cert-recover` 一律被拒（返回 4）。
- **L3（管理员交互终端）**：`sudo ./scripts/ops.sh deploy [--init-backup-repo]`、`rotate-password <vault>`、`restore-drill --snapshot <64位ID> [--publish 127.0.0.1::5984]`、`enable-backup-schedule`、`pause-backup`、`resume-backup`。必须由 root 在交互终端运行，sudo 管理员来源不能冒充无 sudo 的普通用户。
- **内部任务**：`collect` 与 `scheduled-backup` 只由部署生成的 `/etc/cron.d/obsidian-livesync` 调度（collect 每 5 分钟；启用后 scheduled-backup 每日 03:20），普通用户和 Agent 包装器均不可调用。部署还会生成 `/etc/sudoers.d/obsidian-livesync` 的 ops-probe 白名单与 ops-agent 包装器规则，均不得手改。

`--confirm-action` 与 `--confirm-scope` 是权限绑定的一部分，在要求显式携带的场景（所有经 `ops-agent-exec.sh` 包装器调用的 L2，以及任何入口下的 `cert-check`、`cert-recover`）不能省略或填其他范围。部署、`enable-backup-schedule` 和 `pause-backup` 的前置门槛、首次密码文件与挂起回执等细节见 §2.3–§2.6、§3.2–§3.3、§5.3。L2 的 Agent 确认由 `ops-agent-exec.sh` 包装器和 `--agent` 标记绑定，非该包装器使用 `--agent` 一律拒绝。`/ops-status/` 页面、JSON 与日志摘要均需看板鉴权，和 `status --json` 同源；日志摘要只保留 30 天，完整 UTC 日聚合 365 天。

## 6. 公网 IPv4 HTTPS 接入与证书运维

本节面向普通使用者和运维人员，说明不依赖域名、直接用公网 IPv4 提供 HTTPS 同步入口的方案，以及两种入口模式通用的证书查询、核验、恢复与回退步骤。

**占位符统一约定（先替换再执行）**：本节所有命令和配置中的 `<公网IPv4>`、`<新公网IPv4>`、`<旧公网IPv4>`、`<实际域名>`、`<SSH登录用户>` 等尖括号占位符，复制执行前都必须**整体替换为真实值并去掉尖括号**。文中出现的 `203.0.113.10`、`198.51.100.20` 只是文档示例 IP，`sync.example.com` 只是示例域名，`sync.example.invalid` 只是配置模板占位符——都不要原样照抄到生产 `.env` 或客户端。所有服务器命令默认在管理员受控终端执行；标注「管理员交互终端」的步骤必须人类管理员在交互终端操作，不能交给后台巡检身份。

### 6.1 公网 IP 和域名两种方案的选择

公网 HTTPS 入口支持**方案 A（裸域名）**与**方案 B（公网 IPv4）**二选一，两种方案都由 Caddy 统一终止 TLS，CouchDB 5984 始终只绑定回环 `127.0.0.1:5984`，不公网开放。

| 对比项 | 方案 A：域名 HTTPS | 方案 B：公网 IPv4 HTTPS |
| --- | --- | --- |
| 入口 URL 形态 | `https://sync.example.com`（替换为你的实际裸域名），不加 `:5984` 或库名 | `https://<公网IPv4>`（例如文档示例 `https://203.0.113.10`），不加端口或路径 |
| 是否需要域名 / DNS | 需要自有裸域名，添加 A 记录指向服务器公网 IP | 不需要域名，也不需要配置 DNS 记录 |
| 备案与合规说明 | 中国内地轻量服务器须完成域名 ICP 备案及腾讯云接入要求 | 不涉及域名 ICP 备案；但公网 IP 直连是否涉及当地法规或云厂商的接入备案要求，由你按所在地法规与腾讯云规则自行确认，本文不作法规保证 |
| 证书有效期量级 | 约 90 天（Let's Encrypt 常规域名证书量级） | 约 6 天（Let's Encrypt `shortlived` 短期证书量级，示例满血约 160 小时，以 CA 实际签发为准），**远短于域名证书的约 90 天** |
| 对公网 80 / 443 的要求 | 腾讯云防火墙与系统防火墙都须放行公网 TCP 80（HTTP-01）与 443（HTTPS） | 同样须放行公网 TCP 80 与 443，且因证书有效期短、续期更频繁，公网 TCP 80 必须**持续**可达、443 正常服务，22 限管理 IP、5984 不开放 |
| 客户端信任配置 | 系统信任公共 CA（Let's Encrypt）即可，无需安装根证书 | 同样只需系统信任的公共 CA（Let's Encrypt）：**无需安装自签名根证书、无需 SSH 隧道、无需新增 Obsidian 插件** |
| 适用场景 | 有域名、希望入口 URL 长期固定（以后换服务器公网 IP 只需改 DNS，客户端 URL 不用变） | 暂时没有域名、不便做域名备案或想快速用固定公网 IP 直连；代价是公网 IP 变了要逐台改客户端 URL（见 §6.8） |

使用边界：

- 同一时刻 `docker/.env` 的 `COUCHDB_DOMAIN` **只填一个值**（一个裸域名或一个公网 IPv4），不要同时写两个或用逗号、空格分隔。
- 两种方案都使用固定镜像 `caddy:2.10.2`（Caddy 2.10 支持 ACME `profile`），镜像 tag 与 digest 按 §2.3 固定。
- **切换入口后必须同步改所有客户端 URL**：无论从域名切到 IP、从 IP 切回域名，还是更换了公网 IP，服务器端重新 `deploy` 只改变服务端配置；所有电脑与手机上的 LiveSync 远程配置 URL 也必须同步改成新地址，否则客户端会继续连接旧地址导致同步中断（迁移步骤见 §6.8）。

### 6.2 IP HTTPS 部署前置条件

部署 IP HTTPS 前，按下面清单逐项打勾确认，并执行对应的只读检查命令。

- [ ] **1. 确认公网 IP 是固定公网单播 IPv4**
  - 在腾讯云轻量服务器控制台「实例详情」确认公网 IPv4 已绑定在**这台服务器**上，且是你打算长期使用的固定公网 IP（不是每次重启可能变化的临时地址，也不是内网私网地址）。
  - 在服务器上只读查看本机网卡与默认路由，和腾讯云控制台显示对照：
    ```bash
    ip -4 addr show
    ip route show default
    ```
  - `COUCHDB_DOMAIN` 只接受**单个裸域名**（如 `sync.example.com`）或**单个规范公网 IPv4**（如文档示例 `203.0.113.10`）。以下写法一律非法，会在 `deploy` 读取模板校验阶段被拒绝（返回非零，**不建目录、不加锁、不碰任何容器和状态库**）：
    - 带协议头、端口或路径：`https://203.0.113.10`、`203.0.113.10:443`、`203.0.113.10/`、`/obsidian-main`；
    - 前导零写法：如 `192.0.2.01`；
    - 非公开单播地址：私网 `10.0.0.0/8`、`172.16.0.0/12`（172.16–172.31）、`192.168.0.0/16`，回环 `127.0.0.0/8`，链路本地 `169.254.0.0/16`，运营商级 NAT CGNAT `100.64.0.0/10`，组播 `224.0.0.0/4`，保留地址及未指定地址（如 `0.0.0.0`）；
    - IPv6 地址、`.invalid` 占位符（如 `sync.example.invalid`）。

- [ ] **2. 腾讯云防火墙与系统防火墙放通 80/443，限制 22，不开放 5984**
  - 腾讯云轻量服务器控制台「防火墙」（安全组）：放通 TCP `80` 和 TCP `443`（80 需对公网开放供 Let's Encrypt HTTP-01 验证，不能只限管理 IP）；TCP `22` 仅允许你的管理公网 IP；**不要添加 TCP `5984` 放行规则**。
  - 系统防火墙（若启用了 `ufw` 或 `firewalld`）：同样放行 TCP `80`、`443`，限制 TCP `22` 来源，不放行 TCP `5984`。只读查看：
    ```bash
    sudo ufw status
    ```
  - 只读检查本机监听端口（确认 80/443 未被其他程序抢占，5984 只在回环）：
    ```bash
    sudo ss -lntp | grep -E ':(80|443|5984)\b'
    ```
    预期 `5984` 只出现在 `127.0.0.1:5984`（部署后 Caddy 监听 80/443）；若 80 或 443 已被非 Docker/Caddy 的进程（如宿主机 nginx、apache）占用，先停用或迁移该冲突服务，不要直接改 Caddy 公网端口绕过。

- [ ] **3. `docker/.env` 填裸 IPv4 且权限为 `root:root 0600`**
  - 检查 `.env` 权限与属主（不要用 `cat` 打印整份 `.env` 到屏幕共享、聊天或日志，避免泄露密码）：
    ```bash
    sudo stat -c '%U:%G %a %n' /opt/obsidian-sync-deploy/docker/.env
    ```
    预期输出 `root:root 600 /opt/obsidian-sync-deploy/docker/.env`。若不是，执行 `sudo chown root:root /opt/obsidian-sync-deploy/docker/.env && sudo chmod 0600 /opt/obsidian-sync-deploy/docker/.env` 修正后再继续。
  - 用 `sudoedit /opt/obsidian-sync-deploy/docker/.env` 把 `COUCHDB_DOMAIN` 改为你的实际裸公网 IPv4（格式形如 `COUCHDB_DOMAIN=203.0.113.10`，但要把示例 IP 换成你的真实公网 IP，不带引号、不带 `https://`、不带 `:443`、不带 `/`）。`ACME_EMAIL`、`VAULT_MAPPINGS` 等其余键按 §2.4 填写不变。
  - 只读单独检查 `COUCHDB_DOMAIN` 这一行（不打印其他敏感键）：
    ```bash
    sudo grep '^COUCHDB_DOMAIN=' /opt/obsidian-sync-deploy/docker/.env
    ```

- [ ] **4. 固定 Caddy 2.10.2 镜像与凭据文件就绪**
  - Caddy 镜像固定为 `caddy:2.10.2`（Caddy 2.10 才支持 `profile shortlived` 等 ACME `profile` 配置），tag 与 `@sha256:...` digest 已按 §2.3 在 Compose 与 `docker/DEPLOYED_IMAGES.txt` 中固定，**不要手工升级镜像、不要改成 `latest`**。
  - 确认已按 §2.3 满足固定目录布局，并按 §3.1 在 `/etc/obsidian-backup` 准备好 `restic.env` 与 `password`（均为 `root:root 0600`），未准备不得执行首次 `deploy`。

### 6.3 首次证书申请和自动续期机制

**部署命令**（管理员交互终端执行）：

```bash
cd /opt/obsidian-sync-deploy
sudo ./scripts/ops.sh deploy
```

首次部署仅在确认目标为全新空 COS 仓库后才显式加 `--init-backup-repo`（见 §2.5）；后续普通 `deploy`、IP/域名切换或迁移重跑 `deploy` 都**不要**加 `--init-backup-repo`。

**先分清四个命令的操作范围**（不要把 `deploy` 当成 Caddy 单服务恢复工具）：

| 命令 | 级别 | 实际操作范围 |
| --- | --- | --- |
| `cert-status` | L1 | 只读取已发布的脱敏 `status.json` 快照，不调 Docker、不探测网络、不改任何状态 |
| `cert-check` | L2（`caddy-only`） | 只读主动诊断 Caddy 容器状态、本机严格 TLS 与看板匿名 401，**不重启任何容器** |
| `cert-recover` | L2（`caddy-only`） | 仅在全部安全门禁通过时，最多对已有 Caddy 执行一次 `restart --no-deps caddy` 并复验，**绝不操作 CouchDB**（详见 §6.7） |
| `deploy` | **L3（管理员）** | **完整部署编排**：包含启动/协调 CouchDB（`compose up -d --no-deps couchdb`）、CouchDB 健康检查、管理员身份核验、运行 `couchdb-init` 初始化容器、Vault 映射与账号预检及必要的数据库/账号初始化，最后才应用 Caddy 配置 |

关于 `deploy` 必须记住的边界：

- **Caddy 配置应用阶段**只针对 Caddy 服务执行 `up -d`（渲染配置有变化时带 `--force-recreate`，无变化时普通 `up -d --no-deps caddy`），这一步本身不强建 CouchDB；但**完整 `deploy` 前后仍会检查并协调 CouchDB 服务**（例如 CouchDB 原本 `exited` 时会被拉起，且每次都会运行 `couchdb-init` 和映射预检）。
- `deploy` 在正常配置下具备**幂等性**（不重复建库、不重复建已存在账号、不重置已有密码或 ACL、不重建配置未变的运行中容器），但**不能承诺完整 `deploy` 永远不触碰或不启动 CouchDB**。
- 地址变更或配置漂移修复需要运行标准 `deploy` 时，管理员应**提前评估完整部署可能产生的影响**（CouchDB 启动协调、初始化容器执行与短暂维护状态），选择合适窗口执行。不得把标准 `deploy` 包装或替代为 L2 的 `cert-recover`（`cert-recover` 返回 3 时不允许拿 `deploy` 绕过它的安全门禁去硬重启）。

**`deploy` 内部第 6 步「应用 Caddy 配置」阶段的固定顺序**（完整六步编排见 §2.5）：

1. 用当前 Caddy 模板、`VAULT_MAPPINGS` 与 `COUCHDB_DOMAIN` 渲染候选配置，通过环境变量传给固定镜像 `caddy:2.10.2` 执行 `caddy validate` 校验（敏感值不进命令行或日志）；
2. 候选校验通过后，把候选配置原子写入 `Caddyfile.rendered`；
3. 在**这一阶段**只对 caddy 服务执行 `up -d --no-deps --force-recreate caddy`（因 `Caddyfile` 单文件挂载需替换旧 inode），这一阶段本身不强重启、不强建 CouchDB；渲染结果与已应用记录完全一致时不重建 Caddy（走普通 `up -d --no-deps caddy`），且成功后把已应用配置摘要与站点地址摘要记入状态库 `system_kv`（只在应用命令成功后才更新，失败不记）。上次写盘成功但应用失败时，同配置重跑会重新应用。候选校验失败或应用失败返回非零。**注意这仅限于第 6 步 Caddy 应用阶段；前面第 1～5 步仍会协调 CouchDB 并跑 `couchdb-init` 与账号/映射预检（幂等，不重复建已有库或重置密码/ACL，但会拉起已退出的 CouchDB）。**

**IP 模式 Caddy 配置与首次签发原理**：

- IP 模式相比域名模式多出两处配置：全局块 `default_sni <IP>`，以及站点 `tls` 块中的 ACME `profile shortlived` 与仅使用 HTTP-01 质询的配置（`disable_tlsalpn_challenge` 关闭 TLS-ALPN-01，未配置 DNS 质询）。
  - `default_sni <IP>`：让**不携带 SNI**（Server Name Indication）的客户端直接按 IP 发起 TLS 握手时，Caddy 也能选中这张按 IP 签发的证书返回。
  - `profile shortlived` + 仅 HTTP-01：向 Let's Encrypt 申请短期证书，通过公网 80 端口的 HTTP-01 验证申请证书（关闭 TLS-ALPN-01、未配置 DNS 质询，也不需要 DNS API 凭据）。Let's Encrypt 会从公网发起 HTTP 请求访问 `http://<你的公网IPv4>` 完成验证。
  - 域名模式不添加上述 IP 专属配置，保持原 Caddy 自动 HTTPS（默认 ACME profile）行为不变。
- **首次申请**：`deploy` 完成、Caddy 启动后，会自动向 Let's Encrypt 发起 HTTP-01 申请并落盘证书，无需人工运行 `certbot` 或手动 curl 申请。IP 短期证书有效期**约 6 天**（示例满血约 160 小时，以 CA 实际签发为准，远短于域名证书的约 90 天）；新证书剩余约 160 小时远大于 48 小时告警线，不会刚签发就误告警。

**自动续期机制与持久化边界**：

- Caddy 内置 ACME 客户端会在证书到期前自动发起续期、替换证书并落盘持久化，**不需要 Certbot、不需要额外续期 cron、不需要新守护进程**。
- 首次签发与每次自动续期的共同前提是：云安全组（轻量服务器防火墙）与系统防火墙都持续放行公网 TCP 80（供 HTTP-01），443 正常提供 HTTPS 服务，且服务器能正常访问 Let's Encrypt 的 ACME 服务。
- 证书与 ACME 账户数据保存在 Docker 命名卷 `caddy-data:/data` 与 `caddy-config:/config` 中。**重建 Caddy 容器不会丢失证书、不会导致每次重新签发**；但**严禁执行 `docker compose down -v`** 或手工删除 `caddy-data` / `caddy-config` 卷——那会清掉证书与 ACME 账户数据并触发重新申请。
- 客户端侧只需系统信任的公共 CA（Let's Encrypt）即可验证 `https://<公网IPv4>`，**无需安装自签名根证书、无需 SSH 隧道、无需新增 Obsidian 插件**；每个 Vault 仍使用独立的非管理员同步账号和独立 E2EE 口令（§1.3）。

### 6.4 桌面端及移动端 HTTPS 地址配置

首次接入的完整权限与空库前提见 §4.1，其他设备用 Setup URI 加入见 §4.2。本节给出把某台设备连接到 `https://<公网IPv4>` 的具体点击路径（同样适用于从域名地址改为 IP 地址、或更换公网 IP 后改地址）。

1. 打开目标 Vault 的 Obsidian，点左下角齿轮进入 **设置 → Self-hosted LiveSync → 远程配置**（确认当前窗口左上角/标题栏是你正要配置的 Vault）。
2. 在 **`Saved connections`** 区域，若已有该库的连接，选中它点编辑（铅笔图标）修改；若是首次配置该库，点 **`+`** 新增连接并选 **CouchDB**。按下表逐项填写：

   | 字段 | 填写内容 |
   | --- | --- |
   | URL | `https://<公网IPv4>`（把 `<公网IPv4>` 整体替换为实际公网 IPv4 并去掉尖括号，例如形如 `https://203.0.113.10`；**不加 `:443`、不加 `:5984`、不加 `/数据库名` 路径**） |
   | Username | 该 Vault 对应的非管理员同步账号（如 `sync-main`，见 §1.3），**不要用管理员账号** |
   | Password | 该同步账号对应的密码（与 E2EE 口令分开保管） |
   | Database Name | 对应的数据库名（如 `obsidian-main`） |
   | Use Internal API、JWT | **关闭**，保持常规连接 |

3. 点击 **`Test connection and save`**，确认连接测试成功；回到 `Saved connections` 确认目标连接已标记为 **`Active`**（若是新增连接但未激活，选中它切换为 Active）。**安全前提**：只对**已确认归属本人的新服务器地址**做连接测试和同步；测试连接也会向目标地址发送同步账号凭据，**绝不要对旧公网 IP 或归属不明的地址点击 `Test connection and save`**。若是因公网 IP 变化而改地址，必须先完成 §6.8 的服务端新 IP 归属确认与 `cert-check` 验证，且在本端保持暂停同步状态下改好 URL，不要在对旧地址仍处激活状态时测试或同步。
4. **确认 E2EE 口令不变**：进入「远程配置 → 配置 E2EE → 配置」，确认端到端加密已启用，且**该库的独立 E2EE 口令保持原值不变**（同一 Vault 各端必须一致，不要点重新生成）。换 URL 不需要改 E2EE 口令，也不要改同步账号密码。
5. 确认目标 URL 已改为本次验证通过的新地址、旧地址已不再使用（若是 IP 变更迁移，还须按 §6.8 确认旧入口已不再被任何设备使用）后，执行手动同步验证：打开命令面板（Mac `⌘P`，Windows/Linux `Ctrl+P`），执行 `Self-hosted LiveSync: Sync now`。对已有数据的接入端，按 §4.1 第 4～5 步或 §4.2 核对双向结果。
6. **换 URL 只是改连接地址**：
   - **不要点 `Overwrite Server`**（会用本端数据覆盖远端服务器），也**不要点 `Reset / Fetch`**（`Restart and Fetch Data` / 重置并拉取，会重建本地同步数据库），除非你已经按恢复手册（§5.3）明确评估并决定执行该恢复路径。
   - 若是全新空设备第一次加入已有数据的远端，按 §4.2 的 `Join this device` 流程操作，而不是点 `Overwrite Server`。
7. **移动端（iOS / Android）**：
   - 在手机上打开 Obsidian 设置进入「设置 → Self-hosted LiveSync → 远程配置」，操作路径与桌面端相同：URL 同样填公网 `https://<公网IPv4>`（例如形如 `https://203.0.113.10`，不能填 Mac 的 `127.0.0.1`、回环地址或局域网私网 IP）。
   - 确保手机当前使用的网络（Wi-Fi 或 4G/5G 蜂窝流量）能够访问该公网 IP 的 TCP 443（可在手机浏览器先打开 `https://<公网IPv4>/ops-status/`，确认提示输入看板账号密码或返回鉴权拦截而不是证书不受信/超时——注意看板页面要登录才可见，不要为测试去关闭 basic_auth）。
   - iOS / Android 同样使用系统信任的 Let's Encrypt 证书，**不要安装任何自签名根证书描述文件**，不需要开 SSH 隧道，也不需要装额外同步插件。

### 6.5 日常证书状态查询

日常查询分两类：`cert-status`（L1 只读已发布快照，零副作用，随时可查）和 `cert-check`（L2 现场主动实测，纯只读、不重启容器，需确认参数）。

#### `cert-status`：读取已发布证书快照（L1）

管理员终端（任选一种等价写法，注意**直接输出 JSON，不要加 `--json`**）：

```bash
cd /opt/obsidian-sync-deploy
sudo ./scripts/ops.sh cert-status
```

固定绝对路径调用（也是 `ops-probe` 经 sudoers 白名单执行的形式）：

```bash
sudo /opt/obsidian-sync-deploy/scripts/ops.sh cert-status
```

`ops-agent` 通过包装器读取（L1）：

```bash
sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh cert-status
```

输出为**单行扁平 JSON，顶层只有 5 个键，没有嵌套 `host` 字段**。示例输出（数值仅为格式示意）：

```json
{"sampled_at": 1767000000, "caddy_up": 1, "cert_mode": "ipv4", "cert_days_left": null, "cert_hours_left": 132}
```

域名模式示例：

```json
{"sampled_at": 1767000000, "caddy_up": 1, "cert_mode": "domain", "cert_days_left": 72, "cert_hours_left": null}
```

尚未有快照或尚未采集时的空快照示例（退出码仍为 0）：

```json
{"sampled_at": null, "caddy_up": null, "cert_mode": null, "cert_days_left": null, "cert_hours_left": null}
```

5 个字段对照表：

| 字段 | 取值类型 | 含义 |
| --- | --- | --- |
| `sampled_at` | Unix 时间戳（秒，整数）或 `null` | 原始采样时间（最近一次 `collect` 采样时刻）；无快照时为 `null` |
| `caddy_up` | `1` / `0` / `null` | 采样时 Caddy 容器是否在运行（`1` 运行、`0` 未运行）；无采样时为 `null` |
| `cert_mode` | `"domain"` / `"ipv4"` / `null` | 本次采样按哪种模式采集（对应 `COUCHDB_DOMAIN` 是域名还是 IPv4） |
| `cert_days_left` | 整数或 `null` | 域名模式剩余天数；IPv4 模式或无有效样本时为 `null` |
| `cert_hours_left` | 整数或 `null` | IPv4 模式剩余小时；域名模式或无有效样本（过期、身份不匹配、不受信、连接失败等探测返回 None）时为 `null` |

零副作用与退出码：

- `cert-status` 只读已发布的脱敏 `status.json`，**不访问 Docker、不读取 `docker/.env`、不创建 `ops.db` 状态库、不发起任何网络探测**。
- 没有快照或尚未采集时正常返回 0 且相关字段为 `null`。`cert-status` 的退出码**只有 0**（正常读取快照，含空快照）。
- **不接受 `--json` 参数**（它本身就输出 JSON，不要写 `cert-status --json`）。

新鲜度与采样来源：

- 快照由 cron 每 5 分钟运行一次的 `collect` 产生。`collect` 探测时连接 `127.0.0.1:443`，SNI/校验身份设为 `COUCHDB_DOMAIN`，严格校验证书链与 SAN/IP 匹配；证书过期、域名/IP 不匹配、自签未受信或连接失败一律记为 `None`（JSON 中即 `null` 未知），绝不通过关闭证书验证来伪造健康。
- **`sampled_at` 距现在超过 15 分钟**时（看板也会标记过期），说明采样滞后，**不可作为当前健康证据**，应运行 `cert-check` 实测并检查巡检 cron 状态。

#### `cert-check`：现场严格实测（L2 逐次确认）

无论在 `ops-agent` 包装器下还是管理员交互终端下，都**必须显式携带** `--confirm-action cert-check --confirm-scope caddy-only`。

管理员交互终端（复制后整段执行）：

```bash
cd /opt/obsidian-sync-deploy
sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
```

`ops-agent` 入口（自动带 `--agent`，须先获当前用户本次明确同意）：

```bash
sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
```

`cert-check` 检查内容（纯只读诊断，**不重启任何容器**）：

1. 先校验 `docker/.env` 私有权限并读取 `COUCHDB_DOMAIN`（必须是合法裸域名或公网 IPv4）；
2. 用 `docker compose ps` 只读查询 Caddy 容器状态，确认运行中才继续；
3. 对回环 `127.0.0.1:443` 做**严格 TLS 证书校验**：用系统信任库验证证书链、验证证书身份/SAN 与 `COUCHDB_DOMAIN` 匹配及有效期（`cert_hours_left` 按 `notAfter` 计算并向下取整为整数小时）；不关闭证书验证、不接受自签名根证书替代公共 CA；
4. 验证 `/ops-status/` **匿名** HTTPS 访问必须返回 `401`（确认看板 basic_auth 未失效或被误放行）。

输出为单行文本，格式固定为：

```text
本机 HTTPS <结果>，证书剩余小时 <整数或 未知>
```

例如正常时可能输出（小时数随实际证书剩余时间变化）：

```text
本机 HTTPS ok，证书剩余小时 131
```

5 种 `<结果>` 状态、输出与退出码对照表：

| `<结果>` | 含义与触发条件 | 剩余小时显示 | 退出码 |
| --- | --- | --- | --- |
| `ok` | Caddy 容器运行中，严格 TLS 校验通过且剩余小时非负，`/ops-status/` 匿名返回 `401` | 整数（非负） | **0** |
| `exited` | Caddy 容器状态为 `exited`（未运行） | 未知 | **3** |
| `unknown` | 容器状态既不是 `running` 也不是 `exited`（如容器不存在或其他中间态） | 未知 | **3** |
| `tls_unavailable` | 证书探测失败、证书链/身份不受信或已过期（剩余小时为 None 或负数） | 未知 | **3** |
| `unexpected_http` | TLS 本身有效，但 `/ops-status/` 匿名访问没有返回 `401`（例如误放行为 `200`，子项访问虽通但 `ok` 不成立） | 整数（带实际剩余小时） | **3** |

`cert-check` 与 `cert-recover` 通用退出码汇总：

- **0**：正常/成功（`cert-check` 仅 `ok` 时为 0；`cert-recover` 为原本健康未重启或恢复成功，见 §6.7）。`cert-status` 无论快照是否为空都返回 0。
- **2**：参数或确认不符——`--confirm-action` / `--confirm-scope` 缺失、动作名不是 `cert-check`（或 `cert-recover`）、scope 不是 `caddy-only`，或重复传参，均返回 2。
- **3**：检查未通过、前置拒绝或恢复失败——`cert-check` 除上表非 `ok` 的 3 外，配置/权限/模板读取异常（如 `.env` 权限非 `0600`、`COUCHDB_DOMAIN` 非法）也返回 3，输出「无法核验站点配置或容器」，不泄露异常原文或密码。
- **4**：身份或固定路径布局拒绝——例如 `ops-probe` 执行 `cert-check` / `cert-recover`（返回 4），`ops-agent` 绕过包装器直接 sudo 调用（返回 4），或固定生产路径布局不符。

三种身份入口差异对照表：

| 身份 | `cert-status`（L1） | `cert-check`（L2） | `cert-recover`（L2，详见 §6.7） |
| --- | --- | --- | --- |
| 管理员交互终端 | `cd /opt/obsidian-sync-deploy && sudo ./scripts/ops.sh cert-status`（或 `sudo /opt/obsidian-sync-deploy/scripts/ops.sh cert-status`），退出码 0 | `sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only`（在 `/opt/obsidian-sync-deploy` 下），**必须显式带确认参数** | `sudo ./scripts/ops.sh cert-recover --confirm-action cert-recover --confirm-scope caddy-only`（在 `/opt/obsidian-sync-deploy` 下），**必须显式带确认参数** |
| 后台巡检 `ops-probe` | 在 sudoers 白名单 `SUDOERS_L1` 内，可执行 `sudo /opt/obsidian-sync-deploy/scripts/ops.sh cert-status`（返回 0） | 一律被拒，退出码 **4** | 一律被拒，退出码 **4** |
| 交互代办 `ops-agent` | `sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh cert-status` | 必须经 `ops-agent-exec.sh` 包装器、获当前用户当次明确同意并带齐确认参数；绕过包装器直接 sudo 返回 **4** | 必须经 `ops-agent-exec.sh` 包装器、获当前用户本次明确同意后逐次执行一次并带齐确认参数；绕过包装器直接 sudo 返回 **4** |

#### 看板查看路径与证书告警规则

- **看板查看路径**：在浏览器打开 `https://<实际域名>/ops-status/`（域名模式）或 `https://<公网IPv4>/ops-status/`（IP 模式），注意末尾保留 `/`；弹出 Basic Auth 登录框后输入独立看板账号（`DASHBOARD_USER`）和对应看板密码（不是 CouchDB 管理员或同步账号）。页面、`status.json` 与日志摘要均要求看板鉴权，匿名访问正常应返回 `401`。
- **看板显示与过期标记**：IPv4 模式显示「证书剩余小时」，域名模式显示「证书剩余天数」；采样超过 15 分钟页面标记过期。证书告警复用既有告警键 `cert_expiring_14d` 和 SQLite 告警状态表，**不新增数据库表**。
- 采样规则补充：域名模式记录 `cert_mode="domain"` 与 `cert_days_left`（`cert_hours_left` 为 `null`）；IPv4 模式记录 `cert_mode="ipv4"` 与 `cert_hours_left`（`cert_days_left` 为 `null`）。证书过期、域名/IP 不匹配、自签未受信或连接失败时对应剩余时间为 `null`（未知），绝不关闭 TLS 验证伪造健康。

告警阈值表：

| 模式 | `WARNING` 触发条件 | `CRITICAL` 升级条件 | 恢复条件（发送 `RESOLVED` 的判定） | 边界说明 |
| --- | --- | --- | --- | --- |
| 域名模式 | `cert_days_left < 14`（剩余小于 14 天） | —（域名模式证书告警按 WARNING 规则） | `cert_days_left >= 14` | 剩余恰好 14 天不触发 |
| IP 模式 | `cert_hours_left < 48`（剩余小于 48 小时） | `cert_hours_left < 24`（剩余小于 24 小时） | **`cert_hours_left >= 48`** | 剩余 24～47 小时仍处于 firing 状态，严重级为 `WARNING`（从 WARNING 发 `RESOLVED` 恢复的条件是 `>= 48` 小时，不是 `>= 24` 小时） |

告警投递、冷却与缺测语义（严格遵守，不要误读为「一恢复阈值边缘就发 RESOLVED」）：

1. **新证书不误报**：新签发的 IP 短期证书剩余约 160 小时（远大于 48 小时），不会立即触发告警。
2. **升级立即通知**：同一证书告警从 `WARNING` 升级为 `CRITICAL` 时，**立即发送一条**带 `CRITICAL` 严重级标识的 `ALERT`（不受同级 1 小时冷却阻挡；飞书正文在原有内容后附一行严重级，如 `CRITICAL`）。
3. **同级冷却与人工全停抑制**：同为 `WARNING` 或同为 `CRITICAL` 的重复触发遵守既有冷却（默认 **3600 秒**，以**成功投递时间**计），**人工全停抑制逻辑保留**。
4. **缺测不发 `RESOLVED`**：采样缺测（`None`/`null`/unknown）时，已有的证书告警**保持 firing** 并标记 `continuity=awaiting_evidence`（看板/CLI 显示「待确认」），**严重度保持此前已记录等级（CRITICAL 不回落成 WARNING、WARNING 保持 WARNING；人工全停 `suppressed` / `suppressed_existing` 时同样保留）**，SQLite 告警状态与各发布面一致，**绝不发送 `RESOLVED`**。
5. **只发一次 `RESOLVED`**：只有后续真实采样恢复到对应阈值以上（域名 `>= 14` 天，IP `>= 48` 小时）后，才发送**一次** `RESOLVED`；之后重复健康采样不再重发。
6. **观测值不等于 ACME 回执**：证书剩余时间只是外部可观测的 TLS 结果，**不等于某一次具体 ACME 续期请求的成功或失败回执**；续期是否成功要结合 Caddy 日志与后续多次采样判断。

### 6.6 证书临期、过期及续期异常排查

收到证书临期告警或发现客户端 HTTPS 证书报错时，按下面 1 → 2 → 3 → 4 → 5 → 6 → 7 顺序排查，不要一上来就重启容器。

**处理优先级**：IP 模式 `< 48` 小时触发 `WARNING`、`< 24` 小时升级为 `CRITICAL`。`CRITICAL`（不足 24 小时，随时可能过期导致客户端无法同步）优先于 `WARNING` 处理，`WARNING` 优先于日常巡检观察。注意：**证书只是临期但还没过期、身份正确时（`cert-check` 仍为 `ok`），`cert-recover` 会判定入口正常、零重启返回 0**——临期/续期问题应优先排查公网 80 端口 HTTP-01 可达性与 Caddy 日志，而不是反复重启。

1. **第一步：先看 `cert-status` 的采样时间与模式字段**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh cert-status
   ```

   - 先看 `sampled_at`：距现在超过 15 分钟说明快照过期（采集滞后），不能拿它判断当前状态，先查巡检 cron 是否正常运行，并用下一步 `cert-check` 拿实时结果。
   - 看 `cert_mode` 确认当前按域名（`domain`）还是 IP（`ipv4`）模式采集，再看对应的 `cert_days_left` 或 `cert_hours_left`。
   - 对应剩余字段为 `null` 表示**缺测/未知**（可能是证书已过期、域名/IP 与证书 SAN 不符、证书链不受信或连接失败），不是「剩余 0」，也不会触发 `RESOLVED`。

2. **第二步：再跑带确认的 `cert-check` 实测当前 TLS 与看板鉴权**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
   ```

   按输出与退出码分流：
   - `本机 HTTPS ok，证书剩余小时 <整数>`（退出码 0）：当前入口 TLS 证书有效且看板 401 正常。若只是临期告警仍在 firing，继续第 3～4 步排查为什么还没自动续期；若剩余小时已 `>= 48`（IP）或 `cert_days_left >= 14`（域名），等下一轮 5 分钟 `collect` 采样后会发一次 `RESOLVED`。
   - `tls_unavailable` 或 `exited`（退出码 3）：TLS 探测失败/证书过期不受信，或 Caddy 容器已退出，可前往 §6.7 评估是否满足 `cert-recover` 条件（仍需过其内部全部门禁）。
   - `unexpected_http` 或 `unknown`（退出码 3）：不要用 `cert-recover`（会被拒绝），继续第 3～6 步查配置和容器状态。

3. **第三步：查看 `ops.sh logs caddy` 与 `logs monitor` 脱敏摘要**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh logs caddy
   sudo ./scripts/ops.sh logs monitor
   ```

   - 这两条 L1 命令读取的是**脱敏计数与时间摘要**（缺测显示未知），不泄露密钥与请求敏感内容；`caddy` 摘要帮助判断入口错误情况，`monitor` 摘要帮助判断巡检与告警投递是否正常。
   - 若 `ops-agent` 身份排查，用 `sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh logs caddy`（L1）。
   - 若脱敏摘要不足以定位 ACME 失败原因，**人类管理员**可在私有管理员终端只读查看 Caddy 容器原始日志尾部（例如确认 HTTP-01 验证失败、连接超时或 CA 返回的具体错误码）：
     ```bash
     cd /opt/obsidian-sync-deploy
     sudo docker compose -f docker/docker-compose.yml --env-file docker/.env logs --tail=150 caddy
     ```
     原始日志仅在管理员本机排障查看，**不得原样外发到群聊、工单或公共仓库**（可能含访问来源、路径等信息），外发求助前必须脱敏。

4. **第四步：检查公网 TCP 80 是否开放、本机 80/443 是否被占用**

   - **腾讯云侧**：进入轻量服务器控制台「防火墙」，确认有一条允许公网（来源 `0.0.0.0/0` 或全部 IPv4）访问 TCP `80` 的规则，以及 TCP `443` 放行规则。HTTP-01 验证请求来自 Let's Encrypt 分布在公网的验证节点，**把 80 限制为仅管理 IP 会导致续期失败**。若服务器换了公网 IP，还要确认放通的是当前实例防火墙规则。
   - **系统防火墙侧**：若启用了 `ufw`，运行 `sudo ufw status` 确认 `80/tcp` 与 `443/tcp` 为 `ALLOW`（非仅限特定来源 IP）；若用 `firewalld` 或 `iptables`，只读检查 `sudo firewall-cmd --list-all`（如安装）或 `sudo iptables -L INPUT -n` 确认未拦截公网 80/443。不要直接关闭防火墙了事，应按最小规则放行 80/443。
   - **本机端口占用**：只读执行：
     ```bash
     sudo ss -lntp | grep -E ':(80|443)\b'
     ```
     确认 80 与 443 由 Docker/Caddy 正常监听，没有被宿主机上其他 nginx、apache、caddy 等进程抢占 80（抢占 80 会导致 HTTP-01 验证失败）。
   - **公网侧可达性抽测**：如有另一台公网机器或手机流量网络，可在**非本机**环境执行 `curl -I --connect-timeout 8 http://<公网IPv4>/`（把 `<公网IPv4>` 换成实际 IP），确认公网能连到 80 并收到 Caddy 的 HTTP 响应（301/308 跳转 HTTPS 或正常响应都算端口可达）。在本机 curl 自己的公网 IP 可能受网络回环限制，不能单独作为公网不可达的证据。

5. **第五步：核对 `COUCHDB_DOMAIN` 是否等于当前公网 IP**

   ```bash
   sudo grep '^COUCHDB_DOMAIN=' /opt/obsidian-sync-deploy/docker/.env
   ```

   - 若当前是 IP 模式，`COUCHDB_DOMAIN=` 后面的值必须等于服务器**现在的**实际公网 IPv4（裸 IP，无 `https://`、端口或 `/`），同时与你在腾讯云控制台看到的当前公网 IP 一致。
   - 如果服务器公网 IP 已经变了（例如实例重分配了公网 IP），导致 `COUCHDB_DOMAIN` 是旧 IP、证书签给了旧 IP 而客户端访问新 IP，**转 §6.8「公网 IP 变化后的迁移步骤」**处理。在按 §6.8 核实归属并完成新入口验证前，**不要在任何设备上点 `Sync now` 去连旧 IP**：旧 IP 一旦已释放或重新分配，即使它仍能连上且 HTTPS 证书验证成功，也不能证明对方仍是你的服务器。
   - 如果只是 `.env` 被误改（例如多写了 `https://`、端口、前导零或误填占位符），先用 `sudoedit` 修正为合法值并保持 `root:root 0600`，再由管理员运行标准 `deploy`（不带 `--init-backup-repo`；注意 `deploy` 是完整编排，会先协调 CouchDB 启动与初始化，执行前按 §6.3 评估影响）应用，随后用 `cert-check` 复验。

6. **第六步：核对主机时间、磁盘与证书卷可写、出站 ACME 与服务商限流**

   - **主机时间是否正确**（证书过期判断与 ACME 校验都依赖准确时钟，时钟偏差过大会导致证书被误判过期或签发失败）：
     ```bash
     timedatectl status
     ```
     确认 `System clock synchronized: yes` 且时区/UTC 时间准确；若 `no` 或明显偏快/偏慢，由管理员修复系统时间同步（如启用并启动 `chrony` 或 `systemd-timesyncd`，执行 `sudo timedatectl set-ntp true` 后复查 `timedatectl status`）。不要为测试证书手工乱改生产时钟。
   - **磁盘空间与证书卷可写性**（磁盘满或卷权限异常会导致 Caddy 无法写入新证书）：
     ```bash
     df -h /var/lib/docker
     sudo docker inspect --format '{{json .Mounts}}' "$(sudo docker compose -f /opt/obsidian-sync-deploy/docker/docker-compose.yml --env-file /opt/obsidian-sync-deploy/docker/.env ps -q caddy)" | python3 -m json.tool
     ```
     若 `/var/lib/docker` 使用率接近 100%，先由管理员清理无关历史构建缓存或过期日志释放空间（**不得**删除 `caddy-data`、`caddy-config` 证书卷，也不得运行 `docker system prune --volumes`）。再按第 3 步的 Caddy 原始日志确认是否有 `permission denied`、写入失败或证书存储初始化错误；`cert-recover` 和 `deploy` 都不会去删卷，卷内文件与目录属主异常须由管理员在停机窗口内人工核对。
   - **到公开 CA 的出站网络与服务商限流**：Caddy 申请和续期需要服务器能主动出站到 Let's Encrypt 生产目录 `https://acme-v02.api.letsencrypt.org/directory`（公网 TCP `443`）。只读测试出站 HTTPS：
     ```bash
     curl -sS -o /dev/null -w '%{http_code}\n' --connect-timeout 8 https://acme-v02.api.letsencrypt.org/directory
     ```
     正常应输出 `200`；若连接超时、被拦截或 TLS 失败，检查服务器出口网络、系统出站防火墙（如 `ufw`/`iptables` 的 `OUTPUT` 策略）以及云厂商安全策略，确保到公网 443 的出站访问未被阻断。
   - **服务商（Let's Encrypt）限流**：若 Caddy 日志出现 `429`、`too many failed authorizations`、`rate limit` 或 `retry after` 字样，说明触发了 CA 的失败验证或证书签发速率限制（例如域名/IP 重复失败申请、短时间内反复重试）。处理方式是**先消除失败根因（如 80 不可达、IP 不归属、时间错误），然后停止一切人工重试，保留 Caddy 运行让内置调度按退避时间自动重试**；错误提示中的 `retry after` 时间窗口内不要再运行 `deploy` 或 `cert-recover` 强行重签。

7. **第七步：明确处置边界，禁止循环重启强申**

   - **临期但 TLS 仍 `ok` 时**：重点是恢复公网 TCP 80 可达与排除 ACME 报错，让 Caddy 内置续期自己完成；不要反复运行 `cert-recover`（健康探测下它零重启）或反复运行 `deploy` 碰运气。
   - **TLS 已过期（`tls_unavailable`）时**：可以尝试按 §6.7 执行一次 `cert-recover` 拉起 Caddy，触发其内置 ACME 续期流程。但如果重启后仍未恢复（返回 3），**必须停止**，按 §6.9 保留现场并排查网络、CA 可达性或配置，**绝不靠循环重启强行申请证书**——高频失败申请会触发 Let's Encrypt 速率限制，导致接下来一段时间内连正常重试都会被拒绝。
   - 再次牢记：证书剩余小时/天数是外部 TLS 观测结果，**不等于单次 ACME 续期请求的回执**；续期成功要看 Caddy 日志与后续多轮 `collect` / `cert-check` 是否持续恢复。

### 6.7 Caddy 故障恢复操作

`cert-recover` 是 **L2 逐次确认**操作，固定动作名 `cert-recover`、固定作用域 `caddy-only`。它的定位非常克制：**只在严格限定的条件下，尝试把已有的 Caddy 容器拉起一次并复验 HTTPS**，不是重装、不是重新部署，也不是强制申请证书工具。

#### 什么情况下可以用 / 不可以用

**可以用（先跑过 `cert-check` 确认）**：

- `cert-check` 结果为 **`exited`**：Caddy 容器已退出（未运行）；
- `cert-check` 结果为 **`tls_unavailable`**：严格 TLS 探测失败、证书链/身份不受信或证书已过期。证书已过期场景下，可尝试用它拉起 Caddy，触发 Caddy 内置的 ACME 续期流程。

**不要用（会被拒绝，或根本不会重启，请先走对应排查路径）**：

- `unexpected_http`：TLS 证书本身有效，但 `/ops-status/` 匿名访问没有返回 `401`（例如误放行返回 `200`）。这是路由/鉴权配置问题，`cert-recover` 会拒绝重启并返回 3，应人工核对 Caddy 配置与看板鉴权，绝不能为了「消错误」去改坏鉴权。
- `unknown`：容器状态既不是 `running` 也不是 `exited`（如容器不存在或处于异常中间态），`cert-recover` 拒绝重启并返回 3，需人工核对容器与 Compose 状态。
- **配置被手工改过 / 存在配置漂移**：例如手改了 `Caddyfile.rendered`、改了 `docker/config/Caddyfile` 模板、改了 `.env` 的 `COUCHDB_DOMAIN`（包括域名 A 改成域名 B——此时 Caddy 模板里的 `{$COUCHDB_DOMAIN}` 字面文本虽然不变，但实际站点地址已变）或 `VAULT_MAPPINGS` 后还没重新 `deploy`，或状态库缺少已应用摘要/已应用站点地址摘要（例如从旧版本升级后尚未跑过一次成功的标准 `deploy` 建立地址记录）。`cert-recover` 的一致性门禁会拒绝重启并返回 3，请按 §6.9 第 3 步处理。
- **证书只是临期但严格 TLS 探测仍为 `ok`**：证书尚未过期且身份正确（哪怕已触发 48h/24h 告警），`cert-recover` 会输出「入口正常，未重启」**零重启**直接返回 0。请转 §6.6 排查公网 TCP 80 与 Caddy ACME 日志。
- 想强制重新签发证书、删证书卷、重建容器或修复 CouchDB 时：**不要用**——本命令不做这些事情。

#### 完整执行命令

管理员交互终端（在 `/opt/obsidian-sync-deploy` 下，显式携带确认参数）：

```bash
cd /opt/obsidian-sync-deploy
sudo ./scripts/ops.sh cert-recover --confirm-action cert-recover --confirm-scope caddy-only
```

`ops-agent`（必须经包装器，且事先获得当前用户本次明确同意，获批一次只执行一次）：

```bash
sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh cert-recover --confirm-action cert-recover --confirm-scope caddy-only
```

身份限制：`ops-probe` 执行 `cert-recover` 一律被拒（返回 4）；`ops-agent` 绕过 `ops-agent-exec.sh` 包装器直接 sudo 调用会被拒（返回 4）。两种入口下 `--confirm-action cert-recover --confirm-scope caddy-only` 都**不能省略**（缺失、不符或重复传参返回 2）。

#### 内部严格顺序与安全边界

`cert-recover` 内部按以下固定顺序执行，了解这些边界可以避免把它当成「万能重启」：

1. **维护锁与只读状态核验**：先获取既有维护锁 `maintenance_lock`——锁被占用时**直接返回 3**（输出锁/状态核验失败），不做任何重启。在锁内通过 SQLite URI `file://...?mode=ro`（`uri=True`，并开启 `PRAGMA query_only = ON`）**真正以只读方式打开已存在的 `ops.db`**（不调用会自动建库的初始化函数；即使文件在打开瞬间消失，SQLite 也只报错返回 3，**绝不创建 0 字节新库**）：检查无在途任务（`storage.require_idle`）、`stop_mode == "none"`（若处于人工停机中则拒绝），并读取上次部署记录的已应用 Caddy 配置 sha256（`caddy_applied_config_sha256`）与已应用站点地址 sha256（`caddy_applied_address_sha256`）。
2. **先跑只读探测，健康则零重启**：先执行只读 `_cert_probe`（严格 TLS + 看板匿名 `401`）。若结果已经是 `ok` → 直接输出「入口正常，未重启」并返回 0，**不做任何重启**。
3. **只允许两种候选状态进入恢复**：只有探测结果为 `exited` 或 `tls_unavailable` 才允许进入恢复候选；其他状态（`unknown`、`unexpected_http` 等）一律拒绝重启并返回 3（提示人工核对）。
4. **重启前配置与站点地址一致性核对**：按当前 Caddy 模板、`VAULT_MAPPINGS` 与 `COUCHDB_DOMAIN` 重新渲染的结果，必须与磁盘上的 `Caddyfile.rendered` **逐字一致**、其 sha256 必须与状态库已应用配置 sha256 相等，且**当前 `COUCHDB_DOMAIN` 的 sha256 必须与已应用站点地址摘要一致**。任一不符（配置漂移、模板/映射改动、域名 A→B 或 IP A→B 或域名↔IP 改了 `.env` 未部署，以及缺少任一已应用摘要证据）都会**在重启前**拒绝并返回 3（重启次数为 0）。`cert-recover` 绝不自动补写已应用地址摘要；老库缺少该证据时，须由管理员评估影响后执行一次成功的标准 `deploy`（L3 完整编排）建立可信记录。
5. **至多一次受控重启**：只有全部前置门禁通过后才执行**至多一次** `docker compose restart --no-deps caddy`。边界明确：只重启已有 Caddy 容器——**不重建容器、不带 `--force-recreate`、不碰 CouchDB、不停库、不删证书卷、不清数据、不触发强制 ACME 签发、不改防火墙、不重跑 `deploy`**。若这条 restart 命令本身执行失败，返回 3。
6. **重启后有限次自动复验，绝不循环重启**：重启后按 `sleep(0/2/5/10)` 的节奏**最多再探测 4 次**（严格 TLS + 看板匿名 `401`）：其中任一次变为 `ok`，立即输出「本机 HTTPS 已恢复」并返回 0；4 次全部仍非 `ok`，输出「尚未验证恢复，稍后仅执行 cert-check」并返回 3，**绝不循环重启**。

#### 返回码含义与后续动作

| 退出码 | 含义（对应输出或场景） | 你接下来该做什么 |
| --- | --- | --- |
| **0** | 原本就健康未重启（输出「入口正常，未重启」），或重启后复验已恢复（输出「本机 HTTPS 已恢复」） | 无需再重启；可稍后留意看板或 `cert-status` 下一轮更新。返回 0 只代表 HTTPS 恢复可用，不证明某次 ACME 申请已成功 |
| **2** | 参数或确认不符（缺确认参数、action/scope 写错、重复传参） | 对照上面完整命令核对参数拼写；修正参数不等于获得授权，`ops-agent` 仍需当次同意 |
| **3** | 前置拒绝（维护锁占用、有在途任务、人工停机 `stop_mode` 非 `none`、配置不一致/sha256 不符、探测状态非 `exited`/`tls_unavailable`），或 restart 失败，或 4 次复验后仍未恢复（「尚未验证恢复，稍后仅执行 cert-check」） | **停止重试 `cert-recover`**，转 §6.9 安全回退；如需观察后续状态，只执行只读的 `cert-check` |
| **4** | 身份或固定路径布局拒绝（`ops-probe` 调用、`ops-agent` 绕过包装器、路径布局偏离 §2.3 等） | 不要换身份绕过；核对是否使用正确入口与固定生产目录，交管理员处理 |

### 6.8 公网 IP 变化后的迁移步骤

当服务器公网 IPv4 发生变化（需要换成新 IP 继续提供 HTTPS），或需要从 IP 切回域名时，按以下编号步骤逐步执行。**核心原则：先保住本地未同步文件并核实旧 IP 归属，再确认新 IP 归属与 HTTPS 可用，最后逐台改客户端地址；整个过程不删除数据卷、不改动 CouchDB 账号或 E2EE 配置。**

1. **第 1 步：所有设备立即暂停自动同步和手动同步，保存本地未同步修改**
   - 提前通知所有使用者：迁移期间暂停在各设备上继续编辑同一个 Vault，正在编辑的内容先在本机保存为本地文件。
   - 在**每一台电脑和手机**上，立即在 LiveSync 设置里关闭自动同步（暂停同步），迁移完成前**不要点 `Self-hosted LiveSync: Sync now`、不要点 `Replicate`（电脑和云图标）、不要临时开启自动同步**——因为这些动作都会立即向当前配置的远程 URL 发起连接并发送同步凭据。
   - 把尚未同步到服务器的本地修改保存在本地文件中（稳妥做法：把该 Vault 文件夹在本地完整复制一份到安全目录作为离线备份）。**保留原同步数据库、同步账号配置、E2EE 口令配置及本地未同步文件**，不要删除本地 Vault，不要点 `Reset & Fetch` / `Restart and Fetch Data` 或 `Overwrite Server`。

2. **第 2 步：通过腾讯云控制台确认旧公网 IP 归属，决定旧入口能否再碰一次**
   - 登录腾讯云轻量服务器控制台，查看 `<旧公网IPv4>`（旧 IP）当前**是否仍绑定在本人账号的这台目标服务器实例上**。
   - **只有确认旧 IP 仍由本人控制、且仍指向正确的这台服务器时**，才允许对当前在线、且确认连的就是这台服务器的设备，在确有需要时执行**一次** `Self-hosted LiveSync: Sync now` 把未同步修改推上去；完成后立即把该设备重新设为**暂停自动与手动同步**。
   - **只要属于以下任一情况，一律禁止连接旧入口、禁止执行 `Sync now`（同样禁止 `Replicate` 和自动同步）**：
     - 旧 IP **已释放**（已解绑并退回地址池）；
     - 旧 IP **已重新分配**给其他实例或其他账号使用者；
     - 旧 IP 当前**归属无法确认**（控制台查不到绑定关系、已不归属本实例，或原域名解析指向已无法核实的服务器）。
   - 旧 IP 已释放或归属不明时，让各设备**保持离线并保留本地文件**即可：这些未同步修改都还在本地 Vault 和 LiveSync 本地数据库里，等后面新入口配好、URL 改对之后再同步合并，**不需要也不允许连旧 IP 去「抢救同步」**。
   - **必须牢记的安全事实：HTTPS 证书验证成功（浏览器锁标正常、`openssl` 校验通过或插件连接测试显示 TLS 正常）不能单独证明旧 IP 仍属于原服务器。** 如果旧 IP 已被释放并分配给别人，新持有人同样可以在该 IP 上配置受系统信任的证书；客户端校验证书通过只会把同步账号密码交给当前持有这个 IP 的人。如有最近完整 COS 备份可确认兜底（见 §3.2、§5.3），正常换 IP 也不需要从备份恢复。

3. **第 3 步：确认新 IP 归属与防火墙放通（客户端继续保持暂停同步）**
   - 在腾讯云轻量服务器控制台确认 `<新公网IPv4>`（替换为实际新 IP）是**绑定到这台服务器实例**的固定公网 IPv4，归属本人账号。
   - 在轻量服务器「防火墙」与安全组确认 TCP `80`、`443` 已对公网放行（IP 模式的 HTTP-01 首次签发新证书也依赖新 IP 的公网 TCP 80 可达），TCP `22` 限管理 IP，TCP `5984` 不开放；系统防火墙同步确认 80/443 放行。
   - 本步骤只做服务端与网络核查，**各客户端继续保持第 1 步的暂停同步状态**，不要连新也不要连旧。

4. **第 4 步：只改 `.env` 中的 `COUCHDB_DOMAIN` 为新裸 IPv4**

   ```bash
   sudoedit /opt/obsidian-sync-deploy/docker/.env
   ```

   - 只把 `COUCHDB_DOMAIN=` 那一行改为 `COUCHDB_DOMAIN=<新公网IPv4>`（把 `<新公网IPv4>` 换成真实新 IP 数字并去掉尖括号，例如形如 `COUCHDB_DOMAIN=198.51.100.20`，其中 `198.51.100.20` 只是格式示例，必须换成你的真实新 IP；不带 `https://`、不带 `:443`、不带 `/`、不带前导零）。不要改动 `.env` 其他行。
   - 保存退出后确认权限仍为 `root:root 0600`（`sudoedit` 通常保留属主权限，但必须复核）：

     ```bash
     sudo stat -c '%U:%G %a %n' /opt/obsidian-sync-deploy/docker/.env
     ```

     预期输出 `root:root 600 ...`；若不符，执行 `sudo chown root:root /opt/obsidian-sync-deploy/docker/.env && sudo chmod 0600 /opt/obsidian-sync-deploy/docker/.env`。

5. **第 5 步：管理员交互终端重跑标准 `deploy`（完整部署编排，提前评估 CouchDB 影响）**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh deploy
   ```

   - **明确不要加 `--init-backup-repo`**：这是非首次的标准重复部署，`--init-backup-repo` 仅限管理员确认全新空 COS 仓库后的首次初始化。
   - **准确理解 `deploy` 的影响范围（不要误以为它只重启 Caddy）**：`deploy` 是 L3 完整部署编排，依次执行：
     1. 执行 `compose up -d --no-deps couchdb` 启动/协调 CouchDB（**若 CouchDB 原本 `exited`，这一步会把它拉起**；配置未变且运行中的 CouchDB 不会被强建），并做健康检查与管理员身份核验；
     2. 运行一次 `compose run --rm couchdb-init` 初始化容器，做 Vault 映射与账号预检及必要的数据库/账号初始化（幂等：已存在且合规的库和账号不重复创建、不重置已有密码或 ACL）；
     3. 最后按新 IP 渲染并校验 Caddy 候选配置（`caddy validate`），原子写入 `Caddyfile.rendered`，因渲染结果含新 IP 发生变化，仅对 caddy 执行 `up -d --no-deps --force-recreate caddy` 应用新配置（无变化的重复 `deploy` 走普通 `up -d --no-deps caddy`，不重建 Caddy）。
   - 因此管理员**执行前应提前评估完整 `deploy` 对 CouchDB 和当前同步的影响**（§6.3）。它不会删除 CouchDB 数据卷或证书卷，但**不能承诺完全不触碰 CouchDB**；它与只重启 Caddy、绝不碰 CouchDB 的 L2 `cert-recover` 是两回事。
   - Caddy 应用新配置后会自动为新公网 IP 向 Let's Encrypt 申请短期证书（约 6 天有效期量级）。

6. **第 6 步：确认新 IP 部署完成且 `cert-check` 实测新证书通过**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
   ```

   - 首次为新 IP 做 HTTP-01 签发可能需要几秒到数十秒。若 `deploy` 刚结束立刻测到 `tls_unavailable`，先用 §6.6 第 3 步查看 Caddy 日志确认签发是否进行中或报公网 80 不可达，间隔片刻后再运行**只读**的 `cert-check` 复测；**不要连续反复重跑 `deploy`**（每次重跑都会重走完整编排）。
   - 看到 `本机 HTTPS ok，证书剩余小时 <整数>` 且退出码为 **0**，才说明服务端新 IP 证书已经可用。**在新 IP 归属确认、`deploy` 成功、`cert-check` 通过之前，不要开始改任何客户端的 URL 去连接。**
   - **关于刷新延迟**：`cert-status` 和 `/ops-status/` 看板读取的是 cron 每 5 分钟一次的 `collect` 快照，**要等下一轮（最多约 5 分钟）`collect` 执行后**才会刷新为新 IP 的采样和剩余小时，看板也在下一轮更新后反映。所以刚迁移完请用 `cert-check` 实测，不要因为 `cert-status` 还显示旧时间/旧值而误判迁移失败。

7. **第 7 步：逐台电脑与手机先改 URL（改完前保持暂停同步），离线设备先改地址再联网**
   - 在每一台电脑和手机/iPad 上打开目标 Vault：「设置 → Self-hosted LiveSync → 远程配置 → `Saved connections`」，编辑原来的连接。
   - **先确认本端仍处于暂停自动与手动同步状态**（防止保存旧 URL 时或切换瞬间插件自动回连旧 IP），只把 **URL** 从旧地址（如 `https://<旧公网IPv4>` 或 `https://<实际域名>`）改为 **`https://<新公网IPv4>`**（替换 `<新公网IPv4>` 并去掉尖括号，不加 `:5984`、不加 `:443`、不加库名）。
   - **尚未更新连接地址的离线设备（包括此前一直没联网的设备）**：恢复联网同步前，**必须先保持暂停同步状态进入设置把 URL 改为 `https://<新公网IPv4>` 并保存**，确认保存的是新地址后再恢复联网与同步；**严禁先带着旧 IP 的 URL 直接联网同步**。如果某台离线设备一直无法确认它的 URL 已改好，就让它继续保持暂停同步，宁可稍后处理也不要让它自动连旧 IP。
   - **保持不变**：`Username`（该库非管理员同步账号）、`Password`（该同步账号密码）、`Database Name`（对应库名，如 `obsidian-main`）、以及该库独立的 **E2EE 口令**；`Use Internal API` 与 `JWT` 继续关闭。
   - URL 已保存为新 IP 后，再点击 **`Test connection and save`**，确认测试连接成功，确认该连接处于 `Active`，并确认连的是**原来的同一个非空数据库**（仍不点同步按钮，等下一步统一验证）。
   - **不要点 `Overwrite Server`**（会用本机覆盖服务器），**也不要点 `Reset & Fetch` / `Restart and Fetch Data`**（会清空重建本地库）。只换入口 IP 时这两类按钮都不需要碰。
   - 手机/iPad 上同时确认当前网络（Wi-Fi 或蜂窝流量）能访问新公网 IP 的 443 端口。

8. **第 8 步：核对双向 `Sync now` 正常后，再恢复自动同步**
   - 先确认该设备当前激活连接的 URL 确实是 `https://<新公网IPv4>`，再在该设备上手动执行一次 `Self-hosted LiveSync: Sync now`（此前保留在本地未同步的修改会在这里同步上去）。
   - 在设备 A 新建或修改一行测试笔记保存，执行 `Self-hosted LiveSync: Sync now`；在设备 B 执行 `Sync now`，确认收到这处修改。
   - 再在设备 B 修改一处并 `Sync now`，回到设备 A `Sync now` 确认收到。双向都正常后，逐台确认其余 Vault（若共用同一 `COUCHDB_DOMAIN` 入口，所有 Vault 的 URL 主机部分都改成了同一个新 IP，各自仍用自己的库名、账号和 E2EE 口令）也已更新。
   - **只有在双向同步验证全部通过后**，才逐台恢复正常自动同步预设（§4.3），并确认没有任何设备还保留着旧入口 URL 处于活动状态。

**如需切回域名（域名 ↔ IPv4 双向切换说明）**

- 若要把入口从公网 IP 切回原域名（或从域名切到 IP），安全顺序与上面一致，**同样先暂停各端同步再动服务端，不要先连旧入口做 `Sync now`**：
  1. 各端按第 1 步暂停自动与手动同步并保存本地未同步修改；若原 IP 入口已释放或归属不明，禁止再连该旧 IP；
  2. 确认目标裸域名（如 `sync.example.com`）的 DNS A 记录已指向当前服务器**已确认归属**的公网 IP，且安全组 80/443 放通；
  3. `sudoedit /opt/obsidian-sync-deploy/docker/.env` 把 `COUCHDB_DOMAIN` 改回裸域名，确认 `root:root 0600`；
  4. 管理员交互终端运行 `cd /opt/obsidian-sync-deploy && sudo ./scripts/ops.sh deploy`（不加 `--init-backup-repo`；执行前按 §6.3 评估完整 `deploy` 对 CouchDB 的协调与初始化影响）；
  5. 运行带确认的 `cert-check` 实测返回 `ok` 后，在各端保持暂停同步状态下逐台把 URL 改为 `https://<实际域名>`（账号、密码、库名、E2EE 不变，`Test connection and save` 验证，不点 Overwrite/Reset），手动 `Sync now` 验证双向正常后再恢复自动同步。
- 域名 → IPv4、IPv4 → 域名以及同配置重复执行 `deploy` 均支持**幂等重复 `deploy`**（无配置变化时不重建 Caddy，不会重复建库或重置密码；但完整 `deploy` 仍会做 CouchDB 启动协调与初始化检查）。

### 6.9 恢复失败时的安全回退方式

当 `cert-recover` 返回 3（前置拒绝、restart 失败或复验未恢复，例如输出「尚未验证恢复，稍后仅执行 cert-check」），或入口异常迟迟无法恢复时，严格按以下 1 → 6 安全步骤处理。**回退的目标是先保住数据与已验证配置，而不是把服务「硬重启起来」。**

1. **第一步：停止重试，绝不写循环重启脚本**
   - 立即停止再次执行 `cert-recover`，也**绝不编写或运行循环重启脚本**（例如 `while` / `for` 循环包裹 `cert-recover`、`docker restart` 或 `deploy`）。
   - 命令提示「稍后仅执行 cert-check」时，后续只允许间隔一段时间后运行**只读的 `cert-check`** 观察是否自行恢复，不要在观察间隙穿插重启命令。

2. **第二步：保存只读脱敏证据（本机留存，禁止外发敏感原件）**

   ```bash
   cd /opt/obsidian-sync-deploy
   sudo ./scripts/ops.sh cert-status
   sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
   sudo ./scripts/ops.sh logs caddy
   sudo ./scripts/ops.sh logs monitor
   ```

   - 把上面四条命令的输出、退出码和执行时间记录到管理员本机的私有记录文件（保存后执行 `chmod 600` 限制读取权限）供后续排查；上述四条命令本身均不含密码参数。
   - **不要外发**原始容器日志全文、`.env` 文件、密码哈希以外的任何密码、私钥、E2EE 口令、Setup URI 或 recovery code。`ops.sh logs` 与 `cert-status` 输出本身已是脱敏/受控摘要；若额外摘录原始 `docker compose logs`，必须由管理员逐行脱敏后再提供。

3. **第三步：如果是配置漂移导致的前置拒绝**
   - 典型场景：有人手工改过 `Caddyfile.rendered`、改过 Caddy 模板、或在 `.env` 改了 `COUCHDB_DOMAIN`（含域名 A→域名 B）/ `VAULT_MAPPINGS` 却没有重新 `deploy`，导致当前渲染结果与 `Caddyfile.rendered` 不一致、sha256 与已应用摘要不等，或当前 `COUCHDB_DOMAIN` 与状态库记录的已应用站点地址摘要（`caddy_applied_address_sha256`）不一致；也可能是老库缺少已应用配置或已应用地址摘要证据。这类情况 `cert-recover` 在重启前拒绝（返回 3、重启 0 次）是在保护你不把未经校验或未部署的配置跑起来。
   - 由**人类管理员确认目标配置**后处理：
     a. 先用 `sudoedit /opt/obsidian-sync-deploy/docker/.env` 检查配置。**若 `.env` 是被误改的，先改回原本正确的值**（例如恢复正确的 `COUCHDB_DOMAIN` 和原有 `VAULT_MAPPINGS`），并确认权限仍为 `root:root 0600`。**不要反过来手工编辑 `Caddyfile.rendered` 去凑一致**。
     b. 目标配置确认无误后，在**管理员交互终端**运行标准 `deploy` 重新校验并生成一致配置：
        ```bash
        cd /opt/obsidian-sync-deploy
        sudo ./scripts/ops.sh deploy
        ```
        （**不加 `--init-backup-repo`**。）先看清 `deploy` 的真实范围：它是 **L3 完整部署编排**，不是 Caddy 单服务恢复——它会先执行 `compose up -d --no-deps couchdb` 协调启动 CouchDB（原本退出的会被拉起）、做健康检查和管理员核验、运行 `couchdb-init`、做 Vault 映射与账号预检及必要初始化，然后才在第 6 步做 `caddy validate`、原子写入一致的 `Caddyfile.rendered` 并在配置变化时对 caddy 执行 `up -d --no-deps --force-recreate`（成功应用后才更新已应用配置摘要与站点地址摘要）。幂等保证已存在且合规的库/账号不重复建、不重置密码或 ACL、不删数据卷，但**运行完整 `deploy` 前管理员必须确认 CouchDB 启动协调与初始化符合当前维护窗口**，不要把它当成绕过 `cert-recover` 门禁的「只重启 Caddy」按钮。若 `deploy` 返回非零，按错误提示修正前置条件，不要强跳校验。
     c. `deploy` 成功后，立即运行带确认的 `cert-check` 复验：
        ```bash
        cd /opt/obsidian-sync-deploy
        sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only
        ```
        返回码为 **0** 且输出 `本机 HTTPS ok，证书剩余小时 <整数>` 才算入口恢复。

4. **第四步：如果是公网 IP 入口临时不可用（但仍有可用域名，或单台设备急需应急）**
   - **先守住旧 IP 安全底线**：如果公网 IP 入口不可用是因为公网 IP 已变化、旧 IP 已释放或归属不明，**任何设备都不得连接旧 IP（包括 `Sync now`、`Replicate` 和自动同步），HTTPS 验证成功也不能证明旧 IP 还属于本服务器**；各端保持暂停同步、保留离线本地文件，按下面切域名或按 §6.8 迁移。
   - **优先临时切回已验证可用的域名方案（零数据重建）**：前提是你原本拥有一个验证过可用的裸域名（如 `sync.example.com`），且该域名 DNS A 记录仍指向当前可达、已确认归属本人的服务器公网 IP、公网 80/443 对该域名可用。
     a. 用 `sudoedit /opt/obsidian-sync-deploy/docker/.env` 把 `COUCHDB_DOMAIN` 改回原裸域名（不带 `https://` 和 `/`），保存后确认权限仍为 `root:root 0600`。
      b. 管理员交互终端运行 `cd /opt/obsidian-sync-deploy && sudo ./scripts/ops.sh deploy`（不加 `--init-backup-repo`）。域名模式会让 Caddy 回到自动 HTTPS（默认 ACME profile）为该域名申请/使用证书；同样注意完整 `deploy` 会先协调启动 CouchDB、跑 `couchdb-init` 与映射检查再更新 Caddy（不删 CouchDB 数据卷，但会检查并协调 CouchDB 服务，执行前按 §6.3 评估影响）。
      c. 运行 `sudo ./scripts/ops.sh cert-check --confirm-action cert-check --confirm-scope caddy-only` 确认 `ok`（退出码 0）后，让各客户端**在保持暂停同步状态下**先把 LiveSync 远程配置 URL 改为 `https://<实际域名>`，`Test connection and save` 验证无误并手动 `Sync now` 双向验证后，再恢复自动同步（账号、密码、库名、E2EE 均不变，不点 Overwrite/Reset）。**若旧公网 IP 已释放或归属不明，绝不在改 URL 前先连旧 IP 同步。**
   - **单台设备临时离线编辑（不急着改服务端）**：如果只是某一台电脑/手机所在网络暂时访问不了公网入口，可先让这台设备**离线编辑**（关闭该端自动同步或暂不手动同步），LiveSync 本地库与队列会保留本地未同步修改，等网络或服务恢复连接后再执行 `Sync now` 双向合并。**严禁在恐慌下点击 `Overwrite Server` 或 `Reset & Fetch`**，也不要做权威 Vault 重建——恐慌性覆盖比暂时离线更容易造成真实数据丢失。
   - **SSH 隧道连 `127.0.0.1:5984` 仅限管理员临时排障**：
     - 仅人类管理员在受控电脑上临时排障时，可用 SSH 本地端口转发把服务器回环 5984 映射到本机高端口（例如 `ssh -L 15984:127.0.0.1:5984 <SSH登录用户>@<公网IPv4>`，其中 `<SSH登录用户>` 是服务器 SSH 登录账号，不是 CouchDB 账号），然后在受控终端对 `http://127.0.0.1:15984` 做临时只读检查。
     - 这**仅限管理员临时排障**，**不作为普通用户或移动端的长期同步方案**（不要把 LiveSync 客户端长期指向 SSH 隧道）。操作时不要给 SSH 加 `-g` 或把本地转发绑定到 `0.0.0.0` 对局域网开放。
     - **绝不把 5984 暴露到公网**：不要修改 CouchDB 绑定地址到 `0.0.0.0`，不要在腾讯云防火墙或系统防火墙放行 5984。

5. **第五步：明确禁止清单（任何情况下回退都不得做这些事）**
   - **禁止**执行 `docker compose down -v`（`-v` 会删除命名卷，直接销毁证书卷甚至数据库卷）。
   - **禁止**删除 `caddy-data`、`caddy-config` 卷，或删除 `couchdb-data` / `couchdb-config`（对应 `/var/lib/obsidian-livesync/` 下数据目录与 Docker 卷）。
   - **禁止**手动删除证书目录（如 `caddy-data` 卷内的 `certificates` 目录）或删证书文件来「逼 Caddy 重签」。
   - **禁止人为重启、重建或停止 CouchDB**：包括 `docker compose restart couchdb`、`docker compose stop couchdb`、`docker compose up -d --force-recreate couchdb`，也包括用 `sudo ./scripts/ops.sh restart`、`sudo ./scripts/ops.sh restart --all`、`sudo ./scripts/ops.sh stop` 来「顺带修证书」。证书与 Caddy 入口问题不应人为停 CouchDB（上面第 3、4 步标准 `deploy` 编排内部的幂等 `up -d --no-deps couchdb` 协调与初始化检查不属于人为强停强重启，但仍须按 §6.3 提前评估影响后在管理员窗口执行）。
   - **禁止**修改防火墙绕过检查：不要把 TCP 5984 放公网、不要关闭系统防火墙或腾讯云防火墙检查、不要为了 HTTP-01 长期全放所有管理端口、不要关闭 TLS 证书验证或去掉 `/ops-status/` 的 basic_auth。
   - **禁止**频繁重复 `deploy` 或反复重启容器强行申请证书：高频触发 ACME 会撞上 Let's Encrypt 速率限制（rate limit），导致合法续期也被临时封禁。

6. **第六步：回退后仍不恢复时停止自动操作，交人工管理员**
   - 如果完成上述安全回退（恢复配置或切回域名）后 `cert-check` 依然不是 `ok`，**停止一切自动恢复尝试**。
   - **保留容器与数据卷的现状**（不要执行 `down`、不要清理 Docker 卷、不要删日志、不要继续改配置试错），把第 2 步收集的脱敏证据与已执行过的步骤清单交给**人类管理员**做线下排查。
   - 在管理员给出明确结论前，客户端侧维持离线编辑或暂停写入，不执行任何覆盖服务器或重置本地的操作。

---

以上命令的离线逻辑已通过自动化测试，生产环境的真实 Let's Encrypt 签发、无 SNI 客户端直连、移动端同步与自然换证需在授权的真实服务器上按任务 7 验收。
