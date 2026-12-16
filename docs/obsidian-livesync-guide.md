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

- Obsidian 只连接 `https://同步域名`，**不直接连接 COS，也不保存 COS 密钥**。
- CouchDB 负责实时同步；COS 负责异地备份。同步不能替代备份。
- CouchDB 的 5984 端口仅供服务器内部或本机访问，不公网开放。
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

1. 准备域名，例如 `sync.example.com`，添加 A 记录指向服务器公网 IP。
2. 服务器位于中国内地时，先完成域名 ICP 备案及腾讯云接入要求。
3. 在轻量服务器防火墙中开放 TCP 80、443；TCP 22 仅允许管理 IP；**不要开放 TCP 5984**。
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

`VAULT_MAPPINGS` 为 1～5 组 JSON 数组，每项只含 `db_name` 与 `user_name`：`db_name` 须匹配 `[a-z][a-z0-9_+-]{0,63}`，`user_name` 须匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`，不得重名或重复。`ops-status`、`_up`、`_session`、`_cluster_setup`、`_users`、`_active_tasks` 和 `all` 为保留库名（`all` 专用于全库压缩作用域，不得作为单库名）。每个 Vault 使用独立数据库、独立非管理员同步账号和独立 E2EE 配置；管理员账号不得进入 Obsidian、Setup URI、日志或截图。

### 2.5 首次部署与核验

在管理员交互终端运行 `cd /opt/obsidian-sync-deploy && sudo ./scripts/ops.sh deploy`。首次只在确认目标为全新空仓后才显式加 `--init-backup-repo`：部署程序用 `restic cat config` 区分空仓与访问失败，退出码不是“仓库不存在”的失败一律按失败停止，不得把鉴权失败、超时或网络错误当作空仓初始化。后续普通 `deploy` 不得带 `--init-backup-repo`。

部署按固定顺序进行：路径、权限、模板、镜像与镜像内 `curl --version` 能力探测 → 只启动 CouchDB → 宿主机严格核验管理员会话（`admin_session_ok`，不能只看容器 healthcheck）→ `couchdb-init` → 按 `VAULT_MAPPINGS` 逐库预检、创建并回读 `_security`（`admins.names=[]`、`admins.roles=[]`、`members.names=[该库同步账号]`、`members.roles=[]`、账号 `roles=[]`）→ 生成并校验 Caddy 候选 → 安装服务账号、sudoers、cron 与 logrotate。任一步失败都不得继续发起建库、建账号或改 ACL。

部署完成后，先在公开入口执行 `python3 tests/check_site.py https://sync.example.com` 做公开探测；`--acl` 与 `--admin-session` 只能在主机私有管理员终端运行，并须能读取受限配置（`docker/.env`，`root:root 0600`）。再用各同步账号确认只能读写本库。首次同步账号密码由部署写入 `root:root 0600` 的 `/etc/obsidian-backup/initial-vault-passwords.txt`，由管理员线下转入密码管理器后按流程删除，不在终端打印或留档。

### 2.6 扩库与重复部署

只增加库映射时，先修改 `docker/.env` 的 `VAULT_MAPPINGS`，再运行 `sudo ./scripts/ops.sh deploy`。部署先生成并校验 Caddy 候选配置（Caddy 变量通过环境传给固定镜像的 `caddy validate`，敏感值不进命令行或日志），把候选原子写入 `Caddyfile.rendered` 后只对 caddy 服务执行 `up -d --no-deps --force-recreate caddy`，以替换单文件挂载的旧 inode；不重启 CouchDB，不重复创建账号、不重置已有密码或 ACL。无变化的重复部署不重建 Caddy；上次写盘成功但应用失败时，同配置重试会重新应用。候选校验失败或应用失败返回非零并保留可重试状态。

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

每台设备只需安装并启用 **Self-hosted LiveSync**，不需要开发插件，也不需要配置 COS。

### 4.1 第一台设备初始化

以下以主知识库为例，其他 Vault 按 §1.3 的对应数据库、非管理员同步账号和独立 E2EE 配置替换。先完整备份 Vault（包括 `.obsidian`）。安装并启用 Self-hosted LiveSync，打开设置向导选择 **I am setting this up for the first time**，选择 **Configure a remote manually**、远端类型 **CouchDB**，开启 **End-to-End Encryption**（按需开启 Path Obfuscation、Property Encryption），并按以下字段填写连接信息：

| 字段 | 填写值 |
| --- | --- |
| URI | `https://sync.example.com`（末尾不加 `:5984`） |
| Username | `sync-main`（对应 Vault 的非管理员同步账号，不是管理员） |
| Password | 该同步账号的密码 |
| Database name | `obsidian-main` |
| E2EE passphrase | 该 Vault 的独立口令，不是同步账号密码 |

> **Gate 0 未通过前停止。** 官方插件 1.0.53 的非管理员首传路径存在已知兼容性风险：其 `Restart and Initialise Server -> Overwrite Server` 分支会调用 `db.destroy()` 删除重建远端数据库，而 CouchDB 3.5 要求服务器管理员权限才能删除数据库。在获授权环境完成并记录 Gate 0 的四项签核断言（双端上传拉取一致、全程未在客户端填管理员账号、无数据库级 DELETE 请求、完成后 `_security` 与初始 ACL 一致）之前，不得尝试非管理员首传，也不得把任何候选步骤写成已验证步骤。**严禁将 `livesyncadmin` 或任何管理员凭据填入客户端**来绕过报错；Gate 0 通过后只按已批准的逐库试点方案进行。

