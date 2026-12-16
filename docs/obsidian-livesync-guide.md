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

### 2.3 准备系统盘目录和官方 Compose

> **适用范围。** 本节到 §2.6 是**上游官方仓库（`vrtmrz/obsidian-livesync`）的部署示例**，用于说明已核对的 Compose 基线与目录权限，克隆目录 `/opt/obsidian-livesync` 属于该上游示例，**不是本工程的部署步骤**。本工程的正式路径是工程根 `/opt/obsidian-sync-deploy` 与数据根 `/var/lib/obsidian-livesync`；本工程的部署与运维命令（`scripts/ops.sh` 的 deploy、backup、restore-verify 等生产处理器）已接入默认处理器（离线验证，待实机验证），不能按本节上游命令推断其已可执行。不得把下面的上游克隆命令机械替换路径后当作新工程的部署步骤。

```bash
sudo install -d -m 750 -o root -g 5984 /var/lib/obsidian-livesync
sudo install -d -m 750 -o 5984 -g 5984 /var/lib/obsidian-livesync/couchdb-data
sudo install -d -m 750 -o 5984 -g 5984 /var/lib/obsidian-livesync/couchdb-config
sudo install -d -m 755 -o "$USER" -g "$USER" /opt/obsidian-livesync

git clone https://github.com/vrtmrz/obsidian-livesync.git /opt/obsidian-livesync
cd /opt/obsidian-livesync
git checkout cb2acdd882c252d8308f8f14b73073b3ff7bed2e
git rev-parse HEAD | tee DEPLOYED_COMMIT

cd docker
cp .env.example .env
chmod 600 .env
```

仅将数据与配置两个子目录挂入 CouchDB。官方镜像启动后可将子目录改为 `0755`、文件改为 `0644`。宿主机父目录须保持 `root:5984`、`0750`，巡检和 Agent 账号均不加入组 `5984`。启动或升级后用 `stat -c '%u:%g %a' /var/lib/obsidian-livesync` 核对输出为 `0:5984 750`。

上述提交是本文核对的 Compose 基线。以后升级先阅读变更并在测试库验证，不在生产环境直接追最新代码。

### 2.4 修改配置

生成 CouchDB 管理员密码并立即保存到密码管理器：

```bash
openssl rand -hex 32
```

编辑 `/opt/obsidian-livesync/docker/.env`：

```dotenv
COUCHDB_USER=livesyncadmin
COUCHDB_PASSWORD=<上一步生成的管理员密码>
COUCHDB_DATABASE=obsidian-main
COUCHDB_PORT=127.0.0.1:5984
COUCHDB_DOMAIN=sync.example.com
ACME_EMAIL=you@example.com
```

`COUCHDB_PORT` 将 CouchDB 映射为 `127.0.0.1:5984:5984`，只允许服务器本机访问。`.env` 只能由运维用户读取，不提交 Git，不出现在截图或日志中。

修改 `docker-compose.yml` 中 `couchdb` 服务的数据卷，保留原有 `livesync.ini` 挂载：

```yaml
services:
  couchdb:
    volumes:
      - /var/lib/obsidian-livesync/couchdb-data:/opt/couchdb/data
      - /var/lib/obsidian-livesync/couchdb-config:/opt/couchdb/etc/local.d
      - ./config/livesync.ini:/opt/couchdb/etc/local.ini
```

同时完成三项调整：

1. 删除顶层 `volumes:` 中不再使用的 `couchdb-data`、`couchdb-config` 声明，保留 Caddy 数据卷。
2. 将 `couchdb`、`caddy`、`couchdb-init` 的镜像固定为经过验证的版本或 digest。
3. 保留 `couchdb-init`，由它完成认证、CORS、单节点和初始数据库配置。

### 2.5 启动与验证

```bash
cd /opt/obsidian-livesync/docker
docker compose --profile caddy up -d
docker compose ps
docker compose logs --tail=100 couchdb-init
docker compose logs --tail=50 caddy
docker compose images | tee DEPLOYED_IMAGES.txt
```

预期 CouchDB 健康、Caddy 运行、初始化容器以退出码 0 完成。继续验证：

