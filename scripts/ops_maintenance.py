#!/usr/bin/env python3
"""受控维护端远端清理入口（L3），与生产 CLI 分离。

生产入口 ``ops_engine.py`` 不注册任何清理子命令，因此生产侧任何参数组合都无法分派真实
``restic forget / prune / check``。本入口只由 ``scripts/prune-remote.sh`` 在受控维护端调用，
并保留设计 §4.4 的 L3 门禁（拒绝非交互标准输入与 ops-agent/ops-probe 身份）以及三层核对：
生产主机检查、本次生产挂起回执与保护快照全 ID 核对、两次人工确认。门禁先于任何 runner 调用。

回执由生产端 ``ops.sh pause-backup`` 在挂起成功时签发，只能证明「签发时刻生产处于挂起态且
该全 ID 是当时最近的完整成功快照」；回执时效（默认 24 小时）与是否仍然挂起仍需管理员在两次
人工确认时复核。

本轮离线交付未在真实仓库上验证。
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

import ops_engine

PRODUCTION_STATE = Path("/var/lib/obsidian-livesync/state/ops.db")
AGENT_USERS = ("ops-agent", "ops-probe")
EXIT_USAGE = 2
EXIT_FAILED = 3
EXIT_DENIED = 4


def _stdin_confirm(stream, out):
    def confirm_fn(prompt):
        out.write(prompt + "（输入 yes 确认）：")
        answer = stream.readline() if stream is not None else ""
        return answer.strip() == "yes"
    return confirm_fn


def _process_runner(argv):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=3600)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return proc.returncode, proc.stdout


def main(argv=None, *, runner=None, stdin=None, stdout=None, production_state=None, env=None):
    out = stdout or sys.stdout
    stream = stdin or sys.stdin
    environ = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="ops_maintenance.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prune-remote", allow_abbrev=False)
    p.add_argument("--protect-snapshot")
    # P1-2：保护依据来自生产端本次挂起签发的独立回执，不再接受「两个同来源参数相等」。
    p.add_argument("--pause-receipt")
    p.add_argument("--pause-receipt-file")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    # 设计 §4.4：L3 必须同时满足「非 ops-agent/ops-probe 身份」与「管理员交互终端」。
    # 门禁在任何 runner 调用与人工确认之前执行。
    sudo_user = environ.get("SUDO_USER", "")
    if sudo_user in AGENT_USERS:
        out.write(f"拒绝：{sudo_user} 不得执行 L3 清理\n")
        return EXIT_DENIED
    if not bool(getattr(stream, "isatty", lambda: False)()):
        out.write("拒绝：L3 清理必须在管理员交互终端执行\n")
        return EXIT_DENIED
    if production_state is None:
        production_state = PRODUCTION_STATE
    state = Path(production_state)
    if state.exists():
        out.write("检测到生产状态库，请在受控维护端执行，未执行任何操作\n")
        return EXIT_USAGE
    if not args.protect_snapshot:
        out.write("必须给出 --protect-snapshot\n")
        return EXIT_USAGE
    if bool(args.pause_receipt) == bool(args.pause_receipt_file):
        out.write("必须且只能给出本次生产挂起回执：--pause-receipt 或 --pause-receipt-file 之一\n")
        return EXIT_USAGE
    receipt = args.pause_receipt
    if args.pause_receipt_file:
        try:
            receipt = Path(args.pause_receipt_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            out.write("无法读取本次生产挂起回执，未执行任何操作\n")
            return EXIT_USAGE
    code, _ = ops_engine.prune_remote(args.protect_snapshot, receipt,
                                      runner or _process_runner, out,
                                      _stdin_confirm(stream, out))
    return code


if __name__ == "__main__":
    sys.exit(main())
