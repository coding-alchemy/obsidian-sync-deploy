#!/usr/bin/env bash
# 唯一薄 Bash 入口：身份识别、参数预检与转发。由 root 拥有，普通账号不可写。
set -euo pipefail
exec /usr/bin/python3 -E -s /opt/obsidian-sync-deploy/scripts/ops_engine.py "$@"
