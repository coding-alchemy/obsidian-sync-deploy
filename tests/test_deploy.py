"""A2.1/A2.2 离线判定逻辑测试：多库映射校验、ACL 幂等判定与库名白名单渲染。仅用合成输入。

运行：PYTHONPATH=scripts python3 -m unittest discover -s tests -p 'test_deploy.py' -v
"""
import copy
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from opslib.deploy import (check_pinned_images, classify_uri, classify_vault, log_regexp, plan_vaults,
                           provision_action, render_caddy, validate_mappings)

ADMINS = {"admin"}
NOTES = {"db_name": "notes", "user_name": "sync-notes"}
WORK = {"db_name": "notes-work", "user_name": "sync-work"}
SECRET = "S3cret-Value-XYZ"


def acl(user="sync-notes"):
    return {"admins": {"names": [], "roles": []}, "members": {"names": [user], "roles": []}}


def ok(body=None):
    return (200, body if body is not None else {})


def db_info(name="notes"):
    return ok({"db_name": name, "doc_count": 0})


def user_doc(name="sync-notes", **extra):
    return ok({"name": name, "type": "user", "roles": [], "derived_key": SECRET, **extra})


MISSING = (404, {"error": "not_found"})


class ProvisionActionTests(unittest.TestCase):
    def test_three_states(self):
        self.assertEqual(provision_action(404, 404), "create")
        self.assertEqual(provision_action(200, 200), "verify")
        for db_code, user_code in [(200, 404), (404, 200), (503, 404)]:
            with self.assertRaises(ValueError):
                provision_action(db_code, user_code)


class ValidateMappingsTests(unittest.TestCase):
    def assertRejected(self, mappings, admins=ADMINS, needle=""):
        with self.assertRaises(ValueError) as ctx:
            validate_mappings(mappings, admins)
        self.assertIn(needle, str(ctx.exception))

    def test_one_to_five_accepted(self):
        for n in range(1, 6):
            maps = [{"db_name": f"v{i}", "user_name": f"sync-v{i}"} for i in range(n)]
            self.assertEqual(validate_mappings(maps, ADMINS), maps)

    def test_count_bounds(self):
        self.assertRejected([], needle="1～5")
        self.assertRejected([{"db_name": f"v{i}", "user_name": f"sync-v{i}"} for i in range(6)], needle="1～5")
        self.assertRejected("notes", needle="列表")

    def test_duplicates(self):
        self.assertRejected([NOTES, {"db_name": "notes", "user_name": "sync-other"}], needle="库名重复")
        self.assertRejected([NOTES, {"db_name": "other", "user_name": "sync-notes"}], needle="用户名重复")

    def test_illegal_names(self):
        bad_db = ["", "Notes", "1notes", "no tes", "n/../x", "_users", "_x", "a" * 65, None, 5, "notes\n"]
        for name in bad_db:
            with self.subTest(db=name):
                self.assertRejected([{"db_name": name, "user_name": "sync-a"}])
        for name in ["", " sync", "sync a", "a:b", "x" * 65, None, "sync\n", "a,b"]:
            with self.subTest(user=name):
                self.assertRejected([{"db_name": "ok", "user_name": name}])
        self.assertEqual(len(validate_mappings([{"db_name": "a+b", "user_name": "sync-a"}], ADMINS)), 1)

    def test_reserved_paths(self):
        for name in ("ops-status", "_up", "_session", "_cluster_setup", "_users", "_active_tasks"):
            with self.subTest(name=name):
                self.assertRejected([{"db_name": name, "user_name": "sync-a"}])

    def test_admin_identity_conflict(self):
        self.assertRejected([{"db_name": "notes", "user_name": "admin"}], needle="管理员")

    def test_malformed_entries(self):
        self.assertRejected([{"db_name": "notes"}])
        self.assertRejected([{"db_name": "notes", "user_name": "sync-a", "extra": 1}])
        self.assertRejected(["notes"])

    def test_one_bad_entry_rejects_whole_batch_before_any_query(self):
        calls = []
        with self.assertRaises(ValueError):
            plan_vaults([NOTES, {"db_name": "Bad", "user_name": "sync-b"}], ADMINS,
                        lambda m: calls.append(m) or (MISSING, MISSING, None))
        self.assertEqual(calls, [])


