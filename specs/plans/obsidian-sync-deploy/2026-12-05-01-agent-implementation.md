# Obsidian 同步部署执行计划 01 · 模型实施与自动验证

> **给协作 Agent**　执行计划获批后使用 `superpowers:subagent-driven-development` 或 `superpowers:executing-plans` 逐项执行，按实测结果勾选。

**目标**　交付可拷贝部署的工程，自动完成同步、备份、巡检、告警及受控运维的实现与可重复验证。

**架构**　Compose 承载 CouchDB、一次性初始化和 Caddy。宿主机以 Bash 转发到 Python 标准库，维护锁协调停库及磁盘操作，SQLite 供备份、监控和静态看板共享。生产端 Agent 通过受限账号操作。

**技术栈**　Ubuntu/Debian、Docker Compose v2、CouchDB 3.5.1、Caddy 2、restic/S3、Python 3、SQLite、cron、飞书 Webhook v2。

**版本与状态**　v1.7，2026-12-16 记录 Gate 0 四项通过，按负责人要求保留隔离环境运行。原 v1.6 于同日同步挂载隔离、备份截止复核与告警状态的回归修复。原 v1.5 于 2026-12-15 补充备份异常收尾、恢复归属、部署与静态发布的离线实现。原 v1.4 于 2026-12-14 同步离线缺陷专项收尾修复（主机采样时间来源、迁移原子性、维护区间记录与查询、定时窗口取消 8 小时下限、清理回执逐动作复核、映射冲突唯一判断、管理员会话核验、A2 的部署管理员核验顺序对齐，以及本轮 A5 的人工停机窗口归属调用约束）。本执行计划已由项目负责人批准实施（v1.1 为批准时的版本，v1.2～v1.4 为复评同步修订，未改变已批准的实施范围）；2026-12-15 已完成 D1–D6 离线开发，15 个生产 CLI 处理器已接通默认分派。离线回归使用临时 SQLite、合成配置及进程／HTTP 替身。生产部署、跨设备及外部服务验收仍待完成。验收基线为[需求 v1.4](../../2026-12-04-obsidian-sync-deploy-requirements.md)。设计 v1.2 曾获正式批准，v1.3、v1.4 为两轮复评同步修订，[设计 v1.5](../../2026-12-04-obsidian-sync-deploy-design.md) 补录本次实测。交接顺序见[路线图](README.md)和[人工操作计划](2026-12-05-02-human-operations.md)。

## 全局约束

- 4 核、4GB、40GB SSD（约 30GB 可用）、3Mbps、300GB/月；在线总量 ≤ 10GB，私有 COS 50GB，云侧实际用量 ≥ 40GB 告警。
- 1～5 个 Vault，一库一非管理员账号一套 E2EE。客户端仅使用官方 Self-hosted LiveSync 1.0.53。E2EE 口令、Setup URI 和恢复码由用户在设备上保管。
- 生产 5984 只绑 `127.0.0.1`，公网业务端口 80/443，22 限制管理来源。仅 CouchDB 与 Caddy 常驻；宿主机 cron 瞬时运行，所有容器均禁止挂载 Docker socket。
- 上游配置固定提交 `cb2acdd882c252d8308f8f14b73073b3ff7bed2e`。交付 Compose 固定已验证的版本及 digest；本机模拟用合成数据，验证过程不读取已有密钥文件。运行态工具在目标上按授权从受限配置取值，stdout、错误与测试回执都须脱敏。
- 受控云资源、SSH、容器启停、数据库写入和 cron 安装限 H0/H3 明确授权的目标与范围。生产 L2 每次先报告影响并取得本次批准，L3 由人工执行。GC V3、清理或覆盖恢复沿用人工确认。每个任务以一次本地检查或交接为边界，不自动提交 Git。
- 下列示例命令默认在仓库根目录执行。实际执行进度以各阶段勾选及实测证据为准。

---

## 文件职责与共用接口

| 路径 | 主要责任及使用方 |
| --- | --- |
| `tests/gate0_admin.py` | A0 给操作者的一次性隔离建号和脱敏对照入口；仅限回环测试目标 |
| `docker/docker-compose.yml`、`docker/.env.example`、`docker/config/livesync.ini`、`docker/config/Caddyfile`、`docker/scripts/couchdb-init.sh` | A2 固定服务、认证/CORS、五字段访问日志、看板与配置模板。初始化容器只负责服务层，业务库交给宿主机幂等初始化 |
| `scripts/opslib/deploy.py`、`scripts/opslib/state.py`、`scripts/opslib/schema.sql` | A2 主机预检、固定版本部署、多库映射与 ACL、SQLite 事务、进程间锁 |
| `scripts/opslib/storage.py`、`scripts/prune-remote.sh` | A3 文件清单、备份/恢复、串行压缩与人工回收 |
| `scripts/opslib/monitor.py` | A4 采集、脱敏报表、原子发布、飞书通知；供 A3 调用同一发布逻辑 |
| `scripts/ops.sh`、`scripts/ops_engine.py`、`scripts/ops-agent-exec.sh`、`skills/obsidian-sync-ops/SKILL.md` | A5 分派、账号权限、cron 与 Agent 操作说明 |
| `tests/test_state.py`、`tests/test_deploy.py`、`tests/test_storage.py`、`tests/test_monitor.py`、`tests/test_cli.py` | 对应模块用标准库 unittest，以临时目录、SQLite 及替身命令作红绿验证 |
| `tests/check_site.py`、`docs/obsidian-livesync-guide.md` | A6 封装可复用的真实站点核验，A1/A6/A7 在取得证据后更新手册。运行时 `DEPLOYED_COMMIT`、`docker/DEPLOYED_IMAGES.txt`、真实 `.env` 均不作为仓库样例 |

命令和 schema 使用设计 §3.2、§4.4 的名称。模块间统一 `open_state(path: Path) -> sqlite3.Connection`、`maintenance_lock(path: Path)`（上下文内返回整数 fd）。命令行成功返回 0，参数错误返回 2，未获锁或核验失败返回非零。L1 只读查询已发布状态。实现代码中的模块从 `opslib` 导入，测试环境设 `PYTHONPATH=scripts`。

## A0　准备 Gate 0 隔离入口

**实测**　Docker 29.1.3、Compose v2.40.3。隔离入口通过 SSH 回环隧道访问，匿名 `GET /` 返回 401，三个 Origin 的预检均返回 204 并通过响应头校验。测试主机上的启动器只将镜像引用替换为已核对摘要的腾讯云镜像，仍调用同一 `init` / `verify`。

**依赖与交接**　H0 提供测试目标和许可范围。A0 交付固定镜像、隔离地址、一次性管理员入口和计数器。H1 在私有终端完成涉及测试凭据的初始化。开发者提供自动化，用户只需保管凭据、操作两套客户端。

- [x] 核对 Docker 与 Compose 版本，先检查测试容器名、回环端口和目录是否占用。使用单独 Docker 网络、临时目录及可丢弃的数据卷；若同名资源已存在，换用独立测试项目，不停已有服务。选择 CouchDB 3.5.1；随后 A2 使用相同的 CouchDB digest。以下演示在**授权的隔离主机**上解析实际镜像引用。

```bash
docker pull couchdb:3.5.1
docker image inspect --format '{{index .RepoDigests 0}}' couchdb:3.5.1
```

