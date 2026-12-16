#!/usr/bin/env bash
# 远端清理人工入口（L3，仅受控维护端）。
# 生产端须先执行 `sudo ./scripts/ops.sh pause-backup`，取得本次挂起输出中的
# 「最近完整快照全 ID」与同一次输出的挂起回执（单行 JSON）。两者必须成对传入：
#   scripts/prune-remote.sh --protect-snapshot <64位全ID> --pause-receipt '<回执JSON>'
# 或   scripts/prune-remote.sh --protect-snapshot <64位全ID> --pause-receipt-file <路径>
# 缺少回执、回执格式错误、摘要不符、与保护 ID 不一致或超出时效都会在任何删除之前被拒绝；
# 仅凭两个相同 ID 的参数无法证明本次挂起结果。
# 本脚本拒绝在生产主机上运行；真实 forget / prune / check 由与生产 CLI 分离的
# ops_maintenance.py 在逐项核对全 ID 并取得两次人工确认后执行。本轮离线交付未在真实仓库上验证。
set -euo pipefail

if [ -e /var/lib/obsidian-livesync/state/ops.db ]; then
	printf 'prune-remote: 检测到生产状态库，请在受控维护端执行\n' >&2
	exit 1
fi
: "${RESTIC_REPOSITORY:?missing RESTIC_REPOSITORY}"
: "${RESTIC_PASSWORD_FILE:?missing RESTIC_PASSWORD_FILE}"

exec /usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_maintenance.py prune-remote "$@"
