"""用临时 PATH 中的假 curl 运行真实的 docker/scripts/couchdb-init.sh。

不连接任何真实主机或容器：假 curl 由本文件写入临时目录，响应完全由场景文件决定，
并把每次调用的方法与路径追加到调用日志，供断言使用。
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "docker" / "scripts" / "couchdb-init.sh"

FAKE_CURL = r'''#!/usr/bin/env python3
"""记录调用的假 curl：响应由 FAKE_CURL_SCENARIO 决定。"""
import json
import os
import sys
from urllib.parse import urlparse

scenario = json.load(open(os.environ["FAKE_CURL_SCENARIO"]))
log_path = os.environ["FAKE_CURL_LOG"]

argv = sys.argv[1:]
method = None
url = None
dump = None
out = None
write_out = None
data = None
userinfo = None
hdrs = []
flags = []
i = 0
while i < len(argv):
    a = argv[i]
    if a in ("-X", "-u", "-H", "-d", "-o", "-D", "-w"):
        value = argv[i + 1]
        if a == "-X":
            method = value
        elif a == "-u":
            userinfo = value
        elif a == "-H":
            hdrs.append(value)
        elif a == "-d":
            data = value
        elif a == "-o":
            out = value
        elif a == "-D":
            dump = value
        else:
            write_out = value
        i += 2
    elif a.startswith("-") and a != "-":
        flags.append(a)
        i += 1
    else:
        url = a
        i += 1

method = method or "GET"
path = urlparse(url).path
fail = any("f" in f.lstrip("-") for f in flags)


def header(name):
    prefix = name.lower() + ":"
    for item in hdrs:
        if item.lower().startswith(prefix):
            return item.split(":", 1)[1].strip()
    return None


with open(log_path, "a") as fh:
    fh.write(json.dumps({
        "method": method,
        "path": path,
        "url": url,
        "headers": hdrs,
        "data": data,
        "userinfo": userinfo,
    }) + "\n")


def already_enabled():
    if not os.path.exists(log_path):
        return False
    for line in open(log_path):
        line = line.strip()
        if not line:
            continue
        call = json.loads(line)
        if call.get("method") == "POST" and call.get("path") == "/_cluster_setup":
            return True
    return False


status = 200
body = ""
resp_headers = []

ADMIN_PATHS = ("/_up", "/_cluster_setup", "/_node/_local/_config/chttpd/max_http_request_size")

if path in ADMIN_PATHS and userinfo is None:
    status = 401
    resp_headers = ['WWW-Authenticate: Basic realm="couchdb"']
elif path == "/_up":
    status = int(scenario.get("up_status", 200))
    body = json.dumps({"status": "ok"})
elif path == "/_cluster_setup":
    if method == "POST":
        status = int(scenario.get("enable_status", 201))
        body = json.dumps({"ok": True})
    else:
        status = int(scenario.get("cluster_setup_status", 200))
        state = scenario.get("state_after_enable") if already_enabled() else scenario.get("cluster_setup_state")
        body = json.dumps({"state": state})
elif path == "/_node/_local/_config/chttpd/max_http_request_size":
    status = int(scenario.get("size_status", 200))
    body = scenario.get("max_http_request_size", "")
elif path == "/":
    status = int(scenario.get("anon_root_status", 401))
    resp_headers = list(scenario.get("anon_root_headers", []))
elif path == "/_all_dbs":
    cors = dict(scenario.get("cors", {}))
    cors.update(scenario.get("cors_overrides", {}).get(header("Origin") or "", {}))
    status = int(cors.get("status", 204))
    allow_origin = cors.get("allow_origin", "echo")
    if allow_origin == "echo":
        allow_origin = header("Origin")
    if allow_origin is not None:
        resp_headers.append("Access-Control-Allow-Origin: %s" % allow_origin)
    for key, name in (
        ("credentials", "Access-Control-Allow-Credentials"),
        ("methods", "Access-Control-Allow-Methods"),
        ("headers", "Access-Control-Allow-Headers"),
    ):
        if cors.get(key) is not None:
            resp_headers.append("%s: %s" % (name, cors[key]))
else:
    status = 404

head = "HTTP/1.1 %d Status\r\n" % status
head += "".join(item + "\r\n" for item in resp_headers) + "\r\n"

if dump == "-":
    sys.stdout.write(head)
if write_out:
    sys.stdout.write(str(status))
elif out != "/dev/null" and dump != "-":
    sys.stdout.write(body)

sys.stdout.flush()
sys.exit(22 if (fail and status >= 400) else 0)
'''

FAKE_SLEEP = "#!/bin/sh\nexit 0\n"

ORIGINS = ("app://obsidian.md", "capacitor://localhost", "http://localhost")


def good_scenario(**overrides):
    scenario = {
        "up_status": 200,
        "cluster_setup_state": "single_node_enabled",
        "state_after_enable": "single_node_enabled",
        "anon_root_status": 401,
        "anon_root_headers": ['WWW-Authenticate: Basic realm="couchdb"'],
        "cors": {
            "allow_origin": "echo",
            "credentials": "true",
            "status": 204,
            "methods": "GET, HEAD, POST, PUT, DELETE",
            "headers": "authorization, content-type",
        },
        "max_http_request_size": '"4294967296"',
    }
    scenario.update(overrides)
    return scenario


class CouchdbInitTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir()
        for name, text in (("curl", FAKE_CURL), ("sleep", FAKE_SLEEP)):
            target = self.bindir / name
            target.write_text(text)
            target.chmod(0o755)
        self.log = self.tmp / "calls.jsonl"
        self.scenario_path = self.tmp / "scenario.json"

    def run_script(self, scenario, **env):
        self.scenario_path.write_text(json.dumps(scenario))
        environ = {
            "PATH": "%s:%s" % (self.bindir, os.environ["PATH"]),
            "COUCHDB_USER": "admin",
            "COUCHDB_PASSWORD": "synthetic-password",
            "FAKE_CURL_SCENARIO": str(self.scenario_path),
            "FAKE_CURL_LOG": str(self.log),
        }
        environ.update(env)
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env=environ,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def paths(self, method=None):
        return [c["path"] for c in self.calls() if method is None or c["method"] == method]


class HarnessTests(CouchdbInitTestBase):
    def test_script_passes_bash_n(self):
        proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_fake_curl_emits_crlf_headers(self):
        """确认假 curl 的响应头以 CRLF 结尾，且 -f 在 >=400 时非零退出。"""
        self.scenario_path.write_text(json.dumps(good_scenario()))
        env = dict(os.environ, FAKE_CURL_SCENARIO=str(self.scenario_path), FAKE_CURL_LOG=str(self.log))
        proc = subprocess.run(
            [str(self.bindir / "curl"), "-sS", "-D", "-", "-o", "/dev/null", "http://couchdb:5984/"],
            env=env, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b'WWW-Authenticate: Basic realm="couchdb"\r\n', proc.stdout)

        self.scenario_path.write_text(json.dumps(good_scenario(up_status=500)))
        proc = subprocess.run(
            [str(self.bindir / "curl"), "-fsS", "-u", "admin:x", "http://couchdb:5984/_up"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)


class HappyPathTests(CouchdbInitTestBase):
    def test_crlf_headers_and_quoted_size_pass(self):
        proc = self.run_script(good_scenario())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("服务层初始化完成", proc.stderr)

    def test_unquoted_size_passes(self):
        proc = self.run_script(good_scenario(max_http_request_size="4294967296"))
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_admin_reads_are_authenticated(self):
        proc = self.run_script(good_scenario())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        admin_paths = {"/_up", "/_cluster_setup", "/_node/_local/_config/chttpd/max_http_request_size"}
        for call in self.calls():
            if call["path"] in admin_paths:
                self.assertEqual(call["userinfo"], "admin:synthetic-password")
            if call["path"] == "/":
                self.assertIsNone(call["userinfo"])

    def test_three_origins_each_preflighted(self):
        proc = self.run_script(good_scenario())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        preflights = [c for c in self.calls() if c["method"] == "OPTIONS" and c["path"] == "/_all_dbs"]
        self.assertEqual(len(preflights), 3)
        seen = []
        for call in preflights:
            origin = next(h for h in call["headers"] if h.lower().startswith("origin:"))
            seen.append(origin.split(":", 1)[1].strip())
            self.assertIn("Access-Control-Request-Method: POST", call["headers"])
            self.assertTrue(any(h.lower().startswith("access-control-request-headers:") for h in call["headers"]))
        self.assertEqual(seen, list(ORIGINS))


class SingleNodeTests(CouchdbInitTestBase):
    def test_already_single_node_skips_enable(self):
        proc = self.run_script(good_scenario())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("/_cluster_setup", self.paths("POST"))
        self.assertIn("已是单节点", proc.stderr)

    def test_not_single_node_without_permission_fails(self):
        proc = self.run_script(good_scenario(cluster_setup_state="clustered"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("/_cluster_setup", self.paths("POST"))
        self.assertIn("未获得本次建节点许可", proc.stderr)

    def test_enable_single_node_with_permission(self):
        proc = self.run_script(
            good_scenario(cluster_setup_state="clustered", state_after_enable="single_node_enabled"),
            ALLOW_ENABLE_SINGLE_NODE="1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        posts = [c for c in self.calls() if c["method"] == "POST" and c["path"] == "/_cluster_setup"]
        self.assertEqual(len(posts), 1)
        payload = json.loads(posts[0]["data"])
        self.assertEqual(payload["action"], "enable_single_node")
        self.assertEqual(payload["username"], "admin")

    def test_enable_single_node_still_not_enabled_fails(self):
        proc = self.run_script(
            good_scenario(cluster_setup_state="clustered", state_after_enable="clustered"),
            ALLOW_ENABLE_SINGLE_NODE="1",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("建节点后状态仍不是 single_node_enabled", proc.stderr)

    def test_couchdb_not_ready_fails(self):
        proc = self.run_script(good_scenario(up_status=503))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("未在 120 秒内就绪", proc.stderr)


class AnonymousAuthTests(CouchdbInitTestBase):
    def test_anonymous_root_200_fails(self):
        proc = self.run_script(good_scenario(anon_root_status=200))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("应为 401", proc.stderr)

    def test_missing_www_authenticate_fails(self):
        proc = self.run_script(good_scenario(anon_root_headers=[]))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("缺少 WWW-Authenticate", proc.stderr)


class CorsRejectionTests(CouchdbInitTestBase):
    def test_wrong_origin_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "http://evil.example",
            "credentials": "true",
            "methods": "GET, POST",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 源未放行", proc.stderr)

    def test_missing_allow_origin_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": None,
            "credentials": "true",
            "methods": "GET, POST",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 源未放行", proc.stderr)

    def test_missing_credentials_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": None,
            "methods": "GET, POST",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS credentials 未开启", proc.stderr)

    def test_credentials_false_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "false",
            "methods": "GET, POST",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS credentials 未开启", proc.stderr)

    def test_methods_without_post_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "true",
            "methods": "GET, HEAD, PUT",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 未放行 POST", proc.stderr)

    def test_headers_without_authorization_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "true",
            "methods": "GET, POST",
            "headers": "content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 未放行 authorization 头", proc.stderr)

    def test_single_origin_misconfigured_rejected(self):
        scenario = good_scenario()
        scenario["cors_overrides"] = {"http://localhost": {"allow_origin": "capacitor://localhost"}}
        proc = self.run_script(scenario)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 源未放行：http://localhost", proc.stderr)


class CorsStrictnessTests(CouchdbInitTestBase):
    """预检状态、精确 Origin 与完整允许头：三种反例都必须失败。"""

    def test_preflight_403_with_allow_headers_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "true",
            "status": 403,
            "methods": "GET, HEAD, POST, PUT, DELETE",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("应为 204", proc.stderr)

    def test_missing_content_type_in_allow_headers_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "true",
            "methods": "GET, HEAD, POST, PUT, DELETE",
            "headers": "authorization",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("content-type", proc.stderr)

    def test_origin_lookalike_rejected(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "app://obsidianXmd",
            "credentials": "true",
            "methods": "GET, HEAD, POST, PUT, DELETE",
            "headers": "authorization, content-type",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CORS 源未放行", proc.stderr)

    def test_token_internal_space_rejected(self):
        cases = (
            {"headers": "authori zation, content-type"},
            {"headers": "authorization, content- type"},
            {"methods": "PO ST, GET"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                cors = {"allow_origin": "echo", "credentials": "true", "status": 204,
                        "methods": "GET, HEAD, POST, PUT, DELETE",
                        "headers": "authorization, content-type"}
                cors.update(overrides)
                proc = self.run_script(good_scenario(cors=cors))
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("CORS", proc.stderr)

    def test_allow_headers_token_is_not_substring(self):
        proc = self.run_script(good_scenario(cors={
            "allow_origin": "echo",
            "credentials": "true",
            "methods": "GET, HEAD, POST, PUT, DELETE",
            "headers": "x-authorization",
        }))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("authorization", proc.stderr)


class RequestSizeTests(CouchdbInitTestBase):
    def assert_size_rejected(self, raw):
        proc = self.run_script(good_scenario(max_http_request_size=raw))
        self.assertNotEqual(proc.returncode, 0, "size=%r 应被拒绝" % raw)
        self.assertIn("max_http_request_size 不是 4294967296", proc.stderr)

    def test_wrong_quoted_value_rejected(self):
        self.assert_size_rejected('"1024"')

    def test_wrong_number_rejected(self):
        self.assert_size_rejected("1024")

    def test_empty_value_rejected(self):
        self.assert_size_rejected("")

    def test_invalid_json_rejected(self):
        self.assert_size_rejected("not json")

    def test_unterminated_quote_rejected(self):
        self.assert_size_rejected('"4294967296')

    def test_trailing_garbage_rejected(self):
        self.assert_size_rejected('"4294967296" extra')

    def test_object_rejected(self):
        self.assert_size_rejected('{"value":"4294967296"}')

    def test_size_read_failure_rejected(self):
        proc = self.run_script(good_scenario(size_status=500))
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
