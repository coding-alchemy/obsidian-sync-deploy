"""反例均经默认分派，替换主机进程、HTTP 与临时文件边界。"""
import json
import unittest
from contextlib import closing

from opslib import hostio, state
from test_default_cli_flow import World, _run, _write


class RepairDeployTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.tmp.cleanup)

    def _deploy(self, *args):
        return _run(self.world, ["deploy", *args], euid=0, sudo_user="operator")

    def _puts(self):
        return [call for call in self.world.host.calls if call[:2] == ("couch", "PUT")]

    def test_l3_nonroot_is_denied_before_config_or_business(self):
        self.world.envfile.unlink()
        self.assertEqual(_run(self.world, ["deploy"], euid=1001)[0], 4)
        self.assertEqual(_run(self.world, ["deploy"], euid=0, sudo_user="ops-probe")[0], 4)
        self.assertEqual(_run(self.world, ["deploy"], euid=0, sudo_user="ops-agent")[0], 4)
        self.assertEqual(self.world.host.calls, [])
        self.assertFalse((self.world.state_dir / "ops.db").exists())

    def test_lock_busy_or_manual_stop_never_initializes_repository(self):
        self.world.host.run_fn = lambda args: hostio.CommandResult(10 if "cat" in args else 0, "", "")
        with state.maintenance_lock(self.world.host.lock_path):
            self.assertEqual(self._deploy("--init-backup-repo")[0], 3)
        self.assertFalse(any("init" in call[1] for call in self.world.host.calls if call[0] == "run"))
        self.assertEqual(_run(self.world, ["stop"])[0], 0)
        self.world.host.calls.clear()
        self.assertEqual(self._deploy("--init-backup-repo")[0], 3)
        self.assertEqual(self.world.host.calls, [])

    def test_version_record_must_match_full_image_refs(self):
        records = self.world.project / "docker" / "DEPLOYED_IMAGES.txt"
        records.write_text(records.read_text().replace("couchdb:3.5.1", "couchdb:3.4.0"))
        self.assertEqual(self._deploy()[0], 3)
        self.assertEqual(self._puts(), [])
        self.assertIn("3.4.0", records.read_text())

    def test_fifth_candidate_conflict_aborts_before_any_business_put(self):
        self._replace_mappings(5)
        _write(self.world.host.initial_vault_passwords_path,
               "vault-4\tsync-4\tfixture-a\nvault-4\tsync-4\tfixture-b\n", 0o600)
        code, output = self._deploy()
        self.assertEqual(code, 3, output)
        self.assertIn("密码条目", output)
        self.assertEqual(self._puts(), [])
        self.assertEqual(self.world.host.databases, set())

    def test_new_user_denied_on_real_readback_with_extra_role(self):
        couch = self.world.host.couch

        def extra_role(method, path, payload=None, **kw):
            result = couch(method, path, payload, **kw)
            if method == "GET" and "org.couchdb.user:" in path and result.status == 200:
                return hostio.HttpResult(200, dict(result.body, roles=["unexpected"]))
            return result

        self.world.host.couch = extra_role
        self.assertEqual(self._deploy()[0], 3)

    def test_conflicting_rotation_keeps_original_delivery_and_retries(self):
        self.assertEqual(self._deploy()[0], 0)
        path = self.world.host.initial_vault_passwords_path
        original = path.read_bytes()
        couch = self.world.host.couch

        def conflict(method, path, payload=None, **kw):
            if method == "PUT":
                return hostio.HttpResult(409, {})
            return couch(method, path, payload, **kw)

        self.world.host.couch = conflict
        self.assertEqual(_run(self.world, ["rotate-password", "notes"])[0], 3)
        self.assertEqual(path.read_bytes(), original)
        self.world.host.couch = couch
        code, out = _run(self.world, ["rotate-password", "notes"])
        self.assertEqual(code, 0, out)
        self.assertEqual(path.read_text().splitlines(),
                         ["notes\tsync-notes\t" + self.world.host.users["sync-notes"]["password"]])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_restart_clears_the_intent_and_the_current_window(self):
        for args in ([], ["--all"]):
            with self.subTest(args=args):
                world = self.world = World()
                self.addCleanup(world.tmp.cleanup)
                self.assertEqual(_run(world, ["stop", *args])[0], 0)
                world.host.clock += 20
                self.assertEqual(_run(world, ["restart", *args])[0], 0)
                with closing(state.open_state(world.state_dir / "ops.db")) as db:
                    self.assertEqual(db.execute("SELECT stop_mode FROM maintenance_state").fetchone()[0], "none")
                    self.assertEqual(db.execute("SELECT ended_at FROM maintenance_windows").fetchone()[0],
                                     world.host.clock)

    def _replace_mappings(self, count):
        rows = [{"db_name": f"vault-{i}", "user_name": f"sync-{i}"} for i in range(count)]
        raw = json.dumps(rows)
        old = self.world.env["VAULT_MAPPINGS"]
        self.world.env["VAULT_MAPPINGS"] = raw
        self.world.host.env["VAULT_MAPPINGS"] = raw
        env = self.world.envfile
        env.write_text(env.read_text().replace("VAULT_MAPPINGS=" + old, "VAULT_MAPPINGS=" + raw))
        return rows

    def test_five_members_recheck_on_repeat_deploy_without_new_puts(self):
        self._replace_mappings(5)
        code, output = self._deploy()
        self.assertEqual(code, 0, output)
        self.assertIn("跨库读写拒绝各 20", output)
        for _ in range(2):
            self.world.host.calls.clear()
            code, output = self._deploy()
            self.assertEqual(code, 0, output)
            self.assertEqual(self._puts(), [])
            self.assertEqual(len([c for c in self.world.host.calls if c[:2] == ("member", "POST")]), 25)

    def test_candidate_file_failure_blocks_initial_puts_and_rotation(self):
        from unittest.mock import patch
        import ops_engine

        original = ops_engine.write_atomic

        def fail_staging(path, *args):
            if str(path).endswith(".pending"):
                raise OSError("fixture")
            return original(path, *args)

        with patch.object(ops_engine, "write_atomic", side_effect=fail_staging):
            self.assertEqual(self._deploy()[0], 3)
            self.assertEqual(self._puts(), [])
        self.assertEqual(self._deploy()[0], 0)
        self.world.host.calls.clear()
        original_delivery = self.world.host.initial_vault_passwords_path.read_bytes()
        with patch.object(ops_engine, "write_atomic", side_effect=fail_staging):
            self.assertEqual(_run(self.world, ["rotate-password", "notes"])[0], 3)
            self.assertEqual(self._puts(), [])
        self.assertEqual(self.world.host.initial_vault_passwords_path.read_bytes(), original_delivery)

    def test_whole_service_restore_and_invalid_site_evidence(self):
        world = self.world
        self.assertEqual(_run(world, ["stop", "--all"])[0], 0)
        world.host.calls.clear()
        self.assertEqual(_run(world, ["start"])[0], 3)
        self.assertEqual(world.host.calls, [])
        probe = world.host.https_host_probe
        for failed in (lambda *a, **kw: 0, lambda *a, **kw: {"bad": "response"}):
            world.host.https_host_probe = failed
            self.assertEqual(_run(world, ["restart", "--all"])[0], 3)
            with closing(state.open_state(world.state_dir / "ops.db")) as db:
                self.assertEqual(db.execute("SELECT stop_mode FROM maintenance_state").fetchone()[0], "manual_stop_all")
                self.assertIsNone(db.execute("SELECT ended_at FROM maintenance_windows").fetchone()[0])
        world.host.https_host_probe = probe
        self.assertEqual(_run(world, ["restart", "--all"])[0], 0)
        self.assertEqual(_run(world, ["restart"])[0], 0)
        self.assertIn(("compose", ("restart", "couchdb")), world.host.calls)

    def test_compact_space_and_timeout_leave_only_confirmed_jobs_clear(self):
        from unittest.mock import patch
        from opslib import storage

        self._replace_mappings(2)
        world = self.world
        active = 200
        world.disk_free_bytes = storage.compact_required_bytes(active) + storage.MARGIN_BYTES - 1
        self.world.host.env["COMPACT_WAIT_TIMEOUT_SEC"] = "4"
        events = []
        in_flight = None
        can_finish = False

        class Clock:
            def now(self):
                return world.host.clock

            unix_now = now

            def sleep(self, seconds):
                world.host.clock += seconds

        def couch(method, path, payload=None, **kwargs):
            nonlocal in_flight
            if path == "/_up":
                return hostio.HttpResult(200, {"status": "ok"})
            if path == "/_active_tasks":
                tasks = [{"type": "database_compaction", "database": in_flight}] if in_flight and not can_finish else []
                return hostio.HttpResult(200, tasks)
            if method == "POST" and path.endswith("/_compact"):
                in_flight = path.split("/")[1]
                events.append(("post", in_flight))
                return hostio.HttpResult(202, {})
            db = path.strip("/")
            events.append(("get", db))
            return hostio.HttpResult(200, {"sizes": {"active": active},
                                           "compact_running": in_flight == db and not can_finish})

        world.host.couch = couch
        with patch.object(storage, "SystemClock", Clock):
            self.assertEqual(_run(world, ["compact", "all"])[0], 3)
            self.assertFalse(any(op == "post" for op, _ in events))
            world.disk_free_bytes += 1
            self.assertEqual(_run(world, ["compact", "all"])[0], 3)
            self.assertEqual([item for item in events if item[0] == "post"], [("post", "vault-0")])
            self.assertEqual(_run(world, ["restore-verify"])[0], 3)
            self.assertFalse(any(c[0] == "run" for c in world.host.calls))
            self.assertEqual(_run(world, ["collect"], isatty=False)[0], 0)
            with closing(state.open_state(world.state_dir / "ops.db")) as db:
                self.assertEqual(db.execute("SELECT active_job,job_target FROM maintenance_state").fetchone(),
                                 ("compact", "vault-0"))
            can_finish = True
            self.assertEqual(_run(world, ["collect"], isatty=False)[0], 0)
            events.clear()
            self.assertEqual(_run(world, ["compact", "all"])[0], 0)
        with closing(state.open_state(world.state_dir / "ops.db")) as db:
            self.assertEqual(db.execute("SELECT active_job,job_target FROM maintenance_state").fetchone(),
                             ("none", None))
        self.assertEqual(events, [("get", "vault-0"), ("post", "vault-0"), ("get", "vault-0"),
                                  ("get", "vault-1"), ("post", "vault-1"), ("get", "vault-1")])

    def test_deploy_rejects_directory_overlap_and_alias_before_changes(self):
        for case in ("data_root", "state", "db_link", "ancestor_link"):
            with self.subTest(case=case):
                self.world = World()
                self.addCleanup(self.world.tmp.cleanup)
                w = self.world
                w.data.chmod(0o750)
                setting = None
                if case in ("data_root", "state"):
                    setting = w.data if case == "data_root" else w.state_dir
                elif case == "db_link":
                    cfg = w.data / "couchdb-config"
                    (cfg / "local.ini").unlink()
                    cfg.rmdir()
                    outside = w.base / "outside-couchdb"
                    outside.mkdir()
                    cfg.symlink_to(outside, target_is_directory=True)
                else:
                    alias = w.base / "alias"
                    alias.symlink_to(w.data, target_is_directory=True)
                    setting = alias / "new-dashboard"
                if setting:
                    with w.envfile.open("a") as handle:
                        handle.write(f"DASHBOARD_DIR={setting}\n")
                version = w.project / "docker" / "DEPLOYED_IMAGES.txt"
                version.unlink()
                cmp_calls = []

                def repo(args):
                    if "cat" in args:
                        return hostio.CommandResult(0 if "init" in cmp_calls else 10, "", "")
                    if "init" in args:
                        cmp_calls.append("init")
                    return hostio.CommandResult(0, "", "")

                w.host.run_fn = repo
                code, _ = self._deploy("--init-backup-repo")
                actual = (code, w.data.stat().st_mode & 0o777, w.state_dir.stat().st_mode & 0o777,
                          version.exists(), len(cmp_calls), len(self._puts()), len(w.host.calls))
                self.assertIn(actual, ((3, 0o750, 0o700, False, 0, 0, 0),
                                      (4, 0o750, 0o700, False, 0, 0, 0)))

    def test_rotation_preserves_applied_candidate_during_unavailable_session(self):
        self._replace_mappings(2)
        self.assertEqual(self._deploy()[0], 0)
        host = self.world.host
        delivery = host.initial_vault_passwords_path
        pending = delivery.with_suffix(".pending")
        original = delivery.read_bytes()
        couch = host.couch
        puts = 0
        unavailable = False

        def fault(method, path, payload=None, **kw):
            nonlocal puts, unavailable
            if method == "PUT":
                puts += 1
                if puts == 1:
                    result = couch(method, path, payload, **kw)
                    unavailable = True
                    return result
                return hostio.HttpResult(409, {})
            if unavailable and path == "/_session" and kw.get("auth"):
                return hostio.HttpResult(503, {})
            return couch(method, path, payload, **kw)

        host.couch = fault
        rotate = ["rotate-password", "vault-0"]
        self.assertEqual(_run(self.world, rotate)[0], 3)
        candidate = pending.read_bytes()
        self.assertTrue(delivery.read_bytes() == original)
        self.assertEqual(_run(self.world, rotate)[0], 3)
        self.assertEqual((puts, pending.read_bytes() == candidate), (1, True))
        unavailable = False
        self.assertEqual(_run(self.world, rotate)[0], 0)
        self.assertEqual(puts, 1)
        self.assertFalse(pending.exists())
        entries = delivery.read_text().splitlines()
        self.assertTrue(all(row.split("\t")[2] == host.users[row.split("\t")[1]]["password"]
                            for row in entries))
        self.assertEqual(len(entries), 2)
        self.assertEqual(delivery.stat().st_mode & 0o777, 0o600)

    def test_couchdb_only_start_checks_dashboard_auth_without_touching_caddy(self):
        for name in ("start", "restart"):
            with self.subTest(name=name):
                self.world.host.calls.clear()
                self.world.host.probe["/ops-status/"] = 200
                code, out = _run(self.world, [name])
                self.assertEqual(code, 3)
                self.assertIn("看板", out)
                self.assertFalse(any("caddy" in call[1] for call in self.world.host.calls if call[0] == "compose"))

    def test_first_install_and_redeploy_keep_default_directory_modes(self):
        import shutil

        world = self.world
        shutil.rmtree(world.data)
        for _ in range(2):
            self.assertEqual(self._deploy()[0], 0)
            self.assertEqual(tuple(p.stat().st_mode & 0o777 for p in
                                   (world.data, world.dashboard, world.state_dir, world.secrets)),
                             (0o750, 0o755, 0o700, 0o700))

    def test_partial_or_wrong_member_session_cannot_replace_candidate(self):
        self.assertEqual(self._deploy()[0], 0)
        host = self.world.host
        delivery = host.initial_vault_passwords_path
        pending = delivery.with_suffix(".pending")
        couch = host.couch
        puts = 0
        reply = None

        def fault(method, path, payload=None, **kw):
            nonlocal puts
            if method == "PUT":
                puts += 1
            if path == "/_session" and kw.get("auth"):
                if isinstance(reply, BaseException):
                    raise reply
                if reply is not None:
                    return reply
            return couch(method, path, payload, **kw)

        host.couch = fault
        rotate = ["rotate-password", "notes"]
        candidate = None
        for partial in (
            hostio.HttpResult(200, None),
            hostio.HttpResult(401, {}),
            hostio.HttpResult(200, {"ok": True, "userCtx": {"name": "other", "roles": []}}),
            hostio.HttpResult(200, {"ok": True, "userCtx": {"name": "sync-notes", "roles": ["_admin"]}}),
            TimeoutError(),
        ):
            reply = partial
            self.assertEqual(_run(self.world, rotate)[0], 3)
            self.assertEqual(puts, 1)
            if candidate is None:
                candidate = pending.read_bytes()
            self.assertTrue(pending.read_bytes() == candidate, "候选文件发生变动")
        reply = hostio.HttpResult(503, {})
        self.assertEqual(self._deploy()[0], 3)
        self.assertEqual(puts, 1)
        self.assertTrue(pending.read_bytes() == candidate, "重复部署覆盖候选")
        reply = None
        self.assertEqual(_run(self.world, rotate)[0], 0)
        self.assertEqual(puts, 1)
        self.assertTrue(delivery.read_bytes() == candidate)

    def _use_repository_compose(self, world):
        from pathlib import Path

        compose = world.project / "docker" / "docker-compose.yml"
        template = Path(__file__).resolve().parents[1] / "docker" / compose.name
        image_digests = iter(("c" * 64, "c" * 64, "e" * 64))
        lines = [
            line.replace("__PENDING_HOST_DIGEST__", next(image_digests))
            if line.lstrip().startswith("image:") else line
            for line in template.read_text().splitlines()
        ]
        _write(compose, "\n".join(lines) + "\n")
        images = [line.split(":", 1)[1].strip() for line in lines if line.lstrip().startswith("image:")]
        _write(compose.with_name("DEPLOYED_IMAGES.txt"), "\n".join(dict.fromkeys(images)) + "\n")
        for relative in ("config/livesync.ini", "scripts/couchdb-init.sh"):
            _write(compose.parent / relative, (template.parent / relative).read_text())

    def test_deploy_validates_each_compose_file_mount_before_mutation(self):
        from opslib import storage

        for setting in ("ini_link", "init_link", "init_missing", "ancestor_link",
                        "ini_unreadable", "init_group_writable"):
            with self.subTest(setting=setting):
                world = self.world = World()
                self.addCleanup(world.tmp.cleanup)
                self._use_repository_compose(world)
                docker = world.project / "docker"
                images = docker / "DEPLOYED_IMAGES.txt"
                images.unlink()
                source = (docker / "config/livesync.ini" if setting.startswith("ini")
                          else docker / "scripts/couchdb-init.sh")
                target = None
                if setting in ("ini_link", "init_link"):
                    target = world.base / source.name
                    source.rename(target)
                    source.symlink_to(target)
                elif setting == "init_missing":
                    source.unlink()
                elif setting == "ini_unreadable":
                    source.chmod(0)
                elif setting == "init_group_writable":
                    source.chmod(0o664)
                else:
                    target = world.base / "outside-scripts"
                    source.parent.rename(target)
                    source.parent.symlink_to(target, target_is_directory=True)
                    target = target / source.name
                original = (target.read_bytes(), target.stat().st_mode) if target is not None else None
                source_mode = source.lstat().st_mode if setting != "init_missing" else None

                def repo(args):
                    if "cat" in args:
                        initialized = any(call[0] == "run" and "init" in call[1]
                                          for call in world.host.calls)
                        return hostio.CommandResult(0 if initialized else 10, "", "")
                    return hostio.CommandResult(0, "", "")

                world.host.run_fn = repo
                code, _ = self._deploy("--init-backup-repo")
                changes = tuple(sum(call[0] == kind and word in call[1] for call in world.host.calls)
                                for kind, word in (("run", "init"), ("compose", "up"),
                                                   ("compose", "stop"), ("compose", "couchdb-init")))
                problems = storage.source_problems(world.data, world.project)
                if setting == "ini_link":
                    self.assertEqual(problems.get("docker/config/livesync.ini"), "outside_root")
                self.assertEqual((code, changes, len(self._puts()), images.exists()),
                                 (3, (0, 0, 0, 0), 0, False))
                self.assertFalse(world.host.calls)
                if target is not None:
                    self.assertEqual((target.read_bytes(), target.stat().st_mode), original)
                self.assertEqual(source.lstat().st_mode if setting != "init_missing" else None, source_mode)

    def test_repository_compose_mounts_survive_first_and_repeat_deploy(self):
        import os
        from pathlib import Path
        from unittest.mock import patch

        world = self.world
        self._use_repository_compose(world)
        code, out = self._deploy()
        self.assertEqual(code, 0, out)
        credential = world.host.users["sync-notes"]["password"]
        world.host.calls.clear()
        ini = world.project / "docker/config/livesync.ini"
        init = world.project / "docker/scripts/couchdb-init.sh"
        original = Path.lstat

        def image_owner(retag):
            def lstat(path, *args, **kwargs):
                result = original(path, *args, **kwargs)
                if path != retag:
                    return result
                fields = list(result)
                fields[4] = fields[5] = 5984
                return os.stat_result(fields)
            return lstat

        # 初始化脚本保持工程属主，可写 ini 接受容器入口设定的 5984:5984。
        with patch.object(Path, "lstat", image_owner(init)):
            self.assertEqual(self._deploy()[0], 3)
        self.assertFalse(world.host.calls)
        with patch.object(Path, "lstat", image_owner(ini)):
            code, out = self._deploy()
        self.assertEqual(code, 0, out)
        self.assertTrue(world.host.users["sync-notes"]["password"] == credential, "成员凭据发生重置")
        self.assertFalse(self._puts())
