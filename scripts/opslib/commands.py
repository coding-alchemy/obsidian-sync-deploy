"""D1–D5 默认命令处理器：把业务命令（含 L2 cert-check/cert-recover）接到宿主机接口和已有判定库。

所有外部交互都经过 ``opslib.hostio.Host`` 的固定 Program+argv、回环 HTTP 与本地
文件接口；测试通过显式传入替身 host 替换（不以环境变量选择测试执行器）。
所有失败只回传固定、脱敏的中文文案；异常对象文本不进入输出。
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path

from . import deploy, hostio, monitor, state, storage

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FAILED = 3


class CommandError(Exception):
    """固定文案的业务拒绝。"""


def _say(call, text):
    call.out.write(text + "\n")


def _reject(call, text, code=EXIT_FAILED):
    call.out.write("拒绝：" + text + "\n")
    return code


def _fail(call, text= "操作失败"):
    call.out.write("失败：" + text + "\n")
    return EXIT_FAILED


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #
def _host(call, host):
    return host if host is not None else hostio.Host(call.env)


def _mappings(call):
    return deploy.load_effective_mappings(environ=call.env)


def _now(host):
    return int(host.now())


def _restic(host, args, timeout=60):
    """所有 restic 子进程显式带受控环境（restic.env + RESTIC_PASSWORD_FILE）。

    配置不可读或缺少必要字段时直接拒绝，绝不回退 env=None 或用继承环境重试。
    """
    maker = getattr(host, "restic_env", None)
    if not callable(maker):
        raise hostio.HostError("restic 配置不可读")
    env = maker()
    return host.run(["restic", "-o", "s3.bucket-lookup=dns", *args], timeout=timeout, env=env)


_BCRYPT_RE = re.compile(r"^\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}$")


def _valid_bcrypt_hash(value: str) -> bool:
    return bool(isinstance(value, str) and len(value) == 60 and _BCRYPT_RE.match(value))


def _validate_deploy_directory(path, *, extra_owner=None):
    """读校验已有目录及祖先，允许尚未创建的叶子。"""
    if (not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts
            or path.resolve() != path):
        raise CommandError("部署路径必须为无别名的绝对路径")
    owners = {0, os.geteuid()}
    for directory in (path, *path.parents):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISDIR(info.st_mode)
                or (info.st_uid not in owners and (directory != path or info.st_uid != extra_owner))):
            raise CommandError("部署目录类型或属主不安全")
        # 允许固定的 root 粘滞祖先目录，目标目录仍不得由其他用户写入。
        if info.st_mode & 0o022 and not (directory != path and info.st_uid == 0
                                         and info.st_mode & stat.S_ISVTX):
            raise CommandError("部署目录可被其他用户写入")


def _validate_deploy_path_file(path, *, required=False, extra_owner=None):
    _validate_deploy_directory(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if required:
            raise CommandError(f"Compose 挂载源缺失：{path.name}") from None
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid not in (0, os.geteuid(), extra_owner) or info.st_mode & 0o022):
        raise CommandError("部署文件类型、属主或权限不安全")
    if required:
        if not info.st_mode & stat.S_IRUSR:
            raise CommandError(f"Compose 挂载源不可读：{path.name}")
        with path.open("rb"):
            pass


def _overlap(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _validate_deploy_paths(host):
    # 在首次创建锁或状态前验证，避免给冲突路径 chmod 或把敏感目录交给 Caddy。
    _validate_deploy_directory(host.project_root)
    _validate_deploy_path_file(host.env_file)
    if not host.env_file.is_relative_to(host.project_root):
        raise CommandError("部署环境文件须在工程目录内")
    hostio.require_private_file(host.env_file)
    compose_dir = host.compose_file.parent
    # CouchDB 镜像入口会把可写 local.ini 变为 5984 所有的 0644 文件。
    _validate_deploy_path_file(compose_dir / "config/livesync.ini", required=True, extra_owner=5984)
    _validate_deploy_path_file(compose_dir / "scripts/couchdb-init.sh", required=True)
    data = host.data_root
    children = (host.dashboard_dir, host.state_dir, host.caddy_log_dir,
                data / "couchdb-data", data / "couchdb-config")
    protected = (host.project_root, host.secrets_dir)
    _validate_deploy_directory(data)
    for path in (*protected, *children):
        _validate_deploy_directory(path, extra_owner=5984 if path in children[-2:] else None)
    if (any(_overlap(data, p) for p in protected)
            or any(data.is_relative_to(p) for p in children)):
        raise CommandError("部署数据根与其它目录重叠")
    independent = (*protected, *children)
    for i, path in enumerate(independent):
        if any(_overlap(path, other) for other in independent[:i]):
            raise CommandError("部署目录相互重叠")

    hostio.require_private_dir(host.secrets_dir)
    if host.state_dir.exists():
        hostio.require_private_dir(host.state_dir)
    for path in (host.restic_env_path, host.restic_password_path):
        if not path.is_relative_to(host.secrets_dir):
            raise CommandError("备份凭据须在受限凭据目录内")
        _validate_deploy_path_file(path)
        hostio.require_private_file(path)
    for path in (host.compose_file, host.caddy_template, host.caddy_rendered,
                 host.project_root / "DEPLOYED_COMMIT",
                 host.compose_file.with_name("DEPLOYED_IMAGES.txt"), host.state_db_path, host.lock_path,
                 host.state_dir / "ops.db-wal", host.state_dir / "ops.db-shm",
                 host.cron_path, host.sudoers_path, host.logrotate_path):
        _validate_deploy_path_file(path)
    for deploy_file in (host.cron_path, host.sudoers_path, host.logrotate_path):
        if any(_overlap(deploy_file, directory) for directory in (data, *independent)):
            raise CommandError("宿主机安装文件与部署数据目录重叠")

    allowed = {"index.html", "status.json", "logs",
               *(f"logs/{source}.json" for source in ("couchdb", "caddy", "backup", "monitor"))}
    for path in host.dashboard_dir.rglob("*"):
        relative = path.relative_to(host.dashboard_dir).as_posix()
        temp = re.fullmatch(r"\.(.+)\.[0-9]+\.[0-9a-f]{32}\.tmp", path.name)
        if relative not in allowed and (temp is None
                                         or path.with_name(temp[1]).relative_to(host.dashboard_dir).as_posix()
                                         not in allowed - {"logs"}):
            raise CommandError("看板目录含非发布文件")
        if relative == "logs":
            _validate_deploy_directory(path)
        else:
            _validate_deploy_path_file(path)


def _ensure_host_layout(host):
    """持锁后创建已核验布局，按设计 §2.2 设置目录权限。"""
    layout = ((host.state_dir, 0o700), (host.data_root, 0o750),
              (host.dashboard_dir, 0o755), (host.caddy_log_dir, 0o750),
              (host.secrets_dir, 0o700))
    try:
        for path, mode in layout:
            p = Path(path)
            if p.is_symlink():
                raise CommandError("部署目录不能是符号链接")
            p.mkdir(parents=True, exist_ok=True)
            os.chmod(p, mode)
        for name in ("couchdb-data", "couchdb-config"):
            (Path(host.data_root) / name).mkdir(exist_ok=True)
        os.chown(host.data_root, 0, 5984)
    except OSError:
        raise CommandError("部署目录初始化失败") from None


def _load_config_or_fail(call, host):
    try:
        host.values()
    except hostio.HostError as exc:
        raise CommandError(str(exc)) from None


def _open(call, host):
    return state.open_state(host.state_db_path)


def _close(conn):
    try:
        conn.close()
    except Exception:
        pass


def _get_stop_mode(conn):
    row = conn.execute("SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()
    return row[0] if row else "none"


def _health_up(host):
    """带鉴权的 /_up == 200（本机 5984）。只返回布尔，不返回响应正文。"""
    try:
        result = host.couch("GET", "/_up")
        return getattr(result, "status", 0) == 200
    except Exception:
        return False


def _admin_ok(host, expected):
    try:
        result = host.couch("GET", "/_session")
        return result.status == 200 and deploy.admin_session_ok(result.body, expected)
    except Exception:
        return False


def _probe_couchdb_health(host):
    """记录成功鉴权探活的起止时间，失败返回 None。"""
    started_at = _now(host)
    if _health_up(host):
        return started_at, _now(host)
    return None


def _sleep_backoff(host, attempts=5):
    """有限重试，返回首次成功的鉴权探活时段。"""
    for _ in range(attempts):
        recovery = _probe_couchdb_health(host)
        if recovery is not None:
            return recovery
        try:
            host.sleep(1)
        except Exception:
            break
    return None


# --------------------------------------------------------------------------- #
# D2 deploy / rotate-password / start / stop / restart
# --------------------------------------------------------------------------- #
def _require_deploy_templates(host):
    """A2.1 模板、镜像 digest、bcrypt 与目录权限预检。"""
    text = hostio.read_text(host.compose_file, "Compose 模板")
    bad = deploy.check_pinned_images(text)
    if bad:
        raise CommandError("Compose 镜像未固定到版本@sha256 摘要，拒绝部署")
    if not host.env_file.is_file():
        raise CommandError("部署环境文件不存在")
    try:
        hostio.require_private_file(host.env_file, modes=(0o600,))
    except hostio.HostError as exc:
        raise CommandError(str(exc)) from None
    for key in ("COUCHDB_USER", "COUCHDB_PASSWORD", "COUCHDB_DOMAIN", "DASHBOARD_USER", "ACME_EMAIL"):
        try:
            host.require(key)
        except hostio.HostError as exc:
            raise CommandError(str(exc)) from None
    domain = host.get("COUCHDB_DOMAIN")
    email = host.get("ACME_EMAIL")
    try:
        deploy.endpoint_kind(domain)
    except ValueError:
        raise CommandError("同步地址无效") from None
    if (not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[A-Za-z]{2,63}", email)
            or email.lower().endswith(".invalid")):
        raise CommandError("ACME_EMAIL 无效")
    if not _valid_bcrypt_hash(host.get("DASHBOARD_PASSWORD_HASH") or ""):
        raise CommandError("DASHBOARD_PASSWORD_HASH 不是受支持的 bcrypt 哈希")
    # 模板占位值必须由 H3 在目标主机填充；这里统一由 load_effective_mappings 校验。
    try:
        mappings = deploy.load_effective_mappings(environ=host.env)
    except ValueError as exc:
        raise CommandError(f"部署映射不可用：{exc}") from None
    return mappings


def _vault_fetch(host):
    """每个响应保留 (HTTP 状态, JSON 正文) 两元组，供 classify_vault 严格判定。"""
    def pair(result):
        return (getattr(result, "status", None), getattr(result, "body", None))

    def fetch(mapping):
        db = mapping["db_name"]
        user = mapping["user_name"]
        return (pair(host.couch("GET", "/" + db)),
                pair(host.couch("GET", "/_users/org.couchdb.user:" + user)),
                pair(host.couch("GET", "/" + db + "/_security")))
    return fetch


def _password_entries(path):
    if not path.exists() and not path.is_symlink():
        return {}
    hostio.require_private_file(path)
    entries = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not all(parts) or tuple(parts[:2]) in entries:
            raise CommandError("待交付密码条目无效或冲突")
        entries[tuple(parts[:2])] = parts[2]
    return entries


def _write_password_entries(path, entries):
    from ops_engine import write_atomic
    if entries:
        write_atomic(path, "".join(f"{db}\t{user}\t{password}\n"
                                   for (db, user), password in entries.items()), 0o600)
    else:
        path.unlink(missing_ok=True)


def _member_request(host, method, path, auth, body=None):
    result = host.couch(method, path, body, auth=auth)
    return result.status, result.body


def _member_credential_status(host, user, password):
    try:
        status, body = _member_request(host, "GET", "/_session", (user, password))
    except (OSError, hostio.HostError):
        return "unknown"
    if isinstance(body, dict):
        if body.get("ok") is True and deploy.member_session_ok(status, body, user):
            return "verified"
        if status == 401 and body.get("error") == "unauthorized" and body.get("reason"):
            return "rejected"
    return "unknown"


def _create_vault(host, mapping, password):
    """按 A2 建库 / 建账号 / 写五字段 ACL。仅在 plan 的 create 项上调用。"""
    db, user = mapping["db_name"], mapping["user_name"]
    r = host.couch("PUT", "/" + db)
    if getattr(r, "status", 0) not in (200, 201, 202):
        raise CommandError("创建业务库失败，保留现场")
    doc = {"_id": "org.couchdb.user:" + user, "name": user, "type": "user",
           "roles": [], "password": password}
    r = host.couch("PUT", "/_users/org.couchdb.user:" + user, doc)
    if getattr(r, "status", 0) not in (200, 201):
        raise CommandError("创建同步账号失败，保留现场")
    security = {"admins": {"names": [], "roles": []},
                "members": {"names": [user], "roles": []}}
    r = host.couch("PUT", "/" + db + "/_security", security)
    if getattr(r, "status", 0) not in (200, 201):
        raise CommandError("写入业务库 ACL 失败，保留现场")
    # 回读并逐项核验五字段 ACL。
    action, _ = deploy.classify_vault(mapping, *_vault_fetch(host)(mapping))
    if action != "exists_ok":
        raise CommandError("新建业务库 ACL 回读核验失败，保留现场")


def _compose_image_refs(host):
    text = hostio.read_text(host.compose_file, "Compose 模板")
    refs = []
    for line in text.splitlines():
        if line.strip().startswith("image:"):
            refs.append(line.split(":", 1)[1].strip().strip('"').strip("'"))
    return refs


def _service_image_ref(host, service):
    """按服务名取 Compose 中该服务的 image 引用（不依赖镜像列表顺序）。"""
    text = hostio.read_text(host.compose_file, "Compose 模板")
    current = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 2 and line.strip().endswith(":"):
            current = line.strip()[:-1].strip()
        elif current == service and line.strip().startswith("image:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'")
    raise CommandError(f"Compose 缺少 {service} 服务镜像")


def _probe_couchdb_image_curl(host):
    """部署前隔离探测 CouchDB 固定镜像内是否有可用的 curl（设计 §4.1.1）。"""
    ref = _service_image_ref(host, "couchdb")
    if not ref or deploy.check_pinned_images("image: " + ref):
        raise CommandError("CouchDB 服务镜像未固定到版本与 digest")
    probe = host.run(["docker", "run", "--rm", "--network", "none", ref, "curl", "--version"], timeout=30)
    if getattr(probe, "returncode", 1) != 0:
        raise CommandError("CouchDB 固定镜像 curl 能力探测失败")
    return True


_CADDY_APPLIED_KEY = "caddy_applied_config_sha256"
_CADDY_APPLIED_ADDRESS_KEY = "caddy_applied_address_sha256"


def _validate_caddy_candidate(host, rendered):
    """用 Caddy 自身校验候选配置；四个变量走进程环境，值不进 argv。"""
    image = _service_image_ref(host, "caddy")
    values = {}
    for key in ("COUCHDB_DOMAIN", "ACME_EMAIL", "DASHBOARD_USER", "DASHBOARD_PASSWORD_HASH"):
        value = host.get(key) or ""
        if not value:
            raise CommandError("Caddy 配置校验缺少变量：" + key)
        values[key] = value
    fd, name = tempfile.mkstemp(prefix=".Caddyfile.candidate-", dir=str(host.caddy_log_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        env = dict(values)
        env["PATH"] = os.environ.get("PATH", "")
        r = host.run(["docker", "run", "--rm", "--network", "none",
                      "-e", "COUCHDB_DOMAIN", "-e", "ACME_EMAIL", "-e", "DASHBOARD_USER",
                      "-e", "DASHBOARD_PASSWORD_HASH", "--entrypoint", "caddy",
                      "-v", f"{name}:/etc/caddy/Caddyfile:ro", image,
                      "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
                     timeout=30, env=env)
        if getattr(r, "returncode", 1) != 0:
            raise CommandError("Caddy 配置校验失败")
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def _apply_caddy_config(host, conn, rendered):
    """候选有变化或未应用时校验→原子写→只重建 Caddy；完全相同仍走普通 up。"""
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    address_digest = hashlib.sha256(host.require("COUCHDB_DOMAIN").encode("utf-8")).hexdigest()
    try:
        disk = host.caddy_rendered.read_text(encoding="utf-8")
    except OSError:
        disk = None
    if state.get_kv(conn, _CADDY_APPLIED_KEY, "") == digest and disk == rendered:
        r = host.compose("up", "-d", "--no-deps", "caddy")
        if not getattr(r, "ok", False):
            raise CommandError("Caddy 启动失败")
        if state.get_kv(conn, _CADDY_APPLIED_ADDRESS_KEY) != address_digest:
            state.set_kv(conn, _CADDY_APPLIED_ADDRESS_KEY, address_digest, _now(host))
            conn.commit()
        return False
    _validate_caddy_candidate(host, rendered)
    from ops_engine import write_atomic
    write_atomic(host.caddy_rendered, rendered)
    r = host.compose("up", "-d", "--no-deps", "--force-recreate", "caddy")
    if not getattr(r, "ok", False):
        raise CommandError("Caddy 配置应用失败")
    state.set_kv(conn, _CADDY_APPLIED_KEY, digest, _now(host))
    state.set_kv(conn, _CADDY_APPLIED_ADDRESS_KEY, address_digest, _now(host))
    conn.commit()
    return True


def _verify_version_records(host, allow_generate=False):
    """核验 DEPLOYED_COMMIT 与 docker/DEPLOYED_IMAGES.txt 的可追溯版本记录。

    首次部署允许在固定 Compose 已全部固定到 digest 的前提下，按实际 Compose 镜像生成
    精确记录（绝不编造 digest）。已有记录不一致时拒绝。
    """
    commit = Path(host.project_root) / "DEPLOYED_COMMIT"
    images = Path(host.project_root) / "docker" / "DEPLOYED_IMAGES.txt"
    try:
        commit_text = commit.read_text(encoding="utf-8").strip()
    except OSError:
        raise CommandError("缺少 DEPLOYED_COMMIT 版本记录")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_text):
        raise CommandError("DEPLOYED_COMMIT 版本记录无效")
    compose = hostio.read_text(host.compose_file, "Compose 模板")
    refs = _compose_image_refs(host)
    if not refs or deploy.check_pinned_images(compose):
        raise CommandError("Compose 镜像未固定到版本与 digest")
    actual = host.compose("config", "--images")
    if not actual.ok or set(actual.stdout.split()) != set(refs):
        raise CommandError("Compose 实际镜像与固定镜像记录不符")
    try:
        image_text = images.read_text(encoding="utf-8")
    except FileNotFoundError:
        if not allow_generate or images.is_symlink():
            raise CommandError("缺少 docker/DEPLOYED_IMAGES.txt 版本记录") from None
        from ops_engine import write_atomic
        image_text = "\n".join(dict.fromkeys(refs)) + "\n"
        write_atomic(images, image_text)
    if images.is_symlink() or set(image_text.splitlines()) != set(refs):
        raise CommandError("DEPLOYED_IMAGES.txt 与 Compose 镜像不一致")
    return image_text


def _install_host_files(host, conn):
    """幂等安装 cron、sudoers 与日志轮转（重复部署保留已启用的调度）。"""
    import importlib
    oe = importlib.import_module("ops_engine")
    try:
        existing = host.cron_path.read_text(encoding="utf-8")
    except OSError:
        existing = None
    enabled = state.get_kv(conn, "backup_schedule_enabled", "0") == "1"
    text = oe.render_cron(str(host.project_root), backup_enabled=enabled, existing=existing)
    oe.write_atomic(host.cron_path, text, 0o644)
    sudoers_text = oe.render_sudoers(str(host.project_root))
    host.sudoers_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".check-", dir=host.sudoers_path.parent) as temporary:
        candidate = Path(temporary) / "obsidian-livesync"
        oe.write_atomic(candidate, sudoers_text, 0o440)
        if not host.run(["visudo", "-cf", str(candidate)], timeout=15).ok:
            raise CommandError("sudoers 语法核验失败")
    oe.write_atomic(host.sudoers_path, sudoers_text, 0o440)
    logrotate = (
        "/var/log/obsidian-livesync/*.log {\n"
        "    size 10M\n    rotate 5\n    compress\n    missingok\n    notifempty\n"
        "    create 0640 root root\n}\n"
    )
    oe.write_atomic(host.logrotate_path, logrotate, 0o644)


def _ensure_service_accounts(host):
    """创建两个低权服务账号（已存在则跳过，幂等）；创建失败必须中断部署。"""
    for name in ("ops-probe", "ops-agent"):
        r = host.run(["id", "-u", name], timeout=15)
        if getattr(r, "returncode", 1) != 0:
            added = host.run(["useradd", "--system", "--no-create-home",
                              "--shell", "/usr/sbin/nologin", name], timeout=30)
            if getattr(added, "returncode", 1) != 0:
                raise CommandError("创建服务账号失败")


def handle_deploy(call, host=None):
    """部署编排：严格按 A2.3 六步顺序。"""
    host = _host(call, host)
    try:
        _validate_deploy_paths(host)
        mappings = _require_deploy_templates(host)
        try:
            template = hostio.read_text(host.caddy_template, "Caddy 模板")
            rendered = deploy.render_caddy(template, [m["db_name"] for m in mappings],
                                           address=host.require("COUCHDB_DOMAIN"))
        except (ValueError, hostio.HostError):
            raise CommandError("Caddy 模板或站点无效") from None
        if host.state_dir.is_relative_to(host.data_root) and not host.data_root.exists():
            host.data_root.mkdir(parents=True, mode=0o750)
            os.chown(host.data_root, 0, 5984)
        host.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        hostio.require_private_dir(host.state_dir)
        admin = deploy.deployed_admin_name(environ=call.env)
        args = call.args
        init_repo = bool(getattr(args, "init_backup_repo", False))
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                if _get_stop_mode(conn) != "none":
                    return _reject(call, "人工停机期间不能部署")
                hostio.require_private_dir(host.secrets_dir)
                hostio.require_private_file(host.restic_env_path)
                hostio.require_private_file(host.restic_password_path)
                host.restic_env()
                _verify_version_records(host, allow_generate=True)
                _probe_couchdb_image_curl(host)
                _restic_repo_check(host, allow_init=init_repo)
                _ensure_host_layout(host)
                # 1. 仅启动 CouchDB（不得先启 init）
                r = host.compose("up", "-d", "--no-deps", "couchdb")
                if not getattr(r, "ok", False):
                    return _fail(call, "启动 CouchDB 失败")
                if not _sleep_backoff(host):
                    return _fail(call, "CouchDB 基础健康检查失败")
                # 3. 宿主机严格 admin_session_ok：失败时以下任何动作都不做
                if not _admin_ok(host, admin):
                    return _reject(call, "管理员会话严格核验失败")
                # 4. 只有通过严格核验才启动一次性 init
                r = host.compose("run", "--rm", "couchdb-init")
                if not getattr(r, "ok", False):
                    return _fail(call, "初始化容器失败")
                # 5. 全映射预检，任一 reject 则零写入
                plan = deploy.plan_vaults(mappings, [admin], _vault_fetch(host))
                if any(item["action"] == "reject" for item in plan):
                    return _reject(call, "Vault 预检未通过，保留原状态")
                created, cross = _deploy_vaults(host, plan)
                # 6. 应用预检后生成的候选 Caddy 配置并启动
                _apply_caddy_config(host, conn, rendered)
                _ensure_service_accounts(host)
                _install_host_files(host, conn)
                _say(call, f"部署完成：成员 {len(mappings)}，新建 {created}，跨库读写拒绝各 {cross}")
                return EXIT_OK
            finally:
                _close(conn)
    except CommandError as exc:
        return _reject(call, str(exc))
    except OSError:
        return _fail(call, "部署失败（文件访问错误）")
    except Exception:
        return _fail(call, "部署失败")


def _restic_repo_check(host, *, allow_init=False):
    """restic 配置权限 + `cat config` 验仓；只有显式 allow_init 且确认为空仓才 init。

    restic 0.17+ 以退出码 10 明确表示仓库未初始化；其它失败（错口令、网络、拒绝访问）
    无法区分时绝不允许 init。
    """
    hostio.require_private_file(host.restic_env_path)
    hostio.require_private_file(host.restic_password_path)
    r = _restic(host, ["cat", "config"], timeout=60)
    rc = getattr(r, "returncode", 1)
    if rc == 0:
        return True
    if not allow_init:
        raise CommandError("restic 仓库不可用或未初始化")
    if rc != 10:
        raise CommandError("restic 仓库不可用，无法确认全新空仓，拒绝初始化")
    init = _restic(host, ["init"], timeout=120)
    if getattr(init, "returncode", 1) != 0:
        raise CommandError("restic 仓库初始化失败")
    again = _restic(host, ["cat", "config"], timeout=60)
    if getattr(again, "returncode", 1) != 0:
        raise CommandError("restic 仓库初始化后复验失败")
    return True


def _deploy_vaults(host, plan):
    delivery = host.initial_vault_passwords_path
    staging = delivery.with_suffix(".pending")
    effective = _password_entries(delivery)
    staged = _password_entries(staging)
    creds = {}
    new = []
    promoted = {}
    mappings = [{key: row[key] for key in ("db_name", "user_name")} for row in plan]
    for item in plan:
        db, user = item["db_name"], item["user_name"]
        key = (db, user)
        if item["action"] == "create":
            staged[key] = staged.get(key) or effective.get(key) or secrets.token_urlsafe(32)
            new.append((item, key))
            creds[user] = staged[key]
            continue
        candidate = staged.get(key)
        if candidate:
            candidate_status = _member_credential_status(host, user, candidate)
            if candidate_status == "unknown":
                raise CommandError("候选凭据状态未确认，已保留，稍后重试")
            if candidate_status == "verified":
                creds[user] = promoted[key] = candidate
                continue
        password = effective.get(key)
        if not password:
            password = getpass.getpass(f"请输入 {user} 的同步口令：")
        if not password or _member_credential_status(host, user, password) != "verified":
            raise CommandError("已有成员凭据核验失败")
        creds[user] = password

    # 在任何业务 PUT 之前一次性保存整个批次候选。失败的候选与有效交付清单分开。
    if new:
        _write_password_entries(staging, staged)
    for item, key in new:
        _create_vault(host, item, staged[key])
        promoted[key] = staged[key]
    own, read, write, cross, problems = deploy.verify_members(
        mappings, creds, lambda method, path, auth, body=None: _member_request(host, method, path, auth, body))
    if problems or own != len(mappings) or read != cross or write != cross:
        raise CommandError("成员本库与跨库权限核验失败")
    if promoted:
        effective.update(promoted)
        _write_password_entries(delivery, effective)
        _write_password_entries(staging, {key: value for key, value in staged.items() if key not in promoted})
    return len(new), cross


def handle_rotate_password(call, host=None):
    host = _host(call, host)
    try:
        mappings = _mappings(call)
        name = getattr(call.args, "vault", "")
        target = next((m for m in mappings if m["db_name"] == name), None)
        if target is None:
            return _reject(call, "目标库未在部署映射中")
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                path = "/_users/org.couchdb.user:" + target["user_name"]
                got = host.couch("GET", path)
                body = getattr(got, "body", None)
                user = target["user_name"]
                if (got.status != 200 or not isinstance(body, dict)
                        or body.get("name") != user or body.get("type") != "user"
                        or body.get("roles") != [] or not isinstance(body.get("_rev"), str)
                        or not body["_rev"]):
                    return _fail(call, "同步账号身份、角色或版本核验失败")
                hostio.require_private_dir(host.secrets_dir)
                delivery = host.initial_vault_passwords_path
                staging = delivery.with_suffix(".pending")
                effective = _password_entries(delivery)
                staged = _password_entries(staging)
                key = name, user
                candidate = staged.get(key)
                candidate_status = _member_credential_status(host, user, candidate) if candidate else "rejected"
                if candidate_status == "unknown":
                    return _fail(call, "候选凭据状态未确认，已保留，稍后重试")
                if candidate_status == "rejected":
                    candidate = staged[key] = secrets.token_urlsafe(32)
                    _write_password_entries(staging, staged)
                    put = host.couch("PUT", path, dict(body, password=candidate))
                    if put.status not in (200, 201):
                        return _fail(call, "密码轮换冲突或失败，保留现场")
                    if _member_credential_status(host, user, candidate) != "verified":
                        return _fail(call, "新凭据未确认生效，已保留，稍后重试")
                effective[key] = candidate
                _write_password_entries(delivery, effective)
                staged.pop(key, None)
                _write_password_entries(staging, staged)
                _say(call, "密码已轮换，已更新一次性交付文件")
                return EXIT_OK
            finally:
                _close(conn)
    except CommandError as exc:
        return _reject(call, str(exc))
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return _fail(call, "密码轮换失败")


def _service_change(call, host, action):
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                now = _now(host)
                if action == "stop":
                    all_stop = bool(getattr(call.args, "all", False))
                    mode = ("manual_stop_all" if all_stop or _get_stop_mode(conn) == "manual_stop_all"
                            else "manual_stop")
                    storage.set_stop_mode(conn, now, mode)
                    if host.container_state("couchdb") != "exited":
                        stopped = host.compose("stop", "--timeout", "60", "couchdb").ok
                    else:
                        stopped = True
                    if host.container_state("couchdb") != "exited":
                        return _fail(call, "CouchDB 尚未确认停止")
                    wid = storage.current_manual_window_id(conn)
                    if wid is None:
                        wid = storage.open_maintenance_window(conn, _now(host), "manual_stop")
                    if not stopped:
                        return _fail(call, "停止 CouchDB 命令失败，已登记实际停库窗口")
                    if all_stop and host.container_state("caddy") != "exited":
                        if (not host.compose("stop", "--timeout", "60", "caddy").ok
                                or host.container_state("caddy") != "exited"):
                            return _fail(call, "Caddy 尚未确认停止")
                    _say(call, f"已停止 CouchDB（人工窗口 {wid}）" if not all_stop
                         else f"已全停 CouchDB 与 Caddy（人工窗口 {wid}）")
                    return EXIT_OK
                if action in ("start", "restart"):
                    mode = _get_stop_mode(conn)
                    all_requested = bool(getattr(call.args, "all", False))
                    if mode == "manual_stop_all" and not all_requested:
                        return _reject(call, "全停状态需以 --all 的 all-services 授权恢复，Caddy 仍待恢复")
                    services = ["couchdb"] + (["caddy"] if all_requested else [])
                    if action == "restart" and mode == "none":
                        # 运行中服务：必须是真正重启（compose restart），不是空操作。
                        r = host.compose("restart", *services)
                    else:
                        r = host.compose("up", "-d", "--no-deps", *services)
                    if not getattr(r, "ok", False):
                        return _fail(call, "CouchDB 启动或重启失败")
                    if not _sleep_backoff(host) or not _health_up(host):
                        return _fail(call, "CouchDB 启动后健康核验失败")
                    # 对应站点状态（本机 443 的 SNI Host 探测，按实际路径）也必须通过。
                    try:
                        domain = host.get("COUCHDB_DOMAIN") or ""
                        if not domain:
                            return _fail(call, "缺少 COUCHDB_DOMAIN，无法核验站点状态")
                        code = host.https_host_probe(domain, path="/")
                        if code != 401:
                            return _fail(call, "CouchDB 站点状态核验失败")
                        caddy_code = host.https_host_probe(domain, path="/ops-status/")
                        if caddy_code != 401:
                            return _fail(call, "看板匿名鉴权核验失败")
                    except Exception:
                        return _fail(call, "CouchDB 站点状态核验失败")
                    now = _now(host)
                    if mode in storage.MANUAL_MODES:
                        wid = storage.current_manual_window_id(conn)
                        if wid is not None:
                            storage.finish_manual_stop(conn, wid, now)
                        elif mode != "none":
                            # 停机意图已登记但开窗前失败：按重试语义清掉意图。
                            storage.set_stop_mode(conn, now, "none")
                    _say(call, "服务已启动并通过健康核验")
                    return EXIT_OK
                return _fail(call, "未知服务动作")
            finally:
                _close(conn)
    except (CommandError, ValueError, RuntimeError) as exc:
        return _reject(call, str(exc) or "维护状态不允许")
    except (OSError, sqlite3.Error):
        return _fail(call, "服务操作失败")


def handle_start(call, host=None):
    return _service_change(call, host, "start")


def handle_stop(call, host=None):
    return _service_change(call, host, "stop")


def handle_restart(call, host=None):
    return _service_change(call, host, "restart")


# --------------------------------------------------------------------------- #
# D3 backup / scheduled-backup / enable / pause / resume
# --------------------------------------------------------------------------- #
def _publish_dashboard(conn, host):
    # 独立短锁只保护重读/发布，慢通知不能持有它。读事务保证各资源来自同一视图。
    with state.maintenance_lock(host.state_dir / "publication.lock", blocking=True):
        now = _now(host)
        conn.execute("BEGIN")
        try:
            snapshot = monitor.build_status(conn, now, configuration=_collect_config(host))
            sampled = snapshot["host"].get("sampled_at")
            snapshot["sampled_at"] = sampled
            summaries = monitor.read_log_summaries(conn, now, sampled)
            trends = monitor.read_trends(conn)
        finally:
            conn.rollback()
        monitor.publish(snapshot, host.dashboard_dir, summaries=summaries, trends=trends)


def _dashboard_refresh(conn, host):
    try:
        _publish_dashboard(conn, host)
    except Exception:
        pass


def _snapshot_candidates(host, raw_id):
    try:
        r = _restic(host, ["snapshots", str(raw_id), "--json"], timeout=60)
        if getattr(r, "returncode", 1) != 0:
            return None
        data = json.loads(getattr(r, "stdout", "") or "")
        return data if isinstance(data, list) else None
    except Exception:
        return None


def _refresh_cos_stats(conn, host, now):
    """备份后低频读取 raw-data 引用量；失败只把旧值标 stale，不阻断备份收尾。"""
    try:
        r = _restic(host, ["stats", "--mode", "raw-data", "--json"], timeout=120)
        data = json.loads(getattr(r, "stdout", "") or "") if getattr(r, "returncode", 1) == 0 else None
        total = data.get("total_size") if isinstance(data, dict) else None
        if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
            state.set_kv(conn, "cos_ref_dedup_bytes", str(total), now)
            state.set_kv(conn, "cos_stats_stale", "0", now)
        else:
            state.set_kv(conn, "cos_stats_stale", "1", now)
        conn.commit()
        state.checkpoint(conn)
    except Exception:
        try:
            state.set_kv(conn, "cos_stats_stale", "1", now)
            conn.commit()
        except Exception:
            pass


def _confirm_backup_service(host, prev_up, stop_mode, *, allow_start):
    """返回原态确认的证据。维持人工停机态时没有 HTTP 探活起点。"""
    try:
        current = host.container_state("couchdb")
        if prev_up == 0:
            if stop_mode in storage.MANUAL_MODES and current == "exited":
                return None, _now(host)
            return None
        if prev_up != 1 or stop_mode != "none":
            return None
        if current == "running":
            return _probe_couchdb_health(host)
        if current == "exited" and allow_start:
            if host.compose("up", "-d", "--no-deps", "couchdb").ok:
                recovery = _sleep_backoff(host)
                if recovery is not None and host.container_state("couchdb") == "running":
                    return recovery
    except (OSError, hostio.HostError):
        pass
    return None


def _backup_common(call, host, trigger_source):
    """停库备份主流程（人工/定时共用）：预检 → 停库 → 静止清单 → 继承锁上传 → 原态恢复。"""
    host = _host(call, host)
    try:
        _load_config_or_fail(call, host)
        args = call.args
        now = _now(host)
        if trigger_source == "manual":
            minutes = getattr(args, "window_minutes", None)
            if minutes is None or isinstance(minutes, bool) or int(minutes) <= 0:
                return _reject(call, "缺少人工批准的维护窗口（--window-minutes，单位分钟）")
            deadline = storage.manual_deadline(now, int(minutes) * 60)
        else:
            sec = storage.deployed_backup_window_sec(call.env)
            if sec is None or isinstance(sec, bool) or int(sec) <= 0:
                return _reject(call, "BACKUP_WINDOW_SEC 未配置")
            deadline = storage.scheduled_deadline(now, int(sec))
        if deadline is None:
            return _reject(call, "维护窗口无效或已过期")
        ok, reason = storage.validate_maintenance_window(now, deadline)
        if not ok:
            return _reject(call, f"维护窗口无效：{reason}")
        with state.maintenance_lock(host.lock_path) as lock_fd:
            conn = _open(call, host)
            run_id = None
            try:
                storage.require_idle(conn)
                if str(state.get_kv(conn, "backup_paused", "0")) == "1":
                    return _reject(call, "备份已挂起，拒绝执行")
                if trigger_source == "cron" and str(state.get_kv(conn, "backup_schedule_enabled", "0")) != "1":
                    return _reject(call, "备份调度未启用，拒绝执行")
                def preflight_failure(message, diagnostic):
                    storage.record_backup_preflight_failure(conn, now, _now(host), trigger_source,
                                                            diagnostic)
                    _dashboard_refresh(conn, host)
                    return _reject(call, message)

                try:
                    hostio.require_private_dir(host.secrets_dir)
                    hostio.require_private_file(host.restic_env_path)
                    hostio.require_private_file(host.restic_password_path)
                    run_env = host.restic_env()
                except (OSError, ValueError, hostio.HostError):
                    return preflight_failure("restic 配置无效或不可读",
                                             "stage=config category=password_or_auth exit=1")
                missing = storage.missing_sources(host.data_root, host.project_root)
                if missing:
                    return preflight_failure("备份来源不完整：" + ",".join(missing),
                                             "stage=source category=source_read exit=1")
                try:
                    repo_ok = _restic(host, ["cat", "config"], timeout=60).ok
                except (OSError, ValueError, hostio.HostError):
                    repo_ok = False
                if not repo_ok:
                    return preflight_failure("restic 仓库不可用", "stage=repo category=unknown exit=1")
                cstate = host.container_state("couchdb")
                mode = _get_stop_mode(conn)
                if cstate == "running" and mode == "none":
                    prev_up = 1
                elif cstate == "exited" and mode in storage.MANUAL_MODES:
                    prev_up = 0
                else:
                    return preflight_failure("CouchDB 实况与维护意图不一致，拒绝备份",
                                             "stage=service category=unknown exit=1")
                now2 = _now(host)
                if now2 >= deadline:
                    return preflight_failure("维护窗口在停库前已过期，拒绝停止 CouchDB",
                                             "stage=window category=unknown exit=1")
                run_id = storage.begin_backup(conn, now2, prev_up, deadline, os.getpid(),
                                              paths_verified=True, trigger_source=trigger_source)
                _dashboard_refresh(conn, host)
                before_stop = _now(host)
                if before_stop >= deadline:
                    try:
                        storage.cancel_unstarted_backup(conn, run_id, before_stop)
                    finally:
                        _dashboard_refresh(conn, host)
                    return _reject(call, "维护窗口在停库前已过期")
                completed = restored_ok = stopped_by_us = False
                process_state = storage.RESTIC_NOT_STARTED
                try:
                    if prev_up:
                        stopped = host.compose("stop", "--timeout", "60", "couchdb")
                        if not stopped.ok:
                            # 查询容器状态可能失败，先保存已经拿到的停止诊断。
                            storage.finish_backup(conn, run_id, stopped.returncode, None, None,
                                                  storage.diagnostic("stop", "", stopped.returncode),
                                                  now=_now(host))
                        stopped_by_us = host.container_state("couchdb") == "exited"
                        if stopped_by_us:
                            storage.open_maintenance_window(conn, _now(host), "backup", run_id=run_id,
                                                            deadline_at=deadline)
                        if not stopped.ok:
                            return _fail(call, "停库未确认")
                        if not stopped_by_us:
                            storage.finish_backup(conn, run_id, 1, None, None,
                                                  "stage=stop category=unknown exit=1", now=_now(host))
                            return _fail(call, "停库未确认")
                    try:
                        manifest_json = json.dumps(storage.manifest(host.data_root), sort_keys=True)
                    except (OSError, ValueError):
                        storage.finish_backup(conn, run_id, 1, None, None,
                                              "stage=manifest category=unknown exit=1", now=_now(host))
                        return _fail(call, "静止清单采集失败")
                    paths = [str(p) for p in storage.source_paths(host.data_root, host.project_root)]
                    argv = ["restic", "-o", "s3.bucket-lookup=dns", "backup", *paths,
                            "--tag", "obsidian-livesync", "--json"]
                    process_state = storage.RESTIC_STATE_UNKNOWN
                    result = storage.run_restic(argv, lock_fd, env=run_env)
                    process_state = result.process_state
                    finished_at = _now(host)
                    if process_state == storage.RESTIC_STATE_UNKNOWN:
                        storage.finish_backup(conn, run_id, result.exit_code, None, None,
                                              "stage=restic category=unknown exit=1", now=finished_at)
                        return _fail(call, "restic 退出状态未确认，已保留维护标记")
                    full = None
                    raw = result.summary.get("snapshot_id") if result.exit_code == 0 and isinstance(result.summary, dict) else None
                    if isinstance(raw, str) and raw:
                        try:
                            full = storage.resolve_full_id(_snapshot_candidates(host, raw) or [], raw)
                        except ValueError:
                            pass
                    completed = storage.finish_backup(conn, run_id, result.exit_code, full, manifest_json,
                                                      result.diagnostic, result.summary, finished_at)
                finally:
                    try:
                        if process_state in (storage.RESTIC_NOT_STARTED, storage.RESTIC_EXITED):
                            recovery = _confirm_backup_service(
                                host, prev_up, _get_stop_mode(conn), allow_start=stopped_by_us)
                            restored_ok = recovery is not None
                            if restored_ok:
                                storage.finalize_backup_service(conn, run_id, _now(host),
                                                                recovery=recovery, interrupted=True)
                            else:
                                storage.set_couchdb_restored(conn, run_id, 0, _now(host))
                    finally:
                        _dashboard_refresh(conn, host)
                if completed and restored_ok:
                    _refresh_cos_stats(conn, host, _now(host))
                    _dashboard_refresh(conn, host)
                    _say(call, "备份完成：已保存完整快照")
                    return EXIT_OK
                if completed and not restored_ok:
                    return _fail(call, "快照完整但 CouchDB 恢复探活失败，已保留维护标记")
                if restored_ok:
                    return _fail(call, "备份未产生完整快照，保留上次完整记录")
                return _fail(call, "备份未完成且 CouchDB 恢复失败，已保留维护标记")
            finally:
                _close(conn)
    except (CommandError, ValueError, RuntimeError) as exc:
        return _reject(call, str(exc))
    except (OSError, sqlite3.Error):
        return _fail(call, "备份失败，检查维护任务与快照状态")

def handle_backup(call, host=None):
    return _backup_common(call, host, "manual")


def handle_scheduled_backup(call, host=None):
    return _backup_common(call, host, "cron")


def handle_enable_backup_schedule(call, host=None):
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path) as _lock_fd:
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                row = conn.execute(
                    "SELECT 1 FROM backup_runs WHERE is_complete=1 AND couchdb_restored=1 LIMIT 1"
                ).fetchone()
                if row is None:
                    return _reject(call, "没有完整且已恢复的备份记录，不能启用调度")
                if not _health_up(host):
                    return _reject(call, "认证健康探活未通过，不能启用调度")
                import importlib
                oe = importlib.import_module("ops_engine")
                try:
                    existing = host.cron_path.read_text(encoding="utf-8")
                except OSError:
                    existing = None
                text = oe.render_cron(str(host.project_root), backup_enabled=True, existing=existing)
                oe.write_atomic(host.cron_path, text, 0o644)
                state.set_kv(conn, "backup_schedule_enabled", "1", _now(host))
                conn.commit()
                state.checkpoint(conn)
                _say(call, "已启用每日 03:20 备份调度")
                return EXIT_OK
            finally:
                _close(conn)
    except Exception:
        return _fail(call, "启用备份调度失败")


def handle_pause_backup(call, host=None):
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                now = _now(host)
                storage.set_backup_paused(conn, now, True)
                rec = storage.pause_receipt(conn)
                full = rec["full_id"] if rec else storage.protected_snapshot_id(conn)
                if not full:
                    _say(call, "已挂起备份；没有完整快照，不可清理")
                    return EXIT_OK
                _say(call, storage.render_pause_receipt(rec) if rec else "")
                _say(call, f"已挂起备份，最近完整快照：{full}")
                return EXIT_OK
            finally:
                _close(conn)
    except Exception:
        return _fail(call, "挂起备份失败")


def handle_resume_backup(call, host=None):
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                was_paused = state.get_kv(conn, "backup_paused", "0") == "1"
                storage.set_backup_paused(conn, _now(host), False)
                if was_paused:
                    # 低频刷新点：真正由挂起转为恢复后才回读一次仓库引用量。
                    # _refresh_cos_stats 自己提交状态；失败只标 stale，不影响本次恢复。
                    _refresh_cos_stats(conn, host, _now(host))
                _say(call, "已恢复备份")
                return EXIT_OK
            finally:
                _close(conn)
    except Exception:
        return _fail(call, "恢复备份失败")


# --------------------------------------------------------------------------- #
# D4 collect / test-alert
# --------------------------------------------------------------------------- #
def handle_test_alert(call, host=None):
    """只做一条合成通知的投递演练：不读取生产状态、不改状态。"""
    host = _host(call, host)
    try:
        webhook = host.get("FEISHU_WEBHOOK")
        secret = host.get("FEISHU_SECRET") or ""
        if not webhook:
            return _reject(call, "未配置飞书通知地址")
        result = monitor.send_feishu(webhook, secret, "obsidian-sync 测试告警：这是一条合成测试消息")
        if not (isinstance(result, dict) and result.get("ok") is True):
            return _fail(call, "测试告警发送失败")
        _say(call, "测试告警已发送")
        return EXIT_OK
    except Exception:
        return _fail(call, "测试告警发送失败")


def _collect_config(host):
    def positive_integer(key, fallback):
        value = str(host.get(key) or "")
        return int(value) if value.isascii() and value.isdigit() and 0 < int(value) else fallback

    return {"active_vaults": frozenset(x.strip() for x in str(
                host.get("ACTIVE_MONITOR_VAULTS") or "").split(",") if x.strip()),
            "inactive_days": positive_integer("INACTIVE_DAYS", monitor.INACTIVE_DAYS),
            "auth_threshold": positive_integer("AUTH_ERR_THRESHOLD", monitor.AUTH_ERR_THRESHOLD)}


def _collect_fetch(host):
    """vault 指标抓取：区分 401/403、非 200 与连接失败，失败不得标 ok。"""
    def fetch(name):
        try:
            res = host.couch("GET", "/" + name)
        except Exception:
            raise monitor.VaultStopped()
        status = getattr(res, "status", 0)
        if status in (401, 403):
            raise monitor.VaultAuthError()
        if status != 200:
            return None
        body = getattr(res, "body", None)
        return body if isinstance(body, dict) else None
    return fetch


def _caddy_probe(host):
    """独立于 CouchDB 的 /ops-status/ 未登录探测；预期 401 才说明 Caddy 在服务。"""
    domain = host.get("COUCHDB_DOMAIN") or ""
    if not domain:
        return 0
    try:
        try:
            code = host.https_host_probe(domain, path="/ops-status/")
        except TypeError:
            code = host.https_host_probe(domain)
        return 1 if code == 401 else 0
    except Exception:
        return 0


def _cert_probe(host) -> tuple[str, int | None]:
    hostio.require_private_file(host.env_file)
    address = host.require("COUCHDB_DOMAIN")
    deploy.endpoint_kind(address)
    service = host.container_state("caddy")
    if service != "running":
        return ("exited" if service == "exited" else "unknown"), None
    hours = host.cert_hours_left(address)
    if hours is None or hours < 0:
        return "tls_unavailable", None
    return ("ok" if _caddy_probe(host) else "unexpected_http"), hours


def handle_cert_check(call, host=None):
    try:
        result, hours = _cert_probe(_host(call, host))
    except (OSError, ValueError, hostio.HostError):
        return _fail(call, "无法核验站点配置或容器")
    _say(call, f"本机 HTTPS {result}，证书剩余小时 {hours if hours is not None else '未知'}")
    return EXIT_OK if result == "ok" else EXIT_FAILED


def handle_cert_recover(call, host=None):
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path):
            if not host.state_db_path.is_file():
                return _reject(call, "状态库不存在")
            uri = host.state_db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.execute("PRAGMA query_only = ON").fetchone()
                storage.require_idle(conn)
                if _get_stop_mode(conn) != "none":
                    return _reject(call, "人工停机中")
                digest = state.get_kv(conn, _CADDY_APPLIED_KEY)
                address_digest = state.get_kv(conn, _CADDY_APPLIED_ADDRESS_KEY)
            result, _ = _cert_probe(host)
            if result == "ok":
                _say(call, "入口正常，未重启")
                return EXIT_OK
            if result not in ("exited", "tls_unavailable"):
                return _reject(call, "容器状态或匿名鉴权异常，请人工核对")
            expected = deploy.render_caddy(
                hostio.read_text(host.caddy_template, "Caddy 模板"),
                [m["db_name"] for m in _mappings(call)],
                address=host.require("COUCHDB_DOMAIN"))
            disk = hostio.read_text(host.caddy_rendered, "Caddy 生效配置")
            current_address_digest = hashlib.sha256(
                host.require("COUCHDB_DOMAIN").encode("utf-8")).hexdigest()
            if (not address_digest or address_digest != current_address_digest
                    or disk != expected or hashlib.sha256(disk.encode()).hexdigest() != digest):
                return _reject(call, "配置不一致，请由管理员核对部署")
            if not host.compose("restart", "--no-deps", "caddy").ok:
                return _fail(call, "Caddy 启动失败")
            for delay in (0, 2, 5, 10):
                host.sleep(delay)
                if _cert_probe(host)[0] == "ok":
                    _say(call, "本机 HTTPS 已恢复")
                    return EXIT_OK
            return _fail(call, "尚未验证恢复，稍后仅执行 cert-check")
    except (OSError, ValueError, RuntimeError, sqlite3.Error, hostio.HostError, CommandError):
        return _fail(call, "锁、状态或站点核验失败")


def _recover_residual(conn, host, now):
    """获锁后按 active_job 类型处置残留；以 job_target 精确定位本次 run 与窗口。

    返回描述标签（仅供内部判定，不外泄详情）。失败时保留 active_job 与窗口，留给
    下一轮巡检继续确认；只有证据充分（进程已退出、服务确认 200）才清标。
    """
    row = conn.execute(
        "SELECT active_job, job_target, job_prev_couchdb_up, job_deadline_at, job_container_id"
        " FROM maintenance_state WHERE id=1").fetchone()
    if row is None or row[0] in (None, "none"):
        return "none"
    # 调用方已获维护锁。restic 与启动验证容器的进程继承此锁；
    # 记录的 PID 仅供诊断，避免 PID 复用或同进程连续调用阻断接管。
    active = row[0]
    if active == "backup":
        try:
            run_id = int(row[1])
        except (TypeError, ValueError):
            return "backup_unknown"
        if conn.execute("SELECT 1 FROM backup_runs WHERE id=?", (run_id,)).fetchone() is None:
            return "backup_unknown"
        deadline = row[3]
        timed_out = type(deadline) is int and now > deadline > 0
        try:
            recovery = _confirm_backup_service(host, row[2], _get_stop_mode(conn), allow_start=True)
            if recovery is None:
                return "backup_timeout" if timed_out else "backup_health_failed"
            storage.finalize_backup_service(conn, run_id, _now(host), recovery=recovery, interrupted=True)
        except (OSError, RuntimeError, sqlite3.Error):
            return "backup_state_failed"
        return "backup_timeout" if timed_out else "backup_recovered"
    if active == "compact":
        target = row[1] or ""
        try:
            res = host.couch("GET", "/_active_tasks")
            tasks = getattr(res, "body", None)
            if not isinstance(tasks, list):
                return "compact_unknown"
            for task in tasks:
                if isinstance(task, dict) and "compact" in str(task.get("type") or "").lower():
                    if str(task.get("database") or "") == str(target):
                        return "compact_running"
            info = host.couch("GET", "/" + str(target)).body
            flag = info.get("compact_running") if isinstance(info, dict) else None
            if flag is True or (isinstance(flag, int) and not isinstance(flag, bool) and flag != 0):
                return "compact_running"
            if flag is False or (isinstance(flag, int) and not isinstance(flag, bool) and flag == 0):
                storage.clear_job(conn, now)
                return "compact_cleared"
            return "compact_unknown"
        except Exception:
            return "compact_unknown"
    if active == "restore_verify":
        target = str(row[1] or "")
        try:
            name = _restore_container_name(target)
            result = _remove_restore_container(host, name, target, expected_id=row[4])
            if result in ("removed", "absent"):
                storage.clear_job(conn, now)
                return "restore_cleared"
            return "restore_" + result
        except Exception:
            return "restore_unknown"
    return "unknown"


def _deliver_pending(host, conn, pending, now):
    """逐条投递待发通知；空 Webhook 禁发，失败只记固定类别，绝不打断巡检。"""
    webhook = str(host.get("FEISHU_WEBHOOK") or "").strip()
    if not webhook:
        return
    for item in pending:
        action = item.get("action")
        text = item.get("text") or "\n".join(
            [action or "", item.get("rule_id", ""), item.get("target", "")])
        if item.get("rule_id") == "cert_expiring_14d" and action == "ALERT":
            text += "\n" + item["severity"]
        try:
            sent = monitor.send_feishu(webhook, host.get("FEISHU_SECRET") or "", text)
        except Exception:
            sent = {"ok": False, "category": "network"}
        monitor.record_notification(
            conn, item.get("alert_key", ""),
            bool(isinstance(sent, dict) and sent.get("ok") is True),
            now, sent.get("category") if isinstance(sent, dict) else None, action)


def _container_health(host, service, probe):
    """返回健康值与形成该值的实际查询时段。"""
    started = _now(host)
    try:
        current = host.container_state(service)
    except (OSError, hostio.HostError):
        return None, started, _now(host)
    if current != "running":
        return 0, started, _now(host)
    # 容器状态查询只是前置步骤，运行中的服务以 HTTP 探活为证据。
    started = _now(host)
    healthy = int(probe(host))
    return healthy, started, _now(host)


def _push_period_summary(conn, host, now):
    webhook = str(host.get("FEISHU_WEBHOOK") or "").strip()
    if not webhook or host.get("SUMMARY_PUSH_ENABLED") != "1":
        return
    pending = monitor.pending_period_summary(conn, now, host.get("SUMMARY_PUSH_PERIOD") or "daily")
    if not pending:
        return
    key, message = pending
    try:
        result = monitor.send_feishu(webhook, host.get("FEISHU_SECRET") or "", message, now=now)
    except Exception:
        return
    if result.get("ok") is True:
        with conn:
            state.set_kv(conn, "last_summary_push_period", key, _now(host))


def handle_collect(call, host=None):
    """采样与游标一起提交，维护锁忙时仍采样。通知期间允许备份独立发布。"""
    host = _host(call, host)
    try:
        _load_config_or_fail(call, host)
        vaults = tuple(m["db_name"] for m in _mappings(call))
        configuration = _collect_config(host)
        with state.maintenance_lock(host.state_dir / "collect.lock"), closing(_open(call, host)) as conn:
            with ExitStack() as maintenance:
                try:
                    maintenance.enter_context(state.maintenance_lock(host.lock_path))
                    locked = True
                except BlockingIOError:
                    locked = False
                now = _now(host)
                residual = outcome = None
                if locked:
                    residual = conn.execute(
                        "SELECT active_job FROM maintenance_state WHERE id=1").fetchone()[0] or "none"
                    if residual != "none":
                        outcome = _recover_residual(conn, host, now)
                        now = _now(host)
                windows, _ = monitor.log_maintenance_windows(conn, now - 900, now)
                log = monitor.read_log_window(host.caddy_log_dir / "access.log",
                                              monitor.load_log_cursor(conn), vaults, windows)
                rows = monitor.sample_vaults(conn, vaults, _collect_fetch(host), now, log)
                domain = host.get("COUCHDB_DOMAIN") or ""
                try:
                    mode = deploy.endpoint_kind(domain)
                except ValueError:
                    mode = None
                hours = host.cert_hours_left(domain) if mode == "ipv4" else None
                cert_days = host.cert_days_left(domain) if mode == "domain" else None
                couchdb_up, couchdb_probe_started_at, couchdb_observed_at = _container_health(
                    host, "couchdb", _health_up)
                caddy_up, _, _ = _container_health(host, "caddy", _caddy_probe)
                host_row = monitor.host_metrics(
                    disk_path=host.data_root, meminfo_path=host.meminfo_path, sampled_at=now,
                    cert_days_left=cert_days, couchdb_up=couchdb_up, caddy_up=caddy_up)
                monitor.write_samples(conn, rows, host_row, log.get("cursor"), collect_context={
                    "sampled_at": now, "residual": residual, "outcome": outcome,
                    "couchdb_probe_started_at": couchdb_probe_started_at,
                    "couchdb_observed_at": couchdb_observed_at,
                    "cert_mode": mode, "cert_hours_left": hours,
                })
                notify = bool(str(host.get("FEISHU_WEBHOOK") or "").strip())
                # 避免备份在读取恢复证据与写入告警之间提交收尾。
                # apply_alert_states 结束本事务，通知始终在事务及维护锁外。
                conn.execute("BEGIN IMMEDIATE")
                snapshot = monitor.build_status(conn, now, host_sampled_at=now, configuration=configuration)
                pending = monitor.apply_alert_states(conn, snapshot["alerts"], now, notify=notify)

            try:
                logs = host.compose("logs", "--no-color", "--no-log-prefix", "--timestamps",
                                    "--since", str(max(0, now - 900)), "--until", str(now + 1),
                                    "couchdb", timeout=15)
            except (OSError, hostio.HostError):
                logs = hostio.CommandResult(1, "", "")
            with conn:
                state.set_kv(conn, "log_summary_couchdb", json.dumps(monitor.summarize_couchdb(logs, now)), now)
                state.set_kv(conn, "log_summary_caddy",
                             json.dumps(dict(log.get("summary") or {}, sampled_at=now)), now)
            monitor.maintain_history(conn, now)
            _deliver_pending(host, conn, pending, now)
            _push_period_summary(conn, host, now)
            _publish_dashboard(conn, host)
            return EXIT_OK
    except Exception:
        return _fail(call, "采集失败")


# --------------------------------------------------------------------------- #
# D5 compact / restore-verify / restore-drill
# --------------------------------------------------------------------------- #
class _CouchHttpAdapter:
    """给 storage.compact_vaults 的 http 接口做适配。"""
    def __init__(self, host):
        self.host = host

    def get(self, path):
        result = self.host.couch("GET", path)
        if getattr(result, "status", 0) != 200:
            return None
        return getattr(result, "body", None)

    def post(self, path):
        return getattr(self.host.couch("POST", path), "status", 0)


def handle_compact(call, host=None):
    host = _host(call, host)
    try:
        vaults = _mappings(call)
        scope = call.scope
        names = [m["db_name"] for m in vaults] if scope == "all" else [scope]
        with state.maintenance_lock(host.lock_path):
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                result = storage.compact_vaults(
                    conn, names, _CouchHttpAdapter(host), storage.SystemClock(),
                    lambda: storage.free_bytes(host.data_root),
                    int(host.get("COMPACT_WAIT_TIMEOUT_SEC") or 600))
                if result.get("ok"):
                    _say(call, "压缩完成")
                    return EXIT_OK
                _say(call, "压缩未完成，已保留状态")
                return EXIT_FAILED
            finally:
                _close(conn)
    except Exception:
        return _fail(call, "压缩失败")


def _restic_snapshot_ids(host):
    result = _restic(host, ["snapshots", "--json"], timeout=60)
    if getattr(result, "returncode", 1) != 0:
        raise CommandError("无法读取快照列表")
    try:
        data = json.loads(getattr(result, "stdout", "") or "[]")
    except ValueError:
        raise CommandError("快照列表不可读")
    if not isinstance(data, list):
        raise CommandError("快照列表不可读")
    return [item for item in data if isinstance(item, dict)]


def _restore_size(host, full_id):
    result = _restic(host, ["stats", full_id, "--mode", "restore-size", "--json"], timeout=120)
    if getattr(result, "returncode", 1) != 0:
        return None
    try:
        data = json.loads(getattr(result, "stdout", "") or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    size = data.get("total_size", data.get("restore_size"))
    return size if type(size) is int and size >= 0 else None


def _restore_target(call, host, conn):
    """解析目标全 ID 并取备份清单。未传 --snapshot 时只用 is_complete=1 的最新记录。"""
    wanted = getattr(call.args, "snapshot", None)
    record = None
    if wanted:
        ids = _restic_snapshot_ids(host)
        try:
            full = storage.resolve_full_id(ids, wanted)
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        row = conn.execute("SELECT quiesced_manifest_json FROM backup_runs"
                           " WHERE is_complete=1 AND snapshot_id=? ORDER BY id DESC LIMIT 1",
                           (full,)).fetchone()
        record = {"quiesced_manifest_json": row[0] if row else None}
    else:
        record = storage.latest_complete(conn)
        if record is None or not record.get("snapshot_id"):
            return None, None
        full = record["snapshot_id"]
    manifest = record.get("quiesced_manifest_json")
    if not storage._is_full_id(full):
        raise CommandError("快照全 ID 无效")
    if manifest is None and not wanted:
        raise CommandError("最近完整快照缺少静止清单")
    if manifest is not None and not storage.manifest_valid(manifest):
        raise CommandError("本地快照清单无效")
    return full, manifest


def _restore_tree_digest(root):
    """恢复树（停容器后）的确定性内容摘要：相对路径 + 大小 + 内容哈希。"""
    digest = hashlib.sha256()
    try:
        base = Path(root)
        for path in sorted(base.rglob("*")):
            if path.is_symlink():
                return ""
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            h = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    h.update(chunk)
            digest.update(rel.encode("utf-8") + b"\0")
            digest.update(str(path.stat().st_size).encode("ascii") + b"\0")
            digest.update(h.digest())
    except OSError:
        return ""
    return digest.hexdigest()


def _restored_image_digest(target):
    path = Path(target) / "opt" / "obsidian-sync-deploy" / "docker" / "DEPLOYED_IMAGES.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"sha256:[0-9a-f]{64}", text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text.strip() and m else ""


def _restored_couchdb_image(target):
    """按恢复树内 DEPLOYED_IMAGES.txt 的准确 CouchDB 版本与 digest 选择固定镜像。

    恢复树缺乏记录、记录与恢复 Compose 冲突、存在占位或 latest 时一律返回空串（调用方在
    启动容器之前拒绝）。
    """
    base = Path(target) / "opt" / "obsidian-sync-deploy" / "docker"
    try:
        compose_text = (base / "docker-compose.yml").read_text(encoding="utf-8")
        images_text = (base / "DEPLOYED_IMAGES.txt").read_text(encoding="utf-8")
    except OSError:
        return ""
    if deploy.check_pinned_images(compose_text):
        return ""
    refs = [line.strip().split(":", 1)[1].strip().strip('"').strip("'")
            for line in compose_text.splitlines() if line.strip().startswith("image:")]
    if not refs or set(refs) != set(images_text.splitlines()):
        return ""
    # 只使用 Compose 中 couchdb 服务的固定引用，不依据镜像名称猜测。
    service = re.search(r"(?m)^  couchdb:\s*$([\s\S]*?)(?=^  \S|\Z)", compose_text)
    if service:
        for line in service[1].splitlines():
            if line.startswith("    image:"):
                return line.split(":", 1)[1].strip().strip('"').strip("'")
    return ""


def _restore_container_name(target):
    base = Path(target).name.replace("/", "-").replace(" ", "-")
    return "obsidian-restore-" + base[:70]


def _start_restored_container(host, target, publish=None, lock_fd=None):
    """按恢复树的固定镜像启动。自动验证无网络，人工演练仅发布回环。"""
    image = _restored_couchdb_image(target)
    if not image:
        raise CommandError("恢复树缺少固定镜像记录")
    name = _restore_container_name(target)
    data = str(Path(target) / "var" / "lib" / "obsidian-livesync" / "couchdb-data")
    config = str(Path(target) / "var" / "lib" / "obsidian-livesync" / "couchdb-config")
    ini = str(Path(target) / "opt" / "obsidian-sync-deploy" / "docker" / "config" / "livesync.ini")
    argv = [
        "docker", "run", "-d", "--name", name,
        "--network", "none" if publish is None else "bridge",
        "--label", "obsidian.restore.target=" + str(target),
        "-v", data + ":/opt/couchdb/data",
        "-v", config + ":/opt/couchdb/etc/local.d",
        "-v", ini + ":/opt/couchdb/etc/local.ini",
    ]
    if publish is not None:
        if publish != "127.0.0.1::5984":
            raise CommandError("人工演练只允许绑定 127.0.0.1::5984")
        argv.extend(["-p", "127.0.0.1::5984"])
    argv.append(image)
    return host.run(argv, timeout=120, pass_fds=(lock_fd,))


def _restored_env_values(target):
    path = Path(target) / "opt" / "obsidian-sync-deploy" / "docker" / ".env"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", ""
    return (deploy.read_env_value(text, "COUCHDB_USER"),
            deploy.read_env_value(text, "COUCHDB_PASSWORD"))


def _restored_mappings(target):
    """从恢复树自己的 .env 读取受控映射（含当前生产已移除的历史库）。"""
    path = Path(target) / "opt" / "obsidian-sync-deploy" / "docker" / ".env"
    try:
        text = path.read_text(encoding="utf-8")
        raw = deploy.read_env_value(text, "VAULT_MAPPINGS")
        data = json.loads(raw)
        deploy.validate_mappings(data, [deploy.read_env_value(text, "COUCHDB_USER")])
    except Exception:
        raise CommandError("恢复树映射无效")
    return data


def _verify_restored_container(host, target, name, mappings):
    """容器内逐库检查库接口和预期 ACL；凭据只经 curl 标准输入传入，不进入 argv。"""
    user, password = _restored_env_values(target)
    if not user or not password:
        return False
    curl_config = "user = " + json.dumps(f"{user}:{password}", ensure_ascii=False) + "\n"
    def fetch(path):
        url = "http://127.0.0.1:5984/" + path
        response = host.run(["docker", "exec", "-i", name, "curl", "-sS", "-K", "-",
                             "-w", "\n%{http_code}", url], timeout=30, input=curl_config)
        content, _, status = response.stdout.rpartition("\n")
        if not response.ok or status.strip() != "200":
            return None
        try:
            data = json.loads(content)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    for mapping in mappings:
        db = mapping["db_name"]
        account = mapping["user_name"]
        info = fetch(db)
        if info is None or info.get("db_name") != db:
            return False
        acl = fetch(db + "/_security")
        if acl is None:
            return False
        members = acl.get("members")
        admins = acl.get("admins")
        if (not isinstance(members, dict) or members.get("names") != [account]
                or members.get("roles") != []):
            return False
        if (not isinstance(admins, dict) or admins.get("names") != []
                or admins.get("roles") != []):
            return False
    return True


def _wait_restored_ready(host, target, name, mappings):
    for attempt in range(30):
        if _verify_restored_container(host, target, name, mappings):
            return True
        if attempt < 29:
            host.sleep(1)
    return False


_RESTORE_LABEL = "obsidian.restore.target"


def _docker_inspect(host, name):
    """返回 (data|None, state)。state: absent（明确不存在）/ unknown（查询失败）/ present。"""
    try:
        r = host.run(["docker", "inspect", "--type", "container", name], timeout=30)
    except Exception:
        return None, "unknown"
    out = getattr(r, "stdout", "") or ""
    err = getattr(r, "stderr", "") or ""
    if getattr(r, "returncode", 1) != 0:
        missing = {"Error: No such object: " + name, "Error: No such container: " + name,
                   "Error response from daemon: No such container: " + name}
        if r.returncode == 1 and out.strip() in ("", "[]") and err.strip() in missing:
            return None, "absent"
        return None, "unknown"
    try:
        data = json.loads(out)
    except (TypeError, ValueError):
        return None, "unknown"
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    if not isinstance(data, dict):
        return None, "unknown"
    return data, "present"


def _container_ownership(host, name, target, expected_id=None):
    """按精确身份核验：名称 + 任务标签 + 三项真实挂载来源都在本次隔离树。"""
    if not _restore_dir_owned(host, target):
        return "foreign", None
    if expected_id is not None and not storage._is_full_id(expected_id):
        return "unknown", None
    data, state = _docker_inspect(host, expected_id or name)
    if state == "absent" and expected_id is not None:
        _, named = _docker_inspect(host, name)
        if named != "absent":
            return ("foreign" if named == "present" else "unknown"), None
    if state != "present":
        return state, None
    if str(data.get("Name") or "") != "/" + name:
        return "foreign", None
    labels = (data.get("Config") or {}).get("Labels") or {}
    if not isinstance(labels, dict) or labels.get(_RESTORE_LABEL) != str(target):
        return "foreign", None
    mounts = data.get("Mounts") or []
    if not isinstance(mounts, list):
        return "foreign", None
    try:
        root = os.path.realpath(str(target))
    except OSError:
        return "foreign", None
    wanted = {
        "/opt/couchdb/data": str(Path(target) / "var" / "lib" / "obsidian-livesync" / "couchdb-data"),
        "/opt/couchdb/etc/local.d": str(Path(target) / "var" / "lib" / "obsidian-livesync" / "couchdb-config"),
        "/opt/couchdb/etc/local.ini": str(Path(target) / "opt" / "obsidian-sync-deploy" / "docker" / "config" / "livesync.ini"),
    }
    seen = set()
    for mount in mounts:
        if not isinstance(mount, dict):
            return "foreign", None
        dest = mount.get("Destination")
        src = str(mount.get("Source") or "")
        if dest in wanted:
            actual = os.path.realpath(src)
            if (dest in seen or not actual.startswith(root + os.sep)
                    or actual != os.path.realpath(wanted[dest])):
                return "foreign", None
            seen.add(dest)
        elif src and not (os.path.realpath(src) == root or os.path.realpath(src).startswith(root + os.sep)):
            return "foreign", None
    if seen != set(wanted):
        return "foreign", None
    container_id = data.get("Id")
    if not storage._is_full_id(container_id):
        return "unknown", None
    if expected_id is not None and expected_id != container_id:
        return "foreign", None
    return "owned", container_id


def _remove_restore_container(host, name, target, *, expected_id=None):
    """归属核验→删除→再次核验。返回 removed/absent/foreign/unknown/failed（非 bool）。"""
    state, container_id = _container_ownership(host, name, target, expected_id)
    if state == "absent":
        return "absent"
    if state != "owned":
        return state
    try:
        host.run(["docker", "rm", "-f", container_id], timeout=60)
    except Exception:
        return "unknown"
    after, _ = _container_ownership(host, name, target, container_id)
    if after == "absent":
        return "removed"
    if after == "owned":
        return "failed"
    return after


def _restore_endpoint(host, name):
    """读取 docker port 的实际绑定，仅接受 127.0.0.1 的动态高位端口。"""
    try:
        r = host.run(["docker", "port", name, "5984"], timeout=30)
    except Exception:
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", r.stdout.strip())
    if not match:
        return None
    port = int(match[1])
    if 0 < port <= 65535 and host.restore_http_ready(port):
        return f"http://127.0.0.1:{port}"
    return None


def _wait_manual_ack(call):
    """人工抽验等待：显示本机入口并等待管理员输入；EOF（无输入）视为取消。"""
    stdin = getattr(call, "stdin", None)
    if stdin is None:
        return False
    call.out.write("请在本机入口完成抽验后按回车结束（Ctrl-C 取消）...\n")
    try:
        call.out.flush()
    except Exception:
        pass
    try:
        line = stdin.readline()
    except Exception:
        return False
    return line != ""


def _restore_compaction_probe(host, conn):
    current = host.container_state("couchdb")
    if current == "exited" and _get_stop_mode(conn) in storage.MANUAL_MODES:
        return None
    if current != "running":
        raise CommandError("生产 CouchDB 状态未确认，无法核验压缩任务")
    return _CouchHttpAdapter(host)


def _run_restore_verify(call, host, publish=None, lock_fd=None):
    host = _host(call, host)
    if lock_fd is None:
        with state.maintenance_lock(host.lock_path) as fd:
            return _run_restore_verify(call, host, publish=publish, lock_fd=fd)
    conn = _open(call, host)
    try:
        storage.require_idle(conn)
        full, manifest_json = _restore_target(call, host, conn)
        if not full:
            _reject(call, "没有可用的完整快照记录")
            return EXIT_FAILED
        size = _restore_size(host, full)
        if size is None:
            _reject(call, "无法读取快照恢复大小")
            return EXIT_FAILED
        if not storage.restore_space_ok(storage.free_bytes(host.data_root), size):
            _reject(call, "磁盘余量不足，拒绝恢复验证")
            return EXIT_FAILED
        http = _restore_compaction_probe(host, conn)
        target = tempfile.mkdtemp(prefix="restore.", dir=str(host.data_root))
        os.chmod(target, 0o700)
        try:
            storage.begin_restore_verify(conn, _now(host), target, os.getpid(), http=http)
        except RuntimeError:
            shutil.rmtree(target, ignore_errors=True)
            _reject(call, "存在残留任务或在途压缩，拒绝恢复验证")
            return EXIT_FAILED
        # No container has been attempted yet. If restic's state is unknown, its inherited
        # lock protects the tree until collect can take over.
        process_state = storage.RESTIC_NOT_STARTED
        downloaded = False
        try:
            run_env = host.restic_env()
            process_state = storage.RESTIC_STATE_UNKNOWN
            result = storage.run_restic(
                ["restic", "-o", "s3.bucket-lookup=dns", "restore", full, "--target", target],
                lock_fd, env=run_env)
            process_state = result.process_state
            if process_state != storage.RESTIC_EXITED or result.exit_code != 0:
                return _fail(call, "快照下载未完成")
            if not _restore_dir_owned(host, target) or storage.missing_restored_sources(target):
                return _fail(call, "恢复来源不完整")
            if any(path.is_symlink() for path in Path(target).rglob("*")):
                return _fail(call, "恢复树包含符号链接")
            if manifest_json is not None and not storage.compare_manifests(
                    json.loads(manifest_json), storage.restored_manifest(target)):
                return _fail(call, "恢复文件清单不匹配")
            downloaded = True
        finally:
            if not downloaded:
                storage.finish_restore_verify(
                    conn, _now(host), full, target, "", "", False,
                    cleanup_confirmed=process_state != storage.RESTIC_STATE_UNKNOWN)
        return _exercise_restored_container(call, host, conn, lock_fd, target, full,
                                            publish=publish, baseline=manifest_json is not None)
    finally:
        _close(conn)


def _exercise_restored_container(call, host, conn, lock_fd, target, full, *,
                                 publish=None, baseline=True, reused=False):
    """新恢复和复用共用验证、人工等待及按身份清理。"""
    name = _restore_container_name(target)
    ok = False
    record = None
    container_id = None
    try:
        mappings = _restored_mappings(target)
        result = _start_restored_container(host, target, publish=publish, lock_fd=lock_fd)
        candidate_id = result.stdout.strip()
        if storage._is_full_id(candidate_id):
            container_id = candidate_id
            storage.record_restore_container(conn, target, container_id)
        if not result.ok or container_id is None:
            return _fail(call, "临时验证容器启动或身份确认失败")
        if not _wait_restored_ready(host, target, container_id, mappings):
            return _fail(call, "恢复实例的逐库健康或 ACL 核验失败")
        if publish is not None:
            endpoint = _restore_endpoint(host, container_id)
            if not endpoint:
                return _fail(call, "无法核验人工演练回环入口")
            _say(call, f"人工演练入口：{endpoint}")
            if not _wait_manual_ack(call):
                return _fail(call, "人工演练已取消")
        ok = True
    finally:
        clean = _remove_restore_container(host, name, target, expected_id=container_id) in ("removed", "absent")
        if clean and ok and baseline:
            dd = _restore_tree_digest(target)
            idig = _restored_image_digest(target)
            ok = bool(dd and idig)
        else:
            dd = idig = ""
        record = storage.finish_restore_verify(
            conn, _now(host), full, target, dd, idig, ok and baseline and clean,
            cleanup_confirmed=clean)
    if not clean or (baseline and not record):
        return _fail(call, "恢复证据或容器清理未确认")
    if not baseline:
        _say(call, "restored_ok_unverified_baseline（文件基线未核验）")
    elif reused:
        _say(call, "人工演练完成（复用已核验隔离副本，未重新下载）")
    else:
        _say(call, "人工演练完成" if publish else "恢复验证通过")
    return EXIT_OK


def handle_restore_verify(call, host=None):
    try:
        return _run_restore_verify(call, host)
    except CommandError as exc:
        return _reject(call, str(exc))
    except Exception:
        return _fail(call, "恢复验证失败")


def _restore_dir_owned(host, target):
    try:
        p = Path(target)
        root = Path(host.data_root).resolve()
        if not p.is_absolute() or p.resolve().parent != root:
            return False
        if not p.name.startswith("restore.") or not p.is_dir():
            return False
        info = p.lstat()
        return not p.is_symlink() and (info.st_mode & 0o777) == 0o700 and info.st_uid == os.geteuid()
    except OSError:
        return False


def handle_restore_drill(call, host=None):
    """L3 人工演练入口：全程持锁、显式 64 位全 ID、复用也须启动实例并等待人工确认。"""
    full = getattr(call.args, "snapshot", "")
    if not isinstance(full, str) or not re.fullmatch(r"[0-9a-f]{64}", full):
        return _reject(call, "必须提供 64 位完整快照 ID")
    publish = getattr(call.args, "publish", None)
    if publish is not None and publish != "127.0.0.1::5984":
        return _reject(call, "人工演练只允许绑定 127.0.0.1::5984")
    host = _host(call, host)
    try:
        with state.maintenance_lock(host.lock_path) as lock_fd:
            conn = _open(call, host)
            try:
                storage.require_idle(conn)
                raw = state.get_kv(conn, storage.REUSE_RECORD_KEY, "")
                try:
                    record = json.loads(raw) if raw else None
                except ValueError:
                    record = None
                target = str(record.get("target_dir") or "") if isinstance(record, dict) else ""
                reusable = False
                if target and _restore_dir_owned(host, target):
                    dd = _restore_tree_digest(target)
                    if dd and _restored_couchdb_image(target):
                        idig = _restored_image_digest(target)
                        reusable = storage.reuse_allowed(record, full, dd, idig)
                if reusable:
                    if not storage.restore_space_ok(storage.free_bytes(host.data_root), 0):
                        _reject(call, "磁盘余量不足，拒绝人工演练")
                        return EXIT_FAILED
                    http = _restore_compaction_probe(host, conn)
                    storage.begin_restore_verify(conn, _now(host), target, os.getpid(), http=http)
                    return _exercise_restored_container(
                        call, host, conn, lock_fd, target, full,
                        publish="127.0.0.1::5984", reused=True)
                return _run_restore_verify(call, host, publish="127.0.0.1::5984", lock_fd=lock_fd)
            finally:
                _close(conn)
    except (CommandError, RuntimeError) as exc:
        return _reject(call, str(exc) or "存在残留任务，拒绝人工演练")
    except BlockingIOError:
        return _reject(call, "维护锁忙，拒绝人工演练")
    except Exception:
        return _fail(call, "恢复演练失败")


COMMANDS = {
    "deploy": handle_deploy,
    "rotate-password": handle_rotate_password,
    "start": handle_start,
    "stop": handle_stop,
    "restart": handle_restart,
    "backup": handle_backup,
    "scheduled-backup": handle_scheduled_backup,
    "enable-backup-schedule": handle_enable_backup_schedule,
    "pause-backup": handle_pause_backup,
    "resume-backup": handle_resume_backup,
    "test-alert": handle_test_alert,
    "collect": handle_collect,
    "compact": handle_compact,
    "restore-verify": handle_restore_verify,
    "restore-drill": handle_restore_drill,
    "cert-check": handle_cert_check,
    "cert-recover": handle_cert_recover,
}