class ClassifyTests(unittest.TestCase):
    def test_new(self):
        self.assertEqual(classify_vault(NOTES, MISSING, MISSING, None), ("create", ""))

    def test_existing_consistent(self):
        self.assertEqual(classify_vault(NOTES, db_info(), user_doc(), ok(acl())), ("exists_ok", ""))

    def test_missing_roles_key_treated_as_empty(self):
        doc = ok({"name": "sync-notes", "type": "user"})
        sec = ok({"members": {"names": ["sync-notes"]}})
        self.assertEqual(classify_vault(NOTES, db_info(), doc, sec)[0], "exists_ok")

    def test_empty_or_mismatched_db_response_rejected(self):
        for bad_db in ((200, {}), (200, None), (200, []), (200, {"db_name": "other"}),
                       (200, {"db_name": SECRET})):
            with self.subTest(bad_db=bad_db):
                action, reason = classify_vault(NOTES, bad_db, user_doc(), ok(acl()))
                self.assertEqual(action, "reject")
                self.assertIn("notes", reason)
                self.assertNotIn(SECRET, reason)

    def test_empty_or_mismatched_user_doc_rejected(self):
        cases = [
            ("empty_user", (200, {}), "user_doc"),
            ("missing_name", (200, {"type": "user", "roles": []}), "user_doc.name"),
            ("wrong_name", user_doc(name="sync-work"), "user_doc.name"),
            ("missing_type", (200, {"name": "sync-notes", "roles": []}), "user_doc.type"),
            ("wrong_type", user_doc(type="admin"), "user_doc.type"),
            ("secret_in_type", user_doc(type=SECRET), "user_doc.type"),
        ]
        for label, doc, needle in cases:
            with self.subTest(case=label):
                action, reason = classify_vault(NOTES, db_info(), doc, ok(acl()))
                self.assertEqual(action, "reject")
                self.assertIn("notes", reason)
                self.assertIn(needle, reason)
                self.assertNotIn(SECRET, reason)

    def test_half_initialised(self):
        for db, user in ((db_info(), MISSING), (MISSING, user_doc())):
            action, reason = classify_vault(NOTES, db, user, None)
            self.assertEqual(action, "reject")
            self.assertIn("notes", reason)
            self.assertIn("半初始化", reason)

    def test_query_failures_are_not_absence(self):
        bad = [(None, None), (401, {}), (403, {}), (500, {}), (503, {}), (408, {}), (None, {"x": 1})]
        for status in bad:
            for pair in ((status, MISSING), (MISSING, status), (status, status), (status, user_doc()), (db_info(), status)):
                with self.subTest(pair=pair):
                    action, reason = classify_vault(NOTES, pair[0], pair[1], ok(acl()))
                    self.assertEqual(action, "reject")
                    self.assertIn("查询失败", reason)

    def test_extra_acl_entries_rejected_with_field_name(self):
        cases = {
            "admins.names": ("admins", "names", ["x"]),
            "admins.roles": ("admins", "roles", ["r"]),
            "members.names": ("members", "names", ["sync-notes", "other"]),
            "members.roles": ("members", "roles", ["extra"]),
        }
        for field, (group, key, value) in cases.items():
            sec = acl()
            sec[group][key] = value
            action, reason = classify_vault(NOTES, db_info(), user_doc(), ok(sec))
            self.assertEqual(action, "reject", field)
            self.assertIn(field, reason)
            self.assertIn("notes", reason)
        wrong_member = classify_vault(NOTES, db_info(), user_doc(), ok(acl("sync-work")))
        self.assertEqual(wrong_member[0], "reject")
        self.assertIn("members.names", wrong_member[1])

    def test_user_roles_checked(self):
        action, reason = classify_vault(NOTES, db_info(), user_doc(roles=["extra"]), ok(acl()))
        self.assertEqual(action, "reject")
        self.assertIn("user_doc.roles", reason)

    def test_user_doc_name_mismatch(self):
        action, reason = classify_vault(NOTES, db_info(), user_doc(name="sync-work"), ok(acl()))
        self.assertEqual(action, "reject")
        self.assertIn("user_doc.name", reason)

    def test_incomplete_results_rejected(self):
        for sec in (None, (200, None), (200, []), (404, {}), (500, {}), (200, {"admins": "x", "members": {}}),
                    (200, {"admins": {"names": "x"}, "members": {"names": ["sync-notes"]}}),
                    (200, {"admins": {}, "members": {"names": None}})):
            with self.subTest(sec=sec):
                self.assertEqual(classify_vault(NOTES, db_info(), user_doc(), sec)[0], "reject")
        for doc in ((200, None), (200, []), (200, {"name": "sync-notes", "type": "user", "roles": "x"})):
            with self.subTest(doc=doc):
                self.assertEqual(classify_vault(NOTES, db_info(), doc, ok(acl()))[0], "reject")

    def test_reasons_never_contain_credentials(self):
        secs = [acl(), {"admins": {"names": [SECRET], "roles": []}, "members": {"names": [SECRET], "roles": [SECRET]}}]
        for sec in secs:
            for doc in (user_doc(), user_doc(roles=[SECRET], password=SECRET)):
                for db in (db_info(), MISSING, (500, {"reason": SECRET})):
                    _, reason = classify_vault(NOTES, db, doc, ok(sec))
                    self.assertNotIn(SECRET, reason)
        _, reason = classify_vault(NOTES, (401, {"reason": SECRET}), (200, {"password": SECRET}), None)
        self.assertNotIn(SECRET, reason)

    def test_inputs_not_mutated(self):
        db, sec, doc = db_info(), ok(acl()), user_doc()
        before = copy.deepcopy((db, sec, doc))
        classify_vault(NOTES, db, doc, sec)
        self.assertEqual((db, sec, doc), before)


