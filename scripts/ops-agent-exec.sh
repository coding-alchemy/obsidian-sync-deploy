#!/usr/bin/env bash
# 交互代办包装器：ops-agent 唯一可用的 sudo 入口，代码层硬性拒绝 L3 与内部定时命令。
set -euo pipefail
exec /usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_engine.py --agent "$@"