- [x] 在测试 `livesync.ini` 配置 `[couchdb] single_node=true`、`[log] level=warning`。按固定上游初始化脚本在 `[chttpd]` 和 `[httpd]` 开启 `enable_cors`，在 `[chttpd]` 和 `[chttpd_auth]` 开启 `require_valid_user`。保留 `[cors] credentials=true` 和上游三个 origins。CouchDB 只在测试网络可达。客户端均经临时代理连接（本机默认 `127.0.0.1:15984`，跨设备用已授权的测试 TLS 或回环隧道）。`init` 向此入口分别用 `app://obsidian.md`、`capacitor://localhost`、`http://localhost` 发匿名 `OPTIONS /obsidian-gate0/_bulk_docs`，请求方法声明为 POST，请求头声明为 authorization、content-type。须收到 204、与请求相符的允许源/方法/头和 `Access-Control-Allow-Credentials: true`，另验匿名 `GET /` 返回 401。
- [x] 临时代理沿用设计 §4.1 的日志字段过滤，只在**访问日志**细分测试库的写入类别。库根（含尾斜线或查询串）保留为 `/obsidian-gate0`，普通文档路径统一记为 `/obsidian-gate0/`，批量写入端点记为 `/obsidian-gate0/_bulk_docs`。核验结束标记保留为 `/_up`，首段含百分号编码的可疑路径记为 `%`，其余路径归为空串。原请求照常转发。

```caddyfile
request>uri regexp "^(?:(/obsidian-gate0)(?:(/_bulk_docs)/?|(/)[^_/?][^?]*|/?)(?:[?].*)?|(/_up)(?:[?].*)?|/[^/?]*(%)[^/?]*(?:[/?].*)?|.*)$" "${1}${2}${3}${4}${5}"
```

- [x] 交付 `python3 tests/gate0_admin.py init` 和 `python3 tests/gate0_admin.py verify`，均由 H1 在可读取测试代理脱敏日志的受控测试主机运行。测试凭据通过 `getpass.getpass` 本机输入。测试 CouchDB 需要管理员引导口令时由该入口提供启动参数并等候就绪。关闭命令和响应正文回显，使用 stdlib `urllib.request` 请求回环入口。临时基线和游标保存在本次试验的私有目录。

| 阶段 | 请求与数据 | 通过条件 |
| --- | --- | --- |
| 初始化 | `GET /_up`，分别 GET 目标库和 `/_users/org.couchdb.user:sync-gate0` | 鉴权探活 200；目标库及账号均为 404，其他响应中止 |
| 建立隔离映射 | `PUT /obsidian-gate0`，PUT 用户文档（name、type=user、roles=[]、交互输入的临时 password），`PUT /obsidian-gate0/_security` 写设计 §4.5 的 ACL | 每步 2xx，成员 `/_session` 的 name 为 `sync-gate0`、roles 为空。管理员回读完整 ACL 与期望值相等，首次空库 `doc_count=0`。确认初始化请求已记入日志，`init` 自动记录日志文件标识、末尾偏移与开始时间后提示 H1 接入 |
| 首台上传结束，第二台尚未接入 | H1 在本机启动 `verify`。程序读取当前 `GET /obsidian-gate0` 的 `doc_count`，读取从初始游标至此的脱敏访问记录，再等待 H1 完成第二端拉取及双向修改 | 文档数超过接入前基线，首段有成功的数据写入请求。若需另测服务端预置版本记录，在新一轮隔离试验以预置后的计数及日志位置为基线 |
| 两端验证完成 | H1 回到同一 `verify` 按回车。程序自动读至窗口末尾，对整个窗口统计库根 DELETE，以管理员身份回读并比较完整 ACL | 任意状态码的库级 DELETE 均计入，次数须为 0。前后 ACL 按 JSON 结构比较相等。日志截断、无法衔接的轮转、读取或解析失败记“未验证” |

- [x] 用合成记录验证首段写入识别。只有登录、`PUT /<db>/_local/…`、`POST /<db>/_revs_diff` 或失败的数据请求时，结果应为假。成功的整库 POST 建文档、普通文档 PUT 或批量文档 POST 应被识别。另测带尾斜线及查询串的库根 DELETE 返回 403 仍使全窗断言失败。核对日志和回执均不含测试文档 ID、查询串、头或正文。

```python
def saw_data_write(records: list) -> bool:
    data_writes = {("POST", "/obsidian-gate0"), ("PUT", "/obsidian-gate0/"),
                   ("POST", "/obsidian-gate0/_bulk_docs")}
    return any(200 <= row["status"] < 300
               and (row["request"]["method"], row["request"]["uri"]) in data_writes
               for row in records)
```

## A1　核验首传兼容性并固化客户端步骤

- [x] 对照 H1 的客户端观察和 `verify` 脱敏回执，逐项填写[设计 §4.5](../../2026-12-04-obsidian-sync-deploy-design.md)。首传文档增量及写入记录只佐证服务端收到数据。断言 1 还须 H1 确认原为空白的第二端经 Setup URI 拉取后能打开指定笔记和附件，并且两端各自的修改都在对端出现。实测按钮顺序另见手册 §4。回执包含版本与连接路径确认、上述客户端结果、两端仅用成员账号、首段文档增量及写入结果、全窗库级 DELETE 次数、完整 ACL 比较及程序记录的时段。逐项标明通过、失败或未验证。
- [x] 四项断言均有证据并通过后，按实测顺序更新[手册 §4.1～4.2](../../../docs/obsidian-livesync-guide.md)。本次空库未预置版本文档，启用插件内的「启用 LiveSync」并普通重启后，手动 `Sync now` 首传成功。缺少成功证据时继续用隔离测试库定位，停止 A2 的正式接入路径及后续放行。
- [x] 将脱敏回执交给负责人，产出 A2 可引用的实测基线。首传 `doc_count` 从 0 增至 6，全窗共 400 条记录，库级 `DELETE` 为 0，完整 `_security` 前后一致。
- [ ] **清理另行确认。** 负责人要求本次临时环境继续运行。待另行确认目标和影响后，仅清理获准的试验资源并核实测试端口已释放。

## A2　同步服务、多库初始化与共享状态

**输入与交付**　使用 A1 结果和手册 §2。向 A3/A4 交付初始化后的 SQLite 和锁接口，向 A5 交付可由管理员入口调用的部署行为。只使用一次性合成配置测试。

### A2.1　固定服务、生成看板路由与校验部署模板