class PlanVaultsTests(unittest.TestCase):
    def fetch(self, table):
        calls = []

        def fn(mapping):
            calls.append(mapping["db_name"])
            return table[mapping["db_name"]]
        fn.calls = calls
        return fn

    def test_fresh_deploy_all_create(self):
        fetch = self.fetch({"notes": (MISSING, MISSING, None), "notes-work": (MISSING, MISSING, None)})
        plan = plan_vaults([NOTES, WORK], ADMINS, fetch)
        self.assertEqual([(p["db_name"], p["action"]) for p in plan], [("notes", "create"), ("notes-work", "create")])

    def test_repeat_deploy_all_skip(self):
        fetch = self.fetch({"notes": (db_info("notes"), user_doc(), ok(acl())),
                            "notes-work": (db_info("notes-work"), user_doc("sync-work"), ok(acl("sync-work")))})
        plan = plan_vaults([NOTES, WORK], ADMINS, fetch)
        self.assertEqual({p["action"] for p in plan}, {"exists_ok"})

    def test_any_reject_means_no_create_anywhere(self):
        fetch = self.fetch({"notes": (MISSING, MISSING, None), "notes-work": (db_info("notes-work"), MISSING, None)})
        plan = plan_vaults([NOTES, WORK], ADMINS, fetch)
        self.assertEqual([p["action"] for p in plan], ["create", "reject"])
        self.assertFalse(all(p["action"] != "reject" for p in plan))
        self.assertIn("notes-work", plan[1]["reason"])

    def test_fetch_exception_is_a_reject_not_absence(self):
        def boom(mapping):
            raise TimeoutError("timed out " + SECRET)
        plan = plan_vaults([NOTES], ADMINS, boom)
        self.assertEqual(plan[0]["action"], "reject")
        self.assertIn("查询失败", plan[0]["reason"])
        self.assertNotIn(SECRET, plan[0]["reason"])


