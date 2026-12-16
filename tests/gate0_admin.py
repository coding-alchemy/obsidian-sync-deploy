#!/usr/bin/env python3
"""Gate 0 隔离兼容性试验入口（A0）。仅限回环测试目标，只用 Python 标准库。

    python3 tests/gate0_admin.py init     # 准备隔离 CouchDB 3.5.1 + 临时代理，建库建号，保存首传前基线
    python3 tests/gate0_admin.py verify   # 首传后、第二端接入前启动；结束后输出脱敏回执

口令只经 getpass 在本机输入，不写盘、不进日志和回执。只有结论、计数和时间进入输出。
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError

DB = "obsidian-gate0"
SYNC_USER = "sync-gate0"
EXPECTED_ACL = {"admins": {"names": [], "roles": []}, "members": {"names": [SYNC_USER], "roles": []}}
ORIGINS = ("app://obsidian.md", "capacitor://localhost", "http://localhost")
COUCHDB_IMAGE = "couchdb:3.5.1"
COUCHDB_VERSION = "3.5.1"
CADDY_IMAGE = "caddy:2.10.2"
DEFAULT_PROJECT = "gate0-obsidian"
DEFAULT_PORT = 15984
TAIL = 64
METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "COPY", "OPTIONS", "PATCH"}

# 代理日志的路径分类：库根、普通文档、批量写入、核验结束标记 /_up、百分号编码的首段（疑似绕过，按库根删除同等对待）、其余为空串。
CLOSE_MARKER_URI = "/_up"
URI_CATEGORIES = {"", "/" + DB, "/" + DB + "/", "/" + DB + "/_bulk_docs", CLOSE_MARKER_URI, "%"}
DB_ROOT_CATEGORIES = {"/" + DB, "%"}
URI_REGEXP = (r"^(?:(/obsidian-gate0)(?:(/_bulk_docs)/?|(/)[^_/?][^?]*|/?)(?:[?].*)?"
              r"|(/_up)(?:[?].*)?"
              r"|/[^/?]*(%)[^/?]*(?:[/?].*)?|.*)$")
URI_REPLACEMENT = "${1}${2}${3}${4}${5}"

CLIENT_ITEMS = ("version_ok", "candidate_path", "fetch_empty_vault2", "open_note", "open_attachment",
                "edit_1to2", "edit_2to1", "member_only")
ASSERTION1_CLIENT_ITEMS = ("version_ok", "fetch_empty_vault2", "open_note", "open_attachment",
                           "edit_1to2", "edit_2to1")
CLIENT_LABELS = {
    "version_ok": "两端插件版本均为 Self-hosted LiveSync 1.0.53",
    "candidate_path": "首端按候选路径 Settings → Remote Configuration → Saved connections 完成连接（不符请选 n，并另行记录按钮名）",
    "fetch_empty_vault2": "原为空白的第二端经 Setup URI 拉取成功（Restart and Fetch Data 仅用于该测试库）",
    "open_note": "第二端已打开指定笔记",
    "open_attachment": "第二端已打开指定附件",
    "edit_1to2": "首端的修改已在第二端出现",
    "edit_2to1": "第二端的修改已在首端出现",
    "member_only": "两端均只填写成员账号 sync-gate0，未填管理员账号",
}
RESULT_TEXT = {"pass": "通过", "fail": "失败", "unverified": "未验证"}


class Conflict(Exception):
    """已有同名资源或占用，保留现场。"""


class PreconditionError(Exception):
    """Docker 等前置条件不满足。"""


class StepError(Exception):
    """初始化或核验步骤失败，现场保留。"""


class LeakError(Exception):
    """输出文本含疑似敏感内容。"""


# ------------------------------------------------------------------ 配置生成
def render_couch_ini():
    return """[couchdb]
single_node = true

[log]
level = warning

[chttpd]
enable_cors = true
require_valid_user = true

[chttpd_auth]
require_valid_user = true

[httpd]
enable_cors = true

[cors]
credentials = true
origins = app://obsidian.md, capacitor://localhost, http://localhost
headers = accept, authorization, content-type, origin, referer
methods = GET, PUT, POST, HEAD, DELETE
"""


def render_caddyfile():
    return """{
	admin off
	auto_https off
	log default {
		output stderr
		level ERROR
		format filter {
			wrap json
			fields {
				request>uri delete
				request>headers delete
				resp_headers delete
			}
		}
	}
}

