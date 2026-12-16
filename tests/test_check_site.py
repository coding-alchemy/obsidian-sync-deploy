"""A6 离线测试：脱敏探测入口 tests/check_site.py。只用本机回环替身，不连接任何主机。

运行：PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_check_site.py' -v
"""
import base64
import io
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import check_site as cs

MAPPINGS = [{"db_name": "notes", "user_name": "sync-notes"},
            {"db_name": "notes-work", "user_name": "sync-work"}]
CREDS = {"sync-notes": "Pw-Notes-Sentinel-1", "sync-work": "Pw-Work-Sentinel-2"}


class FakeCouch:
    """最小 CouchDB 替身：仅监听 127.0.0.1，按成员 ACL 判定 200/403。"""

    def __init__(self):
        self.cross_read_allowed = False
        self.cross_write_allowed = False
        self.public_status_ok = False
        self.readback_status = 200      # 第二次（回读）GET /<db> 的状态码
        self.readback_body = None       # 回读响应体覆盖（None 表示沿用 dbs）
        self.omit_fields = ()           # 从库信息响应中删除的字段
        self.calls = []                 # 记录 (方法, 路径, 用户)
        self.get_counts = {}
        self.dbs = {"notes": {"db_name": "notes", "doc_count": 3, "update_seq": "11"},
                    "notes-work": {"db_name": "notes-work", "doc_count": 0, "update_seq": "2"}}
        self.owner = {"notes": "sync-notes", "notes-work": "sync-work"}
        self.creds = dict(CREDS)
        self.admin_name = None            # 该账号的 /_session 才会带 _admin 角色
        self.session_override = None      # (status, raw_text)：用于注入异常/截断响应
        self.redirects = {}                # 路径 -> Location（用于验证不跟随重定向）
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_ANY(self):
                outer.handle(self)

            do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_ANY

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def who(self, req):
        header = req.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return None
        name, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        return name if self.creds.get(name) == pw else None

    def serve(self, mappings):
        """把替身切换为给定映射对应的五库/账号集合（合成数据，不含真实凭据）。"""
        self.dbs = {item["db_name"]: {"db_name": item["db_name"], "doc_count": 1, "update_seq": "3"}
                    for item in mappings}
        self.owner = {item["db_name"]: item["user_name"] for item in mappings}
        self.creds = {item["user_name"]: f"Pw-{item['user_name']}-Sentinel" for item in mappings}

    def reply(self, req, status, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        req.send_response(status)
        req.send_header("Content-Type", "application/json")
        req.send_header("Content-Length", str(len(data)))
        req.end_headers()
        if req.command != "HEAD":
            req.wfile.write(data)

    def handle(self, req):
        length = int(req.headers.get("Content-Length") or 0)
        if length:
            req.rfile.read(length)
        path = req.path.split("?")[0]
        user = self.who(req)
        self.calls.append((req.command, path, user))
        if path in self.redirects:
            req.send_response(302)
            req.send_header("Location", self.redirects[path])
            req.send_header("Content-Length", "0")
            req.end_headers()
            return
        if user is None:
            if self.public_status_ok and path == "/ops-status/status.json":
                return self.reply(req, 200, {"sampled_at": 1})
            return self.reply(req, 401, {"error": "unauthorized"})
        if path == "/_session":
            if self.session_override is not None:
                status, raw = self.session_override
                data = raw.encode()
                req.send_response(status)
                req.send_header("Content-Type", "application/json")
                req.send_header("Content-Length", str(len(data)))
                req.end_headers()
                if req.command != "HEAD":
                    req.wfile.write(data)
                return
            roles = ["_admin"] if user == self.admin_name else []
            return self.reply(req, 200, {"ok": True, "userCtx": {"name": user, "roles": roles}})
        db = path.strip("/").split("/")[0]
        if db not in self.dbs:
            return self.reply(req, 404, {"error": "not_found"})
        own = self.owner[db] == user
        if path == f"/{db}" and req.command == "GET":
            if not (own or self.cross_read_allowed):
                return self.reply(req, 403, {"error": "forbidden"})
            key = (user, db)
            self.get_counts[key] = self.get_counts.get(key, 0) + 1
            readback = self.get_counts[key] >= 2
            body = dict(self.dbs[db])
            if readback and self.readback_body is not None:
                body = dict(self.readback_body)
            for field in self.omit_fields:
                body.pop(field, None)
            return self.reply(req, self.readback_status if readback else 200, body)
        if path == f"/{db}/_bulk_docs" and req.command == "POST":
            if own or self.cross_write_allowed:
                return self.reply(req, 201, [])  # 空批次不落库
            return self.reply(req, 403, {"error": "forbidden"})
        return self.reply(req, 404, {"error": "not_found"})


class CheckSiteCase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeCouch()
        self.addCleanup(self.fake.stop)
        self.origin = f"http://127.0.0.1:{self.fake.port}"
        self.out = io.StringIO()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def deployed_env(self, mappings=None, *, admin="admin", raw=None):
        """写一份临时合成部署 .env，只暴露受控映射来源（不写真实凭据）。"""
        value = raw if raw is not None else json.dumps(MAPPINGS if mappings is None else mappings)
        path = self.tmp / "docker.env"
        path.write_text(f"COUCHDB_USER={admin}\n"
                        "COUCHDB_PASSWORD=__REPLACE_ME_ADMIN_PASSWORD__\n"
                        f"VAULT_MAPPINGS='{value}'\n", encoding="utf-8")
        return {"DEPLOY_ENV_FILE": str(path)}
        patcher = mock.patch.dict("os.environ", {"HTTP_PROXY": "", "http_proxy": "",
                                                 "HTTPS_PROXY": "", "https_proxy": "", "NO_PROXY": "*"})
        patcher.start()
        self.addCleanup(patcher.stop)


class PublicModeTests(CheckSiteCase):
    def test_three_paths_must_be_401(self):
        self.assertEqual(cs.check_public(self.origin, self.out), 0)
        text = self.out.getvalue()
        for path in cs.PUBLIC_PATHS:
            self.assertIn(f"{path}：401", text)
        self.assertIn("公开入口核验：通过", text)

    def test_exposed_status_json_fails(self):
        self.fake.public_status_ok = True
        self.assertEqual(cs.check_public(self.origin, self.out), 1)
        self.assertIn("未通过", self.out.getvalue())

    def test_address_with_credentials_or_query_is_rejected(self):
        for bad in (f"http://user:pw@127.0.0.1:{self.fake.port}", f"{self.origin}/?x=1",
                    f"{self.origin}#frag", "ftp://127.0.0.1", "", "   "):
            with self.subTest(origin=bad):
                self.assertEqual(cs.check_public(bad, self.out), 2)
        self.assertNotIn("401", self.out.getvalue())

    def test_unreachable_origin_is_not_a_pass(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]
        self.assertEqual(cs.check_public(f"http://127.0.0.1:{free_port}", self.out), 1)
        self.assertIn("无响应", self.out.getvalue())

    def test_business_subpath_origin_is_rejected_before_any_request(self):
        for bad in (f"{self.origin}/ops-status/", f"{self.origin}/ops-status/status.json",
                    f"{self.origin}//", f"{self.origin}/x"):
            with self.subTest(origin=bad):
                self.fake.calls.clear()
                self.out = io.StringIO()
                self.assertEqual(cs.check_public(bad, self.out), 2)
                self.assertEqual(self.fake.calls, [], "非法源地址不得发出任何请求")

    def test_root_path_origin_is_accepted(self):
        self.assertEqual(cs.parse_origin(f"{self.origin}/"), self.origin)

    def test_redirect_is_not_followed_and_fails(self):
        # status.json 被 302 到一个返回 401 的路径：若跟随重定向会误判为通过。
        self.fake.redirects = {"/ops-status/status.json": "/ops-status/"}
        self.assertEqual(cs.check_public(self.origin, self.out), 1)
        text = self.out.getvalue()
        self.assertIn("/ops-status/status.json：302", text)
        self.assertIn("未通过", text)
        paths = [path for _, path, _ in self.fake.calls]
        self.assertEqual(paths.count("/ops-status/status.json"), 1, "不得跟随重定向再次请求")

    def test_output_has_no_headers_or_body(self):
        cs.check_public(self.origin, self.out)
        text = self.out.getvalue()
        for leaked in ("Authorization", "Basic ", "WWW-Authenticate", "unauthorized", "sampled_at"):
            self.assertNotIn(leaked, text)


class AclModeTests(CheckSiteCase):
    def test_own_read_write_and_cross_denial(self):
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 0)
        text = self.out.getvalue()
        self.assertIn("本库配对：2/2 通过", text)
        self.assertIn("跨库读拒绝：2/2", text)
        self.assertIn("跨库写拒绝：2/2", text)
        self.assertIn("权限配对核验：通过", text)
        for secret in CREDS.values():
            self.assertNotIn(secret, text)
        self.assertNotIn("doc_count", text)

    def test_cross_read_leak_fails(self):
        self.fake.cross_read_allowed = True
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
        self.assertIn("跨库读拒绝：0/2", self.out.getvalue())

    def test_cross_write_leak_fails(self):
        self.fake.cross_write_allowed = True
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
        self.assertIn("跨库写拒绝：0/2", self.out.getvalue())

    def test_wrong_password_is_not_a_pass(self):
        creds = dict(CREDS, **{"sync-notes": "wrong"})
        self.assertEqual(cs.check_acl(MAPPINGS, creds, self.out, origin=self.origin), 1)
        self.assertIn("本库配对：1/2 通过", self.out.getvalue())

    def test_empty_batch_leaves_no_document(self):
        before = json.dumps(self.fake.dbs, sort_keys=True)
        cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin)
        self.assertEqual(json.dumps(self.fake.dbs, sort_keys=True), before)

    def test_pairs_cover_every_other_vault(self):
        pairs = cs.acl_pairs(MAPPINGS)
        self.assertEqual(pairs, [("notes", "sync-notes", ["notes-work"]),
                                 ("notes-work", "sync-work", ["notes"])])

    def test_main_acl_uses_injected_getpass_and_rejects_bad_config(self):
        asked = []
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin  # 入口固定回环地址；测试指向本机替身端口
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)

        def ask(prompt):
            asked.append(prompt)
            return CREDS[prompt.split()[0]]

        code = cs.main(["--acl"], out=self.out, getpass_fn=ask, env=self.deployed_env())
        self.assertEqual(code, 0)
        self.assertEqual(len(asked), 2)
        for bad in ("", "not json", "[]", '[{"db_name":"notes"}]'):
            with self.subTest(raw=bad):
                self.assertEqual(cs.main(["--acl"], out=io.StringIO(), getpass_fn=ask,
                                         env=self.deployed_env(raw=bad)), 2)

    def test_acl_uses_deployed_source_not_process_environment(self):
        """P2-4A：环境变量中的旧单库映射与实际五库部署冲突 → 在询问口令与发请求之前返回 2。"""
        five = [{"db_name": f"notes-{i}", "user_name": f"sync-notes-{i}"} for i in range(1, 6)]
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)
        env = self.deployed_env(five)
        env["VAULT_MAPPINGS"] = json.dumps([{"db_name": "notes", "user_name": "sync-notes"}])
        asked = []

        def ask(prompt):
            asked.append(prompt)
            return "x"

        self.fake.calls.clear()
        code = cs.main(["--acl"], out=self.out, getpass_fn=ask, env=env)
        self.assertEqual(code, 2, self.out.getvalue())
        self.assertEqual(asked, [], "配置冲突时不得询问任何口令")
        self.assertEqual(self.fake.calls, [], "配置冲突时不得发出任何 HTTP 请求")
        self.assertIn("不一致", self.out.getvalue())

    def test_acl_five_vault_deployment_without_stale_environment_passes(self):
        five = [{"db_name": f"notes-{i}", "user_name": f"sync-notes-{i}"} for i in range(1, 6)]
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)
        self.fake.serve(five)
        asked = []
        code = cs.main(["--acl"], out=self.out,
                       getpass_fn=lambda prompt: asked.append(prompt) or self.fake.creds[prompt.split()[0]],
                       env=self.deployed_env(five))
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertEqual(len(asked), 5)
        text = self.out.getvalue()
        self.assertIn("本库配对：5/5 通过", text)
        self.assertIn("跨库读拒绝：20/20", text)
        self.assertIn("跨库写拒绝：20/20", text)

    def test_acl_environment_matching_deployment_passes(self):
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)
        env = self.deployed_env()
        env["VAULT_MAPPINGS"] = json.dumps(MAPPINGS)
        code = cs.main(["--acl"], out=self.out,
                       getpass_fn=lambda prompt: CREDS[prompt.split()[0]], env=env)
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertIn("本库配对：2/2 通过", self.out.getvalue())

    def test_acl_and_compact_share_one_mapping_verdict(self):
        """--acl 与 ops_engine 的 compact 范围校验对同一输入必须给出同一判断。"""
        import ops_engine

        five = [{"db_name": f"notes-{i}", "user_name": f"sync-notes-{i}"} for i in range(1, 6)]
        env = self.deployed_env(five)
        env["VAULT_MAPPINGS"] = json.dumps([{"db_name": "notes", "user_name": "sync-notes"}])
        with self.assertRaises(ValueError):
            cs._deployed_mappings(env)
        with self.assertRaises(ValueError):
            ops_engine.configured_vaults(env)

    def test_missing_or_invalid_deployed_source_fails(self):
        ask = lambda prompt: "x"  # noqa: E731
        missing = {"DEPLOY_ENV_FILE": str(self.tmp / "absent.env")}
        self.assertEqual(cs.main(["--acl"], out=self.out, getpass_fn=ask, env=missing), 2)
        self.assertIn("配置无效", self.out.getvalue())
        no_key = self.tmp / "no-key.env"
        no_key.write_text("COUCHDB_USER=admin\n", encoding="utf-8")
        self.assertEqual(cs.main(["--acl"], out=io.StringIO(), getpass_fn=ask,
                                 env={"DEPLOY_ENV_FILE": str(no_key)}), 2)
        conflict = self.deployed_env([{"db_name": "notes", "user_name": "admin"}])
        self.assertEqual(cs.main(["--acl"], out=io.StringIO(), getpass_fn=ask, env=conflict), 2)

    def test_single_vault_deployment_is_verified_as_one_vault(self):
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)
        env = self.deployed_env([{"db_name": "notes", "user_name": "sync-notes"}])
        code = cs.main(["--acl"], out=self.out, getpass_fn=lambda prompt: CREDS[prompt.split()[0]],
                       env=env)
        self.assertEqual(code, 0, self.out.getvalue())
        text = self.out.getvalue()
        self.assertIn("本库配对：1/1 通过", text)
        self.assertIn("跨库读拒绝：0/0", text)
        self.assertIn("跨库写拒绝：0/0", text)

    def test_main_public_requires_origin(self):
        self.assertEqual(cs.main([], out=self.out, env={}), 2)


