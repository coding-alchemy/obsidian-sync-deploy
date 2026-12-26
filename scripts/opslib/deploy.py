"""多库映射校验与已有库/账号的 ACL 幂等判定（A2.2，纯逻辑 + 受控映射来源读取）。

本模块不发 HTTP 请求、不写数据库、不生成密码。调用方先取得查询结果，再据此决定
建号 / 跳过 / 停止；拒绝原因只含库名、用户名和字段名，不含查询返回的任何值。
"""
import ipaddress
import json
import os
import re
from pathlib import Path

MAX_VAULTS = 5
_DB_RE = re.compile(r"[a-z][a-z0-9_+-]{0,63}")
_USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RESERVED_DB_NAMES = {"ops-status", "_up", "_session", "_cluster_setup", "_users", "_active_tasks", "all"}

# P2-4B：受控部署映射来源。管理员无需导出整份 .env，也不允许进程环境里的旧单库映射
# 覆盖实际部署配置；只读取 VAULT_MAPPINGS 与 COUCHDB_USER 两个键，任何口令都不读取、不返回。
DEPLOY_ENV_FILE = "/opt/obsidian-sync-deploy/docker/.env"
DEPLOY_ENV_FILE_KEY = "DEPLOY_ENV_FILE"


def read_env_value(text, key):
    """从 .env 文本中取出单个键的值（后出现者覆盖前者）；不解析、不回显其它键。"""
    prefix = key + "="
    found = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if not stripped.startswith(prefix):
            continue
        value = stripped[len(prefix):].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        found = value
    return found


def load_deployed_mappings(path=None, environ=None):
    """读取并校验实际部署的 VAULT_MAPPINGS；缺失、不可读、非法或与管理员冲突一律抛 ValueError。"""
    env = os.environ if environ is None else environ
    target = Path(path or env.get(DEPLOY_ENV_FILE_KEY) or DEPLOY_ENV_FILE)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError("部署映射来源不可读") from exc
    raw = read_env_value(text, "VAULT_MAPPINGS")
    if raw is None or not raw.strip():
        raise ValueError("部署映射来源缺少 VAULT_MAPPINGS")
    try:
        mappings = json.loads(raw)
    except ValueError:
        raise ValueError("部署映射来源的 VAULT_MAPPINGS 不是合法 JSON") from None
    admin = read_env_value(text, "COUCHDB_USER") or ""
    return validate_mappings(mappings, {admin} if admin else set())


def deployed_admin_name(path=None, environ=None):
    """读取受控部署来源中的 COUCHDB_USER（只读该键，不读取任何口令）。"""
    env = os.environ if environ is None else environ
    target = Path(path or env.get(DEPLOY_ENV_FILE_KEY) or DEPLOY_ENV_FILE)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError("部署映射来源不可读") from exc
    admin = read_env_value(text, "COUCHDB_USER")
    if not admin:
        raise ValueError("部署映射来源缺少 COUCHDB_USER")
    return admin


def admin_session_ok(payload, expected_user):
    """宿主机侧严格核验 ``GET /_session`` 响应（P2-4B）。

    容器 healthcheck 只能做结构化预检（POSIX shell 无法可靠解析 JSON）；管理员就绪的权威
    核验必须由本函数用标准库严格解析完成，初始化与部署门禁必须依赖本函数的结果：

    - 响应必须是完整合法的 JSON 对象（截断、非法结构一律失败）；
    - ``ok`` 必须严格为布尔 true；
    - ``userCtx`` 必须是对象，且 ``userCtx.name`` 等于预期管理员用户名；
    - ``userCtx.roles`` 必须是字符串数组且包含 ``_admin``。

    其他对象中的 name / roles / _admin 一律不采信。判定过程不回显任何响应内容。
    """
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return False
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return False
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return False
    ctx = payload.get("userCtx")
    if not isinstance(ctx, dict) or ctx.get("name") != expected_user:
        return False
    roles = ctx.get("roles")
    if not isinstance(roles, list) or not all(isinstance(item, str) for item in roles):
        return False
    return "_admin" in roles


