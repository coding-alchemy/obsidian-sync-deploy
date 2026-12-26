#!/usr/bin/env python3
"""统一 CLI 引擎（A5）：命令解析、L1/L2/L3 权限收窄、实际作用域计算与确认参数比较。

顺序固定：解析参数 → 权限校验 → 作用域与确认参数比较 → 分派。权限校验先于任何凭据读取、
状态库打开和操作分派。

默认 HANDLERS 已接通 opslib.commands 的生产处理器（deploy / rotate-password /
start / stop / restart / backup / scheduled-backup / enable-backup-schedule /
pause-backup / resume-backup / test-alert / collect / compact / restore-verify /
restore-drill / cert-check / cert-recover）；status / logs / cert-status 为 L1 只读入口，
cert-check / cert-recover 为 L2 证书动作（固定 caddy-only）。生产处理器经 opslib.hostio 的
宿主机接口执行，测试可显式传入 handlers 替身。权限、作用域与确认判定保持不变。

远端清理不在本 CLI 注册任何子命令：生产侧任何参数组合都无法分派真实 forget / prune /
check。清理只在受控维护端由 scripts/prune-remote.sh 调用 scripts/ops_maintenance.py 执行。
"""
import argparse
import importlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

from opslib.monitor import (ALERT_CONTINUITY_LABELS, COUCHDB_RECOVERY_LABELS,
                            public_alert, summarize_records)

DEPLOY_ROOT = "/opt/obsidian-sync-deploy"
DASHBOARD_DIR = Path("/var/lib/obsidian-livesync/dashboard")
STATUS_JSON = DASHBOARD_DIR / "status.json"
LOG_SUMMARY_DIR = DASHBOARD_DIR / "logs"
CRON_PATH = Path("/etc/cron.d/obsidian-livesync")
SUDOERS_PATH = Path("/etc/sudoers.d/obsidian-livesync")

AGENT_USERS = ("ops-agent", "ops-probe")
LOG_SOURCES = ("couchdb", "caddy", "backup", "monitor")
FULL_ID_RE = re.compile(r"[0-9a-f]{64}")

L1 = ("status", "logs", "cert-status")
L2 = ("test-alert", "start", "restart", "stop", "backup", "compact", "restore-verify")
L3 = ("deploy", "rotate-password", "restore-drill", "enable-backup-schedule",
      "pause-backup", "resume-backup")
INTERNAL = ("collect", "scheduled-backup")
CERT_ACTIONS = ("cert-check", "cert-recover")
L2 += CERT_ACTIONS
LEVELS = {name: "L1" for name in L1}
LEVELS.update({name: "L2" for name in L2})
LEVELS.update({name: "L3" for name in L3})
LEVELS.update({name: "INTERNAL" for name in INTERNAL})

COLLECT_CRON = "*/5 * * * * root {root}/scripts/ops.sh collect"
BACKUP_CRON = "20 3 * * * root {root}/scripts/ops.sh scheduled-backup"
SUDOERS_L1 = ("status", "status --json", "logs couchdb", "logs caddy", "logs backup", "logs monitor",
              "cert-status")

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FAILED = 3
EXIT_DENIED = 4


class Call(NamedTuple):
    command: str
    args: object
    scope: object
    env: dict
    out: object
    stdin: object = None


def confirm(action, actual_scope, approved_action, approved_scope):
    """L2 当次授权：动作与实际作用域必须与批准参数 1:1 相等。"""
    if (action, actual_scope) != (approved_action, approved_scope):
        raise ValueError("本次动作或目标未获确认")


def configured_vaults(env):
    """受控部署映射来源（设计 §4.1.3 / P2-4B）：部署目录 docker/.env 中的 VAULT_MAPPINGS。

    不依赖管理员预先导出整份 .env，也不允许进程环境里的旧单库映射覆盖实际五库配置：
    环境变量存在且与部署映射不一致时明确失败。来源缺失、不可读或映射不合规同样抛
    ValueError，由调用方按参数错误返回 2，绝不静默退化为空集合。
    """
    deploy = importlib.import_module("opslib.deploy")
    try:
        mappings = deploy.load_effective_mappings(environ=env)
    except ValueError as exc:
        raise ValueError(f"部署映射不可用：{exc}") from None
    return tuple(item["db_name"] for item in mappings)