```bash
cd /opt/obsidian-livesync/docker
. ./.env

curl -fsS -u "${COUCHDB_USER}:${COUCHDB_PASSWORD}" \
  http://127.0.0.1:5984/_up

curl -sS -o /dev/null -w '公网未认证状态：%{http_code}\n' \
  https://sync.example.com/
```

公网未认证请求返回 **401** 属于预期结果。再从外部网络确认 5984 不可访问，手机访问域名没有证书警告。

### 2.6 创建五库五账号

以下仅用于新部署。已有同名数据库或账号时先检查，不要直接覆盖。

```bash
cd /opt/obsidian-livesync/docker
. ./.env

COUCH='http://127.0.0.1:5984'
AUTH="${COUCHDB_USER}:${COUCHDB_PASSWORD}"
PASS_MAIN="$(openssl rand -hex 24)"
PASS_WORK="$(openssl rand -hex 24)"
PASS_PROJECTS="$(openssl rand -hex 24)"
PASS_ARCHIVE="$(openssl rand -hex 24)"
PASS_MEDIA="$(openssl rand -hex 24)"

create_vault() {
  local db="$1"
  local user="$2"
  local pass="$3"

  if ! curl -fsS -u "$AUTH" "$COUCH/$db" >/dev/null; then
    curl -fsS -u "$AUTH" -X PUT "$COUCH/$db" >/dev/null
  fi

  curl -fsS -u "$AUTH" \
    -X PUT "$COUCH/_users/org.couchdb.user:$user" \
    -H 'Content-Type: application/json' \
    -d "{\"_id\":\"org.couchdb.user:$user\",\"name\":\"$user\",\"type\":\"user\",\"roles\":[],\"password\":\"$pass\"}" \
    >/dev/null

  curl -fsS -u "$AUTH" \
    -X PUT "$COUCH/$db/_security" \
    -H 'Content-Type: application/json' \
    -d "{\"admins\":{\"names\":[],\"roles\":[]},\"members\":{\"names\":[\"$user\"],\"roles\":[]}}" \
    >/dev/null

  printf '%-22s %-18s %s\n' "$db" "$user" "$pass"
}

create_vault obsidian-main     sync-main     "$PASS_MAIN"
create_vault obsidian-work     sync-work     "$PASS_WORK"
create_vault obsidian-projects sync-projects "$PASS_PROJECTS"
create_vault obsidian-archive  sync-archive  "$PASS_ARCHIVE"
create_vault obsidian-media    sync-media    "$PASS_MEDIA"
```

立即把输出的五组账号密码保存到密码管理器，再清除当前 Shell 中的敏感变量：

```bash
unset COUCHDB_PASSWORD AUTH PASS_MAIN PASS_WORK PASS_PROJECTS PASS_ARCHIVE PASS_MEDIA
```

验证每个账号只能访问自己的数据库。Obsidian 和 Setup URI 中只使用同步账号，**绝不使用 `livesyncadmin`**。

## 3. 接入腾讯云 COS 备份

### 3.1 初始化 restic 仓库

restic 仓库口令独立于 COS 密钥和 CouchDB 凭据。口令丢失后无法解密备份，必须另存到密码管理器或离线介质。

```bash
sudo install -d -m 700 /etc/obsidian-backup
openssl rand -hex 32 | sudo tee /etc/obsidian-backup/password >/dev/null
sudo chmod 600 /etc/obsidian-backup/password
```

安全查看该口令并立即保存，不要在共享屏幕或日志中展示：

```bash
sudo cat /etc/obsidian-backup/password
```

创建 `/etc/obsidian-backup/restic.env`：

```dotenv
export AWS_ACCESS_KEY_ID='<腾讯云子账号 SecretId>'
export AWS_SECRET_ACCESS_KEY='<腾讯云子账号 SecretKey>'
export AWS_DEFAULT_REGION='ap-guangzhou'
export RESTIC_REPOSITORY='s3:https://cos.ap-guangzhou.myqcloud.com/<BucketName-APPID>/obsidian-livesync'
export RESTIC_PASSWORD_FILE='/etc/obsidian-backup/password'
```

`export` 必须保留，否则 restic 子进程可能读不到变量。`ap-guangzhou` 仅为示例，Endpoint 和地域变量必须一起替换；Bucket 完整名称采用 `<BucketName-APPID>` 格式。

