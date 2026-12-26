---
name: obsidian-sync-ops
description: Obsidian Self-hosted LiveSync 部署的受控运维代办（只读巡检与逐次获准的常规操作）
---

# Obsidian 同步部署运维 Skill

本 Skill 只描述**已在目标主机上部署并授权**的入口行为。生产动作已接入默认处理器（离线验证，待实机验证），
被拒绝或返回非零时不得重试、不得改用其他命令绕过。

## 身份与入口

| 身份 | 唯一入口 | 允许范围 |
| --- | --- | --- |
| 后台巡检 `ops-probe` | `sudo /opt/obsidian-sync-deploy/scripts/ops.sh <L1 命令>` | 仅 L1（含 `cert-status`） |
| 交互代办 `ops-agent` | `sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh <L1/L2 命令>` | L1 + 逐次获准的 L2 |
| 人类管理员 | 在受控交互终端执行 `sudo /opt/obsidian-sync-deploy/scripts/ops.sh …` | L3 |
| 宿主机 cron | 由 root 运行固定命令 | `collect`、`scheduled-backup` |

`ops-agent` 不得使用管理员账号，也不得绕过包装器直接 sudo python 或 docker。

## 代办顺序（每次都按此顺序）

1. 先用 L1 读取现状：`status`、`status --json`、`logs couchdb|caddy|backup|monitor`、`cert-status`。
2. 向当前用户说明**本次动作、目标、预计影响**（例如停库时长、是否影响同步）。
3. 只接受当前用户在本次会话中的明确同意；范围或目标变化时重新确认。
4. 用规定包装器携带与实际动作 1:1 绑定的确认参数执行**一次**：
   `--confirm-action <动作> --confirm-scope <实际作用域>`。

## L2 动作与作用域对照

| 命令 | `--confirm-action` | `--confirm-scope` |
| --- | --- | --- |
| `test-alert` | `test-alert` | `feishu` |
| `start` / `restart` | `start` / `restart` | `couchdb` |
| `start --all` / `restart --all` | `start` / `restart` | `all-services` |
| `stop` | `stop` | `couchdb-only` |
| `stop --all` | `stop` | `all-services` |
| `backup --window-minutes <正数>` | `backup` | `all-vaults` |
| `compact <库名\|all>` | `compact` | `<同一库名或 all>`（`all` 为保留的全库作用域，不是库名） |
| `restore-verify` | `restore-verify` | `latest-complete` |
| `restore-verify --snapshot <全 ID>` | `restore-verify` | `<同一 64 位全 ID>` |
| `cert-check` | `cert-check` | `caddy-only` |
| `cert-recover` | `cert-recover` | `caddy-only` |

`cert-check` 与 `cert-recover` 的作用域固定为 `caddy-only`，**即使在交互终端也必须显式携带** `--confirm-action` 与 `--confirm-scope`（缺少、不符或重复传参返回 2）。`ops-agent` 必须经 `ops-agent-exec.sh` 包装器调用，并取得当前用户当次明确同意后逐次执行一次（绕过包装器直接 sudo 会被拒，返回 4）。`ops-probe` 只能跑 `cert-status` 等 L1，绝不能跑 `cert-check` / `cert-recover`（一律被拒，返回 4）。

`couchdb-only` 的批准参数**不能**用于 `stop --all`；库名或快照 ID 与批准范围不一致一律被拒。库名 `all` 是保留字，任何已有该映射的部署都会在压缩前被拒绝，应请管理员人工改名，不得自行改名或删库。部署、看板、状态、锁与恢复路径必须符合设计 §2.2 固定生产布局；任何偏离会在触碰锁或状态前被拒绝。`backup` 必须同时传管理员当次批准的正数 `--window-minutes`：窗口从批准时点起算，实际停库前再次复核。缺失、非正、到期或人工停机意图与容器状态冲突时拒绝。停库期间同步中断，实际可能持续数小时。

## 永不代办

