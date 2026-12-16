"""restore-verify / restore-drill 的默认 CLI 成功路径（离线替身边界）。

全部从 ops_engine.main() 进入默认 HANDLERS，未注入 handlers。
"""
import io
import json
import os
import shutil
import unittest
from unittest import mock

from test_default_cli_flow import FULL, World, _run, _seed_state

from contextlib import closing
from opslib import hostio, state, storage


def _copy_restore_tree(world, target):
    """按 restic 还原后的两棵树布置源文件与目录。"""
    target = str(target)
    shutil.copytree(world.project, os.path.join(target, "opt", "obsidian-sync-deploy"))
    data = os.path.join(target, "var", "lib", "obsidian-livesync")
    for name in ("couchdb-data", "couchdb-config"):
        shutil.copytree(world.data / name, os.path.join(data, name))


class FakeDocker:
    """最小有状态 docker 边界：记录 run 生成的容器，支持 inspect/exec/rm/port。"""

    def __init__(self, world):
        self.world = world
        self.containers = {}
        self.fault = None
        self.removals = []
        self.downloads = 0
        self.runs = []
        self.exec_urls = []
        self.member = "sync-notes"

    def __call__(self, argv, timeout=60, cwd=None, env=None, pass_fds=None, input=None):
        args = [str(x) for x in argv]
        if not args:
            return hostio.CommandResult(0, "", "")
        if args[0] == "restic":
            if "stats" in args:
                return hostio.CommandResult(0, json.dumps({"total_size": 123456}), "")
            if "snapshots" in args:
                return hostio.CommandResult(0, json.dumps([{"id": FULL, "short_id": FULL[:8]}]), "")
            return hostio.CommandResult(0, "", "")
        if args[0] != "docker":
            if args[0] == "id":
                return hostio.CommandResult(0, "0\n", "")
            return hostio.CommandResult(0, "", "")
        sub = args[1] if len(args) > 1 else ""
        if sub == "run":
            self.runs.append(args.copy())
            assert pass_fds
            name = args[args.index("--name") + 1]
            label = next((a.split("=", 1)[1] for a in args if a.startswith("obsidian.restore.target=")), "")
            mounts = []
            for i, a in enumerate(args):
                if a == "-v" and i + 1 < len(args):
                    src, dst = args[i + 1].split(":", 1)
                    mounts.append({"Destination": dst, "Source": src})
            self.containers[name] = {
                "Name": "/" + name,
                "Id": f"{len(self.runs):064x}",
                "Config": {"Labels": {"obsidian.restore.target": label}},
                "Mounts": mounts,
                "HostConfig": {"NetworkMode": args[args.index("--network") + 1] if "--network" in args else "bridge"},
                "State": {"Running": True},
                "Port": "-p" in args and args[args.index("-p") + 1] == "127.0.0.1::5984",
            }
            if self.fault == "start":
                return hostio.CommandResult(124, "", "")
            return hostio.CommandResult(0, self.containers[name]["Id"] + "\n", "")
        if sub == "inspect":
            name = args[-1]
            if self.fault == "engine" or (self.fault == "after_rm" and self.removals):
                return hostio.CommandResult(1, "", "dial unix docker.sock: no such file or directory")
            data = self.containers.get(name)
            if data is None:
                data = next((item for item in self.containers.values() if item["Id"] == name), None)
            if data is not None:
                if self.fault == "label":
                    data = dict(data, Config={"Labels": {}})
                if self.fault == "mount":
                    data = dict(data, Mounts=[])
                return hostio.CommandResult(0, json.dumps([data]), "")
            return hostio.CommandResult(1, "[]", "Error: No such object: " + name)
        if sub == "rm":
            identifier = args[-1]
            name = next((n for n, item in self.containers.items() if item["Id"] == identifier), None)
            assert name is not None
            self.removals.append(name)
            if self.fault == "rm":
                return hostio.CommandResult(1, "", "failed")
            self.containers.pop(name, None)
            return hostio.CommandResult(0, "", "")
        if sub == "port":
            name = args[-2]
            c = self.containers.get(name)
            if c is None:
                c = next((item for item in self.containers.values() if item["Id"] == name), None)
            if c and c["State"]["Running"] and c["Port"] and c["HostConfig"]["NetworkMode"] != "none":
                return hostio.CommandResult(0, "127.0.0.1:49153\n", "")
            return hostio.CommandResult(1, "", "no binding")
        if sub == "exec":
            url = args[-1]
            self.exec_urls.append(url)
            assert input is not None and "user =" in input and "admin:pw" not in " ".join(args)
            if self.fault == "transport":
                return hostio.CommandResult(18, "200", "partial")
            if self.fault == "http":
                return hostio.CommandResult(0, "503", "")
            if url.endswith("/_security"):
                body = {"members": {"names": [self.member], "roles": []},
                        "admins": {"names": [], "roles": []}}
                if self.fault == "acl":
                    body["members"]["roles"] = ["unexpected"]
                code = 18 if self.fault == "security_transport" else 0
                return hostio.CommandResult(code, json.dumps(body) + ("\n200" if "-w" in args else ""), "")
            name = "foreign" if self.fault == "db_body" else url.rsplit("/", 1)[-1]
            return hostio.CommandResult(0, json.dumps({"db_name": name}) + "\n200", "")
        return hostio.CommandResult(0, "", "")