```bash
sudo chmod 600 /etc/obsidian-backup/restic.env
sudo -i
source /etc/obsidian-backup/restic.env
restic -o s3.bucket-lookup=dns init
restic -o s3.bucket-lookup=dns snapshots
exit
```

`s3.bucket-lookup=dns` 用于腾讯云 COS 所需的 virtual-hosted-style 访问，不要省略。

### 3.2 停库后直接备份，不生成整库压缩包

备份流程如下：

```mermaid
sequenceDiagram
    participant Ops as 运维脚本
    participant DB as CouchDB
    participant R as restic
    participant COS as 腾讯云 COS

    Ops->>DB: 停止容器，确保数据目录不再写入
    Ops->>R: 直接读取数据目录、配置和部署文件
    R->>COS: 加密、去重并上传变化数据
    Ops->>DB: 重新启动，恢复同步
    Note over Ops,DB: 普通错误退出时，退出钩子尝试恢复原本在线的 CouchDB
```

**首次备份要安排维护窗口。** 如果实际数据接近 10GB，在 3Mbps 带宽下，仅传输的理论下限约为 7.4 小时，实际还受加密、读取、网络质量和 COS 响应影响。整个 `restic backup` 执行期间 CouchDB 都保持停止，公网同步会暂不可用。后续只上传去重后的变化数据，停库时间按首次实测日志评估。

**维护截止时间必须有明确来源。** 人工首次备份的窗口由管理员结合实测数据量批准后传入，不能用定时窗口常量替代；日常定时备份的窗口取部署 `.env` 的 `BACKUP_WINDOW_SEC`，由管理员结合实际增量、文件扫描与网络情况配置，**没有硬性最短下限**（10GB 在 3Mbps 下约 7.4 小时只是首次接近满容量全量传输的估算，不作为定时窗口依据）。缺少、非法、非正或已过期的窗口一律拒绝进入停库阶段。若已登记的异常备份丢失截止时间，监控不再抑制 CouchDB 故障告警，超过合法截止时间后正常触发紧急告警；系统不会自动强杀 `restic`，也不会擅自启动仍在被读取的 CouchDB。

以下是**人工维护窗口**的示例，保存为 `/opt/obsidian-sync-deploy/docker/backup-now.sh`。先暂停各端编辑，确认 CouchDB 在线、当前没有残留备份或其他维护任务，并在本次操作期间暂停其他维护入口。脚本在停库后记录数据和配置文件的相对路径、大小及 SHA-256，供恢复时核对。

备份源来自**两棵独立目录树**：数据根 `/var/lib/obsidian-livesync` 下的两个目录，工程根 `/opt/obsidian-sync-deploy` 下的五个文件，另有附加的 `Caddyfile`。不得为了凑齐来源而合并目录、使用符号链接或复制生产数据。`ops.sh backup` 内建同一份来源定义，并额外校验存在性、类型（目录／普通文件）、可读性以及**解析后的真实归属**（指向所属根目录之外的符号链接，包括中间目录，一律判不合格）；**预检任一项失败即拒绝，不会调用任何停库操作**。隔离恢复核验复用同一份来源定义，同样拒绝越出恢复根目录的链接。