:8080 {
	reverse_proxy couchdb:5984
	log {
		output file /var/log/caddy/access.log {
			mode 0644
			roll_disabled
		}
		level INFO
		format filter {
			wrap json {
				level_key ""
				name_key ""
				message_key ""
			}
			fields {
				request>remote_ip delete
				request>remote_port delete
				request>client_ip delete
				request>proto delete
				request>tls delete
				request>transfer_encoding delete
				request>headers delete
				resp_headers delete
				bytes_read delete
				user_id delete
				duration delete
				size delete
				request>uri regexp "@REGEXP@" "@REPLACEMENT@"
			}
		}
	}
}
""".replace("@REGEXP@", URI_REGEXP).replace("@REPLACEMENT@", URI_REPLACEMENT)


def render_compose(project, port, couch_image, caddy_image):
    return """name: @P@
services:
  couchdb:
    image: @COUCH@
    container_name: @P@-couchdb
    environment:
      COUCHDB_USER: ${GATE0_ADMIN_USER:?set by gate0_admin.py}
      COUCHDB_PASSWORD: ${GATE0_ADMIN_PASSWORD:?set by gate0_admin.py}
    volumes:
      - couchdb-data:/opt/couchdb/data
      - ./livesync.ini:/opt/couchdb/etc/local.ini
    networks: [gate0]
  proxy:
    image: @CADDY@
    container_name: @P@-proxy
    depends_on: [couchdb]
    ports:
      - "127.0.0.1:@PORT@:8080"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - ./logs:/var/log/caddy
    networks: [gate0]
networks:
  gate0:
    name: @P@-net
volumes:
  couchdb-data:
    name: @P@-couchdb-data
