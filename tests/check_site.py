#!/usr/bin/env python3
"""A6 脱敏探测入口：隔离与生产共用的公开入口核验，以及管理员本机的权限配对核验。

    python3 tests/check_site.py "$SYNC_ORIGIN"          # 公开模式：三个路径均应为 401
    python3 tests/check_site.py --acl                   # 仅管理员在目标主机私有终端运行

公开模式只打印检查名与状态码；--acl 只打印配对计数。凭据只发送到固定的回环 CouchDB 地址，
拒绝重定向，不打印文档 ID、请求头或响应正文。--acl 的库映射只来自受控部署映射来源
（部署目录 docker/.env 的 VAULT_MAPPINGS），不依赖管理员导出整份 .env，也不接受进程环境
里的旧单库映射。真实五库交叉读写留待实机验证。
"""
import argparse
import base64
import getpass
import json
import sys
import urllib.request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

LOOPBACK_ORIGIN = "http://127.0.0.1:5984"
PUBLIC_PATHS = ("/", "/ops-status/", "/ops-status/status.json")
EMPTY_BATCH = {"docs": []}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def response_code(origin: str, path: str) -> int:
    """直接返回该路径的状态码；不跟随任何 HTTP 重定向（3xx 原样返回）。"""
    try:
        with _OPENER.open(Request(origin.rstrip("/") + path), timeout=10) as response:
            return response.status
    except HTTPError as error:
        try:
            return error.code
        finally:
            error.close()