```bash
#!/usr/bin/env bash
set -Eeuo pipefail

data_root=/var/lib/obsidian-livesync
project_root=/opt/obsidian-sync-deploy
cd "$project_root/docker"
source /etc/obsidian-backup/restic.env

sources=(
  "$data_root/couchdb-data" "$data_root/couchdb-config"
  "$project_root/docker/docker-compose.yml" "$project_root/docker/.env"
  "$project_root/docker/config/livesync.ini" "$project_root/DEPLOYED_COMMIT"
  "$project_root/docker/DEPLOYED_IMAGES.txt"
)
additional=("$project_root/docker/config/Caddyfile")
for src in "${sources[@]}" "${additional[@]}"; do
  [[ -e "$src" ]] || { printf '备份源缺失：%s\n' "$src" >&2; exit 1; }
  [[ -r "$src" ]] || { printf '备份源不可读：%s\n' "$src" >&2; exit 1; }
done
for dir in "${sources[@]:0:2}"; do
  [[ -d "$dir" ]] || { printf '备份源必须是目录：%s\n' "$dir" >&2; exit 1; }
done
for file in "${sources[@]:2}" "${additional[@]}"; do
  [[ -f "$file" ]] || { printf '备份源必须是普通文件：%s\n' "$file" >&2; exit 1; }
done
restic -o s3.bucket-lookup=dns cat config >/dev/null
docker compose ps --status running --services couchdb | grep -qx couchdb
manifest_dir=$(mktemp -d "$data_root/manifest.XXXXXX")
printf '本次静止文件清单：%s\n' "$manifest_dir"
trap 'docker compose start couchdb' EXIT
docker compose stop --timeout 60 couchdb
(
  cd "$data_root"
  find couchdb-data couchdb-config -type f -printf '%s\t%p\0' | LC_ALL=C sort -z > "$manifest_dir/sizes.nul"
  find couchdb-data couchdb-config -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum -- > "$manifest_dir/SHA256SUMS"
)
restic -o s3.bucket-lookup=dns backup --tag obsidian-livesync "${sources[@]}" "${additional[@]}"
docker compose start couchdb
trap - EXIT
```

在人工维护窗口执行一次：

```bash
sudo chown root:root /opt/obsidian-sync-deploy/docker/backup-now.sh
sudo chmod 700 /opt/obsidian-sync-deploy/docker/backup-now.sh
sudo /opt/obsidian-sync-deploy/docker/backup-now.sh
```

按 §2.5 核验带鉴权的 `/_up`，单独记录服务恢复结果。七项备份源齐全、停止期间的清单已生成且本次 `restic backup` 退出码为 `0` 时，在生产端加载同一套 restic 环境，用 `restic -o s3.bucket-lookup=dns snapshots '<本次 backup 输出的 ID>' --json` 核对唯一结果。在管理员维护记录中一并保存其完整 `id`（64 个十六进制字符）和本次清单目录，供 §3.3 清理和 §5.3 恢复时核对。退出码为 `3` 的尝试记为失败，继续保护上一次完整快照。

本示例依赖人工排他操作和退出钩子。若进程被强杀，应先等遗留的 `restic` 退出，再恢复原本在线的 CouchDB 并探活。每日低峰调度（建议 `03:20`）应在生产备份入口具备共享维护锁、残留任务检查和巡检恢复，并已手动完成一次完整备份、确认服务恢复后启用。禁止通过 COS 生命周期规则删除 restic 仓库内部对象。

### 3.3 保留历史并人工回收空间

保留策略起点：最近 **7 个日快照、4 个周快照、6 个月快照**。这不是保证落在 50GB 内的固定公式，应结合 COS 实际用量调整。

日常备份使用限定 Bucket 的子账号密钥。`prune` 会真正删除数据，应在受控维护环境中使用单独的管理凭据和同一仓库口令；管理密钥不长期保存在生产服务器上。

1. 在生产端暂停定时和手动备份（`sudo ./scripts/ops.sh pause-backup`），等在途备份完全退出，取得本次挂起输出的最近完整快照全 ID 与**本次挂起回执**。回执是单行 JSON，包含 `full_id`、`run_id`、`issued_at` 和脱敏自校验摘要，只证明签发时刻生产处于挂起态且该 ID 是当时最近的完整成功快照。核对目标仓库和近期恢复演练结果。若无法确认挂起状态、完整 ID 或未签发回执，停止本次清理。
2. 在受控维护环境加载管理凭据，核对同一仓库中确有该快照，再预演保留策略。

   ```bash
   source /secure/path/restic-admin.env
   restic -o s3.bucket-lookup=dns snapshots '<生产端挂起后提供的完整 ID>' --json
   restic -o s3.bucket-lookup=dns forget --dry-run --json \
     --keep-daily 7 --keep-weekly 4 --keep-monthly 6
   ```