class RenderCaddyTests(unittest.TestCase):
    """A2.1：库名白名单渲染与访问日志首段分类。"""

    TEMPLATE = Path(__file__).resolve().parents[1] / "docker" / "config" / "Caddyfile"
    NAMES = ["notes", "notes-work", "a+b"]

    def test_shipped_template_has_exactly_one_marker(self):
        text = self.TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(text.count("<VAULT_ALT>"), 1)
        self.assertIn("basic_auth", text)
        self.assertIn("handle /ops-status/*", text)
        for needle in ("request>headers delete", "resp_headers delete", "request>uri delete"):
            self.assertIn(needle, text)

    def test_render_escapes_and_keeps_single_marker_replaced(self):
        text = self.TEMPLATE.read_text(encoding="utf-8")
        rendered = render_caddy(text, self.NAMES)
        self.assertNotIn("<VAULT_ALT>", rendered)
        self.assertIn(r"notes\-work", rendered)   # re.escape 对 - 不转义，这里按实际输出断言
        self.assertIn(r"a\+b", rendered)
        self.assertEqual(rendered.count("request>uri regexp"), 1)

    def test_render_rejects_bad_input(self):
        text = self.TEMPLATE.read_text(encoding="utf-8")
        for names in ([], ["notes", "notes"], ["ops-status"], ["_users"], ["Notes"], ["notes/../x"], [None],
                      ["a" * 65], ["notes", 5]):
            with self.subTest(names=names):
                with self.assertRaises(ValueError):
                    render_caddy(text, names)
        with self.assertRaises(ValueError):
            render_caddy("no marker here", ["notes"])
        with self.assertRaises(ValueError):
            render_caddy(text + text, ["notes"])

    def test_classification_of_configured_and_unknown_vaults(self):
        cases = {
            "/notes": "/notes", "/notes/": "/notes", "/notes?x=1": "/notes",
            "/notes/_bulk_docs": "/notes", "/notes/机密笔记_test.md?rev=1-abc": "/notes",
            "/notes-work": "/notes-work", "/notes-work/_changes": "/notes-work",
            "/notes-work/_changes?feed=longpoll&timeout=2000": "/notes-work",
            "/notes-workx": "/", "/notes-old": "/", "/notes-old/_bulk_docs": "/",
            "/a+b": "/a+b", "/a+b/doc": "/a+b", "/a/b": "/",
            "/ops-status/": "/ops-status", "/ops-status/status.json": "/ops-status",
            "/_up": "/_up", "/_session": "/_session", "/_users/org.couchdb.user:x": "/_users",
            "/_active_tasks": "/_active_tasks", "/_cluster_setup": "/_cluster_setup",
            "/": "/", "": "/", "/other/doc": "/",
        }
        for uri, want in cases.items():
            with self.subTest(uri=uri):
                self.assertEqual(classify_uri(uri, self.NAMES), want)

    def test_shared_prefix_vaults_never_cross_count(self):
        self.assertEqual(classify_uri("/notes-work/_bulk_docs", ["notes", "notes-work"]), "/notes-work")
        self.assertEqual(classify_uri("/notes/_bulk_docs", ["notes", "notes-work"]), "/notes")
        self.assertEqual(classify_uri("/notesx/_bulk_docs", ["notes", "notes-work"]), "/")

    def test_rendered_regexp_matches_local_classification(self):
        """渲染进 Caddyfile 的正则与 classify_uri 的判定一致。"""
        text = render_caddy(self.TEMPLATE.read_text(encoding="utf-8"), self.NAMES)
        match = re.search(r'request>uri regexp "([^"]+)" "([^"]+)"', text)
        self.assertIsNotNone(match)
        pattern = re.compile(match.group(1))
        replacement = re.sub(r"\$\{(\d)\}", r"\\g<\1>", match.group(2))
        for uri in ("/notes", "/notes-work/_changes", "/a+b/doc", "/notes-old", "/ops-status/status.json", "/x"):
            with self.subTest(uri=uri):
                self.assertEqual(pattern.sub(replacement, uri), classify_uri(uri, self.NAMES))

    def test_log_regexp_shape(self):
        pattern, replacement = log_regexp(["notes"])
        self.assertEqual(replacement, "/${1}")
        self.assertIn("ops-status", pattern)