class AclStrictnessTests(CheckSiteCase):
    """前后两次 GET 都须为 200 且含有效计数与序列；重复映射在发请求前拒绝。"""

    def test_readback_500_fails_even_with_matching_fields(self):
        self.fake.readback_status = 500  # 回读 500，但响应体仍带相同计数与序列
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
        self.assertIn("本库配对：0/2 通过", self.out.getvalue())

    def test_readback_missing_fields_fails(self):
        self.fake.readback_body = {"db_name": "notes"}
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
        self.assertIn("本库配对：0/2 通过", self.out.getvalue())

    def test_missing_doc_count_or_update_seq_fails(self):
        for field in ("doc_count", "update_seq"):
            with self.subTest(field=field):
                self.fake.omit_fields = (field,)
                self.out = io.StringIO()
                self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
                self.assertIn("本库配对：0/2 通过", self.out.getvalue())
        self.fake.omit_fields = ()

    def test_invalid_count_or_sequence_values_fail(self):
        for doc_count, update_seq in ((-1, "11"), ("3", "11"), (True, "11"), (3, None), (3, ""),
                                      (3, True), (3, [])):
            with self.subTest(doc_count=doc_count, update_seq=update_seq):
                self.fake.dbs = {"notes": {"db_name": "notes", "doc_count": doc_count, "update_seq": update_seq},
                                 "notes-work": {"db_name": "notes-work", "doc_count": 0, "update_seq": "2"}}
                self.out = io.StringIO()
                self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
                self.assertIn("本库配对：1/2 通过", self.out.getvalue())

    def test_before_read_must_be_200(self):
        self.fake.readback_status = 200
        original = self.fake.handle

        def handle_with_first_read_failure(req):
            path = req.path.split("?")[0]
            if req.command == "GET" and path in ("/notes", "/notes-work") and \
                    self.fake.get_counts.get((self.fake.who(req), path.strip("/")), 0) == 0:
                self.fake.calls.append((req.command, path, self.fake.who(req)))
                self.fake.get_counts[(self.fake.who(req), path.strip("/"))] = 1
                return self.fake.reply(req, 503, {"error": "unavailable"})
            return original(req)
        self.fake.handle = handle_with_first_read_failure
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 1)
        self.assertIn("本库配对：0/2 通过", self.out.getvalue())

    def test_duplicate_mappings_rejected_before_any_request(self):
        cases = {
            "duplicate_db": [{"db_name": "notes", "user_name": "sync-notes"},
                             {"db_name": "notes", "user_name": "sync-work"}],
            "duplicate_user": [{"db_name": "notes", "user_name": "sync-notes"},
                               {"db_name": "notes-work", "user_name": "sync-notes"}],
        }
        for label, mappings in cases.items():
            with self.subTest(case=label):
                self.fake.calls.clear()
                self.out = io.StringIO()
                self.assertNotEqual(cs.check_acl(mappings, CREDS, self.out, origin=self.origin), 0)
                self.assertEqual(self.fake.calls, [], "重复映射必须在发请求前拒绝")
                self.assertIn("重复", self.out.getvalue())

    def test_duplicate_mappings_rejected_through_main(self):
        raw = json.dumps([{"db_name": "notes", "user_name": "sync-notes"},
                          {"db_name": "notes", "user_name": "sync-work"}])
        code = cs.main(["--acl"], out=self.out, getpass_fn=lambda prompt: "x",
                       env=self.deployed_env(raw=raw))
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.calls, [])
        self.assertIn("配置无效", self.out.getvalue())

    def test_single_vault_zero_cross_pairs_passes(self):
        single = [{"db_name": "notes", "user_name": "sync-notes"}]
        self.assertEqual(cs.check_acl(single, CREDS, self.out, origin=self.origin), 0)
        text = self.out.getvalue()
        self.assertIn("本库配对：1/1 通过", text)
        self.assertIn("跨库读拒绝：0/0", text)
        self.assertIn("跨库写拒绝：0/0", text)
        self.assertIn("权限配对核验：通过", text)

    def test_valid_counts_and_sequence_still_pass(self):
        self.assertEqual(cs.check_acl(MAPPINGS, CREDS, self.out, origin=self.origin), 0)
        self.assertIn("本库配对：2/2 通过", self.out.getvalue())


