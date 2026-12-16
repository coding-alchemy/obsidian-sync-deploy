"""最后一轮离线修复：固定生产布局与 Caddy 校验/重复部署的回归测试。"""
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

import ops_engine
from opslib import hostio, state

from test_default_cli_flow import World, _run
from test_round4_gaps import _repo_world, _set_mappings, _deploy


class FixedLayoutTests(unittest.TestCase):
    def test_env_value_deviation_is_rejected_before_state(self):
        for key in ("OPS_PROJECT_ROOT", "DATA_ROOT", "DASHBOARD_DIR", "CADDY_LOG_DIR", "STATE_DIR"):
            with self.subTest(key=key):
                world = World()
                self.addCleanup(world.tmp.cleanup)
                world.env[key] = str(world.base / "elsewhere")
                code, out = _run(world, ["deploy"], euid=0, sudo_user="operator")
                self.assertEqual(code, 4, out)
                self.assertIn("布局", out)
                self.assertFalse((world.state_dir / "ops.db").exists())
                self.assertFalse((world.base / "elsewhere").exists())

    def test_envfile_state_dir_deviation_rejected_without_second_state_or_stop(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        conn = state.open_state(world.state_dir / "ops.db")
        state.set_kv(conn, "backup_paused", "1", 1)
        conn.commit()
        conn.close()
        held = state.maintenance_lock(world.state_dir / "maintenance.lock")
        held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)
        other = world.base / "other-state"
        other.mkdir(mode=0o700)
        world.envfile.write_text(
            world.envfile.read_text(encoding="utf-8") + f"\nSTATE_DIR={other}\n", encoding="utf-8")
        code, out = _run(world, ["backup", "--window-minutes", "30"], isatty=True, sudo_user="operator")
        self.assertEqual(code, 4, out)
        self.assertIn("布局", out)
        self.assertFalse((other / "ops.db").exists())
        self.assertFalse((other / "maintenance.lock").exists())
        self.assertFalse(any(c[0] == "compose" and ("stop" in c[1] or "up" in c[1])
                             for c in world.host.calls))
        conn = state.open_state(world.state_dir / "ops.db")
        self.assertEqual(state.get_kv(conn, "backup_paused"), "1")
        conn.close()

    def test_env_and_file_conflict_is_rejected(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        world.env["DASHBOARD_DIR"] = str(world.base / "conflict")
        code, out = _run(world, ["deploy"], euid=0, sudo_user="operator")
        self.assertEqual(code, 4, out)
        self.assertIn("布局", out)

    def test_l1_never_reads_deployment_config(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        status = world.dashboard / "status.json"
        status.write_text(json.dumps({"sampled_at": 1234, "vaults": {}}), encoding="utf-8")
        original = Path.read_text
        seen = []

        def spy(path, *args, **kwargs):
            seen.append(str(path))
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", spy):
            code, out = _run(world, ["status", "--json"], isatty=False, sudo_user="ops-probe")
        self.assertEqual(code, 0, out)
        self.assertIn("1234", out)
        self.assertNotIn(str(world.envfile), seen)


class CaddyLastRoundTests(unittest.TestCase):
    def test_validate_argv_uses_entrypoint_caddy(self):
        world = _repo_world(self)
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        validate = [c[1] for c in world.host.calls if c[0] == "run" and "validate" in c[1]]
        self.assertTrue(validate, "没有执行 Caddy 配置校验")
        argv = list(validate[0])
        self.assertIn("--entrypoint", argv)
        self.assertEqual(argv[argv.index("--entrypoint") + 1], "caddy")
        image = argv.index(next(x for x in argv if x.startswith("caddy:2.10.2@")))
        self.assertEqual(argv[image + 1:image + 6],
                         ["validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"])

    def test_dashboard_password_change_reaches_caddy(self):
        world = _repo_world(self)
        self.assertEqual(_deploy(world)[0], 0)
        old = world.host.get("DASHBOARD_PASSWORD_HASH")
        new = "$2b$12$" + "c" * 53
        world.envfile.write_text(world.envfile.read_text(encoding="utf-8").replace(old, new),
                                 encoding="utf-8")
        world.host.calls.clear()
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        caddy_ups = [c[1] for c in world.host.calls if c[0] == "compose" and "caddy" in c[1] and "up" in c[1]]
        self.assertTrue(caddy_ups)
        self.assertFalse(any("--force-recreate" in c for c in caddy_ups))

    def test_caddy_exited_redeploy_restarts_and_missing_file_recovers(self):
        world = _repo_world(self)
        self.assertEqual(_deploy(world)[0], 0)
        world.host.services["caddy"] = "exited"
        world.host.calls.clear()
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        self.assertEqual(world.host.services["caddy"], "running")

        world.host.caddy_rendered.unlink()
        world.host.calls.clear()
        code, out = _deploy(world)
        self.assertEqual(code, 0, out)
        self.assertTrue(world.host.caddy_rendered.exists())


if __name__ == "__main__":
    unittest.main()