3. 从预演的 `remove[].id` 中剔除受保护 ID，向管理员展示最终待删全 ID，逐项核对生产记录。人工确认后仅对最终列表执行 `restic -o s3.bucket-lookup=dns forget <待删全ID...>`。列表为空则跳过 `forget`。
4. 人工确认实际回收的影响后，执行 `restic -o s3.bucket-lookup=dns prune`，成功后执行 `restic -o s3.bucket-lookup=dns check`。两步都成功后再恢复生产备份。中途失败继续保持挂起，可从失败步骤重试。

使用仓库内的受控维护入口时，必须**成对**传入保护 ID 与本次回执：

```bash
scripts/prune-remote.sh --protect-snapshot '<本次挂起给出的完整 ID>' \
  --pause-receipt '<本次挂起回执>'        # 或 --pause-receipt-file <路径>
```

维护端独立解析并核验回执的格式、摘要、保护 ID 一致性与时效（默认 24 小时），任一不符即在**任何真实删除之前**拒绝；仅传入两个相同的旧 ID 无法通过核验。回执的时效与「此刻仍挂起」仍由管理员在两次人工确认时复核。

**时效在每个破坏性动作前重新核验**：预演前一次、第一次确认后 `forget` 前一次、第二次确认后 `prune` 前一次（待删集合为空、只执行 `prune/check` 时同样核验）。任一次核验失败立即终止后续操作；如果 `forget` 已完成而 `prune` 前回执失效，命令会明确报告已完成阶段并保持生产挂起，此时不得继续，须回到生产端重新取得本次挂起回执。回执中的 SHA-256 自校验摘要只用于发现复制或传输错误，不能证明签发者身份。

## 4. 接入 Obsidian 客户端

每台设备只需安装并启用 **Self-hosted LiveSync**，不需要开发插件，也不需要配置 COS。

### 4.1 第一台设备初始化

以下以主知识库为例，其他 Vault 替换为第 1.3 节对应的数据库、账号和独立 E2EE 配置。

1. 备份 Vault，包括 `.obsidian`。
2. 安装并启用 **Self-hosted LiveSync**。
3. 打开设置向导，选择 **I am setting this up for the first time**。
4. 选择 **Configure a remote manually**，远端类型选择 **CouchDB**。
5. 开启 **End-to-End Encryption**，按需开启 **Path Obfuscation** 和 **Property Encryption**。
6. 填写连接信息：

| 字段 | 填写值 |
| --- | --- |
| URI | `https://sync.example.com`，末尾不加 `:5984` |
| Username | `sync-main` |
| Password | `sync-main` 的密码 |
| Database name | `obsidian-main` |
| E2EE passphrase | 主知识库独立口令，不是同步账号密码 |

> **注意（1.0.53 非管理员首传兼容性提示）**：源码核查已确认，Self-hosted LiveSync `1.0.53` 执行下方第 7～8 步 `Restart and Initialise Server -> Overwrite Server` 时会调用 `db.destroy()` 删除重建远端数据库，而 CouchDB `3.5` 要求服务器管理员权限才能删除数据库，使用非管理员同步账号（如 `sync-main`）在此分支会报错中止。**严禁将 `livesyncadmin` 填入客户端绕过报错**；服务端预建空库场景下的免管理员首传步骤待环境实测验证后更新，验证完成前暂停按第 7～9 步执行非管理员首传。

7. 选择 **Create or connect to database and continue**，再选择 **Restart and Initialise Server**。
8. 只有确认当前 Vault 已备份、远端是待初始化的新库时，才确认 **Overwrite Server**。
9. 新库出现 `No Synchronisation Settings Found` 时，核对库名后选择 **Use this device's settings**。
10. 保持 Obsidian 打开，等首次上传结束，再测试创建、修改、重命名和删除。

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
- [ ] 权限复核 `python3 tests/check_site.py --acl` 的库映射来自受控部署映射来源（`docker/.env` 中的 `VAULT_MAPPINGS`，必要时用 `DEPLOY_ENV_FILE` 指向），无需导出整份 `.env`；它与 `ops.sh compact` 共用同一套读取与冲突判断（`opslib.deploy.load_effective_mappings()`），进程环境没有 `VAULT_MAPPINGS` 时正常使用部署配置，环境映射与实际部署不一致时在**询问口令与发出任何请求之前**返回 2。`docker/.env` 为 `root:root 0600`，独立管理员终端须具备实际读取该文件的权限（不得为此放宽权限）；
- [ ] 管理员就绪核验 `python3 tests/check_site.py --admin-session` 通过（只读受控来源的 `COUCHDB_USER`，用标准库严格解析 `/_session`，要求预期管理员身份与同一 `userCtx.roles` 中的 `_admin`）；容器 `healthcheck` 只是容器内 POSIX shell 结构化预检，**不得单独作为管理员就绪验收依据**；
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