class PinnedImageTests(unittest.TestCase):
    """A2.1：开发模板保留占位 digest，check_pinned_images 必须逐条报出；正式部署一律拒绝。"""

    COMPOSE = Path(__file__).resolve().parents[1] / "docker" / "docker-compose.yml"

    def test_shipped_compose_uses_placeholders_and_loopback_only(self):
        text = self.COMPOSE.read_text(encoding="utf-8")
        self.assertEqual(check_pinned_images(text), ["couchdb:3.5.1@sha256:__PENDING_HOST_DIGEST__",
                                                     "couchdb:3.5.1@sha256:__PENDING_HOST_DIGEST__",
                                                     "caddy:2.10.2@sha256:__PENDING_HOST_DIGEST__"])
        self.assertIn('"127.0.0.1:5984:5984"', text)
        self.assertNotIn("docker.sock", text)
        self.assertNotIn("privileged", text)
        for service in ("couchdb:", "couchdb-init:", "caddy:"):
            self.assertIn(service, text)

    def test_pinned_reference_is_accepted(self):
        good = "    image: couchdb:3.5.1@sha256:" + "a" * 64 + "\n"
        self.assertEqual(check_pinned_images(good), [])

    def test_unpinned_or_placeholder_references_are_rejected(self):
        bad = ["image: couchdb:latest", "image: couchdb:3.5.1", "image: couchdb@sha256:" + "a" * 64,
               "image: couchdb:3.5.1@sha256:__PENDING_HOST_DIGEST__", "image: couchdb:3.5.1@sha256:abc",
               "image: couchdb:latest@sha256:" + "a" * 64]
        for line in bad:
            with self.subTest(line=line):
                self.assertEqual(check_pinned_images(line), [line.split(":", 1)[1].strip()])

    def test_env_example_has_placeholders_only(self):
        env = (self.COMPOSE.parents[0] / ".env.example").read_text(encoding="utf-8")
        for key in ("COUCHDB_USER=", "COUCHDB_PASSWORD=", "COUCHDB_DOMAIN=", "ACME_EMAIL=",
                    "DASHBOARD_USER=", "DASHBOARD_PASSWORD_HASH=", "VAULT_MAPPINGS=", "FEISHU_WEBHOOK="):
            self.assertIn(key, env)
        self.assertIn("__REPLACE_ME_ADMIN_PASSWORD__", env)
        self.assertIn("__REPLACE_ME_BCRYPT_HASH__", env)
        self.assertIn("单引号", env)
        self.assertIn("五库示例", env)