def load_effective_mappings(path=None, environ=None):
    """受控部署映射 + 进程环境冲突检查的统一入口（P2-4A）。

    所有需要「实际部署了哪些库」的生产入口（ops_engine 的范围校验、check_site.py --acl）
    必须调用本函数，避免两套不同规则：

    - 进程环境不存在 ``VAULT_MAPPINGS`` 时，正常使用受控部署配置；
    - 环境映射存在但与实际部署映射不一致时，明确抛 ValueError（调用方在任何口令询问
      和 HTTP 请求之前返回参数错误），绝不静默采用旧环境变量；
    - 来源缺失、不可读、非法或与管理员身份冲突时同样抛 ValueError。

    只读取部署来源中的 ``VAULT_MAPPINGS`` 与 ``COUCHDB_USER``，不读取、不返回任何口令。
    """
    env = os.environ if environ is None else environ
    mappings = load_deployed_mappings(path=path, environ=env)
    override = env.get("VAULT_MAPPINGS")
    if override:
        try:
            env_mappings = json.loads(override)
        except ValueError:
            raise ValueError("进程环境中的 VAULT_MAPPINGS 不是合法 JSON") from None
        if env_mappings != mappings:
            raise ValueError("进程环境中的 VAULT_MAPPINGS 与实际部署映射不一致")
    return mappings


def provision_action(db_code: int, user_code: int) -> str:
    if (db_code, user_code) == (404, 404):
        return "create"
    if (db_code, user_code) == (200, 200):
        return "verify"
    raise ValueError("库或用户状态不一致，保留现场")


def validate_mappings(mappings, admin_names):
    """1～5 组 {db_name, user_name}；任何一项不合规即整体拒绝（调用方须在处理任何库前调用）。"""
    if not isinstance(mappings, list):
        raise ValueError("映射必须是列表")
    if not 1 <= len(mappings) <= MAX_VAULTS:
        raise ValueError(f"映射数量必须为 1～{MAX_VAULTS} 组")
    seen_db, seen_user = set(), set()
    for index, item in enumerate(mappings, 1):
        where = f"第 {index} 组映射"
        if not isinstance(item, dict) or set(item) != {"db_name", "user_name"}:
            raise ValueError(f"{where}必须恰好包含 db_name 与 user_name")
        db, user = item["db_name"], item["user_name"]
        if not isinstance(db, str) or not _DB_RE.fullmatch(db):
            raise ValueError(f"{where}库名非法")
        if db == "all":
            raise ValueError(f"{where}库名 all 为全库压缩作用域保留字，请人工改名后重新部署，未改动任何数据")
        if db in RESERVED_DB_NAMES:
            raise ValueError(f"{where}库名与保留路径冲突")
        if not isinstance(user, str) or not _USER_RE.fullmatch(user):
            raise ValueError(f"{where}用户名非法")
        if user in admin_names:
            raise ValueError(f"{where}用户名与管理员身份冲突")
        if db in seen_db:
            raise ValueError(f"库名重复：{db}")
        if user in seen_user:
            raise ValueError(f"用户名重复：{user}")
        seen_db.add(db)
        seen_user.add(user)
    return mappings


def _status(resp):
    if isinstance(resp, tuple) and len(resp) == 2 and isinstance(resp[0], int) and not isinstance(resp[0], bool):
        return resp[0]
    return None


def _body(resp):
    return resp[1] if isinstance(resp, tuple) and len(resp) == 2 else None


def _list_field(group, key):
    """缺省视为空列表（与设计 §4.1 的 .get 语义一致）；存在但类型不是列表则返回 None。"""
    value = group.get(key, [])
    return value if isinstance(value, list) else None


def classify_vault(mapping, db_resp, user_resp, sec_resp):
    """返回 (action, reason)。action 为 "create" / "exists_ok" / "reject"。

    db_resp、user_resp、sec_resp 均为 (HTTP 状态, JSON 体) 或 None（未取得）。
    只有库与账号都明确 404 才允许新建；两者都 200 且 ACL 逐项相符才算已有且一致。
    """
    db, user = mapping["db_name"], mapping["user_name"]
    db_code, user_code = _status(db_resp), _status(user_resp)
    if db_code not in (200, 404) or user_code not in (200, 404):
        return "reject", f"库 {db}：库或账号查询失败，不能视为不存在，保留原状态"
    if (db_code, user_code) == (404, 404):
        return "create", ""
    if db_code != user_code:
        which = "库已存在而账号缺失" if db_code == 200 else "账号已存在而库缺失"
        return "reject", f"库 {db}：半初始化（{which}），保留原状态"

    db_body, doc, sec = _body(db_resp), _body(user_resp), _body(sec_resp)
    if not isinstance(db_body, dict):
        return "reject", f"库 {db}：数据库查询响应不完整，保留原状态"
    if db_body.get("db_name") != db:
        return "reject", f"库 {db}：db_name 缺失或与映射不符，保留原状态"
    if _status(sec_resp) != 200 or not isinstance(doc, dict) or not isinstance(sec, dict):
        return "reject", f"库 {db}：user_doc 或 _security 查询结果不完整，保留原状态"
    if doc.get("name") != user:
        return "reject", f"库 {db}（用户 {user}）：user_doc.name 缺失或与映射不符，保留原状态"
    if doc.get("type") != "user":
        return "reject", f"库 {db}（用户 {user}）：user_doc.type 缺失或不为 user，保留原状态"
    admins, members = sec.get("admins", {}), sec.get("members", {})
    if not isinstance(admins, dict) or not isinstance(members, dict):
        return "reject", f"库 {db}：_security 结构不完整，保留原状态"
    checks = (
        ("user_doc.roles", _list_field(doc, "roles"), []),
        ("admins.names", _list_field(admins, "names"), []),
        ("admins.roles", _list_field(admins, "roles"), []),
        ("members.names", _list_field(members, "names"), [user]),
        ("members.roles", _list_field(members, "roles"), []),
    )
    for field, actual, expected in checks:
        if actual is None:
            return "reject", f"库 {db}：{field} 结构不完整，保留原状态"
        if actual != expected:
            return "reject", f"库 {db}：{field} 与预期不符，保留原状态"
    return "exists_ok", ""