至少每季度演练一次。默认用 §3.2 生产记录中的最近完整快照全 ID。人工指定历史快照时也应核对全 ID。先估算还原大小并查看目标分区余量。

```bash
sudo -i
source /etc/obsidian-backup/restic.env

SNAPSHOT_ID='<已核对的 64 字符完整快照 ID>'
restic -o s3.bucket-lookup=dns stats "$SNAPSHOT_ID" --mode restore-size
df -h /var/lib/obsidian-livesync
```

可用空间至少达到预计还原大小加 5 GiB 后，在同一终端还原至独立目录。

```bash
RESTORE_DIR="$(mktemp -d /var/lib/obsidian-livesync/restore.XXXXXX)"
restic -o s3.bucket-lookup=dns restore "$SNAPSHOT_ID" --target "$RESTORE_DIR"
printf '恢复目录：%s\n' "$RESTORE_DIR"
```

restic 会在目标目录下保留原绝对路径结构。直接目录备份恢复后，保持**两棵独立的目录树**（数据根与工程根），主要文件位于：

```text
$RESTORE_DIR/var/lib/obsidian-livesync/couchdb-data
$RESTORE_DIR/var/lib/obsidian-livesync/couchdb-config
$RESTORE_DIR/opt/obsidian-sync-deploy/DEPLOYED_COMMIT
$RESTORE_DIR/opt/obsidian-sync-deploy/docker/docker-compose.yml
$RESTORE_DIR/opt/obsidian-sync-deploy/docker/.env
$RESTORE_DIR/opt/obsidian-sync-deploy/docker/config/livesync.ini
$RESTORE_DIR/opt/obsidian-sync-deploy/docker/DEPLOYED_IMAGES.txt
$RESTORE_DIR/opt/obsidian-sync-deploy/docker/config/Caddyfile   # 附加来源
```

以上前七项为必备来源，`Caddyfile` 为附加来源。任何指向 `$RESTORE_DIR` 之外的符号链接（含中间目录）都不得用于凑齐来源，核验会直接判不合格。

随后：

1. 启动验证实例前核对上述七项来源齐全。使用 §3.2 的手工清单时，先进入恢复树内的 `var/lib/obsidian-livesync`，按相同的 `find … -printf` 和排序方式重新列出文件大小及相对路径，与该快照的 `sizes.nul` 逐字节比较，再执行 `sha256sum --check '<该快照清单目录>/SHA256SUMS'`。任一差异即判失败。显式抽验无清单的旧快照时，单列“文件基线未核验”与引擎可读性结果。
2. 按恢复出的 `DEPLOYED_IMAGES.txt` 选用固定 CouchDB 镜像，仅挂载恢复目录中的数据和配置，启动**无公网端口**的验证实例。逐库确认引擎可读、`_security` 符合预期，再在隔离测试 Vault 中抽样打开已知笔记和附件。
3. 验证完成后核验本次容器 ID、标签和实际挂载，移除后再次确认容器已消失。清理尚未确认时保留维护任务和恢复目录，巡检获锁后按同一目标重试。恢复副本继续按敏感数据保护。
4. 只有明确要让恢复副本成为新远端时，才安排生产切换。先保存各设备较新的本地工作，再按 LiveSync 要求逐台 Reset/Fetch。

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

## 5.5 生产处理器命令（离线验证，待实机验证）

本工程的 `scripts/ops.sh` 已接入 15 个默认命令处理器：`deploy`、`rotate-password`、`start`、`stop`、`restart`、`backup`、`scheduled-backup`、`enable-backup-schedule`、`pause-backup`、`resume-backup`、`test-alert`、`collect`、`compact`、`restore-verify`、`restore-drill`。L1 只读命令 `status`、`logs` 保持只读。

