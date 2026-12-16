"""A0 离线测试：Gate 0 隔离入口 `gate0_admin.py`。

只用临时文件、合成请求记录和本机回环上的内存替身，不连接任何主机、不调用 docker。
运行：python3 -m unittest discover -s tests -p 'test_gate0_admin.py' -v
"""
import base64
import copy
import io
import json
import re
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import gate0_admin as g

DB = "/obsidian-gate0"
SENTINELS = ("机密笔记_test.md", "rev=1-abc", "Authorization", "Cookie", "Basic ", "obsidian://setuplri")
ADMIN_PW = "AdminPw-Sentinel-0001"
SYNC_PW = "SyncPw-Sentinel-0002"


def rec(method, uri, status, ts=1000.0):
    return {"ts": ts, "status": status, "request": {"method": method, "host": "h", "uri": uri}}


def write_log(path, records, extra=b""):
    with open(path, "ab") as fh:
        for r in records:
            fh.write(json.dumps(r).encode() + b"\n")
        fh.write(extra)


# ---------------------------------------------------------------- 请求分类与代理配置
class CaddyRegexpTests(unittest.TestCase):
    def setUp(self):
        match = re.search(r'request>uri regexp "([^"]+)" "([^"]+)"', g.render_caddyfile())
        self.assertIsNotNone(match, "Caddyfile 缺少 uri 脱敏规则")
        self.pattern = re.compile(match.group(1))
        self.repl = re.sub(r"\$\{(\d)\}", r"\\g<\1>", match.group(2))

    def cat(self, uri):
        return self.pattern.sub(self.repl, uri)

    def test_categories(self):
        cases = {
            DB: DB, DB + "/": DB, DB + "?x=1": DB, DB + "/?a=b": DB,
            DB + "/_bulk_docs": DB + "/_bulk_docs", DB + "/_bulk_docs/": DB + "/_bulk_docs",
            DB + "/_bulk_docs?x=1": DB + "/_bulk_docs",
            DB + "/机密笔记_test.md?rev=1-abc": DB + "/", DB + "/%E6%96%87": DB + "/",
            DB + "/a/b": DB + "/",
            DB + "/_local/abc": "", DB + "/_revs_diff": "", DB + "/_design/x": "",
            "/_up": "/_up", "/_up?x=1": "/_up", "/_up/extra": "",
            "/_session": "", "/obsidian-gate0x": "", "/other/doc": "", "/": "",
            "/obsidian%2Dgate0": "%", "/obsidian-gate0%2F": "%",
        }
        for uri, want in cases.items():
            with self.subTest(uri=uri):
                self.assertEqual(self.cat(uri), want)

    def test_every_output_is_an_allowed_category(self):
        for uri in ("/x%y/z", DB + "//", "/a?b=c", DB + "/_all_docs"):
            self.assertIn(self.cat(uri), g.URI_CATEGORIES)


class ConfigRenderTests(unittest.TestCase):
    def test_couch_ini_has_required_keys(self):
        ini = g.render_couch_ini()
        for needle in ("single_node = true", "level = warning", "enable_cors = true",
                       "require_valid_user = true", "credentials = true",
                       "app://obsidian.md", "capacitor://localhost", "http://localhost"):
            self.assertIn(needle, ini)
        self.assertEqual(ini.count("require_valid_user = true"), 2)
        self.assertEqual(ini.count("enable_cors = true"), 2)

    def test_compose_binds_loopback_only_and_holds_no_secret(self):
        text = g.render_compose("gate0-x", 15984, "couchdb@sha256:" + "a" * 64, "caddy@sha256:" + "b" * 64)
        self.assertIn('"127.0.0.1:15984:8080"', text)
        self.assertEqual(text.count("ports:"), 1, "CouchDB 不得发布端口")
        self.assertIn("gate0-x-couchdb", text)
        self.assertIn("${GATE0_ADMIN_PASSWORD:?", text)
        self.assertNotIn(ADMIN_PW, text)

    def test_caddyfile_strips_headers_and_never_rolls(self):
        text = g.render_caddyfile()
        for needle in ("request>headers delete", "resp_headers delete", "roll_disabled", "auto_https off"):
            self.assertIn(needle, text)

    def test_images_are_pinned_to_patch_or_digest(self):
        pinned = re.compile(r"^[\w./-]+:(?:\d+\.\d+\.\d+(?:-[\w.]+)?|[\w.-]+@sha256:[0-9a-f]{64})$")
        for ref in (g.COUCHDB_IMAGE, g.CADDY_IMAGE):
            with self.subTest(ref=ref):
                self.assertRegex(ref, pinned)