- L3：`deploy`、`rotate-password`、`restore-drill`、`enable-backup-schedule`、`pause-backup`、
  `resume-backup`，以及独立的 `scripts/prune-remote.sh`。
- 内部定时：`collect`、`scheduled-backup`。
- 任何破坏性维护：restic `forget` / `prune`、Garbage Collection、覆盖生产数据恢复。

L3 和破坏性维护由 H3～H5 的管理员在受控终端按权限执行。内部任务由 root 调度。人工抽验默认使用回环动态端口，且全程由管理员持锁操作。

## 只读与副作用约束

- L1 只读已发布的状态和四类脱敏日志摘要。摘要显示未知时，按实际缺测回报。既有告警待确认、已经恢复但通知待重试，以及备份后尚待新采样，应按发布内容回报。
- `cert-status` 只读已发布快照（直接输出单行扁平 JSON，不加 `--json`；顶层键为 `sampled_at`、`caddy_up`、`cert_mode`、`cert_days_left`、`cert_hours_left`），不读 `.env`、不调 Docker、不探测网络；无样本字段为 `null` 按缺测回报（退出码仍为 0），`sampled_at` 超 15 分钟不作健康证据。告警规则：IP 模式 `< 48` 小时 WARNING、`< 24` 小时升级 CRITICAL、`>= 48` 小时才恢复；域名模式 `< 14` 天 WARNING、`>= 14` 天恢复。缺测保持 firing 并标 `continuity=awaiting_evidence`（待确认），绝不发 `RESOLVED`；WARNING 升级 CRITICAL 立即发带严重级标识的 ALERT（不受同级冷却阻挡），同级重复触发遵守冷却与人工全停抑制。
- `cert-check` 为只读诊断（Caddy 容器状态 + 严格 TLS + 看板匿名 401），不重启容器。`cert-recover` 仅在配置渲染文本与磁盘生效文件一致、sha256 与已应用配置摘要相等、当前 `COUCHDB_DOMAIN` 摘要与已应用站点地址摘要一致（老库缺地址摘要证据也拒绝，须管理员标准 `deploy` 建立，不自动补写）、无维护锁冲突、非人工停机/在途任务且探测为 `exited`/`tls_unavailable` 时最多执行一次 `restart --no-deps caddy`；健康时零重启。它以 `mode=ro` 只读打开已有状态库，绝不创建新库，绝不操作 CouchDB。失败或返回 3 时停止，不得循环执行 `cert-recover`、不得改用 `restart --all` 或删除证书卷绕过，也不得把 L3 `deploy` 当作 Caddy 单服务恢复代替它（`deploy` 会协调启动 CouchDB、跑 `couchdb-init` 与账号映射检查，只由管理员按手册 §6.3/§6.9 评估后执行），应如实回报并转人工管理员处理。公网 IP 迁移或切换时，不得建议对旧 IP 在归属不明或已释放时执行 `Sync now`（HTTPS 验证成功不能单独证明旧 IP 归属，详见手册 §6.8）。
- 全停后需有 `all-services` 的当次授权才能恢复两项服务。普通启动及重启也核验看板匿名访问返回 `401`，其启停授权仅包含 CouchDB。探测失败时保留维护意图，回报失败与作用域。
- 证书剩余时间是外部可观测的 TLS 结果，不等于单次 ACME 续期请求的回执。`cert-check` 结果含义：`ok`（0）、`exited`（3）、`unknown`（3）、`tls_unavailable`（3）、`unexpected_http`（3）；配置/权限异常返回 3。`cert-check` 与 `cert-recover` 退出码：0 正常/成功、2 参数或确认不符、3 检查未通过或前置拒绝/恢复失败、4 身份或固定路径布局拒绝。
- 输出只含允许字段构造的摘要；不得透传原始日志、异常文本、完整命令行或凭据。
- 被拒绝时如实回报“未执行”，不得把静态检查写成部署成功。