class CouchDbHealthcheckTests(unittest.TestCase):
    """P2-4C：healthcheck 必须核验预期管理员身份与 _admin 角色。

    判定逻辑从 docker/docker-compose.yml 提取后在本机用假 curl 替身执行，
    不启动容器、不连接真实 CouchDB；真实镜像内执行留待受控主机。
    """

    COMPOSE = Path(__file__).resolve().parents[1] / "docker" / "docker-compose.yml"
    ADMIN = "admin"
    PASSWORD = "__SYNTHETIC_ADMIN_PASSWORD__"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.record = self.tmp / "curl-args"
        fake = self.tmp / "bin" / "curl"
        fake.parent.mkdir(parents=True)
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$FAKE_RECORD"\n'
            'if [ "${FAKE_CURL_FAIL:-0}" = "1" ]; then exit 22; fi\n'
            'printf "%s" "$FAKE_BODY"\n',
            encoding="utf-8")
        fake.chmod(0o755)

    def script(self):
        text = self.COMPOSE.read_text(encoding="utf-8")
        block = text.split("test:\n", 1)[1].split("interval:", 1)[0]
        lines = block.splitlines()
        self.assertEqual(lines[0].strip(), "- CMD-SHELL")
        self.assertEqual(lines[1].strip(), "- |")
        body = textwrap.dedent("\n".join(lines[2:]))
        self.assertIn("$$", body, "Compose 插值必须转义为 $$")
        return body.replace("$$", "$")

    def run_check(self, body, *, curl_fail=False):
        env = dict(os.environ)
        env.update(PATH=f"{self.tmp / 'bin'}{os.pathsep}{env.get('PATH', '')}",
                   COUCHDB_USER=self.ADMIN, COUCHDB_PASSWORD=self.PASSWORD,
                   FAKE_BODY=body, FAKE_CURL_FAIL="1" if curl_fail else "0",
                   FAKE_RECORD=str(self.record))
        # 按容器实际命令用 /bin/sh 执行，避免 Bash 特性掩盖兼容性问题。
        return subprocess.run(["/bin/sh", "-c", self.script()], env=env, cwd=str(self.tmp),
                              capture_output=True, text=True)

    def test_admin_session_with_admin_role_passes(self):
        body = '{"ok":true,"userCtx":{"name":"admin","roles":["_admin"]},"info":{}}'
        done = self.run_check(body)
        self.assertEqual(done.returncode, 0, done.stderr)
        args = self.record.read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:5984/_session", args)
        self.assertIn(f"-u {self.ADMIN}:", args)

    def test_plain_member_session_with_http_success_is_rejected(self):
        body = '{"ok":true,"userCtx":{"name":"admin","roles":["member"]},"info":{}}'
        self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_wrong_user_name_is_rejected(self):
        body = '{"ok":true,"userCtx":{"name":"sync-notes","roles":["_admin"]},"info":{}}'
        self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_missing_or_broken_fields_are_rejected(self):
        for body in ('{"userCtx":{"name":"admin","roles":["_admin"]}}',      # 缺 ok
                     '{"ok":false,"userCtx":{"name":"admin","roles":["_admin"]}}',
                     '{"ok":true,"userCtx":{"name":"admin"}}',               # 缺 roles
                     '{"ok":true,"userCtx":{"name":"admin","roles":[]}}',
                     '{"ok":true,"name":"admin","roles":["_admin"]}',         # 没有 userCtx
                     "",
                     "not json"):
            with self.subTest(body=body):
                self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_truncated_response_is_rejected(self):
        """JSON 在 roles 数组闭合后被截断：括号不配平，必须判为失败。"""
        body = '{"ok":true,"userCtx":{"name":"admin","roles":["_admin"]}'
        self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_admin_role_in_another_object_is_rejected(self):
        """userCtx.roles 为空、其他数组含 _admin：字段不属于同一对象，必须判为失败。"""
        body = '{"ok":true,"userCtx":{"name":"admin","roles":[]},"admins":["_admin"]}'
        self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_top_level_name_and_roles_without_user_ctx_is_rejected(self):
        body = '{"ok":true,"name":"admin","roles":["_admin"],"info":{}}'
        self.assertNotEqual(self.run_check(body).returncode, 0)

    def test_curl_failure_is_rejected(self):
        body = '{"ok":true,"userCtx":{"name":"admin","roles":["_admin"]}}'
        self.assertNotEqual(self.run_check(body, curl_fail=True).returncode, 0)

    def test_script_uses_only_proven_tools_and_never_echoes_credentials(self):
        script = self.script()
        for forbidden in ("python", "jq", "wget", "nc ", "echo $", "set -x", "sed ", "awk ", "grep "):
            self.assertNotIn(forbidden, script)
        self.assertIn("curl", script)
        self.assertIn("_session", script)
        done = self.run_check('{"ok":true,"userCtx":{"name":"admin","roles":["_admin"]}}')
        self.assertNotIn(self.PASSWORD, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