# ---------------------------------------------------------------- 首段写入与库级 DELETE
class FirstWriteTests(unittest.TestCase):
    def test_noise_only_is_not_a_data_write(self):
        noise = [rec("POST", "", 200), rec("PUT", "", 201), rec("POST", "", 200),  # _session / _local / _revs_diff
                 rec("POST", DB + "/_bulk_docs", 500), rec("PUT", DB + "/", 409), rec("PUT", DB + "/", 403),
                 rec("POST", DB + "/_bulk_docs", 401), rec("GET", DB + "/", 200)]
        self.assertFalse(g.saw_data_write(noise))
        self.assertFalse(g.saw_data_write([]))

    def test_successful_writes_are_recognised(self):
        for r in (rec("POST", DB, 201), rec("PUT", DB + "/", 201), rec("POST", DB + "/_bulk_docs", 201)):
            self.assertTrue(g.saw_data_write([r]))

    def test_db_creation_is_not_a_data_write(self):
        self.assertFalse(g.saw_data_write([rec("PUT", DB, 201)]))

    def test_first_upload_state(self):
        ok = [rec("POST", DB + "/_bulk_docs", 201)]
        log_ok = g.LogRead("ok", "", ok, {})
        self.assertEqual(g.first_upload_state(0, 12, log_ok), "pass")
        self.assertEqual(g.first_upload_state(0, 0, log_ok), "fail")          # 无增长
        self.assertEqual(g.first_upload_state(0, 12, g.LogRead("ok", "", [rec("POST", "", 200)], {})), "fail")
        self.assertEqual(g.first_upload_state(0, None, log_ok), "unverified")
        self.assertEqual(g.first_upload_state(0, 12, g.LogRead("unknown", "x", [], {})), "unverified")


class DbDeleteTests(unittest.TestCase):
    def test_403_delete_still_counts(self):
        self.assertEqual(g.count_db_deletes([rec("DELETE", DB, 403)]), 1)
        self.assertEqual(g.count_db_deletes([rec("DELETE", DB, 200), rec("DELETE", DB, 500), rec("DELETE", "%", 404)]), 3)

    def test_document_delete_is_not_db_delete(self):
        self.assertEqual(g.count_db_deletes([rec("DELETE", DB + "/", 200), rec("GET", DB, 200),
                                             rec("DELETE", "", 200)]), 0)

    def test_verdict_fails_even_with_403(self):
        verdict = g.judge(good_server(deletes=1), good_client())
        self.assertEqual(verdict["assertions"][3], "fail")
        self.assertEqual(verdict["overall"], "fail")

    def test_observed_delete_fails_even_when_window_incomplete(self):
        verdict = g.judge(good_server(deletes=None, observed_deletes=1), good_client())
        self.assertEqual(verdict["assertions"][3], "fail")
        self.assertEqual(verdict["overall"], "fail")


# ---------------------------------------------------------------- 日志读取：缺段、截断、解析
class LogReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "access.log"
        write_log(self.path, [rec("PUT", DB, 201), rec("PUT", "", 200)])
        self.cursor = g.make_cursor(self.path)

    def test_reads_only_after_cursor(self):
        write_log(self.path, [rec("POST", DB + "/_bulk_docs", 201)])
        result = g.read_log(self.path, self.cursor)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.records), 1)
        self.assertEqual(result.cursor["offset"], self.path.stat().st_size)

    def test_empty_window_is_ok_with_zero_records(self):
        result = g.read_log(self.path, self.cursor)
        self.assertEqual((result.status, result.records), ("ok", []))

    def test_missing_file_is_unknown(self):
        self.path.unlink()
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_truncation_is_unknown(self):
        self.path.write_bytes(self.path.read_bytes()[:10])
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_rewritten_same_size_is_unknown(self):
        data = self.path.read_bytes()
        self.path.write_bytes(b"x" * len(data))
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_rotation_is_unknown(self):
        old = self.path.with_name("access-old.log")
        self.path.rename(old)
        write_log(self.path, [rec("POST", DB + "/_bulk_docs", 201)] * 5)
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_partial_last_line_is_unknown(self):
        write_log(self.path, [rec("POST", DB + "/_bulk_docs", 201)], extra=b'{"ts": 1, "sta')
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_unparseable_line_is_unknown(self):
        write_log(self.path, [], extra=b"not json\n")
        self.assertEqual(g.read_log(self.path, self.cursor).status, "unknown")

    def test_wrong_shape_is_unknown(self):
        for bad in ({"status": "200", "request": {"method": "GET", "uri": ""}},
                    {"status": 200, "request": {"method": "FETCH", "uri": ""}},
                    {"status": 200, "request": {"uri": ""}}, [1, 2], {"status": 200}):
            with self.subTest(bad=bad):
                with TemporaryDirectory() as tmp:
                    path = Path(tmp) / "a.log"
                    path.write_bytes(b"")
                    cur = g.make_cursor(path)
                    write_log(path, [bad])
                    self.assertEqual(g.read_log(path, cur).status, "unknown")

    def test_unfiltered_uri_is_unknown_and_never_echoed(self):
        write_log(self.path, [rec("GET", DB + "/机密笔记_test.md?rev=1-abc", 200)])
        result = g.read_log(self.path, self.cursor)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.records, [])
        for s in SENTINELS:
            self.assertNotIn(s, result.reason)

    def test_unhashable_method_or_uri_is_unknown_and_never_echoed(self):
        malformed = [
            {"status": 200, "request": {"method": ["GET", "机密笔记_test.md"], "uri": ""}},
            {"status": 200, "request": {"method": {"raw": "机密笔记_test.md"}, "uri": ""}},
            {"status": 200, "request": {"method": "GET", "uri": [DB + "/机密笔记_test.md"]}},
            {"status": 200, "request": {"method": "GET", "uri": {"raw": "机密笔记_test.md"}}},
        ]
        for bad in malformed:
            with self.subTest(bad=bad):
                with TemporaryDirectory() as tmp:
                    path = Path(tmp) / "a.log"
                    path.write_bytes(b"")
                    cur = g.make_cursor(path)
                    write_log(path, [bad])
                    result = g.read_log(path, cur)
                    self.assertEqual(result.status, "unknown")
                    self.assertEqual(result.records, [])
                    for s in SENTINELS:
                        self.assertNotIn(s, result.reason)

    def test_unknown_log_makes_assertion3_unverified(self):
        verdict = g.judge(good_server(deletes=None), good_client())
        self.assertEqual(verdict["assertions"][3], "unverified")
        self.assertNotEqual(verdict["overall"], "pass")