def actual_scope(command, args, env):
    """从解析后的业务参数计算实际作用域；参数不合法抛 ValueError（调用方返回 2）。"""
    if command in CERT_ACTIONS:
        return "caddy-only"
    if command == "test-alert":
        return "feishu"
    if command in ("start", "restart"):
        return "all-services" if getattr(args, "all", False) else "couchdb"
    if command == "stop":
        return "all-services" if getattr(args, "all", False) else "couchdb-only"
    if command == "backup":
        return "all-vaults"
    if command == "compact":
        vault = getattr(args, "vault", None)
        # 先核验受控部署映射来源：缺失、非法或与环境变量不一致时明确失败，
        # 绝不在无法确认实际部署库集合的情况下接受 all。
        configured = configured_vaults(env)
        if vault != "all" and vault not in configured:
            raise ValueError("compact 目标必须是已配置的库名或 all")
        return vault
    if command == "restore-verify":
        snapshot = getattr(args, "snapshot", None)
        if snapshot is None:
            return "latest-complete"
        if not FULL_ID_RE.fullmatch(snapshot):
            raise ValueError("restore-verify 的 --snapshot 必须是 64 位完整 ID")
        return snapshot
    return None


def authorize(command, *, agent, sudo_user, isatty, euid=None):
    """返回 None 表示放行，否则返回拒绝原因。

    先核验实际身份与 sudo 来源，再核验命令等级。--agent 只有在 SUDO_USER=ops-agent
    的受控包装器路径上才算数；ops-probe 即使带 --agent 或 PTY 也只允许 L1。
    通过 sudo 在管理员交互终端执行的非受限管理员是 H3 的合法部署路径；无 sudo
    来源的普通用户不能借 isatty 冒充。内部命令只接受受控 root 调度。
    """
    level = LEVELS.get(command)
    if level is None:
        return f"未知命令：{command}"
    su = "" if sudo_user is None else str(sudo_user)
    if level == "L3" and (euid != 0 or not isatty):
        return "L3 命令需要 root 权限和管理员交互终端"
    if su == "ops-probe":
        return None if level == "L1" else f"ops-probe 仅可执行 L1 命令：{command}"
    if su == "ops-agent":
        if not agent:
            return "ops-agent 只能经 ops-agent-exec.sh 包装器调用"
        if level == "L1" or level == "L2":
            return None
        return f"Agent 包装器拒绝 {level} 命令：{command}"
    if agent:
        return f"只有 ops-agent 的受控包装器可以使用 --agent：{command}"
    if su:
        # H3：经 sudo 的合法管理员在交互终端可执行部署/维护命令；内部任务不属此列。
        if level == "INTERNAL":
            return f"内部任务仅可由受控 root 调度：{command}"
        if isatty and level in ("L1", "L2", "L3"):
            return None
        return f"sudo 管理员来源必须从交互终端执行：{command}"
    if level == "INTERNAL":
        if isatty:
            return f"内部任务仅可由受控 root 调度：{command}"
        if euid is not None and euid != 0:
            return f"内部任务仅可由受控 root 调度：{command}"
        return None
    if level == "L3" and not isatty:
        return "L3 命令必须在管理员交互终端执行"
    return None


def needs_confirmation(level, *, agent, isatty):
    return level == "L2" and (agent or not isatty)