def _seed_complete_snapshot(world):
    conn = state.open_state(world.state_dir / "ops.db")
    conn.execute(
        "INSERT INTO backup_runs (started_at, finished_at, snapshot_id, is_complete,"
        " couchdb_restored, quiesced_manifest_json) VALUES (1, 2, ?, 1, 1, NULL)",
        (FULL,),
    )
    conn.commit()
    conn.close()


class RestoreFlowCliTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.tmp.cleanup)
        self.docker = FakeDocker(self.world)

    def _install(self, manifest="valid", modify=None):
        _seed_complete_snapshot(self.world)
        value = json.dumps(storage.manifest(self.world.data)) if manifest == "valid" else manifest
        with closing(state.open_state(self.world.state_dir / "ops.db")) as db, db:
            db.execute("UPDATE backup_runs SET quiesced_manifest_json=?", (value,))
        self.world.host.run = self.docker
        self.world.host.restore_http_ready = lambda port: port == 49153 and bool(self.docker.containers)

        def restore(argv, *, pass_fds, env, **kwargs):
            self.docker.downloads += 1
            assert len(pass_fds) == 1 and os.get_inheritable(pass_fds[0])
            assert env["RESTIC_PASSWORD_FILE"] == str(self.world.secrets / "password")
            from pathlib import Path
            target = Path(argv[argv.index("--target") + 1])
            _copy_restore_tree(self.world, target)
            if modify is not None:
                modify(target)
            return mock.Mock(stdout=io.StringIO(), wait=mock.Mock(return_value=0))

        self.world.restic = restore

    def _state(self):
        with closing(state.open_state(self.world.state_dir / "ops.db")) as db:
            return (db.execute("SELECT active_job,job_target FROM maintenance_state").fetchone(),
                    state.get_kv(db, storage.REUSE_RECORD_KEY))

    def test_cleanup_retains_exact_job_until_confirmed_absent(self):
        for fault in ("engine", "label", "mount", "rm", "after_rm"):
            with self.subTest(fault=fault):
                self.setUp()
                self._install()
                self.docker.fault = fault
                self.assertNotEqual(_run(self.world, ["restore-verify"])[0], 0)
                (job, target), record = self._state()
                self.assertEqual(job, "restore_verify")
                self.assertTrue(os.path.isdir(target))
                self.assertFalse(record)
                if fault in ("engine", "label", "mount"):
                    self.assertEqual(self.docker.removals, [])
                self.docker.fault = None
                self.assertEqual(_run(self.world, ["collect"], isatty=False)[0], 0)
                self.assertEqual(self._state()[0], ("none", None))
                self.assertEqual(self.docker.containers, {})
                self.assertTrue(os.path.isdir(target))

    def test_bad_file_baseline_never_starts_container(self):
        for manifest in (None, "malformed", json.dumps({})):
            with self.subTest(manifest=manifest):
                self.setUp()
                self._install(manifest)
                self.assertNotEqual(_run(self.world, ["restore-verify"])[0], 0)
                self.assertEqual(self.docker.runs, [])
                self.assertFalse(self._state()[1])

    def test_failed_engine_check_and_ambiguous_start_cannot_issue_record(self):
        for fault in ("transport", "security_transport", "http", "db_body", "acl", "start"):
            with self.subTest(fault=fault):
                self.setUp()
                self._install()
                self.docker.fault = fault
                self.assertNotEqual(_run(self.world, ["restore-verify"])[0], 0)
                self.assertEqual(self._state()[0], ("none", None))
                self.assertFalse(self._state()[1])
                self.assertEqual(len(self.docker.removals), 1)
                self.assertEqual(self.docker.containers, {})

    def test_manual_default_and_explicit_hold_lock_and_wait_on_a_live_port(self):
        for options in ([], ["--publish", "127.0.0.1::5984"]):
            with self.subTest(options=options):
                self.setUp()
                self._install()
                case = self

                class Confirmation(io.StringIO):
                    def readline(self):
                        name, container = next(iter(case.docker.containers.items()))
                        case.assertTrue(container["State"]["Running"])
                        case.assertTrue(case.docker(["docker", "port", name, "5984"]).ok)
                        with case.assertRaises(BlockingIOError):
                            with state.maintenance_lock(case.world.host.lock_path):
                                case.fail("人工抽验未持锁")
                        return "\n"

                code, output = _run(self.world, ["restore-drill", "--snapshot", FULL, *options],
                                    stdin=Confirmation())
                self.assertEqual(code, 0, output)
                self.assertIn("127.0.0.1:49153", output)
                self.assertEqual(self.docker.downloads, 1)
                self.assertEqual(self.docker.containers, {})

    def test_manual_cancel_and_interrupt_never_issue_record(self):
        class Interrupt(io.StringIO):
            def readline(self):
                raise KeyboardInterrupt()

        for stdin in ("", Interrupt()):
            with self.subTest(stdin=type(stdin).__name__):
                self.setUp()
                self._install()
                if isinstance(stdin, Interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        _run(self.world, ["restore-drill", "--snapshot", FULL], stdin=stdin)
                else:
                    self.assertNotEqual(_run(self.world, ["restore-drill", "--snapshot", FULL], stdin=stdin)[0], 0)
                self.assertEqual(self.docker.containers, {})
                self.assertFalse(self._state()[1])

    def test_explicit_old_snapshot_without_baseline_has_no_reuse_record(self):
        self._install(manifest=None)
        code, output = _run(self.world, ["restore-verify", "--snapshot", FULL])
        self.assertEqual(code, 0, output)
        self.assertIn("restored_ok_unverified_baseline", output)
        self.assertFalse(self._state()[1])
        self.assertEqual(self.docker.containers, {})

    def test_verify_uses_historical_mapping_and_its_fixed_image(self):
        self.docker.member = "sync-old"

        def historical(target):
            env = target / "opt/obsidian-sync-deploy/docker/.env"
            env.write_text(env.read_text().replace('"notes"', '"history"').replace('"sync-notes"', '"sync-old"'))

        self._install(modify=historical)
        code, output = _run(self.world, ["restore-verify"])
        self.assertEqual(code, 0, output)
        self.assertEqual(self.docker.exec_urls, ["http://127.0.0.1:5984/history",
                                                  "http://127.0.0.1:5984/history/_security"])
        run = self.docker.runs[0]
        self.assertEqual(run[run.index("--network") + 1], "none")
        self.assertNotIn("-p", run)
        self.assertEqual(run[-1], "couchdb:3.5.1@sha256:" + "c" * 64)

    def test_content_or_image_conflict_cannot_start_verification(self):
        def content(target):
            (target / "var/lib/obsidian-livesync/couchdb-data/doc.txt").write_text("modified")
        def image(target):
            path = target / "opt/obsidian-sync-deploy/docker/DEPLOYED_IMAGES.txt"
            path.write_text(path.read_text().replace("3.5.1", "3.4.0"))
        for modify in (content, image):
            with self.subTest(modify=modify):
                self.setUp()
                self._install(modify=modify)
                self.assertEqual(_run(self.world, ["restore-verify"])[0], 3)
                self.assertEqual(self.docker.runs, [])
                self.assertFalse(self._state()[1])

    def test_modified_reuse_requires_full_restore_space_and_redownload(self):
        from pathlib import Path

        self._install()
        self.assertEqual(_run(self.world, ["restore-verify"])[0], 0)
        directory = Path(json.loads(self._state()[1])["target_dir"])
        (directory / "var/lib/obsidian-livesync/couchdb-data/doc.txt").write_text("changed")
        self.world.disk_free_bytes = storage.MARGIN_BYTES + 123455
        self.assertEqual(_run(self.world, ["restore-drill", "--snapshot", FULL], stdin="\n")[0], 3)
        self.assertEqual(self.docker.downloads, 1)
        self.world.disk_free_bytes += 1
        self.assertEqual(_run(self.world, ["restore-drill", "--snapshot", FULL], stdin="\n")[0], 0)
        self.assertEqual(self.docker.downloads, 2)

    def test_restore_verify_default_main_success(self):
        self._install()
        code, out = _run(self.world, ["restore-verify"])
        self.assertEqual(code, 0, out)
        self.assertIn("恢复验证通过", out)
        self.assertEqual(len(self.docker.containers), 0)

    def test_restore_drill_default_main_success(self):
        self._install()
        code, out = _run(self.world, ["restore-verify"])
        self.assertEqual(code, 0, out)
        # verify 留下的复用记录；演练必须复用但不重新下载，并等待人工确认。
        code, out = _run(self.world, ["restore-drill", "--snapshot", FULL], stdin="ok\n")
        self.assertEqual(code, 0, out)
        self.assertIn("人工演练入口", out)
        self.assertEqual(self.docker.downloads, 1)
        self.assertEqual(len(self.docker.containers), 0)


    def test_renamed_restore_identity_is_not_cleared_or_removed(self):
        self._install()
        case = self

        class RenameBeforeAcknowledgement(io.StringIO):
            def readline(self):
                name = next(iter(case.docker.containers))
                case.original_name = name
                actual = case.docker.containers.pop(name)
                actual["Name"] = "/renamed-fixture"
                case.docker.containers["renamed-fixture"] = actual
                return "\n"

        code, _ = _run(self.world, ["restore-drill", "--snapshot", FULL], stdin=RenameBeforeAcknowledgement())
        self.assertEqual((code, len(self.docker.removals), len(self.docker.containers)), (3, 0, 1))
        self.assertEqual(self._state()[0][0], "restore_verify")
        self.assertFalse(self._state()[1])
        with closing(state.open_state(self.world.state_dir / "ops.db")) as db:
            persisted = db.execute("SELECT job_container_id FROM maintenance_state").fetchone()
        self.assertEqual(persisted, (self.docker.containers["renamed-fixture"]["Id"],))
        self.assertEqual(_run(self.world, ["collect"], isatty=False)[0], 0)
        self.assertEqual(self._state()[0][0], "restore_verify")
        self.assertEqual(self.docker.removals, [])
        actual = self.docker.containers.pop("renamed-fixture")
        actual["Name"] = "/" + self.original_name
        self.docker.containers[self.original_name] = actual
        self.assertEqual(_run(self.world, ["collect"], isatty=False)[0], 0)
        self.assertEqual(self._state()[0], ("none", None))
        self.assertEqual(len(self.docker.removals), 1)

    def test_reused_drill_checks_active_compaction_and_unknown_online(self):
        self._install()
        self.assertEqual(_run(self.world, ["restore-verify"])[0], 0)
        host = self.world.host
        couch = host.couch
        for status, tasks in ((200, [{"type": "database_compaction", "database": "notes"}]),
                              (503, None)):
            def compaction(method, path, payload=None, **kwargs):
                if path == "/_active_tasks":
                    return hostio.HttpResult(status, tasks)
                return couch(method, path, payload, **kwargs)
            host.couch = compaction
            before = len(self.docker.runs)
            self.assertEqual(_run(self.world, ["restore-drill", "--snapshot", FULL], stdin="\n")[0], 3)
            self.assertEqual((len(self.docker.runs), self.docker.downloads), (before, 1))
        self.assertEqual(_run(self.world, ["stop"])[0], 0)
        self.assertEqual(_run(self.world, ["restore-drill", "--snapshot", FULL], stdin="\n")[0], 0)
        self.assertEqual(self.docker.downloads, 1)


if __name__ == "__main__":
    unittest.main()