# ---------------------------------------------------------------- ACL
ACL = {"admins": {"names": [], "roles": []}, "members": {"names": ["sync-gate0"], "roles": []}}


class AclTests(unittest.TestCase):
    def test_identical_ignores_key_order(self):
        shuffled = {"members": {"roles": [], "names": ["sync-gate0"]}, "admins": {"roles": [], "names": []}}
        self.assertEqual(g.acl_state(ACL, shuffled), "pass")

    def test_any_field_change_fails(self):
        def mutate(path, value):
            acl = copy.deepcopy(ACL)
            cur = acl
            for key in path[:-1]:
                cur = cur[key]
            cur[path[-1]] = value
            return acl
        changes = [mutate(("admins", "names"), ["x"]), mutate(("admins", "roles"), ["r"]),
                   mutate(("members", "names"), []), mutate(("members", "names"), ["sync-gate0", "b"]),
                   mutate(("members", "roles"), ["extra"]), {**ACL, "extra": 1}]
        for acl in changes:
            with self.subTest(acl=acl):
                self.assertEqual(g.acl_state(ACL, acl), "fail")
        missing = copy.deepcopy(ACL)
        del missing["members"]["roles"]
        self.assertEqual(g.acl_state(ACL, missing), "fail")

    def test_unreadable_is_unverified(self):
        self.assertEqual(g.acl_state(ACL, None), "unverified")
        self.assertEqual(g.acl_state(None, ACL), "unverified")


# ---------------------------------------------------------------- 综合判定
def good_server(deletes=0, acl="pass", first="pass", second="pass", observed_deletes=0):
    return {"first_upload": first, "second_write": second, "db_deletes": deletes,
            "observed_db_deletes": observed_deletes, "acl": acl}


def good_client():
    return {k: "y" for k in g.CLIENT_ITEMS}


class JudgeTests(unittest.TestCase):
    def test_all_evidence_passes(self):
        verdict = g.judge(good_server(), good_client())
        self.assertEqual(verdict["assertions"], {1: "pass", 2: "pass", 3: "pass", 4: "pass"})
        self.assertEqual(verdict["overall"], "pass")

    def test_server_evidence_alone_is_not_enough(self):
        verdict = g.judge(good_server(), {})
        self.assertEqual(verdict["assertions"][1], "unverified")
        self.assertEqual(verdict["assertions"][2], "unverified")
        self.assertNotEqual(verdict["overall"], "pass")

    def test_each_client_item_is_required_for_assertion1(self):
        for item in g.ASSERTION1_CLIENT_ITEMS:
            for answer in (None, "u"):
                client = good_client()
                client[item] = answer
                with self.subTest(item=item, answer=answer):
                    verdict = g.judge(good_server(), client)
                    self.assertEqual(verdict["assertions"][1], "unverified")
                    self.assertNotEqual(verdict["overall"], "pass")
            client = good_client()
            client[item] = "n"
            self.assertEqual(g.judge(good_server(), client)["assertions"][1], "fail")

    def test_member_only_is_client_evidence(self):
        client = good_client()
        client["member_only"] = "n"
        self.assertEqual(g.judge(good_server(), client)["assertions"][2], "fail")
        client["member_only"] = None
        self.assertEqual(g.judge(good_server(), client)["assertions"][2], "unverified")

    def test_acl_fail_and_first_upload_fail(self):
        self.assertEqual(g.judge(good_server(acl="fail"), good_client())["overall"], "fail")
        self.assertEqual(g.judge(good_server(first="fail"), good_client())["assertions"][1], "fail")

    def test_fail_outranks_unverified(self):
        self.assertEqual(g.judge(good_server(deletes=1, acl="unverified"), {})["overall"], "fail")


# ---------------------------------------------------------------- 脱敏
class RedactionTests(unittest.TestCase):
    def test_receipt_contains_no_sensitive_material(self):
        hostile = [dict(rec("POST", DB + "/_bulk_docs", 201), headers={"Authorization": "Basic QUJD"},
                        note="机密笔记_test.md", resp_headers={"Cookie": "AuthSession=x"})]
        data = {"project": "gate0-x", "window": (1000.0, 2000.0),
                "doc_counts": (0, 12), "first_records": hostile, "second_records": hostile,
                "full_records": hostile,
                "full_status": ("ok", ""), "first_status": ("ok", ""), "second_status": ("ok", ""),
                "deletes": 0, "acl": "pass", "client": good_client(),
                "verdict": g.judge(good_server(), good_client())}
        text = g.render_receipt(data)
        g.assert_clean(text, (ADMIN_PW, SYNC_PW))
        for s in SENTINELS + (ADMIN_PW, SYNC_PW, "setuplri"):
            self.assertNotIn(s, text)
        self.assertIn("服务端证据", text)
        self.assertIn("客户端观察", text)
        self.assertLess(text.index("服务端证据"), text.index("客户端观察"))

    def test_assert_clean_blocks_leaks(self):
        for leak in (ADMIN_PW, "x Authorization: y", "Cookie: a", "obsidian://setuplri?x", "笔记.md",
                     "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=="):
            with self.subTest(leak=leak):
                with self.assertRaises(g.LeakError):
                    g.assert_clean("ok " + leak, (ADMIN_PW,))
        g.assert_clean("全部为计数与结论 count=3", (ADMIN_PW,))

    def test_state_file_has_no_secret_fields(self):
        text = json.dumps(g.new_state("p", 1, "w", "w/l", {}, {}, 0, ACL, 1.0, {"c": "x"}))
        for s in (ADMIN_PW, "password"):
            self.assertNotIn(s, text)


