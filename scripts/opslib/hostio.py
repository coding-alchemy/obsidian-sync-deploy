"""D1 宿主机接口层：受控配置读取、权限检查与固定程序的外部调用。

本模块把“宿主机”收窄成一组可替换的接口：所有外部命令只接受固定程序名和参数数组
（绝不经过 shell）；所有配置来自部署目录的 docker/.env；所有输出在回显前都经过
脱敏。生产处理器通过这里调用；离线测试用替身对象替换 Host（不通过环境变量选择
测试执行器 —— 只要构造参数即可）。
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import deploy

DEFAULT_ENV_FILE = deploy.DEPLOY_ENV_FILE
DEFAULT_DATA_ROOT = "/var/lib/obsidian-livesync"
DEFAULT_PROJECT_ROOT = "/opt/obsidian-sync-deploy"
DEFAULT_SECRETS_DIR = "/etc/obsidian-backup"
DEFAULT_CRON_PATH = "/etc/cron.d/obsidian-livesync"
DEFAULT_SUDOERS_PATH = "/etc/sudoers.d/obsidian-livesync"
DEFAULT_LOGROTATE_PATH = "/etc/logrotate.d/obsidian-livesync"
COUCH_HOST = "127.0.0.1"
COUCH_PORT = 5984

# 设计 §2.2 固定生产布局。测试夹具只替换 DEFAULT_* 常量（指向临时树），生产代码
# 不接受任何可以改道的“可信根”环境变量。


def _norm_path(value) -> str:
    return os.path.normpath(os.path.abspath(str(value)))


def expected_layout() -> dict:
    """返回设计 §2.2 的固定生产路径集合（默认常量可被测试夹具整体 patch）。"""
    project = Path(DEFAULT_PROJECT_ROOT)
    data = Path(DEFAULT_DATA_ROOT)
    secrets = Path(DEFAULT_SECRETS_DIR)
    return {
        "env_file": Path(DEFAULT_ENV_FILE),
        "project_root": project,
        "data_root": data,
        "state_dir": data / "state",
        "dashboard_dir": data / "dashboard",
        "caddy_log_dir": data / "caddy-logs",
        "secrets_dir": secrets,
        "restic_env_path": secrets / "restic.env",
        "restic_password_path": secrets / "password",
        "cron_path": Path(DEFAULT_CRON_PATH),
        "sudoers_path": Path(DEFAULT_SUDOERS_PATH),
        "logrotate_path": Path(DEFAULT_LOGROTATE_PATH),
    }


_ENV_LAYOUT_KEYS = (
    ("DEPLOY_ENV_FILE", "env_file"), ("OPS_PROJECT_ROOT", "project_root"),
    ("DATA_ROOT", "data_root"), ("STATE_DIR", "state_dir"),
    ("DASHBOARD_DIR", "dashboard_dir"), ("CADDY_LOG_DIR", "caddy_log_dir"),
    ("OBSIDIAN_BACKUP_DIR", "secrets_dir"), ("RESTIC_ENV_FILE", "restic_env_path"),
    ("RESTIC_PASSWORD_FILE", "restic_password_path"), ("CRON_PATH", "cron_path"),
    ("SUDOERS_PATH", "sudoers_path"), ("LOGROTATE_PATH", "logrotate_path"),
)


def trusted_layout_problem(env=None):
    """返回固定布局偏离的中文原因；合法返回 None。绝不触发外部调用。

    同时校验业务实际属性（Host 从部署文件解析得到的值）与进程环境覆盖值：任一处
    指向非固定布局都拒绝，避免“环境与文件各说各话”的绕过。
    """
    env = os.environ if env is None else env
    expected = expected_layout()
    try:
        host = Host(env)
        actual = {
            "env_file": host.env_file, "project_root": host.project_root,
            "data_root": host.data_root, "state_dir": host.state_dir,
            "dashboard_dir": host.dashboard_dir, "caddy_log_dir": host.caddy_log_dir,
            "secrets_dir": host.secrets_dir, "restic_env_path": host.restic_env_path,
            "restic_password_path": host.restic_password_path,
            "cron_path": host.cron_path, "sudoers_path": host.sudoers_path,
            "logrotate_path": host.logrotate_path,
        }
        values = host.values()
    except HostError:
        return "部署环境文件不可读，无法验证固定生产路径"
    for name, value in actual.items():
        if _norm_path(value) != _norm_path(expected[name]):
            return f"可信路径布局偏离设计 §2.2：{name} 必须为固定生产布局"
    for key, name in _ENV_LAYOUT_KEYS:
        raw = env.get(key)
        if raw not in (None, "") and _norm_path(raw) != _norm_path(expected[name]):
            return f"可信路径布局偏离设计 §2.2：{name} 必须为固定生产布局"
    for key, name in _ENV_LAYOUT_KEYS:
        if key == "DEPLOY_ENV_FILE":
            continue
        raw = values.get(key)
        if raw not in (None, "") and _norm_path(raw) != _norm_path(expected[name]):
            return f"可信路径布局偏离设计 §2.2：{name} 必须为固定生产布局"
    return None


class HostError(RuntimeError):
    """宿主机接口失败。消息必须是固定文案，不得包含凭据或外部响应正文。"""


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass
class HttpResult:
    status: int
    body: object = None
    headers: object = None


def _as_text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_env_text(text: str) -> dict:
    """受控解析 docker/.env：只取 KEY=VALUE 行；后出现的值覆盖前面的值。"""
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or not key.replace("_", "a").isalnum():
            continue
        values[key] = _unquote(value)
    return values


def read_text(path, what="文件"):
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise HostError(f"{what}不可读") from None


def require_private_file(path, *, modes=(0o600,)) -> Path:
    """权限与归属检查：文件必须存在、是普通文件、非空、权限不得放宽、不能是符号链接。"""
    path = Path(path)
    try:
        st = path.lstat()
    except OSError:
        raise HostError("凭据文件不存在") from None
    if path.is_symlink() or not path.is_file():
        raise HostError("凭据文件类型不安全")
    if hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
        raise HostError("凭据文件归属不安全")
    if (st.st_mode & 0o777) not in modes:
        raise HostError("凭据文件权限不安全")
    if st.st_size <= 0:
        raise HostError("凭据文件为空")
    return path


def require_private_dir(path, *, modes=(0o700,)) -> Path:
    """凭据目录的归属/权限检查：必须是真实目录，不给组或其他用户读。"""
    path = Path(path)
    try:
        st = path.lstat()
    except OSError:
        raise HostError("凭据目录不存在") from None
    if path.is_symlink() or not path.is_dir():
        raise HostError("凭据目录类型不安全")
    if hasattr(os, "geteuid") and os.geteuid() == 0 and st.st_uid != 0:
        raise HostError("凭据目录归属不安全")
    if (st.st_mode & 0o777) not in modes:
        raise HostError("凭据目录权限不安全")
    return path


RESTIC_ENV_REQUIRED = ("RESTIC_REPOSITORY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
RESTIC_ENV_KEYS = ("RESTIC_REPOSITORY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                   "AWS_DEFAULT_REGION", "RESTIC_PASSWORD_FILE")


class Host:
    """宿主机接口。测试用 duck-typed 替身即可，不要求子类化。"""

    def __init__(self, env=None):
        self.env = dict(os.environ if env is None else env)
        self.env_file = Path(self.env.get("DEPLOY_ENV_FILE") or DEFAULT_ENV_FILE)
        self.project_root = Path(self.env.get("OPS_PROJECT_ROOT") or self.env_file.parent.parent)
        self._values = None

    # ---- 配置来源 -------------------------------------------------------
    def values(self) -> dict:
        if self._values is None:
            text = read_text(self.env_file, "部署环境文件")
            self._values = parse_env_text(text)
        return dict(self._values)

    def get(self, key: str, default=None):
        return self.values().get(key, default)

    def require(self, key: str) -> str:
        value = self.get(key)
        if not value or value.startswith("__") or "REPLACE_ME" in value or value.startswith("<"):
            raise HostError(f"部署配置缺少必要字段：{key}")
        return value

    @property
    def data_root(self) -> Path:
        return Path(self.get("DATA_ROOT") or DEFAULT_DATA_ROOT)

    @property
    def state_dir(self) -> Path:
        return Path(self.get("STATE_DIR") or (self.data_root / "state"))

    @property
    def dashboard_dir(self) -> Path:
        return Path(self.get("DASHBOARD_DIR") or (self.data_root / "dashboard"))

    @property
    def caddy_log_dir(self) -> Path:
        return Path(self.get("CADDY_LOG_DIR") or (self.data_root / "caddy-logs"))

    @property
    def meminfo_path(self) -> Path:
        return Path("/proc/meminfo")

    @property
    def state_db_path(self) -> Path:
        return self.state_dir / "ops.db"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "maintenance.lock"

    @property
    def compose_file(self) -> Path:
        return self.project_root / "docker" / "docker-compose.yml"

    @property
    def caddy_template(self) -> Path:
        return self.project_root / "docker" / "config" / "Caddyfile"

    @property
    def caddy_rendered(self) -> Path:
        return self.caddy_log_dir / "Caddyfile.rendered"

    @property
    def secrets_dir(self) -> Path:
        return Path(self.env.get("OBSIDIAN_BACKUP_DIR") or DEFAULT_SECRETS_DIR)

    @property
    def restic_env_path(self) -> Path:
        return Path(self.env.get("RESTIC_ENV_FILE") or (self.secrets_dir / "restic.env"))

    @property
    def restic_password_path(self) -> Path:
        return Path(self.env.get("RESTIC_PASSWORD_FILE") or (self.secrets_dir / "password"))

    @property
    def initial_vault_passwords_path(self) -> Path:
        return self.secrets_dir / "initial-vault-passwords.txt"

    @property
    def cron_path(self) -> Path:
        return Path(self.env.get("CRON_PATH") or DEFAULT_CRON_PATH)

    @property
    def sudoers_path(self) -> Path:
        return Path(self.env.get("SUDOERS_PATH") or DEFAULT_SUDOERS_PATH)

    @property
    def logrotate_path(self) -> Path:
        return Path(self.env.get("LOGROTATE_PATH") or DEFAULT_LOGROTATE_PATH)

    def restic_env(self) -> dict:
        """restic 子进程的受控环境：只沿 restic.env 的已知键，显式补 RESTIC_PASSWORD_FILE。

        不继承全量 os.environ（残留仓库地址等会污染目标），只透传 PATH 让子进程找到
        restic 可执行文件。返回值含凭据，仅供 subprocess env 使用，绝不打印或写诊断。
        """
        data = parse_env_text(read_text(self.restic_env_path, "restic 配置"))
        for key in RESTIC_ENV_REQUIRED:
            value = data.get(key, "")
            if not isinstance(value, str) or not value.strip() or value.startswith("__") \
                    or "REPLACE_ME" in value or "CHANGE_ME" in value or value.startswith("<"):
                raise HostError("restic 配置缺少必要字段：" + key)
        env = {}
        for key in RESTIC_ENV_KEYS:
            if key in data and str(data[key]).strip():
                env[key] = data[key]
        env["RESTIC_PASSWORD_FILE"] = str(self.restic_password_path)
        path = os.environ.get("PATH")
        if path:
            env["PATH"] = path
        return env

    # ---- 外部命令 -------------------------------------------------------
    def run(self, argv, timeout=60, cwd=None, env=None, pass_fds=None, input=None) -> CommandResult:
        """固定程序 + 参数数组的 subprocess 调用；超时和缺失都返回非零。"""
        try:
            kwargs = {}
            if pass_fds:
                kwargs["pass_fds"] = tuple(pass_fds)
            if input is not None:
                kwargs["input"] = input
            done = subprocess.run([str(x) for x in argv], capture_output=True, text=True,
                                  timeout=timeout, cwd=cwd, shell=False, env=env, **kwargs)
            return CommandResult(done.returncode, _as_text(done.stdout), _as_text(done.stderr))
        except subprocess.TimeoutExpired:
            return CommandResult(124, "", "timeout")
        except OSError:
            return CommandResult(127, "", "exec unavailable")

    def compose(self, *args, timeout=120) -> CommandResult:
        # Compose 优先读取进程环境。显式给出与宿主机验证一致的挂载源。
        env = dict(os.environ, DATA_ROOT=str(self.data_root), DASHBOARD_DIR=str(self.dashboard_dir),
                   CADDY_LOG_DIR=str(self.caddy_log_dir))
        env.pop("COUCHDB_DOMAIN", None)
        return self.run(["docker", "compose", "--env-file", str(self.env_file),
                         "-f", str(self.compose_file), *args], timeout=timeout, env=env)

    def compose_ps(self, service=None) -> list:
        args = ["ps", "-a", "--format", "json"]
        if service:
            args.append(service)
        done = self.compose(*args)
        rows = []
        if not done.ok:
            raise HostError("无法查询 Compose 容器状态")
        output = done.stdout.strip()
        try:
            if output.startswith("["):
                rows = json.loads(output)
            elif output:
                rows = [json.loads(line) for line in output.splitlines()]
        except ValueError:
            raise HostError("Compose 容器状态响应无效") from None
        if not all(isinstance(row, dict) for row in rows):
            raise HostError("Compose 容器状态响应无效")
        return rows

    def container_state(self, service: str):
        """返回 'running' / 'exited' / None（不存在）等，仅读状态不改变。"""
        for row in self.compose_ps(service):
            if str(row.get("Service") or row.get("Name") or "") == service:
                return str(row.get("State") or "").lower()
        return None

    # ---- CouchDB HTTP（只允许本机回环，绝不打印凭据）----------------------
    def _couch_headers(self, auth=None):
        user, password = auth if auth is not None else (self.get("COUCHDB_USER") or "",
                                                        self.get("COUCHDB_PASSWORD") or "")
        import base64
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        return {"Authorization": "Basic " + token, "Content-Type": "application/json"}

    def couch(self, method: str, path: str, payload=None, timeout=5, *, auth=None) -> HttpResult:
        if not path.startswith("/"):
            raise HostError("CouchDB 请求路径非法")
        conn = None
        try:
            conn = http.client.HTTPConnection(COUCH_HOST, COUCH_PORT, timeout=timeout)
            body = None if payload is None else json.dumps(payload)
            conn.request(method, path, body=body, headers=self._couch_headers(auth))
            resp = conn.getresponse()
            raw = resp.read()
            data = None
            if raw:
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
            return HttpResult(resp.status, data, dict(resp.getheaders()))
        except (OSError, http.client.HTTPException):
            raise HostError("CouchDB 本机请求失败") from None
        finally:
            if conn is not None:
                conn.close()

    def couch_json(self, method: str, path: str, payload=None, timeout=5):
        return self.couch(method, path, payload, timeout)

    def restore_http_ready(self, port: int) -> bool:
        """独立核验已发布的回环端口，匿名请求不读取或发送凭据。"""
        conn = http.client.HTTPConnection(COUCH_HOST, port, timeout=3)
        try:
            conn.request("GET", "/_up")
            return conn.getresponse().status in (200, 401)
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    # ---- 本机 443 Host/SNI 探测 -------------------------------------------
    def https_host_probe(self, domain: str, timeout=5, path: str = "/_up") -> int:
        """对 127.0.0.1:443 用指定 SNI/Host 做一次 TLS 请求，返回 HTTP 状态码或 0。"""
        context = ssl.create_default_context()
        try:
            raw = socket.create_connection(("127.0.0.1", 443), timeout=timeout)
            with context.wrap_socket(raw, server_hostname=domain) as sock:
                sock.settimeout(timeout)
                request = (f"GET {path} HTTP/1.1\r\nHost: {domain}\r\nConnection: close\r\n\r\n")
                sock.sendall(request.encode("ascii"))
                data = sock.recv(4096).decode("latin1", "replace")
            first_line = data.split("\r\n", 1)[0]
            response = re.fullmatch(r"HTTP/1\.[01] ([1-5][0-9]{2})(?: .*)?", first_line)
            return int(response[1]) if response else 0
        except (OSError, ssl.SSLError, ValueError):
            return 0

    def cert_hours_left(self, domain: str) -> int | None:
        """读取 127.0.0.1:443 按 domain 校验证书的剩余小时数；失败返回 None（unknown）。"""
        try:
            context = ssl.create_default_context()
            with closing(socket.create_connection(("127.0.0.1", 443), timeout=5)) as raw:
                with closing(context.wrap_socket(raw, server_hostname=domain)) as sock:
                    not_after = sock.getpeercert()["notAfter"]
            expiry = ssl.cert_time_to_seconds(not_after)
            return int((expiry - time.time()) // 3600)
        except (OSError, KeyError, TypeError, ValueError):
            return None

    def cert_days_left(self, domain: str) -> int | None:
        """读取 127.0.0.1:443 证书的剩余天数；失败返回 None（unknown）。"""
        hours = self.cert_hours_left(domain)
        return None if hours is None else hours // 24

    def now(self) -> int:
        return int(time.time())

    def sleep(self, seconds: float):
        time.sleep(seconds)