# ------------------------------------------------------------------ 只读查询
def read_published_status(env=None):
    """只读固定发布目录的 status.json；未发布或不可读返回 None，不产生任何副作用。"""
    try:
        return json.loads(Path(STATUS_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_published_log(source, env=None):
    try:
        return json.loads((Path(LOG_SUMMARY_DIR) / f"{source}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


ALLOWED_HOST_KEYS = ("sampled_at", "caddy_up", "couchdb_up", "cert_days_left", "disk_used_pct",
                      "disk_free_bytes", "mem_avail_bytes", "swap_used_bytes",
                      "cert_mode", "cert_hours_left")
ALLOWED_VAULT_KEYS = ("db_status", "log_window_status", "file_bytes", "active_bytes", "external_bytes",
                      "est_frag_bytes", "doc_count", "doc_del_count", "last_ok_req_at",
                      "last_seq_change_at", "seq_baseline_at", "win_ok_reqs", "win_auth_err_reqs",
                      "win_server_err_reqs", "win_server_err_unexpected", "win_server_err_expected")
ALLOWED_MAINTENANCE_KEYS = ("stop_mode", "active_job", "job_started_at", "job_deadline_at")
# P2-3：最近一次尝试与最近一次完整成功备份分开输出，字段与 monitor.sanitize 的白名单一致。
ALLOWED_BACKUP_ATTEMPT_KEYS = ("run_id", "trigger_source", "started_at", "finished_at",
                               "stop_duration_sec", "paths_verified", "restic_exit_code", "is_complete",
                               "snapshot_id", "couchdb_restored", "couchdb_restored_at", "error_summary")
ALLOWED_BACKUP_COMPLETE_KEYS = ("run_id", "trigger_source", "started_at", "finished_at",
                                "snapshot_id", "couchdb_restored")
ALLOWED_BACKUP_KEYS = ("schedule_enabled", "paused", "last_complete_at", "attempt", "latest_complete")
ALLOWED_COS_KEYS = ("ref_dedup_bytes", "stale")


def status_view(data):
    """把已发布快照收敛为允许字段；未知字段一律丢弃，未知结构返回 None。"""
    if not isinstance(data, dict):
        return None

    def pick(source, keys):
        source = source if isinstance(source, dict) else {}
        return {key: source.get(key) for key in keys}

    def pick_nested(source, keys, nested):
        """嵌套结构同样按白名单收敛。

        与 status.json 保持同一空值语义：源为 null 或结构未知时整块输出 null，
        不展开成字段全为 null 的对象，也不透传任何原始字段。
        """
        source = source if isinstance(source, dict) else {}
        view = pick(source, keys)
        for name, inner in nested.items():
            block = source.get(name)
            view[name] = pick(block, inner) if isinstance(block, dict) else None
        return view

    host = pick(data.get("host"), ALLOWED_HOST_KEYS)
    evidence = (data["host"].get("couchdb_recovery") if isinstance(data.get("host"), dict) else None)
    if isinstance(evidence, str) and evidence in COUCHDB_RECOVERY_LABELS:
        host["couchdb_recovery"] = evidence
    vaults = data.get("vaults")
    alerts = data.get("alerts")
    return {
        "sampled_at": data.get("sampled_at"),
        "maintenance": pick(data.get("maintenance"), ALLOWED_MAINTENANCE_KEYS),
        "backup": pick_nested(data.get("backup"), ALLOWED_BACKUP_KEYS,
                              {"attempt": ALLOWED_BACKUP_ATTEMPT_KEYS,
                               "latest_complete": ALLOWED_BACKUP_COMPLETE_KEYS}),
        "host": host,
        "cos": pick(data.get("cos"), ALLOWED_COS_KEYS),
        "vaults": {name: pick(vault, ALLOWED_VAULT_KEYS)
                   for name, vault in sorted(vaults.items())} if isinstance(vaults, dict) else {},
        "alerts": [public_alert(item) for item in alerts] if isinstance(alerts, list) else [],
    }


def render_status_text(view):
    """只读表格输出：允许字段，缺测显示 unknown。

    嵌套块（backup.attempt / backup.latest_complete）为 null 时输出「无记录」，
    与 status.json 及 `ops.sh status --json` 的 null 语义保持一致。
    """
    nested_keys = ("attempt", "latest_complete")

    def fmt(value):
        return "unknown" if value is None else value

    lines = [f"sampled_at: {fmt(view['sampled_at'])}"]
    for group in ("maintenance", "backup", "host", "cos"):
        for key, value in view[group].items():
            if isinstance(value, dict):
                # 备份的 attempt / latest_complete 为嵌套白名单结构，逐字段展开为独立行。
                for inner_key, inner_value in value.items():
                    lines.append(f"{group}.{key}.{inner_key}: {fmt(inner_value)}")
            elif group == "backup" and key in nested_keys and value is None:
                lines.append(f"{group}.{key}: 无记录")
            else:
                lines.append(f"{group}.{key}: {fmt(value)}")
    for name, vault in view["vaults"].items():
        for key, value in vault.items():
            lines.append(f"vault:{name}.{key}: {fmt(value)}")
    for item in view["alerts"]:
        line = f"alert: {fmt(item['rule_id'])} {fmt(item['target'])} {fmt(item['severity'])} {fmt(item['state'])}"
        if item.get("continuity"):
            line += " · " + ALERT_CONTINUITY_LABELS[item["continuity"]]
        lines.append(line)
    return "\n".join(lines) + "\n"


def handle_status(call):
    view = status_view(read_published_status(call.env))
    if call.args.as_json:
        payload = view if view is not None else {"sampled_at": None, "state": "unknown"}
        call.out.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        return EXIT_OK
    if view is None:
        call.out.write("状态：未知（尚未发布）\n")
        return EXIT_OK
    call.out.write(render_status_text(view))
    return EXIT_OK


def handle_cert_status(call):
    view = status_view(read_published_status(call.env)) or {}
    host = view.get("host") or {}
    keys = ("sampled_at", "caddy_up", "cert_mode", "cert_days_left", "cert_hours_left")
    summary = {key: host.get(key) for key in keys}
    call.out.write(json.dumps(summary, sort_keys=True) + "\n")
    return EXIT_OK


def handle_logs(call):
    summary = read_published_log(call.args.source, call.env)
    if summary is None:
        call.out.write(f"{call.args.source}：未知（尚未发布摘要）\n")
        return EXIT_OK
    from opslib.monitor import public_log_summary
    view = public_log_summary(call.args.source, summary)
    if view["counts"] is None:
        call.out.write(f"{call.args.source}：未知（缺少可信采集数据）\n")
    else:
        call.out.write(f"{call.args.source}：{json.dumps(view, sort_keys=True)}\n")
    return EXIT_OK


def not_wired(call):
    call.out.write(f"{call.command}：尚未接通生产动作，本轮未执行任何操作\n")
    return EXIT_FAILED


# ------------------------------------------------------------------ cron 与 sudoers 渲染
def _has_backup_line(text, root):
    return any(line.strip() == BACKUP_CRON.format(root=root) for line in text.splitlines())


def render_cron(root, *, backup_enabled=False, existing=None):
    """渲染 /etc/cron.d/obsidian-livesync：采集任务恒为一条；每日停库备份默认不开启。

    existing 给出时保留其中已启用的每日备份任务，重复部署不回退启用状态；挂起状态保存在
    状态库，由任务运行时检查，不写入 cron。每项任务恰好一条，文件以换行结尾。
    """
    if existing and _has_backup_line(existing, root):
        backup_enabled = True
    lines = [COLLECT_CRON.format(root=root)]
    if backup_enabled:
        lines.append(BACKUP_CRON.format(root=root))
    return "\n".join(lines) + "\n"


def write_atomic(path, text, mode=0o644):
    """同目录唯一临时文件 + os.replace 原子替换。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def render_sudoers(root):
    """ops-probe 仅放行 L1 完整命令行；ops-agent 仅放行专用包装器。无通配符、无 SETENV。"""
    wrapper = f"{root}/scripts/ops-agent-exec.sh"
    l1 = ", \\\n    ".join(f"{root}/scripts/ops.sh {cmd}" for cmd in SUDOERS_L1)
    return (f"Cmnd_Alias OBSIDIAN_L1 = \\\n    {l1}\n\n"
            f"ops-probe ALL=(root) NOPASSWD: OBSIDIAN_L1\n"
            f"ops-agent ALL=(root) NOPASSWD: {wrapper}\n\n"
            "Defaults!OBSIDIAN_L1 env_reset\n"
            "Defaults!OBSIDIAN_L1 !setenv\n")


# ------------------------------------------------------------------ 远端清理（L3，仅人工）
def _restic(runner, args):
    code, out = runner(["restic", "-o", "s3.bucket-lookup=dns", *args])
    return code, out


def prune_remote(protected, receipt, runner, out, confirm_fn, clock=None):
    """受控维护端人工清理：独立回执核对 + 全 ID 保护比对后仅对最终非空集合执行 forget。

    P1-2：保护依据必须来自生产端本次 pause-backup 签发的回执（receipt），不得仅依靠
    两个同来源的命令行参数相等。回执缺失、格式错误、摘要不符、ID 不一致或超出时效时，
    在任何真实删除操作之前拒绝。

    P2-3：回执时效在三个时点各核验一次——预演前、第一次人工确认之后（实际 forget 之前）、
    第二次人工确认之后（实际 prune 之前）。等待交互确认期间回执可能已经过期，回执失效即
    终止后续破坏性操作；待删集合为空时 prune 前同样核验。forget 已经完成而 prune 前回执
    失效时，明确报告已完成阶段并保持生产挂起。clock 为可注入时钟（返回 Unix 纪元秒的
    可调用对象），默认 time.time。返回 (退出码, 最终待删全 ID 列表)。
    """
    storage = importlib.import_module("opslib.storage")
    if not FULL_ID_RE.fullmatch(protected or ""):
        out.write("保护快照 ID 无效，未执行任何删除\n")
        return EXIT_USAGE, []
    if receipt is None or (isinstance(receipt, str) and not receipt.strip()):
        out.write("缺少本次生产挂起回执，未执行任何删除\n")
        return EXIT_USAGE, []
    try:
        data = storage.parse_pause_receipt(receipt)
    except ValueError:
        out.write("本次生产挂起回执格式错误，未执行任何删除\n")
        return EXIT_USAGE, []
    tick = clock if callable(clock) else time.time

    def receipt_valid(stage):
        ok, reason = storage.verify_pause_receipt(data, protected, tick())
        if not ok:
            if stage == "预演前":
                out.write(f"本次生产挂起回执无法核对（{reason}），未执行任何删除\n")
            else:
                out.write(f"本次生产挂起回执在{stage}已失效（{reason}），终止后续操作\n")
        return ok

    if not receipt_valid("预演前"):
        return EXIT_USAGE, []
    receipt_id = data["full_id"]
    code, raw = _restic(runner, ["snapshots", protected, "--json"])
    if code != 0:
        out.write("无法解析保护快照，未执行任何删除\n")
        return EXIT_FAILED, []
    code, dry_run_raw = _restic(runner, ["forget", "--keep-daily", "7", "--keep-weekly", "4",
                                         "--keep-monthly", "6", "--dry-run", "--json"])
    if code != 0:
        # 预演失败即终止：即使 stdout 是合法 JSON（空数组或带候选 ID）也不得继续。
        out.write("清理预演失败，未执行任何删除\n")
        return EXIT_FAILED, []
    try:
        full_id = storage.resolve_full_id(json.loads(raw), protected)
        groups = json.loads(dry_run_raw)
        # 最终待删集合二次检查：仓库内解析出的保护全 ID 必须与本次回执一致
        final = storage.removals(groups, full_id, receipt_id)
    except (ValueError, TypeError):
        out.write("预演结果无法核对，未执行任何删除\n")
        return EXIT_FAILED, []
    if full_id in final:
        out.write("保护快照出现在待删集合，未执行任何删除\n")
        return EXIT_FAILED, []
    out.write(f"保护快照：{full_id}\n待删快照：{len(final)} 个\n")
    for item in final:
        out.write(f"  {item}\n")
    forget_done = False
    if not final:
        out.write("待删集合为空，跳过 forget\n")
    else:
        if not confirm_fn("确认对上述快照执行 forget？"):
            out.write("未确认，保留生产挂起\n")
            return EXIT_FAILED, final
        if not receipt_valid("第一次确认后、forget 前"):
            return EXIT_USAGE, final
        if _restic(runner, ["forget", *final])[0] != 0:
            out.write("forget 失败，保留生产挂起\n")
            return EXIT_FAILED, final
        forget_done = True
    if not confirm_fn("确认执行 prune（不可逆）？"):
        out.write("未确认 prune，保留生产挂起\n")
        return EXIT_FAILED, final
    if not receipt_valid("第二次确认后、prune 前"):
        if forget_done:
            out.write("forget 已完成，prune 未执行；生产保持挂起，请由管理员重新取得本次挂起回执\n")
            return EXIT_FAILED, final
        return EXIT_USAGE, final
    if _restic(runner, ["prune"])[0] != 0 or _restic(runner, ["check"])[0] != 0:
        out.write("prune 或 check 失败，保留生产挂起\n")
        return EXIT_FAILED, final
    out.write("清理完成，请由管理员核对后执行 resume-backup\n")
    return EXIT_OK, final


def _default_commands():
    """延迟导入：只有默认分派才加载宿主机接口与命令处理器。"""
    from opslib import commands
    return dict(commands.COMMANDS)


HANDLERS = _default_commands()
HANDLERS.update({"status": handle_status, "logs": handle_logs})
HANDLERS["cert-status"] = handle_cert_status


# ------------------------------------------------------------------ 解析与分派
def build_parser():
    parser = argparse.ArgumentParser(prog="ops_engine.py", allow_abbrev=False,
                                     description="Obsidian 同步部署运维入口")
    parser.add_argument("--agent", action="store_true", help="由 ops-agent-exec.sh 包装器调用")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name):
        return sub.add_parser(name, allow_abbrev=False)

    def confirm_opts(p):
        p.add_argument("--confirm-action", action="append", default=[])
        p.add_argument("--confirm-scope", action="append", default=[])

    p = add("status")
    p.add_argument("--json", action="store_true", dest="as_json")
    add("logs").add_argument("source", choices=LOG_SOURCES)
    add("cert-status")

    confirm_opts(add("test-alert"))
    for name in CERT_ACTIONS:
        confirm_opts(add(name))
    for _name in ("start", "restart"):
        _p = add(_name)
        _p.add_argument("--all", action="store_true")
        confirm_opts(_p)
    p = add("stop")
    p.add_argument("--all", action="store_true")
    confirm_opts(p)
    p = add("backup")
    p.add_argument("--window-minutes", type=int, default=None)
    confirm_opts(p)
    p = add("compact")
    p.add_argument("vault")
    confirm_opts(p)
    p = add("restore-verify")
    p.add_argument("--snapshot")
    confirm_opts(p)

    add("deploy").add_argument("--init-backup-repo", action="store_true")
    add("rotate-password").add_argument("vault")
    p = add("restore-drill")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--publish", default=None)
    for name in ("enable-backup-schedule", "pause-backup", "resume-backup"):
        add(name)
    for name in INTERNAL:
        add(name)
    return parser


def _single(values, label):
    if len(values) > 1:
        raise ValueError(f"{label} 重复给出")
    return values[0] if values else None


def main(argv=None, *, env=None, stdin=None, stdout=None, handlers=None, isatty=None, euid=None):
    env = os.environ if env is None else env
    out = stdout or sys.stdout
    stdin = stdin or sys.stdin
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    command = args.command
    if command not in LEVELS:
        out.write(f"未知命令：{command}\n")
        return EXIT_USAGE
    level = LEVELS[command]
    if isatty is None:
        isatty = bool(getattr(stdin, "isatty", lambda: False)())
    if euid is None:
        euid = getattr(os, "geteuid", lambda: 0)()
    reason = authorize(command, agent=args.agent, sudo_user=env.get("SUDO_USER", ""),
                       isatty=isatty, euid=euid)
    if reason:
        out.write(f"拒绝：{reason}\n")
        return EXIT_DENIED
    if handlers is None and level != "L1":
        from opslib import hostio as _hostio
        problem = _hostio.trusted_layout_problem(env)
        if problem:
            out.write(f"拒绝：{problem}\n")
            return EXIT_DENIED
    try:
        approved_action = _single(getattr(args, "confirm_action", []), "--confirm-action")
        approved_scope = _single(getattr(args, "confirm_scope", []), "--confirm-scope")
        scope = actual_scope(command, args, env)
    except ValueError as exc:
        out.write(f"参数错误：{exc}\n")
        return EXIT_USAGE
    if command in CERT_ACTIONS or needs_confirmation(level, agent=args.agent, isatty=isatty):
        try:
            confirm(command, scope, approved_action, approved_scope)
        except ValueError as exc:
            out.write(f"拒绝：{exc}\n")
            return EXIT_USAGE
    handler = (handlers or HANDLERS).get(command)
    if handler is None:
        out.write(f"拒绝：未知命令 {command}\n")
        return EXIT_USAGE
    call = Call(command, args, scope, env, out, stdin)
    return handler(call)


if __name__ == "__main__":
    sys.exit(main())