# ---------------------------------------------------------------- 预检
class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.docker_cfg = TemporaryDirectory()
        self.addCleanup(self.docker_cfg.cleanup)
        self.local_env = {"DOCKER_CONFIG": self.docker_cfg.name}

    def runner(self, existing=(), expected_endpoint="unix:///var/run/docker.sock"):
        def run(argv, env=None):
            self.assertEqual(argv[:3], ["docker", "-H", expected_endpoint], f"Docker 未显式绑定 endpoint: {argv}")
            self.assertIsNotNone(env)
            self.assertEqual(env.get("DOCKER_HOST"), expected_endpoint)
            self.assertNotIn("DOCKER_CONTEXT", env)
            sub = argv[3:]
            joined = " ".join(sub)
            if sub[:1] == ["version"]:
                return 0, "27.3.1\n"
            if sub[:2] == ["compose", "version"]:
                return 0, "2.29.7\n"
            for name in existing:
                if name in joined and ("ps" in sub or "ls" in sub):
                    return 0, name + "\n"
            return 0, ""
        return run

    def free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def _write_context(self, cfg_dir, name, host):
        import hashlib
        meta_dir = Path(cfg_dir) / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest()
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "meta.json").write_text(json.dumps({
            "Name": name,
            "Endpoints": {"docker": {"Host": host}},
        }))

    def test_clean_environment_passes(self):
        with TemporaryDirectory() as tmp:
            g.preflight(self.runner(), "gate0-x", self.free_port(), Path(tmp) / "run", env=self.local_env)

    def test_named_local_socket_context_passes(self):
        with TemporaryDirectory() as tmp:
            (Path(self.docker_cfg.name) / "config.json").write_text(json.dumps({"currentContext": "colima"}))
            self._write_context(self.docker_cfg.name, "colima", "unix:///tmp/colima.sock")
            g.preflight(self.runner(expected_endpoint="unix:///tmp/colima.sock"),
                        "gate0-x", self.free_port(), Path(tmp) / "run", env=self.local_env)

    def test_remote_or_unknown_endpoint_rejects_before_touching_docker(self):
        called = []

        def spy_runner(argv, env=None):
            called.append(argv)
            return 0, ""

        cases = [
            ("tcp_env", {"DOCKER_CONFIG": self.docker_cfg.name, "DOCKER_HOST": "tcp://10.0.0.2:2375"}, None),
            ("ssh_env", {"DOCKER_CONFIG": self.docker_cfg.name, "DOCKER_HOST": "ssh://ops@remote"}, None),
            ("remote_ctx", {"DOCKER_CONFIG": self.docker_cfg.name, "DOCKER_CONTEXT": "prod"},
             ("prod", "ssh://ops@prod-host")),
            ("missing_ctx", {"DOCKER_CONFIG": self.docker_cfg.name, "DOCKER_CONTEXT": "ghost"}, None),
        ]
        for label, env, ctx_spec in cases:
            with self.subTest(case=label), TemporaryDirectory() as tmp:
                cfg = Path(tmp) / "docker-cfg"
                cfg.mkdir()
                env = {**env, "DOCKER_CONFIG": str(cfg)}
                if ctx_spec:
                    self._write_context(cfg, ctx_spec[0], ctx_spec[1])
                called.clear()
                with self.assertRaises(g.PreconditionError):
                    g.preflight(spy_runner, "gate0-x", self.free_port(), Path(tmp) / "run", env=env)
                self.assertEqual(called, [], "拒绝远程或未知 endpoint 后不得调用 docker")

    def test_corrupt_docker_config_rejects_before_touching_docker(self):
        called = []
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "docker-cfg"
            cfg.mkdir()
            (cfg / "config.json").write_text("{broken")
            with self.assertRaises(g.PreconditionError):
                g.preflight(lambda argv, env=None: called.append(argv) or (0, ""),
                            "gate0-x", self.free_port(), Path(tmp) / "run", env={"DOCKER_CONFIG": str(cfg)})
            self.assertEqual(called, [])

    def test_init_with_remote_endpoint_never_pulls_or_runs_compose(self):
        called = []

        def spy_runner(argv, env=None):
            called.append(argv)
            return 0, ""

        out = io.StringIO()
        with TemporaryDirectory() as tmp:
            code = g.main(["init", "--project", "gate0-x", "--port", str(self.free_port()),
                           "--workdir", str(Path(tmp) / "run")],
                          runner=spy_runner, getpass_fn=lambda p="": ADMIN_PW,
                          input_fn=lambda p="": "gate0-admin", out=out, sleep=lambda s: None,
                          env={"DOCKER_CONFIG": self.docker_cfg.name, "DOCKER_HOST": "tcp://10.0.0.2:2375"})
            self.assertEqual(code, 1)
            self.assertEqual(called, [])

    def test_existing_resources_are_conflicts(self):
        for name in ("gate0-x-couchdb", "gate0-x-proxy", "gate0-x-net", "gate0-x-couchdb-data"):
            with self.subTest(name=name), TemporaryDirectory() as tmp:
                with self.assertRaises(g.Conflict):
                    g.preflight(self.runner([name]), "gate0-x", self.free_port(), Path(tmp) / "run", env=self.local_env)

    def test_busy_port_and_existing_dir_are_conflicts(self):
        with socket.socket() as s, TemporaryDirectory() as tmp:
            s.bind(("127.0.0.1", 0))
            s.listen()
            with self.assertRaises(g.Conflict):
                g.preflight(self.runner(), "gate0-x", s.getsockname()[1], Path(tmp) / "run", env=self.local_env)
        with TemporaryDirectory() as tmp:
            with self.assertRaises(g.Conflict):
                g.preflight(self.runner(), "gate0-x", self.free_port(), Path(tmp), env=self.local_env)

    def test_old_compose_is_rejected(self):
        def run(argv, env=None):
            if argv[3:5] == ["compose", "version"]:
                return 0, "1.29.2\n"
            return 0, "27.0\n"
        with TemporaryDirectory() as tmp, self.assertRaises(g.PreconditionError):
            g.preflight(run, "gate0-x", self.free_port(), Path(tmp) / "run", env=self.local_env)

    def test_preflight_response_rules(self):
        good = {"access-control-allow-origin": "app://obsidian.md", "access-control-allow-credentials": "true",
                "access-control-allow-methods": "GET, PUT, POST", "access-control-allow-headers": "authorization, content-type"}
        self.assertTrue(g.preflight_ok(204, good, "app://obsidian.md"))
        self.assertFalse(g.preflight_ok(200, good, "app://obsidian.md"))
        self.assertFalse(g.preflight_ok(204, {**good, "access-control-allow-origin": "*"}, "app://obsidian.md"))
        self.assertFalse(g.preflight_ok(204, {**good, "access-control-allow-credentials": "false"}, "app://obsidian.md"))
        self.assertFalse(g.preflight_ok(204, {**good, "access-control-allow-methods": "GET"}, "app://obsidian.md"))
        self.assertFalse(g.preflight_ok(204, {**good, "access-control-allow-headers": "content-type"}, "app://obsidian.md"))


