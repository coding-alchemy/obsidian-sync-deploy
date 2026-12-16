"""本轮六项缺口的默认入口回归（替换系统边界与临时根）。"""
import json
import re
import unittest
from pathlib import Path

from opslib import commands, deploy, hostio, state, storage
import ops_engine
from test_default_cli_flow import World, _run, _write
import test_repair_deploy as _repair


ROOT = Path(__file__).resolve().parents[1]


def _repo_world(test):
    world = World()
    test.addCleanup(world.tmp.cleanup)
    _repair.RepairDeployTests._use_repository_compose(None, world)
    world.host.caddy_template.write_text(
        (ROOT / "docker" / "config" / "Caddyfile").read_text(encoding="utf-8"), encoding="utf-8")
    return world


def _deploy(world):
    return _run(world, ["deploy"], euid=0, sudo_user="operator")


def _set_mappings(world, mappings):
    text = json.dumps(mappings, ensure_ascii=False)
    world.env["VAULT_MAPPINGS"] = text
    world.host.env["VAULT_MAPPINGS"] = text
    envfile = world.envfile.read_text(encoding="utf-8")
    envfile = re.sub(r"^VAULT_MAPPINGS=.*$", "VAULT_MAPPINGS=" + text, envfile, flags=re.M)
    world.envfile.write_text(envfile, encoding="utf-8")


def _rendered_vaults(text):
    match = re.search(r'request>uri regexp "([^"]+)" "/\$\{1\}"', text)
    assert match, text
    return re.compile(match.group(1))


class CaddyWhitelistTests(unittest.TestCase):
    def test_expand_vault_apply_new_whitelist_without_touching_couchdb(self):
        world = _repo_world(self)
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        old = open(world.host.caddy_rendered, "rb")
        self.addCleanup(old.close)
        old_bytes = old.read()
        self.assertNotIn(b"work", old_bytes)

        _set_mappings(world, [{"db_name": "notes", "user_name": "sync-notes"},
                              {"db_name": "work", "user_name": "sync-work"}])
        world.host.calls.clear()
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        # 旧文件句柄（模拟单文件挂载）保持旧内容，新路径已换新 inode。
        old.seek(0)
        self.assertEqual(old.read(), old_bytes)
        new = world.host.caddy_rendered.read_text(encoding="utf-8")
        self.assertIn("work", new)
        self.assertTrue(any(c[0] == "compose" and "--force-recreate" in c[1] and "caddy" in c[1]
                            for c in world.host.calls))
        self.assertFalse(any(c[0] == "compose" and "stop" in c[1] for c in world.host.calls))

        pattern = _rendered_vaults(new)
        self.assertEqual(pattern.fullmatch("/notes/_changes").group(1), "notes")
        self.assertEqual(pattern.fullmatch("/work/_changes").group(1), "work")
        self.assertIsNone(pattern.fullmatch("/other/_changes").group(1))
        # 文档子路径和查询串不进入分类字段（重写只保留库段）
        self.assertEqual(pattern.fullmatch("/notes/private-doc?x=1").group(1), "notes")

    def test_unchanged_rerun_does_not_recreate_caddy(self):
        world = _repo_world(self)
        self.assertEqual(_deploy(world)[0], 0)
        world.host.calls.clear()
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        self.assertFalse(any(c[0] == "compose" and "--force-recreate" in c[1]
                             for c in world.host.calls))

    def test_validation_failure_keeps_old_config_then_same_config_retries(self):
        world = _repo_world(self)
        self.assertEqual(_deploy(world)[0], 0)
        before = world.host.caddy_rendered.read_text(encoding="utf-8")
        _set_mappings(world, [{"db_name": "notes", "user_name": "sync-notes"},
                              {"db_name": "work", "user_name": "sync-work"}])
        base = world.host.run_fn

        def fail_validate(argv):
            if "validate" in argv:
                return hostio.CommandResult(1, "", "")
            return base(argv) if base else hostio.CommandResult(0, "0\n" if argv[:1] == ["id"] else "", "")

        world.host.run_fn = fail_validate
        code, out = _deploy(world)
        self.assertEqual(code, 3, out)
        self.assertIn("Caddy 配置校验失败", out)
        self.assertEqual(world.host.caddy_rendered.read_text(encoding="utf-8"), before)
        world.host.run_fn = None
        self.assertEqual(_deploy(world)[0], 0)

    def test_apply_failure_retries_only_on_next_deploy(self):
        world = _repo_world(self)
        self.assertEqual(_deploy(world)[0], 0)
        _set_mappings(world, [{"db_name": "notes", "user_name": "sync-notes"},
                              {"db_name": "work", "user_name": "sync-work"}])
        original_compose = world.host.compose

        def fail_force(*args, **kwargs):
            if "--force-recreate" in args:
                return hostio.CommandResult(1, "", "")
            return original_compose(*args, **kwargs)

        world.host.compose = fail_force
        code, out = _deploy(world)
        self.assertEqual(code, 3, out)
        self.assertIn("Caddy 配置应用失败", out)
        world.host.compose = original_compose
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)