- [ ] 从固定上游提交的 `docker/docker-compose.yml`、`docker/config/livesync.ini`、`docker/scripts/couchdb-init.sh` 提取已批准配置。Compose 只保留 `couchdb`、`couchdb-init`、`caddy` 及 Caddy 证书卷。删除 init 中上游自动建立默认业务库的步骤。选择明确的镜像补丁标签，分别 pull 并 inspect 得到 digest，再用 `docker run --rm` 验证版本和能力，将实际通过的引用写入 Compose。初始化镜像须含脚本所用 shell/curl，Caddy 须支持设计中的日志过滤字段。
- [ ] 初始化容器经管理员鉴权读取 `GET /_cluster_setup`。返回 `single_node_enabled` 时跳过建节点。若宿主机 `deploy` 在本次启动前确认目标数据目录为空，可给一次性 init 传入本次建节点许可，对尚未就绪的新实例执行一次 `enable_single_node` 后复查期望状态。既有实例出现意外拓扑、读取失败或初始化返回非 2xx 时，保留现场并返回非零。每次仍逐项校验认证、挑战头、CORS 和大小限制，配置失败即退出。在固定 3.5.1 镜像上连续运行两次初始化，均须退出 0，第二次不再发建节点请求。[CouchDB 3.5 API 状态定义](https://docs.couchdb.org/en/stable/api/server/common.html#cluster-setup)
- [ ] CouchDB 使用 `127.0.0.1:5984:5984` 映射，绑定数据、配置及可写 local.ini；healthcheck 用容器内已证明存在的 curl 与 POSIX shell 查询 `/_session`、确认管理员身份与 `_admin`（Compose 引用容器变量时用 `$$`）。该 healthcheck 只是**容器内的结构化预检**，不得单独作为管理员就绪验收依据；管理员就绪的权威核验在宿主机侧（`opslib.deploy.admin_session_ok()` 严格解析 JSON，见设计 §4.1.1 职责划分）。init 等待 CouchDB 健康**并且**等待宿主机严格核验通过后才允许启动（顺序见 A2.3）；Caddy 挂载 `dashboard:/srv/www/ops-status:ro` 对应的宿主机目录及持久证书卷，共用内部服务名 `couchdb:5984`，不依赖 CouchDB 持续在线。各容器日志 `max-size=10m, max-file=3`。
- [ ] 把设计 §4.1 的 Caddyfile 配置块写入 `docker/config/Caddyfile` 模板。在 `deploy.py` 中先校验 1～5 组映射及保留路径，再用下面函数生成只读挂载的运行文件。`docker/.env.example` 列出 `COUCHDB_USER`、`COUCHDB_PASSWORD`、`COUCHDB_DOMAIN`、`ACME_EMAIL`、`DASHBOARD_USER`、`DASHBOARD_PASSWORD_HASH`、`VAULT_MAPPINGS` 及飞书通知配置。提供可直接复制的单库试点与五库 JSON 数组示例（键 `db_name`、`user_name`），仅启用实际选定的一组配置。模板说明 H2 如何用固定镜像内置的 `caddy hash-password` 在私有终端交互输入口令、用单引号包住输出的 bcrypt 摘要。真实部署拒绝占位值、摘要不完整的 bcrypt、非法和重复名称。Compose 按服务最少注入环境，禁止将整个 .env 挂入容器。

```python
import re

def render_caddy(template: str, names: list) -> str:
    if not names or template.count("<VAULT_ALT>") != 1:
        raise ValueError("库名或模板标记无效")
    return template.replace("<VAULT_ALT>", "|".join(re.escape(name) for name in names))
```

- [ ] 在 `tests/test_deploy.py` 先为 `notes`、`notes-work`、`a+b` 及未知 `notes-old` 写分类测试。运行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_deploy.py' -v`，观察初次失败，加入渲染、校验及下节函数后重跑到 `OK`。运行 `docker compose --env-file docker/.env.example -f docker/docker-compose.yml config -q`；用经验证的 Caddy 镜像执行 `caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`，载入合成、非空的环境及渲染结果，预期两项返回 0。相同模板在 A6 通过实际请求检验。
- [ ] 扩展 `.gitignore`，覆盖生产 `docker/.env`、运行时版本记录和 Python 缓存，保留 `docker/.env.example`。部署脚本从交付的可追溯源版本取得 `DEPLOYED_COMMIT`，从实际容器使用的镜像生成 `docker/DEPLOYED_IMAGES.txt`。两项均纳入部署备份；发布包仅携带已核验的源版本和固定镜像配置。静态测试只用临时目录和合成凭据。

### A2.2　幂等初始化与持久状态

- [ ] 将以下测试放进 `tests/test_deploy.py`。首次运行应缺少 `provision_action`。在 `scripts/opslib/deploy.py` 加入其实现；分别模拟查询超时、角色多一项和重复运行，断言不会发出账号密码或 ACL 写请求。

```python
import unittest
from opslib.deploy import provision_action

class ProvisionTests(unittest.TestCase):
    def test_three_states(self):
        self.assertEqual(provision_action(404, 404), "create")
        self.assertEqual(provision_action(200, 200), "verify")
        for db_code, user_code in [(200, 404), (404, 200), (503, 404)]:
            with self.assertRaises(ValueError):
                provision_action(db_code, user_code)
```

```python
def provision_action(db_code: int, user_code: int) -> str:
    if (db_code, user_code) == (404, 404):
        return "create"
    if (db_code, user_code) == (200, 200):
        return "verify"
    raise ValueError("库或用户状态不一致，保留现场")
```

- [ ] 用两个独立 GET 结果调用该函数。新库新号按 A1 的版本初始化要求创建，初始密码经 `secrets.token_urlsafe(32)` 生成，在新账号写入前，先将待交付条目可靠写入 root:root `0600` 的一次性文件；重试时保留未领取条目，部分成功停止并提示管理员核对。已存在时比对设计 §4.1 五项 ACL/角色及管理员重名条件。先预检所有映射，再进行写入；保存凭据和管理 API 响应时禁止打印秘密。
- [ ] `deploy` 创建宿主机路径，模式与属主逐项按设计 §2.2，数据父目录为 `root:5984 0750`。在启动或更新服务、建库和安装 cron 之前，校验 `/etc/obsidian-backup/` 为 root:root `0700`，`restic.env` 和 `password` 为 root:root `0600`、可读且非空，执行 `restic -o s3.bucket-lookup=dns cat config` 并只记录成功或错误类别。普通 `deploy` 验仓失败即退出。
- [ ] `deploy --init-backup-repo` 仅供 H3 管理员对已在 COS 核对桶名、确认全新且为空的专用前缀执行。程序仅在查明目标仓库缺失时用同一配置调用一次 `restic -o s3.bucket-lookup=dns init`，成功后仍须通过 `cat config`。已有仓库可正常打开则跳过初始化。错口令、网络、拒绝访问及无法区分失败原因时退出。对能区分“仓库缺失”的 restic（0.17.0 起，退出码 10）测试此分支。旧版本若只能返回通用错误，由管理员核对空前缀后按手册显式初始化，再运行普通部署。[restic 脚本与退出码](https://restic.readthedocs.io/en/stable/075_scripting.html#checking-if-a-repository-is-already-initialized)
- [ ] 在隔离仓库覆盖新空仓、已有仓、错口令、网络失败和宽松文件权限，断言仅显式新仓路径调用 `init`，预检失败时容器、账号与 cron 均无变化。将成员身份及授权的只读核验写在 `deploy.py`，供 H3 部署和 A6 本机核验入口共同调用。全部映射初始化就绪后，管理员部署进程可复用本批刚生成的同步凭据检查所有已启用库，旧账号凭据可由管理员在私有终端输入。凭据只用于本机核验，交接只给成功/拒绝计数。重复部署验证原密码可用、ACL 保持原值；人为多添一项时拒绝放行。
- [ ] 将设计 §3.2 唯一 SQL 代码块复制为 `scripts/opslib/schema.sql`，在 `maintenance_state` 增加可空整数 `job_pid` 供状态回执标记启动进程；锁及原运行状态决定自愈。以下实现放入 `state.py`。生产数据库和锁位于仅 root 可写的 state 目录。只读 status 不调用初始化函数。

```python
import fcntl
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

def open_state(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(Path(__file__).with_name("schema.sql").read_text())
        with conn:
            conn.execute("INSERT OR IGNORE INTO maintenance_state(id,updated_at) VALUES(1,0)")
        return conn
    except Exception:
        conn.close()
        raise

@contextmanager
def maintenance_lock(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)
```

- [ ] 在 `tests/test_state.py` 用临时数据库运行下面测试；首次导入或建表失败，再次执行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_state.py' -v` 应为 `OK`。维护锁文件固定复用；仅关闭文件描述符，自愈验证见 A3 与 A6。

```python
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from opslib.state import maintenance_lock, open_state

class StateTests(unittest.TestCase):
    def test_durability_and_exclusion(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = open_state(base / "ops.db")
            try:
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT stop_mode FROM maintenance_state").fetchone()[0], "none")
            finally:
                db.close()
            lock = base / "maintenance.lock"
            with maintenance_lock(lock), self.assertRaises(BlockingIOError):
                with maintenance_lock(lock):
                    self.fail("第二次加锁成功")
```

### A2.3　部署编排顺序与管理员就绪门禁（后续生产接线的验收条件）

**现状**　`opslib.deploy.admin_session_ok()` 与 `tests/check_site.py --admin-session` 已存在并通过离线合成响应验证；`deploy` 默认处理器已按本节顺序接入（D1–D6 离线开发），仍只经离线合成响应验证，不代表真实主机已验收。

- [ ] `deploy` 编排必须按以下顺序执行，不得调换或合并：
  1. 启动 CouchDB，**暂不启动初始化容器**；
  2. 等待基础健康检查通过；
  3. 宿主机用标准库严格解析 `/_session`，核验预期管理员用户名与**同一 `userCtx`** 中的 `_admin` 角色（`opslib.deploy.admin_session_ok()`）；
  4. 严格核验通过后**才允许启动** `couchdb-init`；
  5. 初始化成功后才进行业务库、账号与 ACL 的初始化或核验；
  6. 输出脱敏部署回执。
- [ ] 管理员严格核验失败时的行为：不启动 `couchdb-init`、不创建业务库或账号、不写入 ACL、不继续报告部署成功，仅返回脱敏错误（不回显口令与响应正文）。容器 `healthy` **不能单独放行初始化**。人工复核命令 `python3 tests/check_site.py --admin-session` 只是复核手段，不得替代该内部门禁；也**不要在 CouchDB 尚未启动时**执行会话检查。
- [ ] 后续接线的验收条件（用假 runner 与合成响应验证，不连接真实服务）：
  - 管理员严格核验失败时，初始化、建库、账号与 ACL 写入的调用次数**均为零**；
  - 成功时验证实际调用顺序与上面六步一致；
  - 容器 healthcheck 通过但宿主机严格核验失败时，初始化仍不得启动；
  - 核验失败的回执只含脱敏错误类别，不含口令、响应正文与凭据文件内容。

## A3　宿主机维护、备份与隔离恢复

**输入与交付**　依赖 A2 的 `scripts/opslib/state.py`（`open_state(path: Path)` 返回已初始化的 SQLite 连接，`maintenance_lock(path: Path)` 在上下文内返回持锁文件描述符）。创建 `scripts/opslib/storage.py`、`tests/test_storage.py` 和仅供人工维护端使用的 `scripts/prune-remote.sh`。通过 `scripts/ops_engine.py` 接入 `backup`、`compact 库名|all`、`restore-verify [--snapshot ID]`、`pause-backup`、`resume-backup` 和 `enable-backup-schedule`。供五分钟巡检读取的是设计 §3.2 的 `maintenance_state`、`backup_runs`、`system_kv`。生产主机上的实际调用遵循人工计划 H3–H5。

### A3.1　备份前检查与中断恢复

- [ ] 在 `tests/test_storage.py` 建立物理文件夹具和同库残留记录的反例。所有示例均从仓库根目录运行。

```python
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from opslib import storage


class BackupTests(unittest.TestCase):
    def test_residual_backup_preserves_original_state(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE maintenance_state (id, active_job, job_prev_couchdb_up)")
        db.execute("INSERT INTO maintenance_state VALUES (1, 'backup', 1)")
        with self.assertRaises(RuntimeError):
            storage.require_idle(db)
        self.assertEqual(db.execute("SELECT * FROM maintenance_state").fetchone(), (1, "backup", 1))

    def test_manifest_changes_after_same_size_edit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("couchdb-data", "couchdb-config"):
                (root / name).mkdir()
            file = root / "couchdb-data" / "sample.couch"
            file.write_bytes(b"ab")
            before = storage.manifest(root)
            file.write_bytes(b"cd")
            self.assertNotEqual(storage.manifest(root), before)
```

- [ ] 运行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_storage.py' -v`。首次预期为导入失败或缺少目标函数。
- [ ] 在 `scripts/opslib/storage.py` 加入以下逻辑。接受新维护命令时先获锁并调用 `require_idle`。状态缺失或发现残留则拒绝新操作，保留原记录。任务自己的 `finally` 和已获锁的 `collect` 按下文处理原任务。清单按共同父目录的相对路径分块读取，遍历或读取失败进入恢复流程。

```python
import hashlib
import os
import sqlite3
from pathlib import Path


def require_idle(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT active_job FROM maintenance_state WHERE id=1").fetchone()
    if row is None or row[0] != "none":
        raise RuntimeError("维护记录待处置")


def manifest(root: Path) -> dict:
    files = {}
    def raise_walk_error(error):
        raise error
    for directory in ("couchdb-data", "couchdb-config"):
        for folder, _, names in os.walk(root / directory, onerror=raise_walk_error):
            for name in names:
                path = Path(folder, name)
                with path.open("rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    digest = hashlib.sha256()
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(block)
                files[path.relative_to(root).as_posix()] = [size, digest.hexdigest()]
    return files
```

- [ ] 在 `backup` 分支取得锁、通过 `require_idle` 并确认 `backup_paused=0` 后，创建本次尝试记录，在停库前核对凭据文件属主为 root、模式 `0600`，实际读取权限验证仅在宿主机程序内执行。要求两个数据目录、`docker/docker-compose.yml`、`docker/.env`、`docker/config/livesync.ini`、`DEPLOYED_COMMIT`、`docker/DEPLOYED_IMAGES.txt` 齐备；另纳入设计规定的 Caddyfile。运行 `restic -o s3.bucket-lookup=dns cat config` 确认目标仓库可打开。拒绝、读错和网络失败均记录脱敏结果，CouchDB 保持原态。
- [ ] 在同一事务中提交原 CouchDB 是否运行、任务类型、开始时间与截止时间。备份开始及结束均触发一次与巡检相同的看板发布。原来运行时执行 `docker compose stop --timeout 60 couchdb`，确认容器 `exited` 后计算 `manifest`。首备截止时间取人工批准的维护窗口，按 10GB/3Mbps 至少约 7.4 小时另留开销；将运行截止时间用于告警。
- [ ] `restic` 上传以 argv 列表启动，参数为 `-o s3.bucket-lookup=dns backup --tag obsidian-livesync --json` 和核验后的绝对路径。用 `os.set_inheritable(lock_fd, True)` 与 `subprocess.Popen(argv, pass_fds=(lock_fd,), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")`。持续消费合并的输出，提取 summary 的 `snapshot_id`。诊断仅映射为口令/鉴权、仓库锁、网络、源读取或未知等固定类别，记录操作阶段、类别及退出码；原始报错、URL、路径和环境值不进入日志、看板或回执。等待子进程退出后，退出码为 0 且 `snapshots ID --json` 唯一解析出 64 字符十六进制 ID 时，在同一事务保存清单、快照全 ID、完成状态。退出码 3 或缺少有效 summary 时维持上次完整记录。
- [ ] 备份的 `finally` 和已获锁的巡检按原记录恢复。原本在线且 `stop_mode='none'` 时按需启动 CouchDB，带鉴权的 `/_up` 返回 200 方可清标；原本人工停机则维持原态。探活失败保留原标记并发紧急告警，分别记录备份错误和恢复错误，下一轮巡检重试。此时 `start/restart` 提示待巡检接手；管理员可在主机排除故障后重新运行同一受锁巡检。备份后读取 `restic stats --mode raw-data --json` 的 `total_size`；失败仅将上次引用量标为 stale。
- [ ] 扩展同一测试文件，分别注入退出码 3、缺失必备路径、含虚构凭据与路径的网络报错，断言最新完整 ID 不变、预检失败时未停库、诊断只留下阶段/类别/退出码。令第一次恢复探活失败，此时新备份和 `restart` 都应拒绝且原记录完整；下一次巡检探活成功才清标。再跑本节 unittest 至全绿。A6 隔离 Linux 实测仅终止测试父进程，子进程读盘期间抢锁应失败，子进程退出后先发的新备份仍拒绝；巡检恢复原运行状态。用原本人工停机的夹具确认巡检不会自动启库。

### A3.2　恢复与压缩的磁盘边界

- [ ] 在同一测试文件增加可直接运行的边界例。先运行本节 unittest 命令，预期缺少 `enough_space`。

```python
class CapacityTests(unittest.TestCase):
    def test_exact_margin(self):
        margin = 5 * 1024**3
        self.assertFalse(storage.enough_space(19 + margin, 20))
        self.assertTrue(storage.enough_space(20 + margin, 20))
```

- [ ] 在 `storage.py` 中加入容量判定，两个入口均从实际目标目录的 `os.statvfs` 取 `f_bavail * f_frsize`。

```python
def enough_space(free_bytes: int, required_bytes: int) -> bool:
    return free_bytes >= required_bytes + 5 * 1024**3
```

- [ ] `restore-verify` 先取锁、检查残留，在线时查询带鉴权 `/_active_tasks`，若有数据库或视图压缩及查询失败则退出。默认从本地最新完整记录取 ID，显式 ID 唯一解析。读取 `restic stats ID --mode restore-size --json` 的还原体积。空间足够才用 `tempfile.mkdtemp(prefix="restore.", dir=data_root)` 建 `0700` 隔离目录。还原完核对全部七项来源；从恢复树的 `var/lib/obsidian-livesync` 生成相同的文件清单，完全相等才继续。有清单却不匹配即失败。
- [ ] 下载前在锁内提交 `active_job='restore_verify'`，用 `job_target` 记录本次唯一恢复目录名，并据此命名和标识验证容器。还原的 `restic` 及创建/启动验证容器的子进程继承锁 fd。从恢复的 `DEPLOYED_IMAGES.txt` 取镜像 digest，仅将隔离树的 data、config、livesync.ini 挂给临时容器。用 `--network none`，容器内通过 `curl` 逐库检查库接口和 `_security`，凭据从恢复树受限注入。保存 Docker 返回的完整 ID，按 ID 核验归属、清理并复查。名称变更或查询、归属、清理状态不确定时保留接管标记和隔离树。在线复用演练同样核验在途压缩。自动最近快照须匹配静止清单；显式指定无本地清单的旧快照且引擎和 ACL 通过时单列 `restored_ok_unverified_baseline`。
- [ ] 为 H4 的 `restore-drill --snapshot ID` 保留可复用的核验结果。原始备份清单在启动引擎前比对。完整验证通过且验证容器正常停止移除后，将快照全 ID、隔离目录和停容器后数据/配置及必备配置文件的内容摘要保存在仅 root 可写的本机记录。人工演练使用同一全 ID 时，持锁复核根目录归属、交接摘要和镜像；相符即可复用该副本。引擎运行期间可能改写数据或配置，因此复用时对照停容器后的摘要。无匹配记录、记录异常或目录变化时拒绝复用，告知管理员可按完整空间预检另行还原；目录清理由人工确认。
- [ ] `compact` 按配置库顺序持锁逐库处理。从 `GET /db` 取得 `sizes.active`，以 `(6 * active + 4) // 5` 为预估字节调用 `enough_space`，并检查 `/_active_tasks`。接受 `POST /db/_compact` 的 202 后每 2 秒复查任务与目标库状态；首轮空列表继续等。确认目标压缩完成才提交下一库；600 秒仍无完成证据就报告“仍在运行”或“状态未知”并结束。在临时 HTTP 替身中依次返回空、运行中、已结束，断言对第二库的 POST 在完成后发生。在超时后保留后台任务响应，紧随的恢复验证必须在下载前退出。
- [ ] `compact` 提交每库请求前持锁写入 `active_job='compact'` 和目标库。若进程被强杀，巡检获锁后同时核对带鉴权的 `/_active_tasks` 与目标库 `compact_running`；仍在压缩则等待。按上述轮询确认无在途压缩，或经 Docker 确认原引擎已退出，才记录本轮中断并清标；状态不明则保留记录并告警。若残留为 `restore_verify`，按受限记录向 Docker 核实容器名、任务标签和恢复树挂载，只移除本次验证容器；确认容器已不存在后清标。Docker 不可达或资源归属不符则保留标记并告警。两个分支均不改变生产启停状态、不续跑下一库，也不删除恢复树。
- [ ] 运行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_storage.py' -v`。覆盖同大小内容变更、缺源、空间不足、旧快照无清单，以及匹配交接摘要时复用成功、篡改后拒绝。分别模拟压缩仍在运行/已结束和验证容器归属正确/不符；断言只在处置成功后清标，生产库、后续库及恢复目录未被修改。

### A3.3　清理保护与调度开关

- [ ] 为远端删除集合写反例。测试只使用合成全 ID，运行本节 unittest 命令，预期缺少 `removals`。

```python
class CleanupTests(unittest.TestCase):
    def test_same_day_partial_cannot_evict_protected(self):
        good, older = "a" * 64, "b" * 64
        groups = [{"remove": [{"id": good}, {"id": older}]}]
        self.assertEqual(storage.removals(groups, good, good), [older])
        with self.assertRaises(ValueError):
            storage.removals(groups, older, good)
```

- [ ] 在 `storage.py` 内对 `forget --dry-run --json` 的输出实施全 ID 比对。调用前已确认受控环境所选仓库中存在生产端本次挂起交付的唯一全 ID。管理员在交互终端对照挂起输出再输入生产 ID，传入下面的 `confirmed`。无法核对时脚本停止。

```python
import re

def removals(groups: list, protected: str, confirmed: str) -> list:
    if protected != confirmed or not re.fullmatch(r"[0-9a-f]{64}", protected):
        raise ValueError("保护快照与本次生产记录不符")
    ids = {item["id"] for group in groups for item in (group.get("remove") or [])}
    if not all(re.fullmatch(r"[0-9a-f]{64}", item) for item in ids):
        raise ValueError("预演未返回有效全 ID")
    return sorted(ids - {protected})
```

- [ ] `pause-backup` 获锁、检查残留，事务提交 `backup_paused=1` 并按设计 §3.2 执行 WAL checkpoint 后报告最近完整全 ID；没有记录则维持挂起并报告不可清理。手动与定时备份都走同一挂起判断。`scripts/prune-remote.sh` 使用仅受控维护端可用的人工入口，在确认仓库、保护全 ID 与预演集合后仅对最终非空列表执行 `forget`。再独立说明影响并取得 `prune` 确认，成功后 `check`。任一步失败保留生产挂起，空集合仅跳过 `forget`。H5 中由管理员判断 `check` 成功后执行 `resume-backup`。
- [ ] `enable-backup-schedule` 在持锁下查询 `SELECT 1 FROM backup_runs WHERE is_complete=1 AND couchdb_restored=1 LIMIT 1` 并实时验证带鉴权 `/_up`。二者满足后由 L3 人工启用每日 03:20 的唯一任务，任务执行时再检查挂起和维护锁。把测试调度输出写到临时目录，重复启用只出现一项；仅有不完整备份或健康检查失败时均无备份调度。用 `bash -n scripts/prune-remote.sh` 和 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_storage.py' -v` 收尾，预期退出码均为 0。清理确认的集成测试仅用命令替身或隔离仓库；真实 COS 清理留给 H5 的人工受控会话。

## A4　监控采集、看板与飞书通知

**文件与接口**　新增 `scripts/opslib/monitor.py`、`tests/test_monitor.py`，在 `docker/.env.example` 补监控选项。使用 A2 的 `opslib.state.open_state(path)`、`maintenance_lock(path)` 和 A3 的备份记录。A5 接入内部命令 `collect`、L1 `status [--json]` / `logs`、L2 `test-alert`。公开 JSON 使用整秒 UTC 时间戳 `sampled_at`，向 CLI 和 Web 发布同一份快照。

**采集与发布**

- [ ] 在 `tests/test_monitor.py` 加入以下单元测试。从项目根运行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_monitor.py' -v`。先观察模块或函数缺失的失败。

```python
import unittest
from opslib.monitor import classify_request, notification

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
```

- [ ] 将以下纯函数写入 `monitor.py`。日志读取器传入 A2 已归类的首段，剥去开头的 `/`；200～299 和 304 计成功，401/403 和 5xx 分开累计。长轮询在请求结束时才计入。

```python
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
```

- [ ] 逐库通过宿主机回环带鉴权查询 `GET /<db>`。采 `sizes.file/active/external`、`doc_count/doc_del_count`，碎片取 `max(0, file-active)`，文件大小为零时比例未知。将 `update_seq` 用 JSON 稳定编码后求 SHA-256，仅在前后两次成功采样摘要不同才推进 `last_seq_change_at`。第一次、停库和请求错误保留各自状态。测试用相同序列、变化序列及授权失败三组响应，断言成功请求时间和序列变化时间可以不同。
- [ ] 从 `access.log` 按 inode 和字节偏移续读完整 JSON 行，同一事务写入窗口计数和游标。轮转先读完原 inode，再从新文件起点读；历史段丢失、首次无参照、权限错误分别验证 `log_window_status=unknown`、计数为 NULL。数据库指标保持独立。对已完整覆盖但无请求的窗口记录零。用临时日志重复运行两次，计数只增加一次。
- [ ] 核对 `docker compose ps`、带鉴权 `/_up` 和使用同步域名 Host/SNI 的本机看板 HTTPS 响应；未登录看板预期 401。读取证书到期时间、系统分区、`/proc/meminfo`、备份耗时/成功 ID/恢复状态。仅获维护锁时按 A3 对 `backup`、`compact`、`restore_verify` 的残留分别告警并处置；抢锁失败时仍采集服务、磁盘和截止时间。COS 趋势读取最近一次 `restic stats --mode raw-data --json` 结果及 stale，避免每五分钟遍历仓库。
- [ ] 在 SQLite 事务内写 `vault_samples` / `host_samples`，按设计 §3.2 的 `vault_daily_rollup` 聚合完整自然日。明细保留 30 天，日数据保留 365 天。使用 `None` 表示缺测。CLI 表格、JSON、静态 HTML/SVG 趋势使用相同快照。生成目录使用同目录唯一临时文件再 `os.replace`，HTML 插入文本用 `html.escape`。A3 备份起止用同一发布逻辑即时更新；序列化发布时读取最新已提交记录，防止慢采集覆盖较新的备份状态。
- [ ] 令 `status --json` 只读已发布的 `status.json`；首次尚未发布时显示未知。测试连续两次 status/logs 不增加采样、文件或网络调用。检查同时间戳的 CLI 与网页数据相同，静态目录只出现脱敏资源。每日或每周摘要从已落盘的完整 UTC 日汇总生成，按 `last_summary_push_period` 去重。默认关闭，`SUMMARY_PUSH_PERIOD` 选择 `daily` 或 `weekly`。获独立发布锁后重读最新已提交状态，飞书投递在发布锁外完成。

**告警与回归**

- [ ] 逐行落实设计 §4.3 告警矩阵。对每个规则使用该行的触发阈值、服务级抑制和独立恢复阈值生成 `firing/healthy/unknown/suppressed`。按 `(rule_id, target)` 保存状态与冷却时间。设计没有规定的重复通知冷却值先取 60 分钟。下列用例作为 `unittest.subTest` 输入，整表共 14 个规则。

| 规则 | 必须通过的样例 |
| --- | --- |
| `caddy_down`、`couchdb_down` | 普通停库与合法备份期间 Caddy 探测失败仍触发，CouchDB 的预期离线受抑制；只有显式全停可抑制 Caddy |
| `backup_aborted`、`backup_window_exceeded` | 遗留任务在获锁后识别；持锁但截止时间已过仍告警 |
| `backup_failed`、`backup_stale_26h` | 新尝试退出码 3 即触发；启用且未挂起时最近完整成功超过 93,600 秒即触发，即便末次退出码为 0 |
| `disk_warn_70`、`disk_crit_85` | 70% 进入 Warning，85% 升 Critical，按设计 68%/82% 回差恢复；维护期间继续检查 |
| `cos_dedup_warn_40g`、`cert_expiring_14d` | 40 GiB 触发本地趋势辅助预警；旧数据不能解除；证书 13 天预警，新证书采样 ≥14 天才解除 |
| `vault_5xx`、`vault_auth_err_spike` | 忽略维护期间产生的预期 502/503；每库独立统计；15 分钟累计 10 次拒绝触发；窗口不全保持未知 |
| `vault_frag_high`、`vault_inactive` | 512 MiB 且占比 ≥30% 才触发碎片预警；仅配置启用活跃监测的库计超期，首次无可信活动基线为 unknown |

- [ ] 用 `urllib.request` 发送飞书 Webhook v2 文本消息；可选签名取 `base64.b64encode(hmac.digest(f"{timestamp}\n{secret}".encode(), b"", "sha256")).decode()`。仅 HTTP 200 且 JSON `code == 0` 记投递成功；投递失败保留待通知状态，写清故障类别，禁止异常字符串带出完整 URL。冷却只依据已成功通知的时间。告警本地恢复与通知待投递分别记账。恢复通知失败仍可重试，缺测保留已有告警待确认。对发送函数注入本地模拟响应，覆盖 200/code=0、200/code 非零及网络失败，确认纯查询不会触发发送。
- [ ] 重跑上面的 `test_monitor.py` 命令至 `OK`。真实飞书收件在 A7 经当次批准后执行，由 H4 确认收到；整机离线与实际桶用量在 H2 核对腾讯云控制台。

## A5　统一 CLI、宿主机调度和 Agent 权限

**文件与接口**　创建 `scripts/ops.sh`、`scripts/ops_engine.py`、`scripts/ops-agent-exec.sh`、`skills/obsidian-sync-ops/SKILL.md`、`tests/test_cli.py`，修改 `scripts/opslib/deploy.py` 中的安装步骤。Python 从固定子命令分派到 A2 的部署与状态、A3 的存储、A4 的监控。包装器使用 `ops_engine.py --agent` 作权限收窄；生产端 sudoers 唯一放行固定包装器，拒绝直接 sudo Python 或 Docker。

- [ ] 在 `tests/test_cli.py` 添加命令形状与范围测试，根目录执行 `PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_cli.py' -v`；预期先因缺少 `confirm` 失败。

```python
import unittest
from ops_engine import confirm

class AgentScopeTests(unittest.TestCase):
    def test_stop_all_cannot_borrow_couchdb_approval(self):
        with self.assertRaises(ValueError):
            confirm("stop", "all-services", "stop", "couchdb-only")
        self.assertIsNone(confirm("stop", "all-services", "stop", "all-services"))

    def test_no_implicit_confirmation(self):
        with self.assertRaises(ValueError):
            confirm("backup", "all-vaults", None, None)
```

- [ ] 以绝对部署路径安装 root 拥有、普通账号不可写的入口。以下为 `ops.sh` 和交互代办包装器最后的固定命令；两个脚本均使用 Bash shebang 和 `set -euo pipefail`。Python 只从项目随附的 `opslib` 和系统标准库导入。sudoers 使用环境清理且无 `SETENV`。

```bash
# scripts/ops.sh
exec /usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_engine.py "$@"
```

```bash
# scripts/ops-agent-exec.sh
exec /usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_engine.py --agent "$@"
```

- [ ] 在 `ops_engine.py` 中用 `argparse` 精确解析命令、位置参数和标志，关闭缩写，对剩余参数、重复确认选项、未知日志源返回 2；先校验权限再打开凭据或数据库。实际 scope 从解析后的业务参数计算，最后比较两项确认参数：

```python
def confirm(action, actual_scope, approved_action, approved_scope):
    if (action, actual_scope) != (approved_action, approved_scope):
        raise ValueError("本次动作或目标未获确认")
```

| 调用面 | 固定命令和行为 |
| --- | --- |
| L1 | `status`、`status --json` 和 `logs couchdb\|caddy\|backup\|monitor`。输出允许字段构造的摘要，避免透传原日志、异常或完整命令行 |
| L2 | `test-alert → feishu`，`start/restart → couchdb`，`stop → couchdb-only`，`stop --all → all-services`，`backup → all-vaults`，`compact → 配置库名或 all`，`restore-verify → latest-complete 或显式 --snapshot 的 ID`。包装器逐次要求与实际相符的 `--confirm-action` 和 `--confirm-scope` |
| L3 | 仅人类管理员受控终端使用 `deploy`、`rotate-password`、`restore-drill`、`enable-backup-schedule`、`pause-backup`、`resume-backup` 及独立的 `prune-remote.sh`。受限账号分配 PTY 也被拒绝 |
| 内部定时 | root cron 调用 `collect` 和 `scheduled-backup`，Agent 包装器拒绝这两个命令。后者持锁核对已启用、未挂起和无残留任务。备份日志按同一运行记录 ID 区分手动与定时来源，L1 可查该次开始、结束及恢复结果 |

- [ ] `ops-probe` 的 sudoers 只枚举设计 §4.4 的 L1 完整命令行。`ops-agent` 仅可经专用包装器使用白名单命令。两个账号均无 docker 组、5984 组或其他放宽权限的 sudo 规则。用隔离夹具执行 `visudo -cf` 检查生成的文件；模拟 `SUDO_USER=ops-agent` 和 PTY 仍拒绝 L3。L1、L2 子命令禁止接受文件路径、环境覆盖、任意日志源或 shell 片段来扩大权限。
- [ ] 将 `deploy` 接入 A2 的仓库预检、固定镜像、初始化及版本记录，并落实本计划 A2.3 的编排顺序与管理员就绪门禁（宿主机严格核验通过前不得启动 `couchdb-init`、不得建库建号、不得写 ACL）。显式新仓选项 `--init-backup-repo` 仅对人工 L3 部署开放。机器使用 root 管理的单一 `/etc/cron.d/obsidian-livesync`。每次部署渲染后原子替换，自初始安装起包含 `*/5 * * * * root /opt/obsidian-sync-deploy/scripts/ops.sh collect`。仅在 H4 显式启用并通过 A3 门禁后加入 `20 3 * * * root /opt/obsidian-sync-deploy/scripts/ops.sh scheduled-backup`。在虚拟目录内重复渲染，断言文件有换行、权限 0644、各任务恰好一条、重复 deploy 保留已启用或挂起状态。备份和采集日志按大小轮转。
- [ ] `start/stop/restart` 使用 A2 的同一把维护锁与 A3 残留检查。普通停库保留 Caddy；全停写 `manual_stop_all`；启动确认健康后解除人工停机态；操作失败保留可重试的期望状态。启停后核验本机带鉴权的 `/_up` 和公网预期状态码。直接调用上述各入口时统一返回 0 表示操作成功、非零表示拒绝或失败。
- [ ] 人工停机状态与窗口归属的调用约束（`opslib.storage`，本轮已实现状态操作并接入 `start/stop` 默认处理器）：登记停机意图用 `set_stop_mode(db, now, mode)`；确认容器真正停止后才用 `open_maintenance_window(db, now, "manual_stop")` 建立**本轮**实际停库窗口并建立归属关联；正常恢复并确认服务健康后必须调用 `finish_manual_stop(db, window_id, now)`，在同一事务内闭合本次窗口、解除关联并把 `stop_mode` 恢复为 `none`，**不得**用 `close_maintenance_window` 加 `set_stop_mode(..., "none")` 拼凑；归属不明的历史残留窗口会被拒绝结束，也**不得**为其补写结束时间；备份、压缩与恢复核验只结束自己开启的窗口，不得清除人工停机状态及其关联；事务中途失败整体回滚，保留可重试状态。
- [ ] 将以下代办顺序写入 Skill：先读 L1 提供现状、动作、目标与预计影响；只接受当前用户明确同意；用规定包装器携带实际作用域执行一次。范围变化再次确认。首次部署、凭据轮换、清理由 H3/H5 在人工终端执行。后台巡检始终固定 L1。
- [ ] 为管理员接通两个 L3 入口。`rotate-password 库名` 只接受配置中的库，按当前 `_rev` 更新账号并经 A2 流程交付新密码。冲突或写入失败时保留现场。`restore-drill --snapshot ID` 要求明确全 ID。按 A3.2 核对同次验证保留的停容器后摘要与运行余量，匹配即复用；需要重新还原时先检查整份快照体积加余量。以 `--publish 127.0.0.1::5984` 为隔离副本分配回环端口，保持与生产挂载隔离。H4 用独立桌面 Vault 抽验，退出时移除本次容器，恢复目录留待人工处置。测试这两个入口经 Agent 包装器均被拒绝。
- [ ] 在模拟环境依次检查 L3 和内部命令从 Agent 入口返回非零、错 scope 无副作用、允许的 L2 才调用对应处理函数、`status/logs` 不调用启动或外发。运行 `bash -n scripts/ops.sh && bash -n scripts/ops-agent-exec.sh` 及上述 `test_cli.py` 命令，预期全部通过，将可交付入口交给 A6。

## A6　隔离验收与发布交付

**输入**　A2～A5 的可运行工程和 H0 所授权的隔离范围。若 H0 仅授权首传试验，先完成离线检查，再取得专用演练环境的范围授权。**输出**　与被测版本对应的发布包、可由人工本机运行的验证入口、脱敏验收记录，交 H2/H3。

- [ ] 仓库根运行下列检查。Shell 和 Python 返回 0，unittest 能发现各模块用例并显示 `OK`，合成环境的 Compose 解析成功。用 `git ls-files` 同时检查拟交付的文件清单与忽略规则。检查输出只给出文件名及断言结果，包含凭据的配置不得展开打印。

```bash
for f in scripts/*.sh docker/scripts/*.sh; do bash -n "$f" || exit 1; done
PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 -m compileall -q scripts tests
docker compose --env-file docker/.env.example -f docker/docker-compose.yml config -q
git diff --check
git check-ignore -q docker/.env
```

- [ ] 创建 `tests/check_site.py`，作为隔离与生产共用的脱敏探测入口。公开模式用下面的函数对 `/`、`/ops-status/`、`/ops-status/status.json` 各发一次，三个返回码都应为 401，错误只打印检查名和状态。站点地址从命令参数读取，拒绝包含用户名、密码、查询串的地址。使用标准 TLS 证书校验。

```python
from urllib.error import HTTPError
from urllib.request import Request, urlopen

def response_code(origin: str, path: str) -> int:
    try:
        with urlopen(Request(origin.rstrip("/") + path), timeout=10) as response:
            return response.status
    except HTTPError as error:
        try:
            return error.code
        finally:
            error.close()
```

- [ ] `python3 tests/check_site.py "$SYNC_ORIGIN"` 从获准的外部位置检查公开入口。受控环境另对照代理和后端的 `/_up`、`/_session`、`/<db>/_changes?feed=longpoll&timeout=2000` 及 Obsidian Origin 预检的响应行为。
- [ ] `python3 tests/check_site.py --acl` 仅供管理员在目标主机私有终端运行，复用 A2 的核验函数，凭据仅发送到固定的回环 CouchDB 地址，拒绝重定向。本批新账号在部署进程内完成相同检查，独立调用用 `getpass`。逐账号查 `GET /_session` 确认成员名和角色，`GET /<本库>` 须为 200。对其他每个已启用库，`GET /<他库>` 和 `POST /<他库>/_bulk_docs`（固定 JSON `{"docs":[]}`）都须为 403。空批次只探测写入口授权，即使错误放行也没有文档落库。隔离环境先验证本库同样的空批次返回成功且无文档、序列增量。生产首传前回执只记实际配对和状态；单库的跨库配对数为零。成员实际写入由 H4 的客户端同步验收覆盖。[CouchDB 3.5.1 空批次处理](https://github.com/apache/couchdb/blob/3.5.1/src/fabric/src/fabric_doc_update.erl#L28-L31)
- [ ] 在隔离环境按下表演练。需要模拟破坏或停机的项目使用可丢弃的合成库、仓库和专用 VM，先核对范围。跨库 403、日志类别等测试只取预期字段。相应环境或身份缺失时保留“未验证”及所缺条件。

| 演练 | 触发 | 应观察到 |
| --- | --- | --- |
| M1 部署与权限 | 在可丢弃环境用 5 组映射连续部署两次；另测错 restic 口令、库/账号缺一方、普通账号访问数据父目录 | 两次 init 均退出 0，两服务常驻，原密码和 ACL 有效；错口令在改服务/调度前被拒，半初始化保留现场；重启后普通用户仍无法遍历父目录 |
| M1 五库权限 | 用 5 个成员逐一访问 5 个库；真实写入采用仅属本次试验的合成文档；另跑生产用零文档核验 | 5 个本库配对均可读写，20 个跨库配对读、写分别为 403；空批次核验前后各库文档数和更新序列相同 |
| M1/M3 路由和脱敏 | 虚构笔记成功写入、错误密码、停库期间同库请求；查 CLI 与 Web 同一采样 | 201 的 Location、502 的 URI、请求头及虚构文件名没有进入原始访问日志/容器日志/导出；共前缀库正确归类；未认证 JSON 为 401 |
| M2/M3 锁与告警 | 手动备份、人工停机、缺源、退出 3、仅杀父进程、新备份先于巡检抢锁、恢复探活先失败再成功、备份期间停 Caddy | 七项源与清单齐全才更新全 ID；新备份/重启保留原记录；巡检按原态恢复，健康后清标；长备份仍检查 Caddy 和磁盘；专用 VM 获准断电后核对挂起标记仍为 1 |
| M2 恢复、压缩与保留 | 恢复副本、有/无清单、余量不足、压缩首轮空任务和超时、同日完整/残缺快照、较旧保护 ID | 错清单失败；正确快照逐库可读；外部旧快照标基线未知；无公网端口及生产挂载；拒绝空间不足或在途压缩；错误 ID 阻止清理，正确 ID 位于最终保留集 |
| M2 中断收尾与复用 | 中断压缩和隔离验证；人工演练分别使用匹配和已改变的副本 | 巡检确认压缩结束或专属临时容器已清理后才清标，保留恢复目录；同一全 ID 且副本校验通过时不再下载，副本已变时拒绝复用 |
| M3/M4 接入与调度 | 同故障连续采样、日志缺失后恢复、26 小时漏跑、普通与全停、用真实低权测试身份及 PTY 运行门禁 | UNKNOWN 不发恢复，健康后只发一次恢复；账号权限与每次确认范围符合 A5；重复 deploy/启用均只保留一条对应 cron |
| M5 客户端 | 对照 H1 四断言，按 A1 的实测步骤检查发布手册 | 公开文档不再教非管理员走删库首传；设备级双向、迁移和明文验证交 H4 |

- [ ] 在隔离主机使用两个实际低权身份核验。后台 `ops-probe` 可读 L1，尝试 L2 被拒。交互 `ops-agent` 经包装器可直接读 L1，在已授权的合成库上带正确 action/scope 的 L2 成功；缺失、错范围、L3 及内部定时入口均被拒。只读查询无写入。L3 正向演练使用替身或由试验管理员在受控终端启动。
- [ ] 在 `docs/obsidian-livesync-guide.md` 用交付工程的 `/opt/obsidian-sync-deploy`、正式脚本名、首传步骤和权限表替换旧的上游克隆/手工建号主流程。用人工读取 `0600` 文件替换输出密码的旧例，说明无公网端口自动恢复验证和人工明文抽验的入口区别，保留每季度演练、例行维护与安全停机指引。核对所有相对链接和命令参数。
- [ ] 交付清单列出源 commit、各镜像准确 digest、运行目录、各组验收状态和已知未验证项。可从已经获准提交且与被测内容一致的版本用 `git archive --format=tar HEAD` 生成工程包；部署到无 `.git` 的服务器时将已核对的 `git rev-parse HEAD` 随包保存为 `DEPLOYED_COMMIT`。尚有未入版本的实现时继续本地测试，发布前按仓库约定取得相应提交授权，禁止把旧 HEAD 记为新交付。H2 在生产本机填敏感值，H3 操作首次部署。获准传输时只交付该已核验包，不复制环境文件。

## A7　生产侧验证与人工试点交接

**输入**　H3 交付的部署和 ACL 回执，以及指定目标的交互 `ops-agent` 入口。先用包装器执行 L1；每次 L2 从 H4 取得当次批准。**输出**　按需求 §6.2 分开的服务端、客户端、云端和备份验收记录。首轮只读检查完成即可交给 H4。

- [ ] **A7 首轮只读。** 通过 L1 `status --json` / `logs` 收集已发布的就绪信息，对外部授权的单个目标运行 A6 公开探测。核对公网 5984 从授权的外部位置不可达、本机 5984 仅监听回环、TLS 有效和初始化结果。管理员在 H3 使用 A6 的本地权限验证入口，模型只取实际开启库数、成功和拒绝计数。向 H4 返回是否可开始试点、最近完整快照及当前维护状态。
- [ ] **A7 逐项代办。** 每次 L2 都先用 L1 核对当前状态与预计影响，收到本次确认后调用固定包装器。例如首次备份的两参数为 `--confirm-action backup --confirm-scope all-vaults`；独立核验飞书发信和恢复验证时另取本次批准。首次上传窗口内观察代理、停库时长、失败后服务状态。恢复验证使用实际已确认的快照全 ID，报告七项源、文件清单、逐库可读与 ACL、隔离目录以及服务健康状态。保留恢复目录供人工明文演练使用，销毁临时自动验证容器。
- [ ] **A7 回执。** 向 H4 交首次完整全 ID、鉴权健康及隔离恢复结果。H4 人工启用调度后，用 L1 对照下一次低峰任务的定时入口记录、同一运行 ID 的完整快照、停库耗时和恢复后鉴权 `/_up == 200`。将漏跑、跳过或失败报给 H4 并暂停迁入。100～300MB 测试库全项通过即可转单真实库，一周观察从该真实库接入起算。向 H4 汇总告警、磁盘、冲突及备份恢复记录，供其决定是否迁入下一库。
- [ ] **标记完成。** 按路线图的需求验收分组只勾选已实测项，记录失败步骤和目标别名。H5 的轮换、回收或覆盖恢复由管理员在确有需要时执行。交付完成时更新主题路线图与上级计划索引的状态。