# ---------------------------------------------------------------- 回环内存替身：init / verify 端到端
class FakeCouch:
    """按 Caddy 脱敏格式写日志的最小 CouchDB+代理替身，仅监听 127.0.0.1。"""

    def __init__(self, log_path, admin, port, delete_status=403):
        self.log_path, self.admin, self.port = log_path, admin, port
        self.delete_status = delete_status
        self.up_status = 200
        self.freeze_log = False
        self.drop_close_marker_log = False
        self.db = None
        self.docs = 0
        self.users = {}
        self.security = None
        self.lock = threading.Lock()
        match = re.search(r'request>uri regexp "([^"]+)" "([^"]+)"', g.render_caddyfile())
        self.pattern = re.compile(match.group(1))
        self.repl = re.sub(r"\$\{(\d)\}", r"\\g<\1>", match.group(2))
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_ANY(self):
                outer.handle(self)

            do_GET = do_HEAD = do_PUT = do_POST = do_DELETE = do_OPTIONS = do_ANY

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).touch()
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
        if (name, pw) == self.admin:
            return "admin"
        if name in self.users and self.users[name] == pw:
            return name
        return None

    def reply(self, req, status, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else b""
        entry = {"ts": 1000.0, "request": {"method": req.command, "host": "h",
                                           "uri": self.pattern.sub(self.repl, req.path)}, "status": status}
        skip = self.freeze_log or (self.drop_close_marker_log and req.command == "HEAD" and req.path.split("?")[0] == "/_up")
        if not skip:
            with self.lock, open(self.log_path, "ab") as fh:  # 先落日志再应答，避免测试内竞态
                fh.write(json.dumps(entry).encode() + b"\n")
        req.send_response(status)
        for k, v in (headers or {}).items():
            req.send_header(k, v)
        req.send_header("Content-Length", str(len(data)))
        req.end_headers()
        if req.command != "HEAD":
            req.wfile.write(data)

    def handle(self, req):
        length = int(req.headers.get("Content-Length") or 0)
        raw = req.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        method, path = req.command, req.path.split("?")[0]
        if method == "OPTIONS":
            origin = req.headers.get("Origin", "")
            return self.reply(req, 204, headers={
                "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true",
                "Access-Control-Allow-Methods": "GET, PUT, POST, HEAD, DELETE",
                "Access-Control-Allow-Headers": "accept, authorization, content-type, origin, referer"})
        user = self.who(req)
        if user is None:
            return self.reply(req, 401, {"error": "unauthorized"})
        if path == "/_up":
            return self.reply(req, self.up_status, {"status": "ok"})
        if path == "/":
            return self.reply(req, 200, {"couchdb": "Welcome", "version": "3.5.1"})
        if path == "/_session":
            roles = ["_admin"] if user == "admin" else []
            return self.reply(req, 200, {"ok": True, "userCtx": {"name": "admin" if user == "admin" else user, "roles": roles}})
        if path.startswith("/_users/org.couchdb.user:"):
            name = path.split(":", 1)[1]
            if method == "GET":
                return self.reply(req, 200 if name in self.users else 404, {})
            self.users[name] = body["password"]
            return self.reply(req, 201, {"ok": True})
        if path == DB:
            if method == "PUT":
                self.db = True
                return self.reply(req, 201, {"ok": True})
            if method == "DELETE":
                return self.reply(req, self.delete_status, {"error": "forbidden"})
            if method in ("GET", "HEAD"):
                if not self.db:
                    return self.reply(req, 404, {})
                return self.reply(req, 200, {"db_name": "obsidian-gate0", "doc_count": self.docs, "doc_del_count": 0})
        if path == DB + "/_security":
            if method == "PUT":
                self.security = body
                return self.reply(req, 200, {"ok": True})
            return self.reply(req, 200, self.security)
        if path == DB + "/_bulk_docs" and method == "POST":
            self.docs += len(body["docs"])
            return self.reply(req, 201, [])
        if path.startswith(DB + "/") and method in ("PUT", "GET", "DELETE"):
            if method == "PUT":
                self.docs += 1
            return self.reply(req, 200, {"ok": True})
        return self.reply(req, 404, {})


def call(port, method, path, user, pw, body=None):
    import urllib.request
    from urllib.error import HTTPError
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode())
    req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        return opener.open(req, timeout=5).status
    except HTTPError as exc:
        return exc.code


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.work = Path(self.tmp.name) / "run"
        self.docker_cfg = Path(self.tmp.name) / "docker-cfg"
        self.docker_cfg.mkdir()
        self.local_env = {"DOCKER_CONFIG": str(self.docker_cfg)}
        self.fake = None
        self.addCleanup(lambda: self.fake and self.fake.stop())
        self.out = io.StringIO()

    def runner(self, argv, env=None):
        self.assertEqual(argv[:3], ["docker", "-H", "unix:///var/run/docker.sock"], f"未绑定 endpoint: {argv}")
        self.assertIsNotNone(env)
        self.assertEqual(env.get("DOCKER_HOST"), "unix:///var/run/docker.sock")
        self.assertNotIn("DOCKER_CONTEXT", env)
        sub = argv[3:]
        if sub[:1] == ["version"]:
            return 0, "27.3.1\n"
        if sub[:2] == ["compose", "version"]:
            return 0, "2.29.7\n"
        if "inspect" in sub:
            image = sub[-1].split(":")[0]
            return 0, f"{image}@sha256:{'c' * 64}\n"
        if "up" in sub and "compose" in sub:
            self.assertEqual(env["GATE0_ADMIN_PASSWORD"], ADMIN_PW)
            self.fake = FakeCouch(self.work / "logs" / "access.log", ("gate0-admin", ADMIN_PW), self.port,
                                  delete_status=self.delete_status)
            return 0, ""
        return 0, ""

    delete_status = 403

    def passwords(self):
        answers = iter([ADMIN_PW, SYNC_PW, SYNC_PW])
        return lambda prompt="": next(answers)

    def init(self, fn_input=None):
        names = iter(["gate0-admin"])
        return g.main(["init", "--project", "gate0-x", "--port", str(self.port), "--workdir", str(self.work)],
                      runner=self.runner, getpass_fn=self.passwords(),
                      input_fn=fn_input or (lambda p="": next(names)), out=self.out, sleep=lambda s: None,
                      env=self.local_env)

    def client_upload(self):
        self.assertEqual(call(self.port, "POST", DB + "/_bulk_docs", "sync-gate0", SYNC_PW, {"docs": [{}, {}, {}]}), 201)
        self.assertEqual(call(self.port, "PUT", DB + "/doc1", "sync-gate0", SYNC_PW, {}), 200)

    def phase2_edits(self):
        self.assertEqual(call(self.port, "PUT", DB + "/doc1-edit", "sync-gate0", SYNC_PW, {}), 200)
        self.assertEqual(call(self.port, "POST", DB + "/_bulk_docs", "sync-gate0", SYNC_PW, {"docs": [{}]}), 201)

    def verify(self, answers, during=None, secrets=True, sleep=None):
        queue = list(answers)

        def fn_input(prompt=""):
            if during and prompt.startswith("完成"):
                during()
            return queue.pop(0) if queue else ""
        names = iter(["gate0-admin"])

        def inp(prompt=""):
            return next(names) if "管理员用户名" in prompt else fn_input(prompt)
        return g.main(["verify", "--project", "gate0-x", "--workdir", str(self.work)],
                      runner=self.runner, getpass_fn=lambda p="": ADMIN_PW,
                      input_fn=inp, out=self.out, sleep=sleep or (lambda s: None))

    def all_yes(self):
        return ["", *["y"] * len(g.CLIENT_ITEMS)]  # 回车 + 各项客户端观察

    def test_init_creates_state_with_baseline_and_no_secrets(self):
        self.assertEqual(self.init(), 0, self.out.getvalue())
        state = json.loads((self.work / "state.json").read_text())
        self.assertEqual(state["baseline"]["doc_count"], 0)
        self.assertEqual(state["baseline"]["acl"], ACL)
        self.assertEqual(state["cursor"]["offset"], (self.work / "logs" / "access.log").stat().st_size)
        blob = self.out.getvalue() + json.dumps(state) + "".join(
            p.read_text() for p in self.work.iterdir() if p.is_file() and p.name != "state.json")
        for s in (ADMIN_PW, SYNC_PW) + SENTINELS:
            self.assertNotIn(s, blob)
        self.assertEqual((self.work.stat().st_mode & 0o777), 0o700)

    def test_init_refuses_existing_resources_and_keeps_scene(self):
        self.assertEqual(self.init(), 0)
        marker = (self.work / "state.json").read_text()
        self.assertEqual(self.init(), 3)  # 目录已存在
        self.assertEqual((self.work / "state.json").read_text(), marker)

    def test_init_refuses_existing_database_without_writing(self):
        self.fake = FakeCouch(self.work / "logs" / "access.log", ("gate0-admin", ADMIN_PW), self.port)
        self.fake.db = True
        # 预置同名库 → preflight 因端口被占用而保留现场并退出
        self.assertEqual(self.init(), 3)
        self.assertIsNone(self.fake.security)

    def test_verify_passes_only_with_server_and_client_evidence(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        code = self.verify(self.all_yes(), during=self.phase2_edits)
        text = self.out.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn("Gate 0 程序判定：通过", text)
        self.assertTrue((self.work / "receipt.txt").exists())
        for s in SENTINELS + (ADMIN_PW, SYNC_PW):
            self.assertNotIn(s, text)

    def test_verify_frozen_log_after_first_upload_is_unverified(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def freeze():
            self.fake.freeze_log = True
            self.phase2_edits()

        code = self.verify(self.all_yes(), during=freeze)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：未验证", text)
        self.assertIn("库级 DELETE 次数：未验证", text)
        self.assertIn("Gate 0 程序判定：未验证", text)
        self.assertNotIn("Gate 0 程序判定：通过", text)

    def test_verify_phase2_admin_queries_only_cannot_pass(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        code = self.verify(self.all_yes())  # 第二阶段没有任何客户端写入，只有验证程序自己的管理员查询
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 1：失败", text)
        self.assertIn("Gate 0 程序判定：失败", text)

    def test_init_binds_verified_endpoint_even_if_context_switches_before_pull(self):
        import hashlib
        for name, host in (("colima", "unix:///tmp/colima.sock"), ("prod", "ssh://ops@prod-host")):
            meta_dir = self.docker_cfg / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest()
            meta_dir.mkdir(parents=True, exist_ok=True)
            (meta_dir / "meta.json").write_text(json.dumps({"Name": name, "Endpoints": {"docker": {"Host": host}}}))
        (self.docker_cfg / "config.json").write_text(json.dumps({"currentContext": "colima"}))
        calls = []
        switched = False

        def spy_runner(argv, env=None):
            nonlocal switched
            calls.append((list(argv), dict(env or {})))
            self.assertEqual(argv[:3], ["docker", "-H", "unix:///tmp/colima.sock"])
            self.assertEqual(env.get("DOCKER_HOST"), "unix:///tmp/colima.sock")
            self.assertNotIn("DOCKER_CONTEXT", env)
            sub = argv[3:]
            if sub[:1] == ["version"]:
                return 0, "27.3.1\n"
            if sub[:2] == ["compose", "version"]:
                return 0, "2.29.7\n"
            if sub[:2] == ["volume", "ls"] and not switched:
                # 预检最后一步完成后、第一次 pull 前切换 currentContext 到远程 prod
                (self.docker_cfg / "config.json").write_text(json.dumps({"currentContext": "prod"}))
                switched = True
                return 0, ""
            if "inspect" in sub:
                image = sub[-1].split(":")[0]
                return 0, f"{image}@sha256:{'c' * 64}\n"
            if "up" in sub and "compose" in sub:
                self.assertEqual(env.get("GATE0_ADMIN_USER"), "gate0-admin")
                self.assertEqual(env.get("GATE0_ADMIN_PASSWORD"), ADMIN_PW)
                self.fake = FakeCouch(self.work / "logs" / "access.log", ("gate0-admin", ADMIN_PW), self.port)
                return 0, ""
            return 0, ""

        names = iter(["gate0-admin"])
        env = {"DOCKER_CONFIG": str(self.docker_cfg), "DOCKER_CONTEXT": "colima"}
        code = g.main(["init", "--project", "gate0-x", "--port", str(self.port), "--workdir", str(self.work)],
                      runner=spy_runner, getpass_fn=self.passwords(),
                      input_fn=lambda p="": next(names), out=self.out, sleep=lambda s: None, env=env)
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertTrue(switched)
        self.assertTrue(any("pull" in argv for argv, _ in calls))
        self.assertTrue(any("up" in argv for argv, _ in calls))

    def test_verify_unrelated_head_does_not_satisfy_closing_marker(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def unrelated_heads_without_marker():
            self.phase2_edits()
            self.fake.drop_close_marker_log = True
            self.assertEqual(call(self.port, "HEAD", "/", "gate0-admin", ADMIN_PW), 200)
            self.assertEqual(call(self.port, "HEAD", "/_session", "gate0-admin", ADMIN_PW), 200)
            self.assertEqual(call(self.port, "HEAD", DB, "gate0-admin", ADMIN_PW), 200)

        code = self.verify(self.all_yes(), during=unrelated_heads_without_marker)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：未验证", text)
        self.assertIn("库级 DELETE 次数：未验证", text)
        self.assertIn("Gate 0 程序判定：未验证", text)
        self.assertNotIn("Gate 0 程序判定：通过", text)

    def test_verify_first_phase_db_delete_with_frozen_second_log_fails_assertion3(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW), 403)

        def freeze():
            self.fake.freeze_log = True
            self.phase2_edits()

        code = self.verify(self.all_yes(), during=freeze)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：失败", text)
        self.assertIn("至少观察到 1 次，总数未知", text)
        self.assertIn("Gate 0 程序判定：失败", text)

    def test_verify_stops_when_first_upload_has_no_write(self):
        self.assertEqual(self.init(), 0)
        call(self.port, "GET", "/_session", "sync-gate0", SYNC_PW)  # 仅登录，无数据写入
        code = self.verify(self.all_yes())
        self.assertEqual(code, 1)
        self.assertFalse((self.work / "receipt.txt").exists())
        self.assertIn("首传", self.out.getvalue())

    def test_db_delete_with_403_fails_gate(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def edit_and_delete():
            self.phase2_edits()
            call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW)

        code = self.verify(self.all_yes(), during=edit_and_delete)
        self.assertEqual(code, 1)
        self.assertIn("Gate 0 程序判定：失败", self.out.getvalue())
        self.assertIn("库级 DELETE 次数：1", self.out.getvalue())

    def test_document_delete_is_not_counted(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def edit_and_doc_delete():
            self.phase2_edits()
            call(self.port, "DELETE", "/obsidian-gate0/doc1?rev=1-abc", "sync-gate0", SYNC_PW)

        code = self.verify(self.all_yes(), during=edit_and_doc_delete)
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertIn("库级 DELETE 次数：0", self.out.getvalue())

    def test_acl_change_fails_gate(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def tamper():
            self.phase2_edits()
            self.fake.security = {**ACL, "members": {"names": ["sync-gate0"], "roles": ["extra"]}}
        self.assertEqual(self.verify(self.all_yes(), during=tamper), 1)
        self.assertIn("Gate 0 程序判定：失败", self.out.getvalue())

    def test_missing_client_answers_is_not_pass(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        code = self.verify([""] + ["u"] * len(g.CLIENT_ITEMS), during=self.phase2_edits)
        self.assertEqual(code, 1)
        self.assertIn("Gate 0 程序判定：未验证", self.out.getvalue())

    def test_log_truncation_is_unverified(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        log = self.work / "logs" / "access.log"

        def truncate():
            self.phase2_edits()
            log.write_bytes(b"")
        code = self.verify(self.all_yes(), during=truncate)
        self.assertEqual(code, 1)
        self.assertIn("未验证", self.out.getvalue())
        self.assertNotIn("Gate 0 程序判定：通过", self.out.getvalue())


class SecondPhaseDeleteEvidenceTests(EndToEndTests):
    """第二阶段已观察到的库级删除证据不得因结束探测失败或标记未落盘而丢失。"""

    def test_delete_403_then_end_probe_503_fails_assertion3(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def edit_delete_and_break_probe():
            self.phase2_edits()
            self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW), 403)
            self.fake.up_status = 503  # HEAD /_up 返回 503

        code = self.verify(self.all_yes(), during=edit_delete_and_break_probe)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：失败", text)
        self.assertIn("库级 DELETE 次数：至少观察到 1 次，总数未知", text)
        self.assertIn("Gate 0 程序判定：失败", text)
        self.assertNotIn("断言 3：未验证", text)

    def test_delete_403_then_marker_not_flushed_fails_assertion3(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def edit_delete_and_drop_marker():
            self.phase2_edits()
            self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW), 403)
            self.fake.drop_close_marker_log = True  # 结束请求成功，但标记不落盘

        code = self.verify(self.all_yes(), during=edit_delete_and_drop_marker)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：失败", text)
        self.assertIn("库级 DELETE 次数：至少观察到 1 次，总数未知", text)
        self.assertIn("Gate 0 程序判定：失败", text)
        self.assertNotIn("断言 3：未验证", text)

    def test_delete_seen_only_while_waiting_for_marker_still_fails(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        fired = {"done": False}

        def edit_and_drop_marker():
            self.phase2_edits()
            self.fake.drop_close_marker_log = True

        def sleep(_seconds):
            if not fired["done"]:  # 删除记录只在等待标记的某次轮询之后才出现
                fired["done"] = True
                self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW), 403)

        code = self.verify(self.all_yes(), during=edit_and_drop_marker, sleep=sleep)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：失败", text)
        self.assertIn("库级 DELETE 次数：至少观察到 1 次，总数未知", text)
        self.assertNotIn("断言 3：未验证", text)

    def test_complete_window_counts_one_request_once(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()
        fired = {"done": False}

        def edit_and_drop_marker():
            self.phase2_edits()
            self.fake.drop_close_marker_log = True

        def sleep(_seconds):
            if not fired["done"]:
                fired["done"] = True
                self.fake.drop_close_marker_log = False
                self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0", "sync-gate0", SYNC_PW), 403)
                self.assertEqual(call(self.port, "HEAD", "/_up", "gate0-admin", ADMIN_PW), 200)

        code = self.verify(self.all_yes(), during=edit_and_drop_marker, sleep=sleep)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("库级 DELETE 次数：1", text)
        self.assertNotIn("至少观察到", text)
        self.assertIn("断言 3：失败", text)

    def test_incomplete_window_with_only_document_delete_stays_unverified(self):
        self.assertEqual(self.init(), 0)
        self.client_upload()

        def edit_doc_delete_and_drop_marker():
            self.phase2_edits()
            self.assertEqual(call(self.port, "DELETE", "/obsidian-gate0/doc1?rev=1-abc", "sync-gate0", SYNC_PW), 200)
            self.fake.drop_close_marker_log = True

        code = self.verify(self.all_yes(), during=edit_doc_delete_and_drop_marker)
        text = self.out.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("断言 3：未验证", text)
        self.assertIn("库级 DELETE 次数：未验证", text)
        self.assertIn("Gate 0 程序判定：未验证", text)


if __name__ == "__main__":
    unittest.main()