VAULT_ALT_MARKER = "<VAULT_ALT>"
# 设计 §4.1：访问日志只保留首段分类，其余固定路径同样只记首段。
LOG_FIXED_SEGMENTS = ("ops-status", "_up", "_session", "_cluster_setup", "_users", "_active_tasks")
PLACEHOLDER_TOKENS = ("__PENDING", "REPLACE_ME", "CHANGE_ME", "<", ">")


def endpoint_kind(value: str) -> str:
    """裸域名返回 domain，规范字符串公网 IPv4 返回 ipv4；其余一律抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("同步地址无效")
    if (len(value) <= 253
            and re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}", value)
            and not value.lower().endswith(".invalid")):
        labels = value.split(".")
        if all(1 <= len(label) <= 63 and not label.startswith("-")
               and not label.endswith("-") for label in labels):
            return "domain"
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        raise ValueError("同步地址无效") from None
    if str(addr) != value or not addr.is_global or addr.is_multicast or addr.is_reserved:
        raise ValueError("需要公网 IPv4")
    return "ipv4"


def render_caddy(template: str, names: list, *, address=None) -> str:
    """把已通过白名单的库名按正则字面值转义后拼成 <VAULT_ALT>，生成只读挂载的运行文件。"""
    kind = endpoint_kind(address) if address is not None else None
    if not names or template.count(VAULT_ALT_MARKER) != 1:
        raise ValueError("库名或模板标记无效")
    for name in names:
        if not isinstance(name, str) or not _DB_RE.fullmatch(name) or name in RESERVED_DB_NAMES:
            raise ValueError("库名未通过白名单校验")
    if len(set(names)) != len(names):
        raise ValueError("库名重复")
    if kind == "ipv4":
        if any(template.count(tag) != 1
               for tag in ("<IP_SNI>", "<IP_TLS>", "# <IP_SNI>", "# <IP_TLS>")):
            raise ValueError("IP 证书模板不完整")
        sni = "default_sni " + address
        tls = (
            "tls {\n"
            "\t\tissuer acme {\n"
            "\t\t\tdir https://acme-v02.api.letsencrypt.org/directory\n"
            "\t\t\tprofile shortlived\n"
            "\t\t\tdisable_tlsalpn_challenge\n"
            "\t\t}\n"
            "\t}"
        )
        template = template.replace("# <IP_SNI>", sni).replace("# <IP_TLS>", tls)
    else:
        template = (template.replace("\t# <IP_SNI>\n", "").replace("\t# <IP_TLS>\n", "")
                    .replace("# <IP_SNI>", "").replace("# <IP_TLS>", ""))
    ordered = sorted(names, key=lambda n: (-len(n), n))  # 共前缀库先匹配较长者
    return template.replace(VAULT_ALT_MARKER, "|".join(re.escape(name) for name in ordered))


def log_regexp(names: list) -> tuple:
    """返回 (正则, 替换)。首段必须在 /、? 或 URI 末尾结束；未知路径统一记为 /。"""
    alt = "|".join(re.escape(name) for name in sorted(names, key=lambda n: (-len(n), n)))
    fixed = "|".join(LOG_FIXED_SEGMENTS)
    return (r"^(?:/(%s|%s)(?:[/?].*)?|.*)$" % (alt, fixed), "/${1}")


def classify_uri(uri: str, names: list) -> str:
    """与渲染后的 Caddy 访问日志规则一致的本地判定，用于部署前自检与离线测试。"""
    pattern, _ = log_regexp(names)
    match = re.match(pattern, uri)
    if not match or match.group(1) is None:
        return "/"
    return "/" + match.group(1)


def check_pinned_images(text: str) -> list:
    """Compose 中每个 image 必须固定到版本@sha256:<64位十六进制>；返回不合规的引用。"""
    bad = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("image:"):
            continue
        ref = stripped.split(":", 1)[1].strip().strip('"').strip("'")
        tag = ref.split("@", 1)[0].rsplit(":", 1)[-1] if ":" in ref else ""
        if (any(token in ref for token in PLACEHOLDER_TOKENS) or ref.endswith(":latest")
                or "@sha256:" in ref and tag.lower() == "latest"):
            bad.append(ref)
            continue
        if not re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", ref):
            bad.append(ref)
    return bad


def plan_vaults(mappings, admin_names, fetch):
    """先校验全部映射，再逐库查询并判定。fetch(mapping) 返回 (db_resp, user_resp, sec_resp)。

    返回与映射同序的 [{db_name, user_name, action, reason}]。调用方只有在没有任何 "reject" 时
    才可对 "create" 项写入；"exists_ok" 项必须跳过建号、改密和改 ACL。
    """
    validate_mappings(mappings, admin_names)
    plan = []
    for mapping in mappings:
        try:
            db_resp, user_resp, sec_resp = fetch(mapping)
            action, reason = classify_vault(mapping, db_resp, user_resp, sec_resp)
        except Exception as exc:  # 不回显异常文本，避免带出凭据或请求细节
            action, reason = "reject", f"库 {mapping['db_name']}：查询失败（{type(exc).__name__}），保留原状态"
        plan.append({**mapping, "action": action, "reason": reason})
    return plan


def acl_pairs(mappings):
    """返回 [(本库, 成员账号, [其他库...])]，顺序与映射一致。"""
    names = [item["db_name"] for item in mappings]
    return [(item["db_name"], item["user_name"], [n for n in names if n != item["db_name"]])
            for item in mappings]


def _valid_db_info(status, body) -> bool:
    """库信息必须为 200，且含有效 doc_count（非负整数）与 update_seq（非空字符串或非负整数）。"""
    if status != 200 or not isinstance(body, dict):
        return False
    doc_count = body.get("doc_count")
    if not isinstance(doc_count, int) or isinstance(doc_count, bool) or doc_count < 0:
        return False
    update_seq = body.get("update_seq")
    if isinstance(update_seq, bool) or not isinstance(update_seq, (int, str)):
        return False
    if isinstance(update_seq, str) and not update_seq.strip():
        return False
    if isinstance(update_seq, int) and update_seq < 0:
        return False
    return True


def member_session_ok(status, body, user):
    ctx = body.get("userCtx") if isinstance(body, dict) else None
    return status == 200 and isinstance(ctx, dict) and ctx.get("name") == user and ctx.get("roles") == []


def verify_members(mappings, creds, request):
    """通过成员会话、本库空批次及跨库拒绝核验授权，仅返回脱敏计数。"""
    EMPTY_BATCH = {"docs": []}
    pairs = acl_pairs(mappings)
    own_ok = cross_read_denied = cross_write_denied = 0
    problems = 0
    for db, user, others in pairs:
        auth = (user, creds.get(user, ""))
        status, session = request("GET", "/_session", auth=auth)
        if not member_session_ok(status, session, user):
            problems += 1
            continue
        before_status, before = request("GET", f"/{db}", auth=auth)
        if not _valid_db_info(before_status, before):
            problems += 1
            continue
        write_status, _ = request("POST", f"/{db}/_bulk_docs", auth=auth, body=EMPTY_BATCH)
        after_status, after = request("GET", f"/{db}", auth=auth)
        if write_status not in (200, 201, 202) or not _valid_db_info(after_status, after) \
                or after["doc_count"] != before["doc_count"] \
                or after["update_seq"] != before["update_seq"]:
            problems += 1
            continue
        own_ok += 1
        for other in others:
            read_status, _ = request("GET", f"/{other}", auth=auth)
            cross_write_status, _ = request("POST", f"/{other}/_bulk_docs", auth=auth,
                                            body=EMPTY_BATCH)
            cross_read_denied += 1 if read_status == 403 else 0
            cross_write_denied += 1 if cross_write_status == 403 else 0
            if read_status != 403 or cross_write_status != 403:
                problems += 1
    total_cross = sum(len(others) for _, _, others in pairs)
    return own_ok, cross_read_denied, cross_write_denied, total_cross, problems
