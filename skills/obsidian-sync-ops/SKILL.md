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
| 后台巡检 `ops-probe` | `sudo /opt/obsidian-sync-deploy/scripts/ops.sh <L1 命令>` | 仅 L1 |
| 交互代办 `ops-agent` | `sudo /opt/obsidian-sync-deploy/scripts/ops-agent-exec.sh <L1/L2 命令>` | L1 + 逐次获准的 L2 |
| 人类管理员 | 在受控交互终端执行 `sudo /opt/obsidian-sync-deploy/scripts/ops.sh …` | L3 |
| 宿主机 cron | 由 root 运行固定命令 | `collect`、`scheduled-backup` |

`ops-agent` 不得使用管理员账号，也不得绕过包装器直接 sudo python 或 docker。

## 代办顺序（每次都按此顺序）

1. 先用 L1 读取现状：`status`、`status --json`、`logs couchdb|caddy|backup|monitor`。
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

`couchdb-only` 的批准参数**不能**用于 `stop --all`；库名或快照 ID 与批准范围不一致一律被拒。库名 `all` 是保留字，任何已有该映射的部署都会在压缩前被拒绝，应请管理员人工改名，不得自行改名或删库。部署、看板、状态、锁与恢复路径必须符合设计 §2.2 固定生产布局；任何偏离会在触碰锁或状态前被拒绝。`backup` 必须同时传管理员当次批准的正数 `--window-minutes`：窗口从批准时点起算，实际停库前再次复核。缺失、非正、到期或人工停机意图与容器状态冲突时拒绝。停库期间同步中断，实际可能持续数小时。

## 永不代办

- L3：`deploy`、`rotate-password`、`restore-drill`、`enable-backup-schedule`、`pause-backup`、
  `resume-backup`，以及独立的 `scripts/prune-remote.sh`。
- 内部定时：`collect`、`scheduled-backup`。
- 任何破坏性维护：restic `forget` / `prune`、Garbage Collection、覆盖生产数据恢复。

L3 和破坏性维护由 H3～H5 的管理员在受控终端按权限执行。内部任务由 root 调度。人工抽验默认使用回环动态端口，且全程由管理员持锁操作。

## 只读与副作用约束

- L1 只读已发布的状态和四类脱敏日志摘要。摘要显示未知时，按实际缺测回报。既有告警待确认、已经恢复但通知待重试，以及备份后尚待新采样，应按发布内容回报。
- 全停后需有 `all-services` 的当次授权才能恢复两项服务。普通启动及重启也核验看板匿名访问返回 `401`，其启停授权仅包含 CouchDB。探测失败时保留维护意图，回报失败与作用域。
- 输出只含允许字段构造的摘要；不得透传原始日志、异常文本、完整命令行或凭据。
- 被拒绝时如实回报“未执行”，不得把静态检查写成部署成功。
