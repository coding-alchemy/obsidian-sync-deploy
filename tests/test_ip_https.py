"""任务 1：公网 IPv4 与 Caddy 证书配置（离线默认分派 + 模板渲染）。"""
import hashlib
import io
import ipaddress
import json
import re
import shutil
import sqlite3
import ssl
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import _safety
import ops_engine
from opslib import commands, deploy, hostio, monitor, state
from test_default_cli_flow import _run
from test_round4_gaps import _deploy, _repo_world

ROOT = Path(__file__).resolve().parents[1]
CADDY_TEMPLATE = ROOT / "docker" / "config" / "Caddyfile"
IP = "192.0.2.10"


def use_ip(test, ip=IP):
    world = _repo_world(test)
    p = world.envfile
    p.write_text(p.read_text(encoding="utf-8").replace(
        "COUCHDB_DOMAIN=example.test", "COUCHDB_DOMAIN=" + ip), encoding="utf-8")
    original = ipaddress.IPv4Address.is_global.fget
    flag = patch.object(ipaddress.IPv4Address, "is_global",
                        property(lambda addr: str(addr) == ip or original(addr)))
    flag.start()
    test.addCleanup(flag.stop)
    return world


def _set_domain(world, value):
    p = world.envfile
    text = re.sub(r"(?m)^COUCHDB_DOMAIN=.*$", "COUCHDB_DOMAIN=" + value,
                  p.read_text(encoding="utf-8"))
    p.write_text(text, encoding="utf-8")


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class EndpointTests(unittest.TestCase):
    def test_valid_domain_and_public_ipv4(self):
        self.assertEqual(deploy.endpoint_kind("sync.example.com"), "domain")
        self.assertEqual(deploy.endpoint_kind("example.test"), "domain")
        self.assertEqual(deploy.endpoint_kind("8.8.8.8"), "ipv4")
        self.assertEqual(deploy.endpoint_kind("1.1.1.1"), "ipv4")

    def test_documentation_ip_only_public_inside_temporary_patch(self):
        with self.assertRaises(ValueError):
            deploy.endpoint_kind(IP)
        original = ipaddress.IPv4Address.is_global.fget
        with patch.object(ipaddress.IPv4Address, "is_global",
                          property(lambda self: True)):
            self.assertEqual(deploy.endpoint_kind(IP), "ipv4")
        self.assertIs(ipaddress.IPv4Address.is_global.fget, original)
        with self.assertRaises(ValueError):
            deploy.endpoint_kind(IP)

    def test_invalid_values_raise_value_error(self):
        for value in (
            "example.invalid", "SYNC.EXAMPLE.INVALID", "::1", "2001:4860:4860::8888",
            "::ffff:8.8.8.8", "127.0.0.1", "10.0.0.1", "192.168.1.10", "172.16.0.1",
            "172.31.255.255", "100.64.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0",
            "255.255.255.255", "192.0.2.10", "192.0.2.01", "1.2.3.999", "8.8.8.8:443",
            "https://8.8.8.8", "http://8.8.8.8/", "8.8.8.8/", " 8.8.8.8", "8.8.8.8 ",
            "sync.example.com ", "https://example.test", "example.test:443",
            "example.test/a", "", "   ", None, 134744072, True, b"8.8.8.8",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    deploy.endpoint_kind(value)


class IpCaddyTests(unittest.TestCase):
    NAMES = ["notes", "notes-work"]

    def setUp(self):
        self.template = CADDY_TEMPLATE.read_text(encoding="utf-8")

    def test_template_has_ip_markers_and_base_directives(self):
        self.assertEqual(self.template.count("\t# <IP_SNI>\n"), 1)
        self.assertEqual(self.template.count("\t# <IP_TLS>\n"), 1)
        self.assertIn("\temail {$ACME_EMAIL}\n\t# <IP_SNI>\n", self.template)
        self.assertIn("{$COUCHDB_DOMAIN} {\n\t# <IP_TLS>\n", self.template)
        self.assertEqual(self.template.count("<VAULT_ALT>"), 1)
        self.assertIn("basic_auth", self.template)
        self.assertIn("couchdb:5984", self.template)

    def test_ip_render_inserts_sni_shortlived_http_challenge_and_preserves_base(self):
        rendered = deploy.render_caddy(self.template, self.NAMES, address="8.8.8.8")
        self.assertRegex(rendered, r"(?m)^\tdefault_sni 8\.8\.8\.8$")
        self.assertNotRegex(rendered, r"(?m)^\s*#\s*default_sni")
        self.assertIn("profile shortlived", rendered)
        self.assertIn("issuer acme", rendered)
        self.assertIn("disable_tlsalpn_challenge", rendered)
        self.assertNotIn("disable_http_challenge", rendered)
        self.assertNotIn("acme-staging", rendered)
        for residue in ("<IP_SNI>", "<IP_TLS>", "<IP_", "<VAULT_ALT>"):
            self.assertNotIn(residue, rendered)
        for kept in ("request>uri delete", "request>headers delete", "resp_headers delete",
                     "request>remote_ip delete", "couchdb:5984", "basic_auth",
                     "handle /ops-status/*"):
            self.assertIn(kept, rendered)
        self.assertIn("notes", rendered)
        self.assertIn(re.escape("notes-work"), rendered)

    def test_ip_render_with_documentation_ip_under_patch(self):
        with patch.object(ipaddress.IPv4Address, "is_global", property(lambda self: True)):
            rendered = deploy.render_caddy(self.template, ["notes"], address=IP)
        self.assertRegex(rendered, r"(?m)^\tdefault_sni " + re.escape(IP) + r"$")

    def test_domain_and_none_render_strip_ip_markers_and_match_legacy(self):
        legacy_template = self.template.replace("\t# <IP_SNI>\n", "").replace("\t# <IP_TLS>\n", "")
        ordered = sorted(self.NAMES, key=lambda n: (-len(n), n))
        expected = legacy_template.replace("<VAULT_ALT>", "|".join(re.escape(n) for n in ordered))
        for rendered in (
            deploy.render_caddy(self.template, self.NAMES, address="sync.example.com"),
            deploy.render_caddy(self.template, self.NAMES),
        ):
            self.assertEqual(rendered, expected)
            self.assertNotIn("default_sni", rendered)
            self.assertNotIn("profile shortlived", rendered)
            for residue in ("<IP_SNI>", "<IP_TLS>", "<IP_", "<VAULT_ALT>"):
                self.assertNotIn(residue, rendered)

    def test_ip_render_rejects_missing_or_duplicate_ip_markers(self):
        variants = (
            self.template.replace("\t# <IP_SNI>\n", ""),
            self.template.replace("\t# <IP_TLS>\n", ""),
            self.template.replace("\t# <IP_SNI>", "\t# <IP_SNI>\n\t# <IP_SNI>"),
            self.template.replace("\t# <IP_TLS>", "\t# <IP_TLS>\n\t# <IP_TLS>"),
            self.template.replace("\t# <IP_SNI>", "<IP_SNI>"),
            self.template.replace("\t# <IP_TLS>", "# <IP_TLS> extra <IP_TLS>"),
        )
        for template in variants:
            with self.subTest(template=template[:60]):
                with self.assertRaises(ValueError):
                    deploy.render_caddy(template, self.NAMES, address="8.8.8.8")

    def test_render_rejects_invalid_address(self):
        for address in ("10.0.0.1", "100.64.0.1", IP, "8.8.8.8:443", "example.invalid", ""):
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    deploy.render_caddy(self.template, self.NAMES, address=address)


class IpDeployTests(unittest.TestCase):
    def test_ip_deploy_first_success_and_idempotent_rerun(self):
        w = use_ip(self)
        code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 0, out)
        rendered_path = w.host.caddy_rendered
        self.assertTrue(rendered_path.is_file())
        text = rendered_path.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^\tdefault_sni " + re.escape(IP) + r"$")
        self.assertIn("profile shortlived", text)
        self.assertIn("disable_tlsalpn_challenge", text)
        self.assertNotIn("<IP_", text)
        self.assertNotIn("<VAULT_ALT>", text)
        digest = _sha256(rendered_path)

        w.host.calls.clear()
        code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 0, out)
        self.assertEqual(_sha256(rendered_path), digest)
        self.assertFalse(any(c[0] == "compose" and "--force-recreate" in c[1]
                             for c in w.host.calls))
        caddy_ups = [c for c in w.host.calls if c[0] == "compose" and "caddy" in c[1]
                     and "up" in c[1]]
        self.assertEqual(caddy_ups, [("compose", ("up", "-d", "--no-deps", "caddy"))])

    def test_domain_to_ip_to_domain_switch(self):
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        text = w.host.caddy_rendered.read_text(encoding="utf-8")
        self.assertNotIn("default_sni", text)
        self.assertNotIn("profile shortlived", text)
        self.assertNotIn("<IP_", text)
        self.assertEqual(w.host.get("COUCHDB_DOMAIN"), "example.test")

        _set_domain(w, IP)
        original = ipaddress.IPv4Address.is_global.fget
        with patch.object(ipaddress.IPv4Address, "is_global",
                          property(lambda addr: str(addr) == IP or original(addr))):
            w.host.calls.clear()
            self.assertEqual(_run(w, ["deploy"], euid=0, sudo_user="operator")[0], 0)
            ip_text = w.host.caddy_rendered.read_text(encoding="utf-8")
            self.assertIn("default_sni " + IP, ip_text)
            self.assertIn("profile shortlived", ip_text)
            self.assertNotIn("<IP_", ip_text)

        with self.assertRaises(ValueError):
            deploy.endpoint_kind(IP)
        _set_domain(w, "example.test")
        w.host.calls.clear()
        code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 0, out)
        back = w.host.caddy_rendered.read_text(encoding="utf-8")
        self.assertNotIn("default_sni", back)
        self.assertNotIn("profile shortlived", back)
        self.assertNotIn("<IP_", back)
        self.assertNotIn("<VAULT_ALT>", back)
        self.assertIn("{$COUCHDB_DOMAIN}", back)
        self.assertEqual(w.host.get("COUCHDB_DOMAIN"), "example.test")
        self.assertEqual(hostio.parse_env_text(w.envfile.read_text(encoding="utf-8"))["COUCHDB_DOMAIN"],
                         "example.test")
        self.assertTrue(any(c[0] == "compose" and "--force-recreate" in c[1]
                            and "caddy" in c[1] for c in w.host.calls))

    def test_invalid_addresses_rejected_without_side_effects(self):
        for bad in ("10.1.2.3", "100.64.0.1", IP, "8.8.8.8:443", "example.invalid",
                    "https://8.8.8.8", "8.8.8.8/"):
            with self.subTest(bad=bad):
                w = _repo_world(self)
                _set_domain(w, bad)
                code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
                self.assertEqual(code, 3, out)
                self.assertEqual(w.host.calls, [])
                self.assertFalse((w.state_dir / "ops.db").exists())
                self.assertFalse(w.host.caddy_rendered.exists())

    def test_invalid_email_rejected_separately_from_address(self):
        w = _repo_world(self)
        _set_domain(w, "sync.example.com")
        p = w.envfile
        p.write_text(p.read_text(encoding="utf-8").replace(
            "ACME_EMAIL=ops@example.test", "ACME_EMAIL=ops@example.invalid"), encoding="utf-8")
        code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 3, out)
        self.assertIn("ACME_EMAIL 无效", out)
        self.assertNotIn("同步地址无效", out)
        self.assertEqual(w.host.calls, [])

    def test_missing_ip_marker_template_rejected_before_business_side_effects(self):
        w = use_ip(self)
        template = w.host.caddy_template.read_text(encoding="utf-8")
        w.host.caddy_template.write_text(
            template.replace("\t# <IP_TLS>\n", ""), encoding="utf-8")
        code, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 3, out)
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())
        self.assertFalse(w.host.caddy_rendered.exists())