def parse_origin(value: str) -> str:
    """只接受合法的 http(s) 站点源地址：允许根路径 /，拒绝业务子路径、用户名、口令、查询串与片段。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("站点地址为空")
    text = value.strip()
    if any(ch in text for ch in ("?", "#", "@", " ", "\t", "\n")):
        raise ValueError("站点地址不得包含用户名、口令、查询串或片段")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("站点地址必须以 http:// 或 https:// 开头")
    if not parts.netloc or not parts.hostname:
        raise ValueError("站点地址缺少主机名")
    if parts.path not in ("", "/"):
        raise ValueError("站点地址只能是站点源地址，不得包含业务子路径")
    if parts.query or parts.fragment:
        raise ValueError("站点地址不得包含查询串或片段")
    return f"{parts.scheme}://{parts.netloc}"


def check_public(origin: str, out) -> int:
    try:
        base = parse_origin(origin)
    except ValueError as exc:
        out.write(f"地址无效：{exc}\n")
        return 2
    failed = 0
    for path in PUBLIC_PATHS:
        try:
            code = response_code(base, path)
        except (URLError, OSError, ValueError):
            out.write(f"{path}：无响应\n")
            failed += 1
            continue
        out.write(f"{path}：{code}\n")
        if code != 401:
            failed += 1
    out.write("公开入口核验：通过\n" if not failed else "公开入口核验：未通过\n")
    return 0 if not failed else 1


def _request(origin, method, path, auth=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(origin + path, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        resp = _OPENER.open(req, timeout=10)
    except HTTPError as exc:
        resp = exc
    except (URLError, OSError, ValueError):
        return None, None
    try:
        raw = resp.read()
        parsed = json.loads(raw) if raw else None
    except (OSError, ValueError):
        parsed = None
    finally:
        resp.close()
    return resp.status if hasattr(resp, "status") else resp.code, parsed


def acl_pairs(mappings):
    return _deploy().acl_pairs(mappings)


def _deploy():
    """复用 opslib.deploy 的映射校验与受控部署映射来源（不复制第二套规则）。"""
    from pathlib import Path
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    from opslib import deploy
    return deploy


def _validate_mappings(mappings):
    """形状、唯一性、保留名与管理员冲突校验；不合规必须在发出任何请求前被拒绝。"""
    return _deploy().validate_mappings(mappings, set())


def check_acl(mappings, creds, out, origin=None) -> int:
    """逐账号核验：本库可读、空批次可写且无文档落库；其他库读与空批次写均为 403。

    creds: {user_name: password}。只输出计数，不输出任何库内容或凭据。
    前后两次 ``GET /<db>`` 都必须是 200 且含有效计数与序列；重复映射在发请求前拒绝。
    """
    origin = origin or LOOPBACK_ORIGIN
    try:
        _validate_mappings(mappings)
    except ValueError as exc:
        out.write(f"配置无效：{exc}\n")
        return 2
    def request(method, path, auth, body=None):
        return _request(origin, method, path, auth=auth, body=body)

    own_ok, cross_read_denied, cross_write_denied, total_cross, problems = (
        _deploy().verify_members(mappings, creds, request))
    out.write(f"本库配对：{own_ok}/{len(mappings)} 通过\n")
    out.write(f"跨库读拒绝：{cross_read_denied}/{total_cross}\n")
    out.write(f"跨库写拒绝：{cross_write_denied}/{total_cross}\n")
    out.write("权限配对核验：通过\n" if not problems else "权限配对核验：未通过\n")
    return 0 if not problems else 1


def check_admin_session(out, *, origin=None, name=None, password=None):
    """宿主机侧管理员就绪核验（P2-4B）：严格 JSON 解析，不采信其他对象中的字段。

    容器 healthcheck 只是结构化预检；初始化与部署门禁必须以本核验结果为准。
    """
    deploy = _deploy()
    base = origin or LOOPBACK_ORIGIN
    status, body = _request(base, "GET", "/_session", auth=(name, password))
    ok = status == 200 and deploy.admin_session_ok(body, name)
    out.write("管理员会话核验：通过\n" if ok else "管理员会话核验：未通过\n")
    return 0 if ok else 1


def _load_mappings(raw):
    try:
        mappings = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("VAULT_MAPPINGS 不是合法 JSON") from None
    return _validate_mappings(mappings)


def _deployed_mappings(env):
    """P2-4A/B：--acl 只接受受控部署映射来源（部署目录 docker/.env 的 VAULT_MAPPINGS）。

    与 ops_engine 使用同一套加载与冲突检查逻辑（deploy.load_effective_mappings）：
    进程环境不存在 VAULT_MAPPINGS 时正常使用部署配置；环境映射与实际部署映射不一致时
    明确失败。失败发生在询问口令与发出任何 HTTP 请求之前。
    缺失、不可读、非法或与管理员身份冲突同样明确失败，且不读取、不回显任何口令。
    """
    return _deploy().load_effective_mappings(environ=env)


def main(argv=None, *, out=None, getpass_fn=None, env=None):
    import os
    out = out or sys.stdout
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="check_site.py", allow_abbrev=False)
    parser.add_argument("origin", nargs="?")
    parser.add_argument("--acl", action="store_true", help="仅管理员在目标主机私有终端运行")
    parser.add_argument("--admin-session", action="store_true",
                        help="宿主机侧严格核验管理员会话（初始化/部署门禁的权威依据）")
    args = parser.parse_args(argv)
    if args.admin_session:
        try:
            name = _deploy().deployed_admin_name(environ=env)
        except ValueError as exc:
            out.write(f"配置无效：{exc}\n")
            return 2
        ask = getpass_fn or getpass.getpass
        return check_admin_session(out, name=name, password=ask(f"{name} 口令（不回显）："))
    if args.acl:
        try:
            mappings = _deployed_mappings(env)
        except ValueError as exc:
            out.write(f"配置无效：{exc}\n")
            return 2
        ask = getpass_fn or getpass.getpass
        creds = {item["user_name"]: ask(f"{item['user_name']} 口令（不回显）：") for item in mappings}
        return check_acl(mappings, creds, out)
    if not args.origin:
        out.write("公开模式需要站点地址参数\n")
        return 2
    return check_public(args.origin, out)


if __name__ == "__main__":
    sys.exit(main())