""".replace("@P@", project).replace("@COUCH@", couch_image).replace("@CADDY@", caddy_image) \
       .replace("@PORT@", str(port))


# ------------------------------------------------------------------ 访问日志
class LogRead(NamedTuple):
    status: str      # "ok" | "unknown"
    reason: str      # 固定类别说明，不含日志内容
    records: list
    cursor: dict


def _tail_digest(data):
    return hashlib.sha256(data[-TAIL:]).hexdigest()


def make_cursor(path, offset=None):
    st = os.stat(path)
    end = st.st_size if offset is None else offset
    with open(path, "rb") as fh:
        start = max(0, end - TAIL)
        fh.seek(start)
        head = fh.read(end - start)
    return {"dev": st.st_dev, "ino": st.st_ino, "offset": end, "tail": _tail_digest(head)}


def _unknown(reason):
    return LogRead("unknown", reason, [], {})


def _normalise(row):
    if not isinstance(row, dict):
        return None
    request, status = row.get("request"), row.get("status")
    if not isinstance(request, dict) or isinstance(status, bool) or not isinstance(status, int):
        return None
    method, uri = request.get("method"), request.get("uri")
    if not isinstance(method, str) or not isinstance(uri, str):
        return None
    if method not in METHODS or uri not in URI_CATEGORIES or not 100 <= status <= 599:
        return None
    ts = row.get("ts")
    ts = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None
    return {"ts": ts, "status": status, "request": {"method": method, "uri": uri}}


def read_log(path, cursor):
    """从游标读到文件末尾。任何缺段、截断、替换或无法解析都返回 unknown，且不回显日志内容。"""
    try:
        st = os.stat(path)
    except OSError:
        return _unknown("日志文件缺失或不可读")
    if (st.st_dev, st.st_ino) != (cursor["dev"], cursor["ino"]):
        return _unknown("日志文件已被轮转或替换")
    offset = cursor["offset"]
    if st.st_size < offset:
        return _unknown("日志被截断")
    try:
        with open(path, "rb") as fh:
            start = max(0, offset - TAIL)
            fh.seek(start)
            head = fh.read(offset - start)
            data = fh.read()
    except OSError:
        return _unknown("日志读取失败")
    if _tail_digest(head) != cursor["tail"]:
        return _unknown("游标之前的日志内容已变化")
    if data and not data.endswith(b"\n"):
        return _unknown("日志末行不完整")
    records = []
    for number, line in enumerate(data.split(b"\n")[:-1], 1):
        try:
            row = json.loads(line)
        except ValueError:
            return _unknown(f"第 {number} 行无法解析")
        item = _normalise(row)
        if item is None:
            return _unknown(f"第 {number} 行格式或路径分类不符合脱敏约定")
        records.append(item)
    new_cursor = {"dev": st.st_dev, "ino": st.st_ino, "offset": offset + len(data), "tail": _tail_digest(head + data)}
    return LogRead("ok", "", records, new_cursor)


def saw_data_write(records):
    data_writes = {("POST", "/obsidian-gate0"), ("PUT", "/obsidian-gate0/"),
                   ("POST", "/obsidian-gate0/_bulk_docs")}
    return any(200 <= row["status"] < 300 and (row["request"]["method"], row["request"]["uri"]) in data_writes
               for row in records)


def count_db_deletes(records):
    """任意状态码的库级 DELETE 都计入；普通文档 DELETE（分类为 /obsidian-gate0/）不计。"""
    return sum(1 for row in records
               if row["request"]["method"] == "DELETE" and row["request"]["uri"] in DB_ROOT_CATEGORIES)


def _count_close_markers(records):
    return sum(1 for row in records
               if row["request"]["method"] == "HEAD" and row["request"]["uri"] == CLOSE_MARKER_URI
               and row["status"] == 200)


class SecondWindow:
    """第二阶段日志窗口：每次成功读取都保留记录与已确认的库级删除。

    第二阶段反复从同一游标重读，重叠记录只累计一次；窗口最终不完整时，已确认的删除
    证据仍然保留，供断言 3 判为失败（总数未知）而不是“未验证”。
    """

    def __init__(self):
        self.records = []
        self.deletes = 0
        self.close_markers = 0
        self.reason = "尚未读取第二阶段日志"

    def add(self, result):
        """并入一次读取。成功返回 None；失败返回固定类别说明，已确认的删除不回退。"""
        if result.status != "ok":
            self.reason = result.reason
            return result.reason
        seen = len(self.records)
        if len(result.records) < seen or result.records[:seen] != self.records:
            self.reason = "第二阶段日志与已读取部分不一致"
            return self.reason
        new = result.records[seen:]
        self.records.extend(new)
        self.deletes += count_db_deletes(new)
        self.close_markers += _count_close_markers(new)
        self.reason = ""
        return None


# ------------------------------------------------------------------ 判定
def first_upload_state(baseline, current, log):
    if log.status != "ok" or isinstance(current, bool) or not isinstance(current, int):
        return "unverified"
    if current <= baseline or not saw_data_write(log.records):
        return "fail"
    return "pass"


def second_phase_state(log):
    if log.status != "ok":
        return "unverified"
    return "pass" if saw_data_write(log.records) else "fail"


def acl_state(before, after):
    if before is None or after is None:
        return "unverified"
    return "pass" if before == after else "fail"


def _combine(states):
    states = list(states)
    if "fail" in states:
        return "fail"
    return "pass" if all(s == "pass" for s in states) else "unverified"


def _answer_state(value):
    return {"y": "pass", "n": "fail"}.get(value, "unverified")


def judge(server, client):
    deletes = server["db_deletes"]
    observed_deletes = server.get("observed_db_deletes", 0)
    second_write = server.get("second_write", "unverified")
    if (deletes is not None and deletes > 0) or observed_deletes > 0:
        a3 = "fail"
    elif deletes == 0:
        a3 = "pass"
    else:
        a3 = "unverified"
    assertions = {
        1: _combine([server["first_upload"], second_write]
                    + [_answer_state(client.get(k)) for k in ASSERTION1_CLIENT_ITEMS]),
        2: _answer_state(client.get("member_only")),
        3: a3,
        4: server["acl"],
    }
    return {"assertions": assertions, "overall": _combine(assertions.values())}


# ------------------------------------------------------------------ 脱敏
_LEAK_PATTERNS = (re.compile(r"(?i)authorization"), re.compile(r"(?i)cookie"), re.compile(r"obsidian://"),
                  re.compile(r"(?<!obsidian)\.md\b"), re.compile(r"Basic [A-Za-z0-9+/=]{8,}"))


def assert_clean(text, secrets=()):
    for secret in secrets:
        if secret and secret in text:
            raise LeakError("输出含口令")
    for pattern in _LEAK_PATTERNS:
        if pattern.search(text):
            raise LeakError("输出含疑似敏感内容")


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _request_counts(records):
    names = {"": "其他路径", "%": "首段含百分号编码"}
    counter = Counter((r["request"]["method"], r["request"]["uri"], r["status"] // 100) for r in records)
    return [f"  - {m} {names.get(u, u)} {c}xx × {n}" for (m, u, c), n in sorted(counter.items())]


def render_receipt(data):
    verdict, client = data["verdict"], data["client"]
    first, full = data["first_status"], data["full_status"]
    second = data.get("second_status", full)
    base, first_count = data["doc_counts"]
    deletes = data["deletes"]
    lines = ["Gate 0 脱敏回执", f"试验：{data['project']}",
             f"时间窗口（UTC）：{_iso(data['window'][0])} → {_iso(data['window'][1])}", "",
             "【服务端证据】代理访问日志与管理员回读，只佐证服务端收到数据，不证明客户端能打开内容",
             f"- 首传文档数：基线 {base} → 首传后 {first_count}"]
    if first[0] == "ok":
        lines.append(f"- 首段日志完整，成功的数据写入：{'有' if saw_data_write(data['first_records']) else '无'}")
    else:
        lines.append(f"- 首段日志：未验证（{first[1]}）")
    if second[0] == "ok":
        second_recs = data.get("second_records", [])
        lines.append(f"- 第二阶段日志已覆盖核验终点，成功的数据写入：{'有' if saw_data_write(second_recs) else '无'}")
    else:
        lines.append(f"- 第二阶段日志：未验证（{second[1]}）")
    if full[0] == "ok":
        lines.append(f"- 全窗日志完整（含首、末两段），记录数 {len(data['full_records'])}")
        lines.extend(_request_counts(data["full_records"]))
    else:
        lines.append(f"- 全窗日志：未验证（{full[1]}）")
    observed_deletes = data.get("observed_deletes", 0)
    if deletes is not None:
        lines.append(f"- 库级 DELETE 次数：{deletes}")
    elif observed_deletes > 0:
        lines.append(f"- 库级 DELETE 次数：至少观察到 {observed_deletes} 次，总数未知（日志覆盖不完整）")
    else:
        lines.append("- 库级 DELETE 次数：未验证")
    lines.append(f"- 完整 _security 前后比较：{ {'pass': '一致', 'fail': '不一致', 'unverified': '未验证（读取失败）'}[data['acl']] }")
    lines += ["", "【客户端观察】操作者填报，程序无法核实"]
    for key in CLIENT_ITEMS:
        text = {"y": "已确认", "n": "否定"}.get(client.get(key), "未验证")
        lines.append(f"- {CLIENT_LABELS[key]}：{text}")
    lines += ["", "【四项断言】"]
    basis = {1: "服务端首传证据 + 客户端第二端拉取、打开与双向修改", 2: "仅客户端填报",
             3: "服务端全窗日志", 4: "服务端 _security 回读"}
    for number in (1, 2, 3, 4):
        lines.append(f"- 断言 {number}：{RESULT_TEXT[verdict['assertions'][number]]}（依据：{basis[number]}）")
    lines += ["", f"Gate 0 程序判定：{RESULT_TEXT[verdict['overall']]}",
              "说明：设计 §4.5 的勾选仍待 A1 与 H1 共同核对，本回执不改动设计文档。"]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 状态
def new_state(project, port, workdir, log_path, cursor, member_check, doc_count, acl, started_at, images):
    return {"version": 1, "project": project, "port": port, "workdir": str(workdir), "log_path": str(log_path),
            "started_at": started_at, "cursor": cursor,
            "baseline": {"doc_count": doc_count, "acl": acl},
            "init_checks": member_check, "images": images}


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


# ------------------------------------------------------------------ HTTP（仅回环）
class Resp(NamedTuple):
    status: object
    headers: dict
    body: object


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def http(port, method, path, auth=None, headers=None, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    try:
        resp = _OPENER.open(req, timeout=timeout)
    except HTTPError as exc:
        resp = exc
    except (URLError, OSError, ValueError):
        return Resp(None, {}, None)
    try:
        raw = resp.read()
        parsed = json.loads(raw) if raw else None
    except (OSError, ValueError):
        parsed = None
    finally:
        resp.close()
    return Resp(resp.status if hasattr(resp, "status") else resp.code,
                {k.lower(): v for k, v in resp.headers.items()}, parsed)


def preflight_ok(status, headers, origin):
    def tokens(name):
        return {t.strip().lower() for t in headers.get(name, "").split(",") if t.strip()}
    return (status == 204 and headers.get("access-control-allow-origin") == origin
            and headers.get("access-control-allow-credentials", "").lower() == "true"
            and "post" in tokens("access-control-allow-methods")
            and {"authorization", "content-type"} <= tokens("access-control-allow-headers"))


# ------------------------------------------------------------------ 预检与运行器
def default_runner(argv, env=None):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=900)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return proc.returncode, proc.stdout


def _is_local_unix_endpoint(host):
    return (isinstance(host, str) and host.startswith("unix:///")
            and len(host) > len("unix:///") and not any(c.isspace() for c in host))


def resolve_docker_endpoint(env=None):
    """仅根据 Docker CLI 本地配置和环境变量解析 endpoint，不接触守护进程。"""
    environ = os.environ if env is None else env
    docker_host = environ.get("DOCKER_HOST")
    if docker_host:
        if not _is_local_unix_endpoint(docker_host):
            raise PreconditionError("DOCKER_HOST 不是本机 Unix socket，已拒绝操作 Docker")
        return docker_host

    cfg_dir = Path(environ.get("DOCKER_CONFIG") or (Path.home() / ".docker"))
    context = environ.get("DOCKER_CONTEXT")
    if not context:
        cfg_file = cfg_dir / "config.json"
        if cfg_file.exists():
            try:
                cfg = json.loads(cfg_file.read_text())
            except (OSError, ValueError):
                raise PreconditionError("无法解析 Docker 本地配置 config.json") from None
            if not isinstance(cfg, dict):
                raise PreconditionError("Docker 本地配置 config.json 格式无效")
            current = cfg.get("currentContext", "default")
            if not isinstance(current, str) or not current:
                raise PreconditionError("Docker currentContext 无效")
            context = current
        else:
            context = "default"

    if context == "default":
        return "unix:///var/run/docker.sock"

    meta_file = cfg_dir / "contexts" / "meta" / hashlib.sha256(context.encode("utf-8")).hexdigest() / "meta.json"
    try:
        meta = json.loads(meta_file.read_text())
    except (OSError, ValueError):
        raise PreconditionError("无法确定当前 Docker context 的本地 endpoint") from None
    if not isinstance(meta, dict) or meta.get("Name") != context:
        raise PreconditionError("Docker context 元数据无效")
    endpoints = meta.get("Endpoints")
    docker_ep = endpoints.get("docker") if isinstance(endpoints, dict) else None
    host = docker_ep.get("Host") if isinstance(docker_ep, dict) else None
    if not _is_local_unix_endpoint(host):
        raise PreconditionError("当前 Docker context 不是本机 Unix socket，已拒绝操作 Docker")
    return host


def _docker_env(base_env, endpoint, extra=None):
    env = dict(os.environ if base_env is None else base_env)
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = endpoint
    if extra:
        env.update(extra)
    return env


def _docker_run(runner, endpoint, args, base_env=None, extra_env=None):
    return runner(["docker", "-H", endpoint, *args], env=_docker_env(base_env, endpoint, extra_env))


def preflight(runner, project, port, workdir, env=None):
    endpoint = resolve_docker_endpoint(env)
    rc, out = _docker_run(runner, endpoint, ["version", "--format", "{{.Server.Version}}"], base_env=env)
    if rc != 0 or not out.strip():
        raise PreconditionError("无法连接 Docker 守护进程")
    rc, out = _docker_run(runner, endpoint, ["compose", "version", "--short"], base_env=env)
    match = re.match(r"v?(\d+)\.", out.strip()) if rc == 0 else None
    if not match or int(match.group(1)) < 2:
        raise PreconditionError("需要 Docker Compose v2")
    names = [f"{project}-couchdb", f"{project}-proxy"]
    queries = [["ps", "-a", "--filter", f"name=^/{n}$", "--format", "{{.Names}}"] for n in names]
    queries.append(["ps", "-a", "--filter", f"label=com.docker.compose.project={project}", "-q"])
    queries.append(["network", "ls", "--filter", f"name=^{project}-net$", "--format", "{{.Name}}"])
    queries.append(["volume", "ls", "--filter", f"name=^{project}-couchdb-data$", "--format", "{{.Name}}"])
    for query in queries:
        rc, out = _docker_run(runner, endpoint, query, base_env=env)
        if rc != 0:
            raise PreconditionError("Docker 资源查询失败")
        if out.strip():
            raise Conflict("已有同名试验资源（容器、网络或数据卷）")
    if Path(workdir).exists():
        raise Conflict("试验目录已存在")
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            raise Conflict("回环端口已被占用") from None
    return endpoint


# ------------------------------------------------------------------ 命令
class Ctx(NamedTuple):
    runner: object
    getpass_fn: object
    input_fn: object
    out: object
    sleep: object
    env: object = None


def say(ctx, text=""):
    ctx.out.write(text + "\n")


def _int_or_none(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _expect(resp, ok, step):
    if resp.status not in ok:
        raise StepError(f"{step}（HTTP {resp.status if resp.status is not None else '无响应'}）")
    return resp


def _admin_credentials(ctx, confirm_new=False):
    name = (ctx.input_fn("管理员用户名（测试用，回车默认 gate0-admin）：") or "").strip() or "gate0-admin"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", name) or name == SYNC_USER:
        raise StepError("管理员用户名不合法或与成员账号同名")
    password = ctx.getpass_fn("管理员口令（不回显）：")
    if len(password) < 12:
        raise StepError("口令至少 12 个字符")
    return name, password


def _read_member_status(port, auth):
    resp = http(port, "GET", "/_session", auth=auth)
    ctx_info = (resp.body or {}).get("userCtx", {}) if isinstance(resp.body, dict) else {}
    return resp.status == 200 and ctx_info.get("name") == auth[0] and ctx_info.get("roles") == []


def _wait_log(ctx, log_path, accept):
    for _ in range(20):
        result = read_log(log_path, make_cursor(log_path, 0))
        if result.status == "ok" and accept(result.records):
            return
        ctx.sleep(0.5)
    raise StepError("访问日志未记录初始化请求，请检查代理日志配置")


def _wait_second_log(ctx, log_path, cursor, window, before_markers):
    """等待结束标记落盘。每次轮询从同一游标重读，重叠记录由 window 去重。"""
    for _ in range(20):
        result = read_log(log_path, cursor)
        reason = window.add(result)
        if reason is not None:
            return _unknown(reason)
        if window.close_markers > before_markers:
            return LogRead("ok", "", window.records, result.cursor)
        ctx.sleep(0.5)
    return _unknown("访问日志未覆盖核验终点（结束标记未落盘）")


def cmd_init(args, ctx):
    port, project = args.port, args.project
    workdir = Path(args.workdir) if args.workdir else Path.home() / ".gate0" / project
    try:
        endpoint = preflight(ctx.runner, project, port, workdir, env=ctx.env)
    except Conflict as exc:
        say(ctx, f"保留现场并退出：{exc}。请换用 --project / --port / --workdir，不会停止已有服务。")
        return 3
    except PreconditionError as exc:
        say(ctx, f"前置条件不满足：{exc}")
        return 1
    try:
        admin_user, admin_pw = _admin_credentials(ctx)
        sync_pw = ctx.getpass_fn("成员账号 sync-gate0 的测试口令（不回显）：")
        if len(sync_pw) < 12 or sync_pw == admin_pw or ctx.getpass_fn("再次输入成员口令：") != sync_pw:
            raise StepError("成员口令不一致、少于 12 个字符或与管理员口令相同")
        images = {}
        for ref in (COUCHDB_IMAGE, CADDY_IMAGE):
            if _docker_run(ctx.runner, endpoint, ["pull", ref], base_env=ctx.env)[0] != 0:
                raise StepError(f"拉取镜像失败：{ref}")
            rc, out = _docker_run(ctx.runner, endpoint,
                                  ["image", "inspect", "--format", "{{index .RepoDigests 0}}", ref],
                                  base_env=ctx.env)
            digest = out.strip()
            if rc != 0 or not re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", digest):
                raise StepError(f"无法解析镜像 digest：{ref}")
            images[ref] = digest
        workdir.parent.mkdir(parents=True, exist_ok=True)
        workdir.mkdir(mode=0o700)
        os.chmod(workdir, 0o700)
        (workdir / "logs").mkdir()
        log_path = workdir / "logs" / "access.log"
        for name, text in (("livesync.ini", render_couch_ini()), ("Caddyfile", render_caddyfile()),
                           ("docker-compose.yml", render_compose(project, port, images[COUCHDB_IMAGE], images[CADDY_IMAGE]))):
            (workdir / name).write_text(text)
            os.chmod(workdir / name, 0o644)
        rc, _ = _docker_run(ctx.runner, endpoint,
                            ["compose", "-p", project, "-f", str(workdir / "docker-compose.yml"),
                             "up", "-d", "--pull", "never"],
                            base_env=ctx.env,
                            extra_env={"GATE0_ADMIN_USER": admin_user, "GATE0_ADMIN_PASSWORD": admin_pw})
        if rc != 0:
            raise StepError("docker compose up 失败")
        admin = (admin_user, admin_pw)
        for _ in range(60):
            if http(port, "GET", "/_up", auth=admin).status == 200:
                break
            ctx.sleep(2)
        else:
            raise StepError("等待 CouchDB 就绪超时")
        root = _expect(http(port, "GET", "/", auth=admin), {200}, "读取版本")
        if not isinstance(root.body, dict) or root.body.get("version") != COUCHDB_VERSION:
            raise StepError(f"CouchDB 版本不是 {COUCHDB_VERSION}")
        _expect(http(port, "GET", "/"), {401}, "匿名 GET / 应返回 401")
        for origin in ORIGINS:
            resp = http(port, "OPTIONS", f"/{DB}/_bulk_docs", headers={
                "Origin": origin, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type"})
            if not preflight_ok(resp.status, resp.headers, origin):
                raise StepError(f"CORS 预检不符合要求（HTTP {resp.status}）")
        user_path = "/_users/org.couchdb.user:" + SYNC_USER
        _expect(http(port, "GET", f"/{DB}", auth=admin), {404}, "目标库应不存在")
        _expect(http(port, "GET", user_path, auth=admin), {404}, "成员账号应不存在")
        _expect(http(port, "PUT", f"/{DB}", auth=admin), {201, 202}, "创建目标库")
        _expect(http(port, "PUT", user_path, auth=admin,
                     body={"name": SYNC_USER, "type": "user", "roles": [], "password": sync_pw}),
                {201, 202}, "创建成员账号")
        _expect(http(port, "PUT", f"/{DB}/_security", auth=admin, body=EXPECTED_ACL), {200, 201, 202}, "写入 ACL")
        acl = _expect(http(port, "GET", f"/{DB}/_security", auth=admin), {200}, "回读 ACL").body
        if acl_state(EXPECTED_ACL, acl) != "pass":
            raise StepError("管理员回读的 ACL 与期望不一致")
        info = _expect(http(port, "GET", f"/{DB}", auth=admin), {200}, "读取库信息").body or {}
        if info.get("doc_count") != 0:
            raise StepError("新建库的 doc_count 不为 0")
        if not _read_member_status(port, (SYNC_USER, sync_pw)):
            raise StepError("成员账号会话核验失败（名称或角色不符）")
        _expect(http(port, "GET", f"/{DB}", auth=(SYNC_USER, sync_pw)), {200}, "成员读取目标库")
        _wait_log(ctx, log_path, lambda recs: any(
            r["request"]["method"] == "PUT" and r["request"]["uri"] == "/" + DB and 200 <= r["status"] < 300
            for r in recs))
        ctx.sleep(1)
        started = time.time()
        cursor = make_cursor(log_path)
        checks = {"cors_origins_ok": len(ORIGINS), "anonymous_root": 401, "member_roles": [], "empty_db": True}
        state = new_state(project, port, workdir, log_path, cursor, checks, 0, acl, started, images)
        write_private(workdir / "state.json", json.dumps(state, indent=2))
    except StepError as exc:
        say(ctx, f"init 中止，现场已保留：{exc}")
        return 1
    except Exception as exc:  # 不输出异常内容，避免带出请求细节
        say(ctx, f"init 中止，现场已保留：内部错误（{type(exc).__name__}）")
        return 1
    say(ctx, "init 完成")
    say(ctx, f"- 客户端入口：http://127.0.0.1:{port}（仅回环；跨设备请用已授权的测试 TLS 或回环隧道）")
    say(ctx, f"- 库 {DB}、成员 {SYNC_USER}（roles 为空）已建立，完整 ACL 回读一致，doc_count=0")
    say(ctx, f"- CORS 预检：{len(ORIGINS)}/{len(ORIGINS)} 个 Obsidian Origin 通过，匿名 GET / 返回 401")
    say(ctx, f"- 日志游标与基线已保存到试验目录（state.json，不含口令）：{workdir}")
    say(ctx, "两套客户端只填写成员账号。Vault 1 首传结束、Vault 2 尚未接入时运行：")
    say(ctx, f"  python3 tests/gate0_admin.py verify --project {project} --workdir {workdir}")
    return 0


def _load_state(workdir):
    state = json.loads((workdir / "state.json").read_text())
    if state.get("version") != 1 or state["baseline"]["acl"] != EXPECTED_ACL:
        raise StepError("state.json 版本或基线 ACL 异常")
    return state


def _doc_count(port, auth):
    resp = http(port, "GET", f"/{DB}", auth=auth)
    return _int_or_none(resp.body.get("doc_count")) if resp.status == 200 and isinstance(resp.body, dict) else None


def _read_acl(port, auth):
    resp = http(port, "GET", f"/{DB}/_security", auth=auth)
    return resp.body if resp.status == 200 and isinstance(resp.body, dict) else None


def cmd_verify(args, ctx):
    workdir = Path(args.workdir) if args.workdir else Path.home() / ".gate0" / args.project
    receipt_path = workdir / "receipt.txt"
    try:
        state = _load_state(workdir)
    except (OSError, ValueError, KeyError, StepError):
        say(ctx, "未找到有效的试验状态，请先运行 init。")
        return 1
    if receipt_path.exists():
        say(ctx, "本次试验已生成回执，不再重复运行。需要重做请清理后用新的 --project 重新 init。")
        return 1
    port, log_path, cursor = state["port"], Path(state["log_path"]), state["cursor"]
    admin_pw = ""
    try:
        admin = _admin_credentials(ctx)
        admin_pw = admin[1]
        baseline = state["baseline"]["doc_count"]
        first_count = _doc_count(port, admin)
        first_log = read_log(log_path, cursor)
        first_state = first_upload_state(baseline, first_count, first_log)
        say(ctx, "首传服务端证据（仅佐证服务端收到数据）")
        say(ctx, f"- 文档数：基线 {baseline} → 当前 {first_count if first_count is not None else '未读取'}")
        if first_log.status == "ok":
            say(ctx, f"- 日志完整，成功的数据写入：{'有' if saw_data_write(first_log.records) else '无'}")
        else:
            say(ctx, f"- 日志未验证：{first_log.reason}")
        if first_state != "pass":
            say(ctx, f"首传核对结果：{RESULT_TEXT[first_state]}。未生成回执，试验保持原状。"
                     "排查后可在第二端接入前重新运行 verify。")
            return 1
        mid_cursor = first_log.cursor
        say(ctx, "首传核对通过。请现在在第二端完成拉取、打开指定笔记和附件，并两端各修改一次。")
        ctx.input_fn("完成第二端拉取、打开笔记和附件、两端各改一次并在对端确认后，按回车：")
        say(ctx, "请如实填报客户端观察（y=是，n=否，直接回车=未验证）：")
        client = {}
        for key in CLIENT_ITEMS:
            answer = (ctx.input_fn(f"- {CLIENT_LABELS[key]}：") or "").strip().lower()
            client[key] = answer if answer in ("y", "n") else None
        final_count = _doc_count(port, admin)
        acl_after = _read_acl(port, admin)
        pre_close = read_log(log_path, mid_cursor)
        window = SecondWindow()
        reason = window.add(pre_close)
        if reason is not None:
            second_log = _unknown(reason)
        else:
            before_markers = window.close_markers
            if http(port, "HEAD", "/_up", auth=admin).status != 200:
                # 结束探测失败：窗口不完整，但已读到的删除证据必须保留。
                second_log = _unknown("结束核验探测失败，无法确认日志覆盖核验终点")
            else:
                second_log = _wait_second_log(ctx, log_path, mid_cursor, window, before_markers)
        second_state = second_phase_state(second_log)
        observed_deletes = ((count_db_deletes(first_log.records) if first_log.status == "ok" else 0)
                            + window.deletes)
        if first_log.status == "ok" and second_log.status == "ok":
            full_records = first_log.records + second_log.records
            full_status = ("ok", "")
            deletes = observed_deletes
        else:
            full_records = []
            full_status = ("unknown", second_log.reason if second_log.status != "ok" else first_log.reason)
            deletes = None
        server = {"first_upload": first_state, "second_write": second_state,
                  "db_deletes": deletes, "observed_db_deletes": observed_deletes,
                  "acl": acl_state(state["baseline"]["acl"], acl_after)}
        verdict = judge(server, client)
        text = render_receipt({
            "project": state["project"], "window": (state["started_at"], time.time()),
            "doc_counts": (baseline, first_count), "first_records": first_log.records,
            "second_records": window.records, "full_records": full_records,
            "first_status": (first_log.status, first_log.reason),
            "second_status": (second_log.status, second_log.reason),
            "full_status": full_status, "deletes": deletes, "observed_deletes": observed_deletes,
            "acl": server["acl"], "client": client, "verdict": verdict})
        assert_clean(text, (admin_pw,))
        write_private(receipt_path, text)
        ctx.out.write(text)
        return 0 if verdict["overall"] == "pass" else 1
    except StepError as exc:
        say(ctx, f"verify 中止：{exc}")
        return 1
    except LeakError:
        say(ctx, "回执含疑似敏感内容，已拒绝输出和保存。")
        return 1
    except Exception as exc:
        say(ctx, f"verify 中止：内部错误（{type(exc).__name__}）")
        return 1


def _project(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", value):
        raise argparse.ArgumentTypeError("项目名只能含小写字母、数字、- 和 _")
    return value


def main(argv=None, *, runner=None, getpass_fn=None, input_fn=None, out=None, sleep=time.sleep, env=None):
    parser = argparse.ArgumentParser(prog="gate0_admin.py", description="Gate 0 隔离兼容性试验入口")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--project", type=_project, default=DEFAULT_PROJECT)
        p.add_argument("--workdir", help="试验私有目录，默认 ~/.gate0/<project>")
        if name == "init":
            p.add_argument("--port", type=int, default=DEFAULT_PORT)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    ctx = Ctx(runner or default_runner, getpass_fn or getpass.getpass, input_fn or input, out or sys.stdout, sleep, env)
    return cmd_init(args, ctx) if args.command == "init" else cmd_verify(args, ctx)


if __name__ == "__main__":
    sys.exit(main())