class AdminSessionTests(CheckSiteCase):
    """P2-4B：宿主机侧严格 JSON 的管理员就绪核验（初始化/部署门禁的权威依据）。"""

    ADMIN_PW = "Pw-Admin-Sentinel"

    def setUp(self):
        super().setUp()
        saved = cs.LOOPBACK_ORIGIN
        cs.LOOPBACK_ORIGIN = self.origin
        self.addCleanup(setattr, cs, "LOOPBACK_ORIGIN", saved)
        self.fake.creds["admin"] = self.ADMIN_PW

    def run_main(self, env=None):
        return cs.main(["--admin-session"], out=self.out,
                       getpass_fn=lambda prompt: self.ADMIN_PW,
                       env=self.deployed_env() if env is None else env)

    def test_admin_session_with_admin_role_passes(self):
        self.fake.admin_name = "admin"
        self.assertEqual(self.run_main(), 0, self.out.getvalue())
        self.assertIn("管理员会话核验：通过", self.out.getvalue())
        self.assertNotIn(self.ADMIN_PW, self.out.getvalue())

    def test_plain_member_session_is_rejected(self):
        self.fake.admin_name = None
        self.assertEqual(self.run_main(), 1)

    def test_wrong_password_is_rejected(self):
        self.fake.admin_name = "admin"
        code = cs.main(["--admin-session"], out=self.out,
                       getpass_fn=lambda prompt: "wrong", env=self.deployed_env())
        self.assertEqual(code, 1)

    def test_structurally_invalid_or_foreign_field_responses_are_rejected(self):
        self.fake.admin_name = "admin"
        for raw in ('{"ok":true,"userCtx":{"name":"admin","roles":["_admin"]}',        # 截断
                    '{"ok":true,"userCtx":{"name":"admin","roles":[]},"admins":["_admin"]}',
                    '{"ok":true,"name":"admin","roles":["_admin"]}',                   # 没有 userCtx
                    '{"ok":true,"userCtx":{"name":"admin"}}',                          # 缺 roles
                    '{"ok":true,"userCtx":{"name":"sync-notes","roles":["_admin"]}}',  # 用户名不符
                    '{"ok":"true","userCtx":{"name":"admin","roles":["_admin"]}}',     # ok 非布尔
                    ""):
            with self.subTest(raw=raw):
                self.fake.session_override = (200, raw)
                self.out = io.StringIO()
                self.assertEqual(self.run_main(), 1, raw)

    def test_missing_deployed_source_fails_before_asking_password(self):
        asked = []
        code = cs.main(["--admin-session"], out=self.out,
                       getpass_fn=lambda prompt: asked.append(prompt) or "x",
                       env={"DEPLOY_ENV_FILE": str(self.tmp / "absent.env")})
        self.assertEqual(code, 2)
        self.assertEqual(asked, [])
        self.assertEqual(self.fake.calls, [])
        self.assertIn("配置无效", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