class TrustedLayoutTests(unittest.TestCase):
    def test_deviation_of_trusted_paths_is_rejected_before_state(self):
        for key in ("OPS_PROJECT_ROOT", "DATA_ROOT", "DASHBOARD_DIR", "CADDY_LOG_DIR", "STATE_DIR"):
            with self.subTest(key=key):
                world = World()
                self.addCleanup(world.tmp.cleanup)
                world.env[key] = str(world.base / "elsewhere")
                world.host.env[key] = str(world.base / "elsewhere")
                code, out = _deploy(world)
                self.assertEqual(code, 4, out)
                self.assertIn("布局", out)
                self.assertFalse((world.state_dir / "ops.db").exists())

    def test_l1_reads_published_file_from_trusted_root_not_global(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        status = world.dashboard / "status.json"
        status.write_text(json.dumps({"sampled_at": 1234, "vaults": {"notes": {"doc_count": 42}}}), encoding="utf-8")
        old = ops_engine.STATUS_JSON
        ops_engine.STATUS_JSON = "/definitely/not/the/file.json"
        try:
            code, out = _run(world, ["status", "--json"], isatty=False, sudo_user="ops-probe")
        finally:
            ops_engine.STATUS_JSON = old
        self.assertEqual(code, 0, out)
        self.assertIn("1234", out)

    def test_valid_layout_duplicate_deploy_and_collect_still_same_source(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        self.assertEqual(_deploy(world)[0], 0)
        self.assertEqual(_deploy(world)[0], 0)
        code, out = _run(world, ["collect"], isatty=False, internal=True)
        self.assertEqual(code, 0, out)
        code, out = _run(world, ["status", "--json"], isatty=False, sudo_user="ops-probe")
        self.assertEqual(code, 0, out)
        self.assertIn("vaults", out)


class AllNameConflictTests(unittest.TestCase):
    def test_all_is_reserved_in_mapping_validation(self):
        with self.assertRaises(ValueError) as caught:
            deploy.validate_mappings([{"db_name": "all", "user_name": "sync-all"}], ["admin"])
        self.assertIn("all", str(caught.exception))

    def test_existing_all_mapping_rejects_compact_and_posts_nothing(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        _set_mappings(world, [{"db_name": "all", "user_name": "sync-all"},
                              {"db_name": "notes", "user_name": "sync-notes"}])
        original = world.host.couch
        seen = []

        def record(method, path, payload=None, timeout=5, *, auth=None):
            seen.append((method, path))
            return original(method, path, payload, timeout, auth=auth)

        world.host.couch = record
        code, out = _run(world, ["--agent", "compact", "all", "--confirm-action", "compact",
                                 "--confirm-scope", "all"], sudo_user="ops-agent")
        self.assertNotEqual(code, 0, out)
        self.assertEqual([c for c in seen if c[0] == "POST"], [])
        self.assertIn("all", out)

    def test_small_contains_all_is_still_legal(self):
        mappings = [{"db_name": "small", "user_name": "sync-small"}]
        self.assertEqual(deploy.validate_mappings(mappings, ["admin"])[0]["db_name"], "small")


class CouchdbCurlProbeTests(unittest.TestCase):
    def test_probe_uses_actual_couchdb_service_and_runs_before_changes(self):
        world = _repo_world(self)
        calls = world.host.calls
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        probe = [i for i, c in enumerate(calls)
                 if c[0] == "run" and c[1][:4] == ("docker", "run", "--rm", "--network")
                 and "curl" in c[1] and "--version" in c[1]]
        self.assertTrue(probe)
        argv = calls[probe[0]][1]
        self.assertIn("couchdb:3.5.1@sha256:" + "c" * 64, argv)
        init_index = next(i for i, c in enumerate(calls)
                          if c[0] == "compose" and "couchdb-init" in c[1])
        self.assertLess(probe[0], init_index)

    def test_probe_failure_blocks_all_business_actions(self):
        world = _repo_world(self)

        def fail_probe(argv):
            if "curl" in argv and "--version" in argv:
                return hostio.CommandResult(1, "", "")
            return hostio.CommandResult(0, "0\n" if argv[:1] == ["id"] else "", "")

        world.host.run_fn = fail_probe
        code, out = _deploy(world)
        self.assertEqual(code, 3, out)
        self.assertIn("curl", out)
        self.assertEqual(world.host.databases, set())
        self.assertFalse(any(c[0] == "compose" and ("up" in c[1] or "run" in c[1]) for c in world.host.calls))

    def test_probe_uses_service_order_not_image_list(self):
        world = _repo_world(self)
        text = ("services:\n"
                "  caddy:\n    image: caddy:2.10.2@sha256:" + "e" * 64 + "\n"
                "  couchdb:\n    image: couchdb:3.5.1@sha256:" + "c" * 64 + "\n")
        world.project.joinpath("docker", "docker-compose.yml").write_text(text, encoding="utf-8")
        self.assertEqual(commands._service_image_ref(world.host, "couchdb"), "couchdb:3.5.1@sha256:" + "c" * 64)


class ResumeStatsTests(unittest.TestCase):
    def test_resume_after_pause_refreshes_stats_under_same_lock(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        from opslib import state as st

        conn = st.open_state(world.state_dir / "ops.db")
        st.set_kv(conn, "backup_paused", "1", 1)
        st.set_kv(conn, "cos_ref_dedup_bytes", "1234", 1)
        conn.commit()
        conn.close()
        world.host.run_fn = lambda argv: hostio.CommandResult(
            0, '{"total_size": 4321}\n' if "stats" in argv else "", "")
        code, out = _run(world, ["resume-backup"])
        self.assertEqual(code, 0, out)
        conn = st.open_state(world.state_dir / "ops.db")
        self.assertEqual(st.get_kv(conn, "cos_ref_dedup_bytes"), "4321")
        self.assertEqual(st.get_kv(conn, "cos_stats_stale"), "0")
        conn.close()

    def test_stats_failure_keeps_old_value_stale_without_new_backup(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        from opslib import state as st

        conn = st.open_state(world.state_dir / "ops.db")
        st.set_kv(conn, "backup_paused", "1", 1)
        st.set_kv(conn, "cos_ref_dedup_bytes", "1234", 1)
        conn.commit()
        conn.close()
        world.host.run_fn = lambda argv: hostio.CommandResult(1, "", "") if "stats" in argv else hostio.CommandResult(0, "", "")
        code, out = _run(world, ["resume-backup"])
        self.assertEqual(code, 0, out)
        conn = st.open_state(world.state_dir / "ops.db")
        self.assertEqual(st.get_kv(conn, "cos_ref_dedup_bytes"), "1234")
        self.assertEqual(st.get_kv(conn, "cos_stats_stale"), "1")
        count = conn.execute("SELECT COUNT(*) FROM backup_runs").fetchone()[0]
        conn.close()
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