L3 命令由管理员在交互终端用 `sudo ./scripts/ops.sh ...` 执行，进程必须具备 root 权限。部署先校验环境、实际挂载路径及目录属主，再检查版本记录和维护状态。数据根使用 `root:5984 0750`，凭据及状态目录使用 `0700`。看板与 CouchDB 数据、配置、状态、日志和凭据使用各自的目录。部署拒绝路径重叠、符号链接及祖先路径别名。`docker/config/livesync.ini` 和 `docker/scripts/couchdb-init.sh` 须在部署前就位，并通过路径、文件类型、可读性和权限核验。镜像入口调整后，可写的 `livesync.ini` 可以由 UID `5984` 拥有。初始化脚本须由 root 保护。首次建仓需明确使用 `deploy --init-backup-repo`，且 restic 须确认目标仓库不存在。CouchDB 管理员会话通过后才运行初始化容器，随后用每个 Vault 的成员账号核对本库及跨库授权。首次凭据和轮换成功的凭据从 `/etc/obsidian-backup/initial-vault-passwords.txt` 私下转交密码管理器，确认保存后按流程移除交付文件。改密后若成员会话暂时无法核验，命令保留 `initial-vault-passwords.pending` 内的候选。待会话可核验后在管理员终端重试。候选已生效时重试只完成交付；候选明确未生效时才可生成新值。交付给客户端的值以正式交付文件为准。

人工备份带上当次批准的正数窗口分钟。例如 `sudo ./scripts/ops.sh backup --window-minutes <分钟> --confirm-action backup --confirm-scope all-vaults`。窗口缺失、非正、非法或在实际发送停库命令前已经到期时拒绝，含看板发布耗尽剩余窗口的情况。如果人工停机意图仍在而容器已经运行，手动及定时备份均拒绝。合法的人工停机期间可备份，结束后维持停机。若停库失败，备份记录保留停止命令的退出码。容器状态暂时不可查询时保留维护任务。若确认容器仍运行，须等鉴权 `/_up` 返回 `200` 才能完成同一次任务的收尾。停库期间同步中断。上传进程退出状态不确定时保持停库和维护记录，待进程释放继承锁后由巡检接管；SQLite 收尾失败时保留已确认的完整快照，巡检重试同一次收尾而无须重新上传。巡检、通知和看板按实际 CouchDB 观测时段判定故障。备份恢复以鉴权 `/_up` 返回 `200` 的实际查询时段为依据。看板保留原样本，成功探活明确晚于停库观测时显示已确认恢复。两次观测的顺序无法确认时显示待采样。较新的探活失败仍触发故障告警，即使维护窗口在故障之后才关闭。

- **自动恢复验证**使用 `sudo ./scripts/ops.sh restore-verify`，验证最近完整快照的 SHA-256 清单和恢复库 ACL。实例使用 `--network none`，无发布端口。显式指定无本地清单的旧快照时，文件基线单列未核验。
- **人工抽验**使用 `sudo ./scripts/ops.sh restore-drill --snapshot <64位全ID>`。默认在 `127.0.0.1` 分配动态端口，原显式选项 `--publish 127.0.0.1::5984` 仍可用。命令确认端口就绪后显示入口并持锁等待，远程操作者通过已授权的 SSH 隧道进入。用隔离桌面 Vault 与对应成员账号抽查笔记及附件，按回车结束，Ctrl-C 或输入结束视为取消。仅摘要和固定镜像均匹配的隔离副本可复用。在线生产库的压缩状态未知或仍在压缩时，演练拒绝启动。命令按 Docker 完整 ID、名称、任务标签和实际挂载核验归属。身份不一致时保留任务和恢复树，等待巡检复核。
- **全停与恢复**使用 `sudo ./scripts/ops.sh stop --all --confirm-action stop --confirm-scope all-services`。恢复时使用 `sudo ./scripts/ops.sh start --all --confirm-action start --confirm-scope all-services`，或用同范围的 `restart --all`。命令核对本机鉴权 `/_up` 返回 `200`、同步根路径和看板匿名访问各返回 `401`，通过后关闭当次维护窗口。普通 `start` 或 `restart` 同样核验看板鉴权，其启停作用域仅包含 CouchDB。