CouchDB 管理员账号不得进入 Obsidian、Setup URI、日志或截图。
### 4.2 其他设备加入

1. 首台设备执行命令 **Self-hosted LiveSync: Copy settings as a new Setup URI**，设置新的 URI 口令。
2. 将 **Setup URI 与 URI 口令分渠道传递**。
3. 新设备建立空 Vault，安装同一插件，选择 **I am adding a device to an existing synchronisation setup**，导入 URI。
4. 选择 **Restart and Fetch Data**，按向导以远端文件为准并保留本地额外文件。
5. 等完整拉取结束，检查笔记和大附件，再做双向同步测试。

Setup URI 内含连接凭据。URI、URI 口令、Vault E2EE 口令和 ID recovery code 应分类安全保存，不混入公开文档或工单。

### 4.3 参数基线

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
sudo ./scripts/ops.sh logs couchdb
sudo ./scripts/ops.sh logs caddy
sudo ./scripts/ops.sh logs backup
sudo ./scripts/ops.sh logs monitor
df -h /
free -h
```

访问同步域名的 `/ops-status/`，使用独立看板账号查看采样时间、告警、最近备份尝试和最近完整快照。页面、JSON 和日志摘要资源均要求看板鉴权。日志命令读取脱敏计数与时间，缺测显示未知。明细保留 30 天，完整 UTC 日聚合保留 365 天。采样超过 15 分钟时页面标记过期。COS 快照引用数据量用于趋势观察，计费用量以腾讯云控制台为准。

巡检独立记录本地告警与投递状态。即使飞书 Webhook 为空，磁盘等指标仍按阈值和回差触发、降级及恢复。已有告警遇到缺测时标记为待确认，直到采到恢复证据。页面和 CLI 会标示已恢复、通知待重试的告警。启用通知后，冷却以成功投递时间为准，投递失败可重试。启用 `SUMMARY_PUSH_ENABLED=1` 后，`SUMMARY_PUSH_PERIOD=daily` 推送上一完整 UTC 日，`weekly` 推送上一完整 UTC 周（周一开始）。摘要默认关闭，按已落盘汇总生成，成功后当期去重。

根分区使用率达到 70% 时检查增长来源，达到 85% 时优先处理；不要等到写满后才压缩。清理时优先处理可确认的 Docker 无用缓存和旧日志，不动 CouchDB 数据文件及 restic 仓库对象。

## 5.5 生产处理器命令与角色权限

`scripts/ops.sh` 是唯一的受控入口，15 个默认业务命令均已接入处理器：`deploy`、`rotate-password`、`start`、`stop`、`restart`、`backup`、`scheduled-backup`、`enable-backup-schedule`、`pause-backup`、`resume-backup`、`test-alert`、`collect`、`compact`、`restore-verify`、`restore-drill`；L1 只读命令 `status`、`logs` 不写任何状态。

- **L1（只读）**：`status [--json]`、`logs <couchdb|caddy|backup|monitor>`。由 `ops-probe` 经 sudoers 白名单直接调用，只能读已发布数据，不读部署密钥、不写状态、不触发告警。
- **L2（逐次批准）**：`test-alert`、`start [--all]`、`restart [--all]`、`stop [--all]`、`backup --window-minutes <分钟>`、`compact <库名|all>`、`restore-verify [--snapshot 64位ID]`。经 `scripts/ops-agent-exec.sh` 的受控包装器（`--agent`）调用，必须逐次确认。确认必须精确匹配实际范围：test-alert→feishu，start/restart→couchdb（带 `--all` 为 all-services），stop→couchdb-only（带 `--all` 为 all-services），backup→all-vaults，compact→库名或 all，restore-verify→latest-complete 或 64 位 ID。`--confirm-action` 必须等于命令名，`--confirm-scope` 必须等于上述实际范围，不一致即拒绝。
- **L3（管理员交互终端）**：`sudo ./scripts/ops.sh deploy [--init-backup-repo]`、`rotate-password <vault>`、`restore-drill --snapshot <64位ID> [--publish 127.0.0.1::5984]`、`enable-backup-schedule`、`pause-backup`、`resume-backup`。必须由 root 在交互终端运行，sudo 管理员来源不能冒充无 sudo 的普通用户。
- **内部任务**：`collect` 与 `scheduled-backup` 只由部署生成的 `/etc/cron.d/obsidian-livesync` 调度（collect 每 5 分钟；启用后 scheduled-backup 每日 03:20），普通用户和 Agent 包装器均不可调用。部署还会生成 `/etc/sudoers.d/obsidian-livesync` 的 ops-probe 白名单与 ops-agent 包装器规则，均不得手改。

`--confirm-action` 与 `--confirm-scope` 是权限绑定的一部分，不能省略或填其他范围。部署、`enable-backup-schedule` 和 `pause-backup` 的前置门槛、首次密码文件与挂起回执等细节见 §2.3–§2.6、§3.2–§3.3、§5.3。L2 的 Agent 确认由 `ops-agent-exec.sh` 包装器和 `--agent` 标记绑定，非该包装器使用 `--agent` 一律拒绝。`/ops-status/` 页面、JSON 与日志摘要均需看板鉴权，和 `status --json` 同源；日志摘要只保留 30 天，完整 UTC 日聚合 365 天。