class HostComposeEnvTests(unittest.TestCase):
    def test_compose_env_omits_couchdb_domain_so_env_file_wins(self):
        w = _repo_world(self)
        host = hostio.Host({"DEPLOY_ENV_FILE": str(w.envfile)})
        captured = {}

        def fake_run(argv, timeout=60, cwd=None, env=None, **kwargs):
            captured["argv"] = list(argv)
            captured["env"] = dict(env or {})
            return hostio.CommandResult(0, "", "")

        with patch.dict("os.environ", {"COUCHDB_DOMAIN": "evil.example.com"}, clear=False):
            with patch.object(host, "run", fake_run):
                result = host.compose("config")
        self.assertTrue(result.ok)
        self.assertNotIn("COUCHDB_DOMAIN", captured["env"])
        self.assertIn("--env-file", captured["argv"])
        self.assertIn(str(w.envfile), captured["argv"])
        self.assertEqual(host.get("COUCHDB_DOMAIN"), "example.test")


class CertificateSampleTests(unittest.TestCase):
    def test_tls_identity_and_hours(self):
        with patch.object(hostio.socket, "create_connection") as connect, \
                patch.object(hostio.ssl, "create_default_context") as create, \
                patch.object(hostio.time, "time", return_value=0):
            ctx = create.return_value
            wrap = ctx.wrap_socket
            tls = wrap.return_value
            tls.getpeercert.return_value = {"notAfter": "Jan  2 23:59:59 1970 GMT"}
            host = hostio.Host({})

            self.assertEqual(host.cert_hours_left(IP), 47)
            connect.assert_called_once_with(("127.0.0.1", 443), timeout=5)
            self.assertEqual(wrap.call_args.kwargs.get("server_hostname"), IP)
            self.assertIs(wrap.call_args.args[0], connect.return_value)
            create.assert_called_once_with()
            self.assertIsNot(ctx.check_hostname, False)
            self.assertIsNot(ctx.verify_mode, ssl.CERT_NONE)
            self.assertTrue(tls.close.called)

            domain = "sync.example.com"
            self.assertEqual(host.cert_days_left(domain), 1)
            self.assertEqual(wrap.call_args.kwargs.get("server_hostname"), domain)
            self.assertEqual(create.call_count, 2)
            self.assertIsNot(create.return_value.check_hostname, False)
            self.assertIsNot(create.return_value.verify_mode, ssl.CERT_NONE)

            wrap.side_effect = ssl.SSLCertVerificationError("IP mismatch")
            self.assertIsNone(host.cert_hours_left(IP))
            self.assertIsNone(host.cert_days_left(domain))

            wrap.side_effect = None
            connect.side_effect = OSError("connection refused")
            self.assertIsNone(host.cert_hours_left(IP))
            self.assertIsNone(host.cert_days_left(domain))

            connect.side_effect = None
            for bad_cert in ({}, {"notAfter": "not-a-tls-timestamp"}, None):
                with self.subTest(cert=bad_cert):
                    tls.getpeercert.return_value = bad_cert
                    self.assertIsNone(host.cert_hours_left(IP))
                    self.assertIsNone(host.cert_days_left(domain))

            # 已过期证书返回负的小时数而非 None。
            tls.getpeercert.return_value = {"notAfter": "Jan  2 23:59:59 1970 GMT"}
            with patch.object(hostio.time, "time", return_value=172799 + 7200):
                self.assertEqual(host.cert_hours_left(IP), -2)

    def test_current_sample(self):
        w = use_ip(self)
        self.assertEqual(_deploy(w)[0], 0)
        self.assertEqual(w.host.get("COUCHDB_DOMAIN"), IP)

        for hours in (47, None):
            with self.subTest(hours=hours):
                w.host.clock += 300
                w.host.cert_hours_left = lambda domain: hours
                code, out = _run(w, ["collect"], isatty=False)
                self.assertEqual(code, 0, out)

                snap = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
                cli_json = json.loads(_run(w, ["status", "--json"])[1])
                self.assertEqual(snap, cli_json)
                self.assertEqual(snap["host"]["cert_mode"], "ipv4")
                self.assertEqual(snap["host"]["cert_hours_left"], hours)
                self.assertIsNone(snap["host"]["cert_days_left"])
                self.assertEqual(snap["host"]["sampled_at"], w.host.clock)

                html_text = (w.dashboard / "index.html").read_text(encoding="utf-8")
                self.assertIn("证书剩余小时", html_text)
                self.assertNotIn("证书剩余天数", html_text)
                expected_dd = "47" if hours == 47 else "未知"
                self.assertIn(f"<dt>证书剩余小时</dt><dd>{expected_dd}</dd>", html_text)

                with closing(state.open_state(w.host.state_db_path)) as db:
                    kv_ctx = json.loads(state.get_kv(db, "collect_recovery", "{}"))
                    self.assertEqual(kv_ctx.get("cert_mode"), "ipv4")
                    self.assertEqual(kv_ctx.get("cert_hours_left"), hours)
                    self.assertEqual(kv_ctx.get("sampled_at"), w.host.clock)

                    refreshed = monitor.refresh_status(db, w.host.clock + 30)
                    self.assertEqual(refreshed["host"]["cert_mode"], "ipv4")
                    self.assertEqual(refreshed["host"]["cert_hours_left"], hours)
                    self.assertEqual(refreshed["host"]["sampled_at"], w.host.clock)

    def test_domain_mode_and_legacy_samples(self):
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        self.assertEqual(w.host.get("COUCHDB_DOMAIN"), "example.test")

        seen_domains = []

        def fake_days(domain):
            seen_domains.append(domain)
            return 30

        def forbidden_hours(domain):
            raise AssertionError("domain mode must not call cert_hours_left")

        w.host.cert_days_left = fake_days
        w.host.cert_hours_left = forbidden_hours
        w.host.clock += 300
        code, out = _run(w, ["collect"], isatty=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(seen_domains, ["example.test"])

        snap = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(snap, json.loads(_run(w, ["status", "--json"])[1]))
        self.assertEqual(snap["host"]["cert_mode"], "domain")
        self.assertIsNone(snap["host"]["cert_hours_left"])
        self.assertEqual(snap["host"]["cert_days_left"], 30)
        self.assertEqual(snap["host"]["sampled_at"], w.host.clock)

        html_text = (w.dashboard / "index.html").read_text(encoding="utf-8")
        self.assertIn("证书剩余天数", html_text)
        self.assertNotIn("证书剩余小时", html_text)
        self.assertIn("<dt>证书剩余天数</dt><dd>30</dd>", html_text)

        # 关闭并重新打开 SQLite 后，域名模式新字段仍能从同一采样快照恢复。
        with closing(state.open_state(w.host.state_db_path)) as db:
            refreshed = monitor.refresh_status(db, w.host.clock + 30)
            self.assertEqual(refreshed["host"]["cert_mode"], "domain")
            self.assertIsNone(refreshed["host"]["cert_hours_left"])
            self.assertEqual(refreshed["host"]["cert_days_left"], 30)
            self.assertEqual(refreshed["host"]["sampled_at"], w.host.clock)

        # 旧版 collect_recovery（无 cert_mode/cert_hours_left）：显示天数、新字段为 None。
        legacy_ctx = {"sampled_at": w.host.clock, "residual": None, "outcome": None}
        with closing(state.open_state(w.host.state_db_path)) as db:
            with db:
                state.set_kv(db, "collect_recovery", json.dumps(legacy_ctx), w.host.clock)
        with closing(state.open_state(w.host.state_db_path)) as db:
            status = monitor.refresh_status(db, w.host.clock + 10)
            self.assertIsNone(status["host"]["cert_mode"])
            self.assertIsNone(status["host"]["cert_hours_left"])
            self.assertEqual(status["host"]["cert_days_left"], 30)
            self.assertEqual(status["host"]["sampled_at"], w.host.clock)

        # 与当前 host 样本 sampled_at 不匹配的上下文不得串入 cert_mode/hours。
        stale_ctx = {"sampled_at": w.host.clock - 300, "cert_mode": "ipv4",
                     "cert_hours_left": 5}
        with closing(state.open_state(w.host.state_db_path)) as db:
            with db:
                state.set_kv(db, "collect_recovery", json.dumps(stale_ctx),
                             w.host.clock - 300)
        with closing(state.open_state(w.host.state_db_path)) as db:
            status = monitor.build_status(db, w.host.clock + 10)
            self.assertIsNone(status["host"]["cert_mode"])
            self.assertIsNone(status["host"]["cert_hours_left"])

        # 全新空状态库（无 host_samples 行）不抛 KeyError。
        with closing(state.open_state(w.state_dir / "empty-ops.db")) as db:
            empty = monitor.refresh_status(db, w.host.clock + 10)
            self.assertIsNone(empty["host"].get("cert_mode"))
        self.assertIsNone(empty["host"].get("cert_hours_left"))


def approve(name):
    return [name, "--confirm-action", name, "--confirm-scope", "caddy-only"]


class CertificateQueryTests(unittest.TestCase):
    def test_snapshot_only(self):
        w = _repo_world(self)
        w.envfile.unlink()
        w.host.values = lambda: self.fail("L1 不得读配置")
        rc, text = _run(w, ["cert-status"], sudo_user="ops-probe")
        self.assertEqual(rc, 0)
        self.assertIsNone(json.loads(text)["sampled_at"])
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

    def test_diagnose(self):
        w = use_ip(self)
        w.host.cert_hours_left = lambda domain: 72
        check = approve("cert-check")
        self.assertEqual(_run(w, check, sudo_user="ops-probe")[0], 4)
        self.assertEqual(_run(w, check, sudo_user="ops-agent")[0], 4)
        self.assertEqual(_run(w, ["--agent"] + check, sudo_user="ops-agent")[0], 0)
        self.assertEqual(_run(w, ["cert-check"])[0], 2)
        self.assertEqual(_run(w, check)[0], 0)
        w.host.probe["/ops-status/"] = 200
        self.assertEqual(_run(w, check)[0], 3)
        self.assertFalse(w.host.calls)

    def test_snapshot_published_fields_strict_args_and_missing(self):
        w = _repo_world(self)
        w.host.values = lambda: self.fail("L1 不得读配置")
        status_path = w.dashboard / "status.json"
        payload = {
            "sampled_at": 999999,  # 顶层时间不得替代 host 内原始采样时间
            "host": {
                "sampled_at": 12345,
                "caddy_up": 1,
                "cert_mode": "ipv4",
                "cert_hours_left": 47,
                "cert_days_left": None,
                "couchdb_up": 1,
                "secret_field": "HOST-SECRET",
            },
            "token": "TOP-SECRET",
            "vaults": {"notes": {"secret": "VAULT-SECRET"}},
        }
        status_path.write_text(json.dumps(payload), encoding="utf-8")
        keys = {"sampled_at", "caddy_up", "cert_mode", "cert_days_left", "cert_hours_left"}

        rc, text = _run(w, ["cert-status"], sudo_user="ops-probe")
        self.assertEqual(rc, 0, text)
        data = json.loads(text)
        self.assertEqual(set(data), keys)
        self.assertEqual(data, {
            "sampled_at": 12345,
            "caddy_up": 1,
            "cert_mode": "ipv4",
            "cert_hours_left": 47,
            "cert_days_left": None,
        })
        for leaked in ("TOP-SECRET", "HOST-SECRET", "VAULT-SECRET", "secret_field", "token"):
            self.assertNotIn(leaked, text)
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

        status_path.unlink()
        rc, text = _run(w, ["cert-status"], sudo_user="ops-probe")
        self.assertEqual(rc, 0, text)
        data = json.loads(text)
        self.assertEqual(set(data), keys)
        self.assertTrue(all(value is None for value in data.values()))

        for extra in (["--json"], ["unexpected"], ["--confirm-action", "cert-status"]):
            with self.subTest(extra=extra):
                with redirect_stderr(io.StringIO()):
                    rc, _ = _run(w, ["cert-status"] + extra, sudo_user="ops-probe")
                self.assertEqual(rc, 2)
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

    def test_confirm_boundaries(self):
        w = use_ip(self)
        w.host.cert_hours_left = lambda domain: 72
        check = approve("cert-check")
        bad_argvs = [
            ["cert-check", "--confirm-action", "cert-recover", "--confirm-scope", "caddy-only"],
            ["cert-check", "--confirm-action", "cert-check", "--confirm-scope", "all-services"],
            ["cert-check", "--confirm-action", "cert-check", "--confirm-scope", "couchdb-only"],
            ["cert-check", "--confirm-action", "cert-check"],
            ["cert-check", "--confirm-scope", "caddy-only"],
            ["cert-check", "--confirm-action", "cert-check",
             "--confirm-action", "cert-check", "--confirm-scope", "caddy-only"],
            ["cert-check", "--confirm-action", "cert-check",
             "--confirm-scope", "caddy-only", "--confirm-scope", "caddy-only"],
            ["cert-check", "--json"],
            ["cert-check", "extra"],
        ]
        for argv in bad_argvs:
            for isatty in (True, False):
                with self.subTest(argv=argv, isatty=isatty):
                    with redirect_stderr(io.StringIO()):
                        rc, _ = _run(w, argv, isatty=isatty)
                    self.assertEqual(rc, 2)

        # ops-probe 仅可 L1：即使带正确确认或 --agent 也返回 4。
        self.assertEqual(_run(w, check, sudo_user="ops-probe")[0], 4)
        self.assertEqual(_run(w, check, sudo_user="ops-probe", isatty=False)[0], 4)
        self.assertEqual(_run(w, ["--agent"] + check, sudo_user="ops-probe")[0], 4)
        self.assertEqual(_run(w, ["--agent"] + check, sudo_user="ops-probe", isatty=False)[0], 4)
        # --agent 仅属于 ops-agent 包装器路径。
        self.assertEqual(_run(w, ["--agent"] + check)[0], 4)
        self.assertEqual(_run(w, ["--agent"] + check, sudo_user="operator")[0], 4)
        # sudo 管理员非交互一律拒绝（4）。
        self.assertEqual(_run(w, check, sudo_user="operator", isatty=False)[0], 4)
        # 普通用户（无 sudo 来源）非交互也必须给当次确认参数。
        self.assertEqual(_run(w, ["cert-check"], isatty=False)[0], 2)
        self.assertEqual(_run(w, check, isatty=False)[0], 0)
        # ops-agent 经包装器调用 L2 同样必须显式确认。
        self.assertEqual(_run(w, ["--agent", "cert-check"], sudo_user="ops-agent")[0], 2)
        self.assertEqual(_run(w, ["--agent"] + check, sudo_user="ops-agent")[0], 0)

        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

    def test_result_categories_ipv4_and_zero_side_effects(self):
        w = use_ip(self)
        box = {"hours": 72}
        w.host.cert_hours_left = lambda domain: box["hours"]
        check = approve("cert-check")

        rc, out = _run(w, check)
        self.assertEqual(rc, 0, out)
        self.assertIn("ok", out)
        self.assertIn("72", out)

        # hours == 0 尚未过期（仅 hours < 0 判 tls_unavailable）。
        box["hours"] = 0
        rc, out = _run(w, check)
        self.assertEqual(rc, 0, out)
        self.assertIn("ok", out)

        w.host.services["caddy"] = "exited"
        w.host.cert_hours_left = lambda domain: self.fail("caddy 非 running 不应探测证书")
        rc, out = _run(w, check)
        self.assertEqual(rc, 3, out)
        self.assertIn("exited", out)

        w.host.services["caddy"] = "running"
        w.host.cert_hours_left = lambda domain: box["hours"]
        for state_value in ("unknown", None, "created", "restarting"):
            with self.subTest(container_state=state_value):
                with patch.object(w.host, "container_state", return_value=state_value):
                    rc, out = _run(w, check)
                self.assertEqual(rc, 3, out)
                self.assertIn("unknown", out)

        for bad_hours in (None, -1, -48):
            with self.subTest(hours=bad_hours):
                box["hours"] = bad_hours
                rc, out = _run(w, check)
                self.assertEqual(rc, 3, out)
                self.assertIn("tls_unavailable", out)
        box["hours"] = 72

        for status_code in (200, 403, 500):
            with self.subTest(probe_status=status_code):
                w.host.probe["/ops-status/"] = status_code
                rc, out = _run(w, check)
                self.assertEqual(rc, 3, out)
                self.assertIn("unexpected_http", out)

        # 只读探测：从不调用 compose/run/couch，也不重启或触碰 CouchDB。
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

    def test_result_categories_domain_mode(self):
        w = _repo_world(self)
        w.host.cert_hours_left = lambda domain: 120
        w.host.cert_days_left = lambda domain: self.fail("cert-check 不依赖 cert_days_left")
        check = approve("cert-check")

        rc, out = _run(w, check)
        self.assertEqual(rc, 0, out)
        self.assertIn("ok", out)
        self.assertIn("120", out)

        w.host.probe["/ops-status/"] = 200
        rc, out = _run(w, check)
        self.assertEqual(rc, 3, out)
        self.assertIn("unexpected_http", out)
        self.assertEqual(w.host.calls, [])
        self.assertFalse((w.state_dir / "ops.db").exists())

    def test_config_errors_sanitized_and_zero_couchdb(self):
        for scenario in ("loose_env_mode", "missing_env", "invalid_domain", "private_ip"):
            with self.subTest(scenario=scenario):
                w = use_ip(self)
                w.host.cert_hours_left = lambda domain: self.fail("配置非法时不应探测证书")
                if scenario == "loose_env_mode":
                    w.envfile.chmod(0o644)
                elif scenario == "missing_env":
                    w.envfile.unlink()
                elif scenario == "invalid_domain":
                    _set_domain(w, "example.invalid")
                elif scenario == "private_ip":
                    _set_domain(w, "10.0.0.1")
                rc, out = _run(w, approve("cert-check"))
                if scenario == "missing_env":
                    # .env 缺失先被 L2 trusted_layout_problem 布局门禁拒绝（4，未进 handler）。
                    self.assertEqual(rc, 4, out)
                    self.assertIn("拒绝：", out)
                else:
                    self.assertEqual(rc, 3, out)
                    self.assertIn("无法核验站点配置或容器", out)
                for leaked in ("192.0.2.10", "example.invalid", "10.0.0.1", "Traceback",
                               "同步地址无效", "需要公网 IPv4", "凭据文件"):
                    self.assertNotIn(leaked, out)
                self.assertEqual(w.host.calls, [])
                self.assertFalse(any(c[0] in ("compose", "run", "couch", "member")
                                     for c in w.host.calls))
                self.assertFalse((w.state_dir / "ops.db").exists())

    def test_level_sudoers_and_registry_wiring(self):
        self.assertIn("cert-status", ops_engine.L1)
        self.assertIn("cert-status", ops_engine.SUDOERS_L1)
        self.assertEqual(ops_engine.LEVELS.get("cert-status"), "L1")
        self.assertIn("cert-check", ops_engine.L2)
        self.assertIn("cert-check", getattr(ops_engine, "CERT_ACTIONS", ()))
        self.assertEqual(ops_engine.LEVELS.get("cert-check"), "L2")
        self.assertNotIn("cert-check", ops_engine.L1)
        self.assertNotIn("cert-status", ops_engine.L2)
        self.assertIsNotNone(getattr(ops_engine, "handle_cert_status", None))
        self.assertIs(ops_engine.HANDLERS.get("cert-status"),
                      getattr(ops_engine, "handle_cert_status", None))
        self.assertIsNotNone(getattr(commands, "handle_cert_check", None))
        self.assertIs(ops_engine.HANDLERS.get("cert-check"),
                      getattr(commands, "handle_cert_check", None))

        text = ops_engine.render_sudoers(str(ROOT))
        self.assertEqual(text.count(f"{ROOT}/scripts/ops.sh cert-status"), 1)
        self.assertNotIn("cert-status*", text)
        self.assertNotIn("ops.sh cert-check", text)
        self.assertNotIn("*", text)

        w = _repo_world(self)
        self.assertEqual(_run(w, ["cert-status"], sudo_user="ops-agent")[0], 4)
        self.assertEqual(_run(w, ["--agent", "cert-status"], sudo_user="ops-agent")[0], 0)
        self.assertEqual(w.host.calls, [])


class CertificateAlertTests(unittest.TestCase):
    """任务 3：证书告警与恢复通知（IPv4 小时双阈值 + 严重级保持/升级 + 域名兼容）。"""

    @staticmethod
    def _cert_item(status):
        items = [item for item in status["alerts"]
                 if item["rule_id"] == "cert_expiring_14d"]
        if len(items) != 1:
            raise AssertionError("expected exactly one cert_expiring_14d alert, got %r" % (items,))
        return items[0]

    @staticmethod
    def _cert_texts(w):
        return [event["content"]["text"] for event in w.feishu_calls
                if "cert_expiring_14d" in event["content"]["text"]]

    @staticmethod
    def _cert_row(w):
        with closing(state.open_state(w.host.state_db_path)) as db:
            return db.execute(
                "SELECT is_active, is_firing, severity, last_alert_at,"
                " last_notified_at, last_summary FROM alert_states"
                " WHERE alert_key='cert_expiring_14d|cert'").fetchone()

    def _eval_cert(self, host, stop_mode="none", active=False):
        snapshot = {
            "host": host,
            "maintenance": {"stop_mode": stop_mode},
            "active_alerts": ({"cert_expiring_14d|cert": True} if active else {}),
        }
        return self._cert_item({"alerts": monitor.evaluate(snapshot, 1700000000)})

    def test_threshold_boundaries(self):
        rule = monitor.RULE_BY_ID["cert_expiring_14d"]
        self.assertEqual(rule["severity"], "WARNING")
        self.assertEqual(rule["threshold"], 14)
        self.assertEqual(rule["target"], "cert")
        self.assertEqual(rule["trigger"], "域名 <14 天，IPv4 <48 小时预警、<24 小时严重")
        self.assertEqual(rule["recover"], "同模式有效样本恢复到预警线及以上")
        self.assertEqual(len([r for r in monitor.RULES if r["target"] == "cert"]), 1)

        # IPv4 模式：只按剩余小时判定（decoy cert_days_left 必须被忽略）。
        ip_cases = [
            (160, 1, "healthy", "WARNING"),   # 新签发 160 小时不立即误告警
            (48, 1, "healthy", "WARNING"),    # 48 < 48 为 False
            (47, 90, "firing", "WARNING"),    # <48 小时预警，即便 days=90 也按小时
            (24, 90, "firing", "WARNING"),    # 24 < 24 为 False，仍 WARNING
            (23, 90, "firing", "CRITICAL"),   # <24 小时 CRITICAL
            (0, 90, "firing", "CRITICAL"),    # 到期不误判为恢复
            (-3, 90, "firing", "CRITICAL"),   # 已过期负数仍为 CRITICAL firing
            (None, 30, "unknown", "WARNING"), # 缺小时样本不按 decoy days 告警/恢复
        ]
        for hours, decoy_days, expected_state, expected_sev in ip_cases:
            with self.subTest(mode="ipv4", hours=hours):
                item = self._eval_cert({"cert_mode": "ipv4",
                                        "cert_hours_left": hours,
                                        "cert_days_left": decoy_days})
                self.assertEqual(item["state"], expected_state)
                self.assertEqual(item["severity"], expected_sev)
                self.assertEqual(item["target"], "cert")

        missing = self._eval_cert({"cert_mode": "ipv4", "cert_hours_left": None},
                                  active=True)
        self.assertEqual(missing["state"], "unknown")
        self.assertEqual(missing.get("continuity"), "awaiting_evidence")

        # 域名模式（显式 domain 与缺省 cert_mode）：只按天数 <14 判定。
        for mode in ("domain", None):
            base = {"cert_hours_left": 5}  # decoy hours 在域名模式下必须忽略
            if mode is not None:
                base["cert_mode"] = mode
            for days, expected in ((13, "firing"), (14, "healthy"), (None, "unknown")):
                with self.subTest(mode=mode, days=days):
                    host = dict(base, cert_days_left=days)
                    item = self._eval_cert(host)
                    self.assertEqual(item["state"], expected)
                    self.assertEqual(item["severity"], "WARNING")
            active_item = self._eval_cert(dict(base, cert_days_left=13), active=True)
            self.assertEqual(active_item["state"], "firing")
            unknown_active = self._eval_cert(dict(base, cert_days_left=None), active=True)
            self.assertEqual(unknown_active.get("continuity"), "awaiting_evidence")

        # manual_stop_all 下 IPv4 与域名告警均抑制。
        for host in ({"cert_mode": "ipv4", "cert_hours_left": 47},
                     {"cert_mode": "ipv4", "cert_hours_left": 23},
                     {"cert_mode": "domain", "cert_days_left": 13}):
            item = self._eval_cert(host, stop_mode="manual_stop_all")
            self.assertEqual(item["state"], "suppressed")

        # 真实默认分派 collect 覆盖 IP 端到端阈值链路（含 160 小时不误报、24 小时不误升级）。
        w = use_ip(self)
        w.disk_free_gib = 40
        self.assertEqual(_deploy(w)[0], 0)
        value = {"hours": 160}
        w.host.cert_hours_left = lambda domain: value["hours"]
        for hours, state_expected, sev_expected, sent_count in (
                (160, "healthy", "WARNING", 0),
                (48, "healthy", "WARNING", 0),
                (47, "firing", "WARNING", 1),
                (24, "firing", "WARNING", 1)):
            value["hours"] = hours
            w.host.clock += 300
            code, out = _run(w, ["collect"], isatty=False, internal=True)
            self.assertEqual(code, 0, out)
            snap = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
            item = self._cert_item(snap)
            self.assertEqual(item["state"], state_expected)
            self.assertEqual(item["severity"], sev_expected)
            self.assertEqual(len(self._cert_texts(w)), sent_count)
        self.assertIn("WARNING", self._cert_texts(w)[0])

    def test_ip_cert_transition(self):
        w = use_ip(self)
        w.disk_free_gib = 40
        self.assertEqual(_deploy(w)[0], 0)
        domain = w.host.get("COUCHDB_DOMAIN")
        self.assertEqual(deploy.endpoint_kind(domain), "ipv4")
        self.assertEqual(w.host.now(), w.host.clock)

        sequence = (160, 48, 47, 24, 23, None, 22, 160, 159)
        expected_states = ("healthy", "healthy", "firing", "firing", "firing",
                           "unknown", "firing", "healthy", "healthy")
        for index, (hours, expected) in enumerate(zip(sequence, expected_states)):
            w.host.cert_hours_left = lambda name, value=hours: value
            w.host.clock += 300
            self.assertEqual(w.host.now(), w.host.clock)
            code, out = _run(w, ["collect"], isatty=False, internal=True)
            self.assertEqual(code, 0, out)

            snap = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
            item = self._cert_item(snap)
            self.assertEqual(item["state"], expected, "hours=%r" % hours)
            if expected == "firing":
                self.assertEqual(item["severity"],
                                 "CRITICAL" if hours < 24 else "WARNING")
            if hours is None:
                self.assertEqual(item["continuity"], "awaiting_evidence")
                # 同时核对从数据库重新构建的快照，不依赖未持久化内存态。
                with closing(state.open_state(w.host.state_db_path)) as db:
                    built = monitor.build_status(db, w.host.now())
                built_item = self._cert_item(built)
                self.assertEqual(built_item["state"], "unknown")
                self.assertEqual(built_item.get("continuity"), "awaiting_evidence")
                row = self._cert_row(w)
                self.assertEqual((row[0], row[1]), (1, 1))  # is_active / is_firing 保持
            if index in (5, 6):
                # 缺测 None 那一步及恢复前均不得发出 RESOLVED。
                self.assertEqual(len(self._cert_texts(w)), 2)
            if index >= 7:
                self.assertEqual(len(self._cert_texts(w)), 3)

        texts = self._cert_texts(w)
        self.assertEqual([t.splitlines()[0] for t in texts],
                         ["ALERT", "ALERT", "RESOLVED"])
        self.assertIn("WARNING", texts[0])
        self.assertIn("CRITICAL", texts[1])
        self.assertNotIn("CRITICAL", texts[2])
        self.assertNotIn("WARNING", texts[2])
        self.assertEqual(self._cert_row(w)[0], 0)  # 恢复后 is_active=0

    def test_delivery_failure_retry_and_suppress_and_domain_compat(self):
        from opslib import storage
        from test_default_cli_flow import _FeishuResponse

        # 1) CRITICAL 升级通知在冷却内立即尝试；投递失败不推进成功游标、下轮立即补发。
        w = use_ip(self)
        w.disk_free_gib = 40
        self.assertEqual(_deploy(w)[0], 0)
        ok_feishu = w.feishu
        value = {"hours": 47}
        w.host.cert_hours_left = lambda domain: value["hours"]

        w.host.clock += 300
        self.assertEqual(_run(w, ["collect"], isatty=False, internal=True)[0], 0)
        t_warn = w.host.clock
        self.assertEqual(len(self._cert_texts(w)), 1)
        self.assertIn("WARNING", self._cert_texts(w)[0])
        row = self._cert_row(w)
        self.assertEqual(row[2], "WARNING")
        self.assertEqual(row[3], t_warn)  # last_alert_at

        # 23 小时（冷却 300s < 3600s）→ 立即尝试 CRITICAL 升级投递，但飞书返回 code=8 失败。
        w.feishu = lambda *args, **kwargs: _FeishuResponse(b'{"code":8}')
        value["hours"] = 23
        w.host.clock += 300
        self.assertEqual(_run(w, ["collect"], isatty=False, internal=True)[0], 0)
        self.assertEqual(len(self._cert_texts(w)), 2, "冷却内 WARNING->CRITICAL 应触发升级投递")
        self.assertEqual(self._cert_texts(w)[1].splitlines()[0], "ALERT")
        self.assertIn("CRITICAL", self._cert_texts(w)[1])
        row = self._cert_row(w)
        self.assertIsNone(row[3], "升级投递失败时 last_alert_at 必须保持 NULL 供下轮重试")
        self.assertEqual(row[4], t_warn, "投递失败不得推进 last_notified_at 成功游标")
        self.assertTrue(str(row[5]).startswith("deliver_failed:"), row[5])
        self.assertEqual(row[2], "CRITICAL")

        # 再隔 300s（距首次成功 ALERT 共 600s，仍在 3600s 冷却内）恢复成功 → 立即补发 CRITICAL。
        w.feishu = ok_feishu
        w.host.clock += 300
        t_retry = w.host.clock
        self.assertEqual(_run(w, ["collect"], isatty=False, internal=True)[0], 0)
        self.assertEqual(len(self._cert_texts(w)), 3, "升级失败后恢复成功应立即补发，不被冷却吞掉")
        self.assertEqual(self._cert_texts(w)[2].splitlines()[0], "ALERT")
        self.assertIn("CRITICAL", self._cert_texts(w)[2])
        row = self._cert_row(w)
        self.assertEqual(row[3], t_retry)
        self.assertEqual(row[5], "notified")

        # 随后再次 collect 23 小时（无新的升级）→ 冷却内不重复发。
        w.host.clock += 300
        self.assertEqual(_run(w, ["collect"], isatty=False, internal=True)[0], 0)
        self.assertEqual(len(self._cert_texts(w)), 3)

        # 2) 人工全停抑制：已有 firing CRITICAL 时不新发 ALERT/RESOLVED，severity 保持；无历史告警时不新发。
        self.assertEqual(_run(w, ["stop", "--all"])[0], 0)
        value["hours"] = 47
        w.host.clock += 300
        self.assertEqual(_run(w, ["collect"], isatty=False, internal=True)[0], 0)
        self.assertEqual(len(self._cert_texts(w)), 3, "manual_stop_all 抑制期不得新发证书通知")
        snap = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
        item = self._cert_item(snap)
        self.assertEqual(item["state"], "suppressed")
        self.assertEqual(item.get("continuity"), "suppressed_existing")
        self.assertEqual(self._cert_row(w)[2], "CRITICAL")

        # 域名世界：先验证无历史告警时 manual_stop_all 完全静默，再解除停机做域名兼容序列。
        w2 = _repo_world(self)
        w2.disk_free_gib = 40
        self.assertEqual(_deploy(w2)[0], 0)
        w2.host.cert_hours_left = lambda domain: (_ for _ in ()).throw(
            AssertionError("域名模式不应调用 cert_hours_left"))
        days_value = {"days": 13}
        w2.host.cert_days_left = lambda domain: days_value["days"]
        with closing(state.open_state(w2.host.state_db_path)) as db:
            storage.set_stop_mode(db, w2.host.now(), "manual_stop_all")
        w2.host.clock += 300
        self.assertEqual(_run(w2, ["collect"], isatty=False, internal=True)[0], 0)
        self.assertEqual(self._cert_texts(w2), [])
        snap = json.loads((w2.dashboard / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(self._cert_item(snap)["state"], "suppressed")
        with closing(state.open_state(w2.host.state_db_path)) as db:
            storage.set_stop_mode(db, w2.host.now(), "none")

        # 3) 域名兼容：13 天 ALERT → 冷却内 13 天不重复 → 14 天 RESOLVED 一次。
        for days, count, first_lines in (
                (13, 1, ["ALERT"]),
                (13, 1, ["ALERT"]),
                (14, 2, ["ALERT", "RESOLVED"]),
                (14, 2, ["ALERT", "RESOLVED"])):
            days_value["days"] = days
            w2.host.clock += 300
            code, out = _run(w2, ["collect"], isatty=False, internal=True)
            self.assertEqual(code, 0, out)
            texts = self._cert_texts(w2)
            self.assertEqual(len(texts), count)
            self.assertEqual([t.splitlines()[0] for t in texts], first_lines)
        self.assertIn("WARNING", self._cert_texts(w2)[0])
        self.assertNotIn("WARNING", self._cert_texts(w2)[1])

        # 4) 旧 DB 行（severity='WARNING'、is_firing=NULL 走 COALESCE 回退）跨连接重载兼容。
        with closing(state.open_state(w2.host.state_db_path)) as db:
            with db:
                db.execute(
                    "UPDATE alert_states SET is_active=1, is_firing=NULL, severity='WARNING',"
                    " last_alert_at=?, last_notified_at=? WHERE alert_key='cert_expiring_14d|cert'",
                    (w2.host.clock, w2.host.clock))
        # 关闭连接重新打开，走 collect 触发 7 列 SELECT/解包与严重级保持。
        w2.host.clock += 300
        self.assertEqual(_run(w2, ["collect"], isatty=False, internal=True)[0], 0)
        # 重载的旧 firing 行 + 当前 14 天（>=14）→ 发一次 RESOLVED（恢复旧库中未恢复的行）。
        self.assertEqual(len(self._cert_texts(w2)), 3)
        self.assertEqual(self._cert_texts(w2)[-1].splitlines()[0], "RESOLVED")

        # 旧 WARNING firing 行 + 当前 CRITICAL 小时样本跨连接 apply_alert_states 升级。
        wi = use_ip(self, ip="192.0.2.11")
        wi.disk_free_gib = 40
        self.assertEqual(_deploy(wi)[0], 0)
        with closing(state.open_state(wi.host.state_db_path)) as db:
            with db:
                db.execute(
                    "INSERT INTO alert_states(alert_key,rule_id,target,severity,is_active,"
                    "first_triggered_at,last_notified_at,last_alert_at,last_summary) "
                    "VALUES('cert_expiring_14d|cert','cert_expiring_14d','cert','WARNING',1,?, ?, ?, 'notified')"
                    " ON CONFLICT(alert_key) DO UPDATE SET is_active=1, is_firing=NULL,"
                    " severity='WARNING', last_alert_at=excluded.last_alert_at",
                    (wi.host.now() - 1000, wi.host.now() - 1000, wi.host.now() - 100))
        # 重新打开 SQLite 连接后直接调用 apply_alert_states（同规则冷却内 CRITICAL 升级）。
        with closing(state.open_state(wi.host.state_db_path)) as db:
            critical = [r for r in monitor.evaluate(
                {"host": {"cert_mode": "ipv4", "cert_hours_left": 23},
                 "maintenance": {"stop_mode": "none"},
                 "active_alerts": {"cert_expiring_14d|cert": True}},
                wi.host.now()) if r["rule_id"] == "cert_expiring_14d"]
            pending = monitor.apply_alert_states(db, critical, wi.host.now())
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["action"], "ALERT")
        self.assertEqual(pending[0]["severity"], "CRITICAL")
        # 空表默认元组分支（7 元素解包）也不抛 IndexError/OperationalError。
        with closing(state.open_state(wi.state_dir / "fresh-empty.db")) as db:
            with closing(state.open_state(wi.host.state_db_path)) as src:
                src.backup(db)
            db.execute("DELETE FROM alert_states WHERE alert_key='cert_expiring_14d|cert'")
            db.commit()
            pending_new = monitor.apply_alert_states(db, critical, wi.host.now())
        self.assertEqual(len(pending_new), 1)
        self.assertEqual(pending_new[0]["action"], "ALERT")
        self.assertEqual(pending_new[0]["severity"], "CRITICAL")


class CertificateRecoverTests(unittest.TestCase):
    def setUp(self):
        self.w = use_ip(self)
        self.assertEqual(_deploy(self.w)[0], 0)
        self.h = self.w.host
        self.h.cert_hours_left = lambda domain: 52
        self.h.calls.clear()
        self.argv = approve("cert-recover")

    def test_safe_paths(self):
        for bad in (["cert-recover"], self.argv[:-1] + ["all-services"],
                    ["cert-recover"] + approve("cert-check")[1:],
                    self.argv + ["--confirm-scope", "caddy-only"]):
            self.assertEqual(_run(self.w, bad)[0], 2)
        self.assertEqual(_run(self.w, self.argv, sudo_user="ops-probe")[0], 4)
        self.assertEqual(_run(self.w, self.argv)[0], 0)
        self.h.services["caddy"] = "exited"
        with state.maintenance_lock(self.h.lock_path):
            self.assertEqual(_run(self.w, self.argv)[0], 3)
        self.assertEqual(self.h.calls, [])
        self.assertEqual(_run(self.w, self.argv)[0], 0)
        self.assertEqual(self.h.calls, [("compose", ("restart", "--no-deps", "caddy"))])

    def test_failure_does_not_loop(self):
        self.h.cert_hours_left = lambda domain: None
        self.assertEqual(_run(self.w, self.argv)[0], 3)
        self.assertEqual(self.h.calls, [("compose", ("restart", "--no-deps", "caddy"))])

    def test_config_drift_blocks_restart(self):
        self.h.services["caddy"] = "exited"
        path = self.h.caddy_rendered
        path.write_text(path.read_text() + "\n# drift\n")
        self.assertEqual(_run(self.w, ["--agent"] + self.argv, sudo_user="ops-agent")[0], 3)
        self.assertEqual(self.h.calls, [])

    def test_maintenance_is_respected(self):
        from contextlib import closing
        self.h.services["caddy"] = "exited"
        for mode, job in (("manual_stop_all", "none"), ("none", "backup")):
            with closing(state.open_state(self.h.state_db_path)) as db, db:
                db.execute("UPDATE maintenance_state SET stop_mode=?, active_job=? WHERE id=1",
                           (mode, job))
            self.assertEqual(_run(self.w, self.argv)[0], 3)
        self.assertEqual(self.h.calls, [])

    def _exited_world(self):
        w = use_ip(self)
        self.assertEqual(_deploy(w)[0], 0)
        w.host.cert_hours_left = lambda domain: 52
        w.host.services["caddy"] = "exited"
        w.host.calls.clear()
        return w

    def _assert_only_caddy_restart_boundary(self, calls):
        for entry in calls:
            self.assertEqual(entry[0], "compose", "禁止非 compose 副作用调用: %r" % (entry,))
            args = entry[1]
            self.assertEqual(args, ("restart", "--no-deps", "caddy"))
            for forbidden in ("couchdb", "couchdb-init", "down", "--all", "-v",
                              "--volumes", "rm", "volume", "up", "--force-recreate"):
                self.assertNotIn(forbidden, args)

    def test_healthy_zero_restart_and_cert_volume_untouched(self):
        self.assertEqual(ops_engine.LEVELS.get("cert-recover"), "L2")
        self.assertIn("cert-recover", ops_engine.L2)
        self.assertIn("cert-recover", ops_engine.CERT_ACTIONS)
        self.assertNotIn("cert-recover", ops_engine.L1)
        self.assertIs(ops_engine.HANDLERS.get("cert-recover"),
                      getattr(commands, "handle_cert_recover", None))
        self.assertNotIn("ops.sh cert-recover", ops_engine.render_sudoers(str(ROOT)))

        cert_dir = self.w.data / "caddy-data" / "certificates" / "acme.test"
        cert_dir.mkdir(parents=True, exist_ok=True)
        sentinel = cert_dir / "cert.pem"
        sentinel.write_text("sentinel-certificate", encoding="utf-8")
        rendered_before = self.h.caddy_rendered.read_bytes()
        rendered_mtime = self.h.caddy_rendered.stat().st_mtime_ns
        sentinel_mtime = sentinel.stat().st_mtime_ns

        # 52 小时正常与 5 小时临期但严格 TLS ok 都不重启，配置与模拟证书卷完全不动。
        for hours in (52, 5):
            with self.subTest(hours=hours):
                self.h.cert_hours_left = lambda domain, value=hours: value
                rc, out = _run(self.w, self.argv)
                self.assertEqual(rc, 0, out)
                self.assertIn("入口正常，未重启", out)
                self.assertEqual(self.h.calls, [])
                self.assertEqual(self.h.services["couchdb"], "running")
                self.assertEqual(self.h.services["caddy"], "running")

        self.assertEqual(self.h.caddy_rendered.read_bytes(), rendered_before)
        self.assertEqual(self.h.caddy_rendered.stat().st_mtime_ns, rendered_mtime)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "sentinel-certificate")
        self.assertEqual(sentinel.stat().st_mtime_ns, sentinel_mtime)
        self.assertEqual([p.name for p in cert_dir.iterdir()], ["cert.pem"])

    def test_only_caddy_restarted_across_scenarios(self):
        restart_call = ("compose", ("restart", "--no-deps", "caddy"))

        # 场景 1：Caddy exited，restart 拉起成功返回 0，且只执行一次 restart --no-deps caddy。
        self.h.services["caddy"] = "exited"
        rc, out = _run(self.w, self.argv)
        self.assertEqual(rc, 0, out)
        self.assertIn("本机 HTTPS 已恢复", out)
        self.assertEqual(self.h.services["caddy"], "running")
        self.assertEqual(self.h.services["couchdb"], "running")
        self.assertEqual(self.h.calls, [restart_call])
        self._assert_only_caddy_restart_boundary(self.h.calls)

        # 场景 2：restart 命令本身失败（非 0）→ 返回 3 且 restart 恰好调用 1 次。
        w2 = self._exited_world()
        real_compose = w2.host.compose

        def failing_compose(*args, **kwargs):
            real_compose(*args, **kwargs)
            if tuple(args) == ("restart", "--no-deps", "caddy"):
                return hostio.CommandResult(1, "", "simulated restart failure")
            return hostio.CommandResult(0, "", "")

        with patch.object(w2.host, "compose", side_effect=failing_compose):
            rc, out = _run(w2, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertIn("Caddy 启动失败", out)
        self.assertEqual(w2.host.calls, [restart_call])
        self.assertEqual(w2.host.services["couchdb"], "running")
        self._assert_only_caddy_restart_boundary(w2.host.calls)

        # 场景 3：restart 后复验持续失败（TLS 恒 None）→ 返回 3，4 次复验不会重启 4 次。
        w3 = self._exited_world()
        w3.host.cert_hours_left = lambda domain: None
        rc, out = _run(w3, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertIn("尚未验证恢复，稍后仅执行 cert-check", out)
        self.assertEqual(w3.host.calls, [restart_call])
        self.assertEqual(w3.host.services["couchdb"], "running")
        self._assert_only_caddy_restart_boundary(w3.host.calls)

    def test_abnormal_probe_results_block_restart(self):
        # caddy running、证书小时正常，但匿名 /ops-status/ 返回 200（unexpected_http）→ 拒绝重启。
        self.h.probe["/ops-status/"] = 200
        rc, out = _run(self.w, self.argv)
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.h.calls, [])
        self.h.probe["/ops-status/"] = 401

        # caddy 状态非 running 非 exited（映射 unknown）→ 拒绝重启。
        for container_state in ("restarting", "created", "unknown", None):
            with self.subTest(container_state=container_state):
                with patch.object(self.h, "container_state", return_value=container_state):
                    rc, out = _run(self.w, self.argv)
                self.assertEqual(rc, 3, out)
                self.assertEqual(self.h.calls, [])
        self.assertEqual(self.h.services["couchdb"], "running")

    def test_config_drift_variants_block_restart(self):
        # a. .env 的 COUCHDB_DOMAIN 改为另一个合法地址 → expected 与 disk 不一致。
        w = self._exited_world()
        _set_domain(w, "other.example.com")
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertEqual(w.host.calls, [])

        # b. Caddyfile 模板被改动导致 expected 变化 → 拒绝重启。
        w = self._exited_world()
        w.host.caddy_template.write_text(
            w.host.caddy_template.read_text(encoding="utf-8") + "\n# template drift\n",
            encoding="utf-8")
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertEqual(w.host.calls, [])

        # c. system_kv 缺失 caddy_applied_config_sha256 记录 → digest 为 None 拒绝重启。
        w = self._exited_world()
        with closing(state.open_state(w.host.state_db_path)) as db, db:
            db.execute("DELETE FROM system_kv WHERE key=?", (commands._CADDY_APPLIED_KEY,))
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertEqual(w.host.calls, [])

        # d. 状态库不存在 → 返回 3，绝不重建空 ops.db。
        w = self._exited_world()
        db_path = w.host.state_db_path
        db_path.unlink()
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertFalse(db_path.exists(), "cert-recover 不得创建新的状态库文件")
        self.assertEqual(w.host.calls, [])

        # e. .env 权限 0o644 非私有 → require_private_file 拒绝，返回 3 且无 traceback。
        w = self._exited_world()
        w.envfile.chmod(0o644)
        self.addCleanup(w.envfile.chmod, 0o600)
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3, out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(w.host.calls, [])

    def test_stop_mode_cleared_reloads_state(self):
        self.h.services["caddy"] = "exited"
        with closing(state.open_state(self.h.state_db_path)) as db, db:
            db.execute("UPDATE maintenance_state SET stop_mode='manual_stop_all' WHERE id=1")
        rc, out = _run(self.w, self.argv)
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.h.calls, [])
        with closing(state.open_state(self.h.state_db_path)) as db:
            self.assertEqual(db.execute(
                "SELECT stop_mode FROM maintenance_state WHERE id=1").fetchone()[0],
                "manual_stop_all")

        with closing(state.open_state(self.h.state_db_path)) as db, db:
            db.execute("UPDATE maintenance_state SET stop_mode='none' WHERE id=1")
        rc, out = _run(self.w, self.argv)
        self.assertEqual(rc, 0, out)
        self.assertIn("本机 HTTPS 已恢复", out)
        self.assertEqual(self.h.calls, [("compose", ("restart", "--no-deps", "caddy"))])
        self.assertEqual(self.h.services["couchdb"], "running")


class DomainValidationFixTests(unittest.TestCase):
    """P2-3：域名标签与总长度规则及非法地址部署零副作用。"""

    def test_domain_label_and_total_length_rules(self):
        for value in (
            "example.test",
            "a-b.c-d.example.com",
            "a" * 63 + ".example.test",
            "a" + "-" + "b" * 61 + ".example.test",
            "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 61,  # 253 字符
        ):
            with self.subTest(valid=value):
                self.assertEqual(deploy.endpoint_kind(value), "domain")

        too_long_254 = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 62
        self.assertEqual(len(too_long_254), 254)
        for value in (
            "-bad.example.test",
            "bad-.example.test",
            "foo.-bar.example.test",
            "foo.bar-.example.test",
            "a" * 64 + ".example.test",
            too_long_254,
            "-bad.example.com",
            ".example.test",
            "example..test",
            "bad-.test",
        ):
            with self.subTest(invalid=value):
                with self.assertRaises(ValueError):
                    deploy.endpoint_kind(value)

        self.assertEqual(deploy.endpoint_kind("8.8.8.8"), "ipv4")
        self.assertEqual(deploy.endpoint_kind("1.1.1.1"), "ipv4")
        for ip in ("192.0.2.10", "192.168.1.5", "127.0.0.1", "10.1.2.3", "192.0.2.01"):
            with self.assertRaises(ValueError):
                deploy.endpoint_kind(ip)

    def test_invalid_domain_deploy_rejected_before_side_effects(self):
        w = _repo_world(self)
        self.assertFalse((w.state_dir / "ops.db").exists())
        self.assertFalse(w.host.lock_path.exists())
        self.assertFalse(w.host.caddy_rendered.exists())
        initial_entries = sorted(p.name for p in w.state_dir.iterdir())
        bad_domains = (
            "-bad.example.test",
            "bad-.example.test",
            "a" * 64 + ".example.test",
            "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 62,
        )
        for bad in bad_domains:
            with self.subTest(bad=bad[:40]):
                _set_domain(w, bad)
                w.host.calls.clear()
                rc, out = _run(w, ["deploy"], euid=0, sudo_user="operator")
                self.assertEqual(w.host.calls, [], "非法地址不得产生 Docker/CouchDB/run 调用")
                self.assertEqual(rc, 3, out)
                self.assertFalse((w.state_dir / "ops.db").exists())
                self.assertFalse(w.host.lock_path.exists())
                self.assertFalse(w.host.caddy_rendered.exists())
                self.assertEqual(sorted(p.name for p in w.state_dir.iterdir()), initial_entries)
                self.assertEqual(w.feishu_calls, [])


class RecoverDriftFixTests(unittest.TestCase):
    """P2-1：cert-recover 识别未部署的站点地址变化与缺失证据。"""

    ADDRESS_KEY = "caddy_applied_address_sha256"

    def _kv(self, w, key):
        with closing(sqlite3.connect(w.host.state_db_path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM system_kv WHERE key=?", (key,)).fetchone()
        return None if row is None else row[0]

    def test_domain_a_to_b_not_deployed_blocks_exited_and_tls_unavailable(self):
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        _set_domain(w, "new.example.test")
        for mode in ("exited", "tls_unavailable"):
            with self.subTest(mode=mode):
                w.host.services["caddy"] = "exited" if mode == "exited" else "running"
                w.host.cert_hours_left = lambda d: (None if mode == "tls_unavailable" else 52)
                w.host.calls.clear()
                rc, out = _run(w, approve("cert-recover"))
                self.assertEqual(w.host.calls, [], "未部署的域名切换不得触发重启: %r" % (rc,))
                self.assertEqual(rc, 3, out)
                self.assertIn("不一致", out)

    def test_ip_a_to_b_and_cross_mode_not_deployed_block_restart(self):
        original = ipaddress.IPv4Address.is_global.fget
        with patch.object(ipaddress.IPv4Address, "is_global",
                          property(lambda a: str(a) in (IP, "192.0.2.11") or original(a))):
            w = use_ip(self)
            self.assertEqual(_deploy(w)[0], 0)
            for label, new_value in (("ip-a-to-b", "192.0.2.11"),
                                     ("ip-to-domain", "new.example.test")):
                with self.subTest(case=label):
                    _set_domain(w, new_value)
                    w.host.services["caddy"] = "exited"
                    w.host.cert_hours_left = lambda d: None
                    w.host.calls.clear()
                    rc, _ = _run(w, approve("cert-recover"))
                    self.assertEqual(w.host.calls, [])
                    self.assertEqual(rc, 3)

        w2 = _repo_world(self)
        self.assertEqual(_deploy(w2)[0], 0)
        _set_domain(w2, IP)
        with patch.object(ipaddress.IPv4Address, "is_global",
                          property(lambda a: str(a) == IP or original(a))):
            w2.host.services["caddy"] = "exited"
            w2.host.cert_hours_left = lambda d: None
            w2.host.calls.clear()
            rc, _ = _run(w2, approve("cert-recover"))
            self.assertEqual(w2.host.calls, [])
            self.assertEqual(rc, 3)

    def test_legacy_missing_address_evidence_requires_deploy_not_autofill(self):
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        with closing(state.open_state(w.host.state_db_path)) as db, db:
            db.execute("DELETE FROM system_kv WHERE key=?", (self.ADDRESS_KEY,))
        self.assertIsNone(self._kv(w, self.ADDRESS_KEY))

        for mode in ("exited", "tls_unavailable"):
            with self.subTest(mode=mode):
                w.host.services["caddy"] = "exited" if mode == "exited" else "running"
                w.host.cert_hours_left = lambda d: (52 if mode == "exited" else None)
                w.host.calls.clear()
                rc, _ = _run(w, approve("cert-recover"))
                self.assertEqual(w.host.calls, [])
                self.assertEqual(rc, 3)
                self.assertIsNone(self._kv(w, self.ADDRESS_KEY), "cert-recover 不得自动补写已应用证据")

        self.assertEqual(_deploy(w)[0], 0)
        self.assertIsNotNone(self._kv(w, self.ADDRESS_KEY))
        w.host.services["caddy"] = "exited"
        w.host.cert_hours_left = lambda d: 52
        w.host.calls.clear()
        rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(w.host.calls, [("compose", ("restart", "--no-deps", "caddy"))])

    def test_new_address_deploy_success_then_recover_and_failure_not_marked(self):
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        old_evidence = self._kv(w, self.ADDRESS_KEY)

        _set_domain(w, "new.example.test")
        real_compose = w.host.compose

        def failing_caddy_up(*args, **kwargs):
            if "up" in args and "caddy" in args:
                real_compose(*args, **kwargs)
                return hostio.CommandResult(1, "", "simulated caddy apply failure")
            return real_compose(*args, **kwargs)

        with patch.object(w.host, "compose", side_effect=failing_caddy_up):
            rc, _ = _deploy(w)
        self.assertNotEqual(rc, 0)
        self.assertEqual(self._kv(w, self.ADDRESS_KEY), old_evidence)
        w.host.services["caddy"] = "exited"
        w.host.cert_hours_left = lambda d: None
        w.host.calls.clear()
        rc, _ = _run(w, approve("cert-recover"))
        self.assertEqual(w.host.calls, [])
        self.assertEqual(rc, 3)

        w_legacy = _repo_world(self)
        self.assertEqual(_deploy(w_legacy)[0], 0)
        with closing(state.open_state(w_legacy.host.state_db_path)) as db, db:
            db.execute("DELETE FROM system_kv WHERE key=?", (self.ADDRESS_KEY,))
        _set_domain(w_legacy, "other.example.test")
        with patch.object(w_legacy.host, "compose", side_effect=failing_caddy_up):
            self.assertNotEqual(_deploy(w_legacy)[0], 0)
        self.assertIsNone(self._kv(w_legacy, self.ADDRESS_KEY))

        # 正式 deploy 成功后允许正常受控恢复。
        self.assertEqual(_deploy(w)[0], 0)
        new_evidence = self._kv(w, self.ADDRESS_KEY)
        self.assertIsNotNone(new_evidence)
        self.assertNotEqual(new_evidence, old_evidence)
        self.assertEqual(len(new_evidence), 64)
        for secret_key in ("COUCHDB_PASSWORD", "DASHBOARD_PASSWORD"):
            secret = w.host.get(secret_key)
            if secret:
                self.assertNotIn(str(secret), new_evidence)

        w.host.services["caddy"] = "running"
        w.host.cert_hours_left = lambda d: None
        real_restart_compose = w.host.compose

        def recover_compose(*args, **kwargs):
            r = real_restart_compose(*args, **kwargs)
            if tuple(args) == ("restart", "--no-deps", "caddy"):
                w.host.cert_hours_left = lambda d: 52
            return r

        w.host.calls.clear()
        with patch.object(w.host, "compose", side_effect=recover_compose):
            rc, out = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(w.host.calls, [("compose", ("restart", "--no-deps", "caddy"))])

    def test_mapping_drift_blocks_domain_mode_recover(self):
        from test_round4_gaps import _set_mappings
        w = _repo_world(self)
        self.assertEqual(_deploy(w)[0], 0)
        mappings = deploy.load_effective_mappings(environ=w.host.values())
        extra = list(mappings) + [dict(mappings[0], db_name="notes_extra", user_name="sync_extra")]
        _set_mappings(w, extra)
        w.host.services["caddy"] = "exited"
        w.host.cert_hours_left = lambda d: None
        w.host.calls.clear()
        rc, _ = _run(w, approve("cert-recover"))
        self.assertEqual(w.host.calls, [])
        self.assertEqual(rc, 3)


class CertAlertSeverityPublishFixTests(unittest.TestCase):
    """P2-2：缺测与抑制时各发布面严重度与 SQLite alert_states 一致。"""

    @staticmethod
    def _cert_item(payload):
        items = [i for i in payload["alerts"] if i["rule_id"] == "cert_expiring_14d"]
        assert len(items) == 1, items
        return items[0]

    def _collect_with_hours(self, w, holder, hours):
        holder["hours"] = hours
        w.host.cert_hours_left = lambda d: holder["hours"]
        w.host.clock += 300
        rc, out = _run(w, ["collect"], isatty=False, internal=True)
        self.assertEqual(rc, 0, out)

    def _assert_surfaces(self, w, *, db_sev, db_active, db_firing,
                         state_expected, sev_expected, continuity_expected, feishu_count):
        uri = w.host.state_db_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute(
                "SELECT severity, is_active, is_firing FROM alert_states"
                " WHERE alert_key='cert_expiring_14d|cert'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(tuple(row), (db_sev, db_active, db_firing), "SQLite alert_states 不一致")
            for builder in (monitor.build_status, monitor.refresh_status):
                with closing(sqlite3.connect(uri, uri=True)) as ro:
                    item = self._cert_item(builder(ro, w.host.now()))
                self.assertEqual(item["state"], state_expected, builder.__name__)
                self.assertEqual(item["severity"], sev_expected, builder.__name__)
                self.assertEqual(item.get("continuity"), continuity_expected, builder.__name__)

        published = json.loads((w.dashboard / "status.json").read_text(encoding="utf-8"))
        pitem = self._cert_item(published)
        self.assertEqual((pitem["state"], pitem["severity"], pitem.get("continuity")),
                         (state_expected, sev_expected, continuity_expected), "status.json 不一致")

        rc, text = _run(w, ["status", "--json"])
        self.assertEqual(rc, 0, text)
        sitem = self._cert_item(json.loads(text))
        self.assertEqual((sitem["state"], sitem["severity"], sitem.get("continuity")),
                         (state_expected, sev_expected, continuity_expected), "status --json 不一致")

        texts = [e["content"]["text"] for e in w.feishu_calls
                 if "cert_expiring_14d" in e["content"]["text"]]
        self.assertEqual(len(texts), feishu_count, "飞书通知数量或内容变化: %r" % (texts,))
        return texts

    def test_23_none_22_160_sequence_all_surfaces(self):
        w = use_ip(self)
        w.disk_free_gib = 40
        self.assertEqual(_deploy(w)[0], 0)
        holder = {"hours": 23}

        self._collect_with_hours(w, holder, 23)
        texts = self._assert_surfaces(
            w, db_sev="CRITICAL", db_active=1, db_firing=1,
            state_expected="firing", sev_expected="CRITICAL", continuity_expected=None, feishu_count=1)
        self.assertTrue(texts[0].startswith("ALERT") and "CRITICAL" in texts[0])

        self._collect_with_hours(w, holder, None)
        self._assert_surfaces(
            w, db_sev="CRITICAL", db_active=1, db_firing=1,
            state_expected="unknown", sev_expected="CRITICAL",
            continuity_expected="awaiting_evidence", feishu_count=1)

        self._collect_with_hours(w, holder, 22)
        self._assert_surfaces(
            w, db_sev="CRITICAL", db_active=1, db_firing=1,
            state_expected="firing", sev_expected="CRITICAL", continuity_expected=None, feishu_count=1)

        self._collect_with_hours(w, holder, 160)
        texts = self._assert_surfaces(
            w, db_sev="WARNING", db_active=0, db_firing=0,
            state_expected="healthy", sev_expected="WARNING", continuity_expected=None, feishu_count=2)
        self.assertTrue(texts[1].startswith("RESOLVED"), texts[1])

        w2 = use_ip(self)
        w2.disk_free_gib = 40
        self.assertEqual(_deploy(w2)[0], 0)
        holder2 = {"hours": None}
        self._collect_with_hours(w2, holder2, None)
        uri = w2.host.state_db_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as ro:
            row = ro.execute(
                "SELECT severity, is_active FROM alert_states"
                " WHERE alert_key='cert_expiring_14d|cert'").fetchone()
        self.assertEqual(row, ("WARNING", 0))
        published = json.loads((w2.dashboard / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(self._cert_item(published)["severity"], "WARNING")
        self.assertEqual(self._cert_item(published)["state"], "unknown")
        self.assertEqual(w2.feishu_calls, [])

    def test_warning_unknown_and_critical_or_warning_suppressed_keep_severity(self):
        for start_hours, expected_sev in ((47, "WARNING"), (23, "CRITICAL")):
            with self.subTest(expected_sev=expected_sev):
                w = use_ip(self)
                w.disk_free_gib = 40
                self.assertEqual(_deploy(w)[0], 0)
                holder = {"hours": start_hours}
                self._collect_with_hours(w, holder, start_hours)
                self._assert_surfaces(
                    w, db_sev=expected_sev, db_active=1, db_firing=1,
                    state_expected="firing", sev_expected=expected_sev,
                    continuity_expected=None, feishu_count=1)

                if expected_sev == "WARNING":
                    self._collect_with_hours(w, holder, None)
                    self._assert_surfaces(
                        w, db_sev="WARNING", db_active=1, db_firing=1,
                        state_expected="unknown", sev_expected="WARNING",
                        continuity_expected="awaiting_evidence", feishu_count=1)

                with closing(state.open_state(w.host.state_db_path)) as db, db:
                    db.execute("UPDATE maintenance_state SET stop_mode='manual_stop_all' WHERE id=1")
                self._collect_with_hours(w, holder, start_hours)
                self._assert_surfaces(
                    w, db_sev=expected_sev, db_active=1, db_firing=1,
                    state_expected="suppressed", sev_expected=expected_sev,
                    continuity_expected="suppressed_existing", feishu_count=1)

                with closing(state.open_state(w.host.state_db_path)) as db, db:
                    db.execute("UPDATE maintenance_state SET stop_mode='none' WHERE id=1")
                self._collect_with_hours(w, holder, 160)
                texts = self._assert_surfaces(
                    w, db_sev="WARNING", db_active=0, db_firing=0,
                    state_expected="healthy", sev_expected="WARNING",
                    continuity_expected=None, feishu_count=2)
                self.assertTrue(texts[-1].startswith("RESOLVED"), texts[-1])


class CertRecoverReadonlyDbFixTests(unittest.TestCase):
    """P3-1：cert-recover 以 SQLite mode=ro 打开且测试隔离层严格核验 URI。"""

    def test_normal_readonly_open_and_maintenance_gates(self):
        w = use_ip(self)
        self.assertEqual(_deploy(w)[0], 0)
        w.host.cert_hours_left = lambda d: 52
        w.host.calls.clear()
        self.assertEqual(_run(w, approve("cert-recover"))[0], 0)
        self.assertEqual(w.host.calls, [])
        size_before = w.host.state_db_path.stat().st_size

        w.host.services["caddy"] = "exited"
        for mode, job in (("manual_stop_all", "none"), ("none", "backup")):
            with closing(state.open_state(w.host.state_db_path)) as db, db:
                db.execute("UPDATE maintenance_state SET stop_mode=?, active_job=? WHERE id=1",
                           (mode, job))
            w.host.calls.clear()
            self.assertEqual(_run(w, approve("cert-recover"))[0], 3)
            self.assertEqual(w.host.calls, [])
        self.assertTrue(w.host.state_db_path.exists())
        self.assertEqual(w.host.state_db_path.stat().st_size, size_before)

    def test_missing_db_and_toctou_disappear_never_create_db(self):
        w = use_ip(self)
        self.assertEqual(_deploy(w)[0], 0)
        w.host.services["caddy"] = "exited"
        w.host.cert_hours_left = lambda d: 52
        db_path = w.host.state_db_path

        db_path.unlink()
        w.host.calls.clear()
        rc, _ = _run(w, approve("cert-recover"))
        self.assertEqual(rc, 3)
        self.assertFalse(db_path.exists(), "状态库不存在时不得新建")
        self.assertEqual(w.host.calls, [])

        self.assertEqual(_deploy(w)[0], 0)
        self.assertTrue(db_path.exists() and db_path.stat().st_size > 0)
        w.host.services["caddy"] = "exited"
        original_is_file = Path.is_file
        removed = []

        def vanish_after_check(path_self):
            if path_self == db_path and not removed:
                removed.append(True)
                db_path.unlink()
            return True if path_self == db_path else original_is_file(path_self)

        w.host.calls.clear()
        with patch.object(Path, "is_file", autospec=True, side_effect=vanish_after_check):
            rc, out = _run(w, approve("cert-recover"))
        self.assertTrue(removed, "测试故障注入未触发")
        self.assertEqual(rc, 3, out)
        self.assertFalse(db_path.exists(), "文件在连接前消失时仍不得创建新的 ops.db")
        self.assertEqual(w.host.calls, [])
        self.assertNotIn("Traceback", out)

    def test_safety_layer_accepts_local_ro_uri_and_rejects_outside_or_unsafe_uri(self):
        w = _repo_world(self)
        inner_root = w.base
        db_inside = inner_root / "inside.db"
        with closing(sqlite3.connect(str(db_inside))) as db:
            db.execute("CREATE TABLE t (v TEXT)")
            db.execute("INSERT INTO t VALUES ('ok')")
            db.commit()
        outside_dir = Path(inner_root).parent / (Path(inner_root).name + "-outside")
        outside_dir.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(outside_dir, ignore_errors=True))
        db_outside = outside_dir / "outside.db"
        with closing(sqlite3.connect(str(db_outside))) as db:
            db.execute("CREATE TABLE t (v TEXT)")
            db.commit()

        with _safety.blocked_io(write_root=inner_root) as calls:
            with closing(sqlite3.connect(db_inside.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT v FROM t").fetchone(), ("ok",))
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO t VALUES ('nope')")
            with closing(sqlite3.connect(str(db_inside))) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM t").fetchone(), (1,))

            unsafe = [
                (str(db_outside), False),
                (db_outside.as_uri() + "?mode=ro", True),
                ("file:///etc/passwd?mode=ro", True),
                (db_inside.as_uri() + "?mode=rwc", True),
                (db_inside.as_uri() + "?mode=memory", True),
                (db_inside.as_uri() + "?mode=ro", False),  # uri=False 仅当字面文件名，不特批
                ("file:" + str(inner_root) + "/sub/%2e%2e/%2e%2e/"
                 + outside_dir.name + "/outside.db?mode=ro", True),
                ("file://127.0.0.1" + str(inner_root) + "/inside.db?mode=ro", True),
            ]
            for target, uri_flag in unsafe:
                with self.subTest(target=target[:60], uri=uri_flag):
                    before = len(calls)
                    with self.assertRaises(AssertionError):
                        sqlite3.connect(target, uri=uri_flag)
                    self.assertGreater(len(calls), before, "拒绝时必须被隔离层记录")
                    self.assertIn(("sqlite3.connect",), calls[before:])


if __name__ == "__main__":
    unittest.main()
