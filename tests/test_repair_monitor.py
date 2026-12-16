"""默认巡检链路的发布竞争、历史、摘要和只读查询。"""
import json
import time
import unittest
from contextlib import closing

from opslib import hostio, state
from test_default_cli_flow import World, _FeishuResponse, _run, _seed_state
from test_repair_backup import BACKUP, Upload


class RepairMonitorTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.tmp.cleanup)
        _seed_state(self.world)
        self.world.host.databases.add("notes")

    def collect(self):
        return _run(self.world, ["collect"], isatty=False)

    def read(self):
        return json.loads((self.world.dashboard / "status.json").read_text())

    def test_slow_locked_out_collect_cannot_overwrite_completed_backup(self):
        world = self.world
        world.disk_free_gib = 20
        world.restic = Upload(world)
        scope = state.maintenance_lock(world.host.lock_path)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        observed = []

        def runner(args):
            if "snapshots" in args:
                from test_default_cli_flow import FULL
                return hostio.CommandResult(0, json.dumps([{"id": FULL}]), "")
            if "stats" in args:
                return hostio.CommandResult(0, '{"total_size":9216}', "")
            return hostio.CommandResult(0, "", "")

        world.host.run_fn = runner

        def delayed(request, **kwargs):
            if not observed:
                scope.__exit__(None, None, None)
                world.host.clock += 2
                observed.append(_run(world, BACKUP)[0])
                observed.append(self.read())
            raise OSError("delivery fixture")

        world.feishu = delayed
        self.assertEqual(self.collect()[0], 0)
        self.assertEqual(observed[0], 0)
        self.assertIsNotNone(observed[1]["backup"]["latest_complete"])
        self.assertEqual(self.read()["backup"], observed[1]["backup"])
        self.assertEqual(self.read()["cos"]["ref_dedup_bytes"], 9216)
        self.assertGreaterEqual(self.read()["sampled_at"], observed[1]["sampled_at"])
        page = (world.dashboard / "index.html").read_text()
        self.assertIn(observed[1]["backup"]["latest_complete"]["snapshot_id"], page)
        rc, result = _run(world, ["status", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(result), self.read())

    def test_history_rollup_retention_and_summary_delivery_retry(self):
        world = self.world
        now = world.host.clock
        yesterday = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
        stale = time.strftime("%Y-%m-%d", time.gmtime(now - 366 * 86400))
        with closing(state.open_state(world.state_dir / "ops.db")) as db, db:
            db.executemany(
                "INSERT INTO vault_samples(sampled_at,db_name,db_status,log_window_status,file_bytes,"
                " active_bytes,est_frag_bytes,win_ok_reqs) VALUES (?,'notes','ok','ok',?,200,200,7)",
                [(now - 86400, 400), (now - 2 * 86400, 350), (now - 33 * 86400, 200)])
            db.execute("INSERT INTO host_samples(sampled_at) VALUES (?)", (now - 33 * 86400,))
            db.execute("INSERT INTO vault_daily_rollup(day,db_name,max_file_bytes) VALUES (?,'notes',99)",
                       (stale,))
        with world.envfile.open("a") as handle:
            handle.write("SUMMARY_PUSH_ENABLED=1\nSUMMARY_PUSH_PERIOD=daily\n")
        responses = iter((b'{"code":false}', b'{"code":0}'))
        world.feishu = lambda request, **kw: _FeishuResponse(
            next(responses) if "巡检摘要" in json.loads(request.data)["content"]["text"] else b'{"code":0}')
        for iteration in range(3):
            self.assertEqual(self.collect()[0], 0)
            with closing(state.open_state(world.state_dir / "ops.db")) as db:
                self.assertEqual(db.execute(
                    "SELECT max_file_bytes,total_ok_reqs FROM vault_daily_rollup WHERE day=? AND db_name='notes'",
                    (yesterday,)).fetchone(), (400, 7))
                self.assertEqual(db.execute("SELECT count(*) FROM vault_samples WHERE sampled_at=?",
                                            (now - 33 * 86400,)).fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM host_samples WHERE sampled_at=?",
                                            (now - 33 * 86400,)).fetchone()[0], 0)
                self.assertFalse(db.execute("SELECT 1 FROM vault_daily_rollup WHERE day=?", (stale,)).fetchone())
                self.assertEqual(state.get_kv(db, "last_summary_push_period"),
                                 None if iteration == 0 else "daily:" + yesterday)
            world.host.clock += 300
        summaries = [r for r in world.feishu_calls if "巡检摘要" in r["content"]["text"]]
        self.assertEqual(len(summaries), 2)
        self.assertIn("7", summaries[0]["content"]["text"])
        self.assertIn("<svg", (world.dashboard / "index.html").read_text())

    def test_four_real_summaries_and_read_only_queries(self):
        world = self.world
        now = world.host.clock
        sentinel = "synthetic-sensitive-note.md"
        world.restic = Upload(world)
        world.host.run_fn = lambda argv: hostio.CommandResult(1, "", "") if "cat" in argv else None
        self.assertNotEqual(_run(world, BACKUP)[0], 0)
        compose = world.host.compose

        def with_logs(*args, **kwargs):
            if args[0] == "logs":
                self.assertEqual(args[-1], "couchdb")
                return hostio.CommandResult(
                    0, f"2023-11-14T22:13:20.000000000Z [error] {sentinel}\n", "")
            return compose(*args, **kwargs)

        world.host.compose = with_logs
        self.assertEqual(self.collect()[0], 0)
        with (world.caddylogs / "access.log").open("a") as log:
            for code in (200, 403):
                log.write(json.dumps({"ts": now + 3, "status": code,
                                      "request": {"method": "GET", "uri": "/notes/" + sentinel}}) + "\n")
        world.host.clock += 300
        self.assertEqual(self.collect()[0], 0)
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for root in (world.dashboard, world.state_dir)
                  for p in root.rglob("*") if p.is_file()}
        host_before = list(world.host.calls)
        feishu_before = list(world.feishu_calls)
        expected = {"couchdb": ("server_err", 1), "caddy": ("auth_err", 1),
                    "backup": ("server_err", 1), "monitor": ("ok", 2)}
        for source, (key, count) in expected.items():
            raw = (world.dashboard / "logs" / (source + ".json")).read_text()
            self.assertNotIn(sentinel, raw)
            summary = json.loads(raw)
            self.assertEqual(summary["counts"][key], count)
            self.assertGreaterEqual(summary["last_ts"], now)
        for _ in range(2):
            self.assertEqual(_run(world, ["status"])[0], 0)
            self.assertEqual(json.loads(_run(world, ["status", "--json"])[1]), self.read())
            for source in expected:
                rc, output = _run(world, ["logs", source])
                self.assertEqual(rc, 0)
                self.assertIn("last_ts", output)
                self.assertNotIn(sentinel, output)
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.read_bytes())
                                  for root in (world.dashboard, world.state_dir)
                                  for p in root.rglob("*") if p.is_file()})
        self.assertEqual(host_before, world.host.calls)
        self.assertEqual(feishu_before, world.feishu_calls)

    def test_weekly_summary_uses_completed_utc_week_and_is_opt_in(self):
        world = self.world
        now = world.host.clock
        with closing(state.open_state(world.state_dir / "ops.db")) as db, db:
            db.executemany(
                "INSERT INTO vault_samples(sampled_at,db_name,db_status,log_window_status,win_ok_reqs)"
                " VALUES (?,'notes','ok','ok',?)", ((now - 7 * 86400, 19), (now - 86400, 888)))
        self.assertEqual(self.collect()[0], 0)
        self.assertFalse(any("巡检摘要" in event["content"]["text"] for event in world.feishu_calls))
        with world.envfile.open("a") as config:
            config.write("SUMMARY_PUSH_ENABLED=1\nSUMMARY_PUSH_PERIOD=weekly\n")
        for _ in range(2):
            world.host.clock += 300
            self.assertEqual(self.collect()[0], 0)
        sent = [event["content"]["text"] for event in world.feishu_calls if "巡检摘要" in event["content"]["text"]]
        self.assertEqual(len(sent), 1)
        self.assertIn("成功 19", sent[0])
        self.assertNotIn("888", sent[0])
        with closing(state.open_state(world.state_dir / "ops.db")) as db:
            self.assertEqual(state.get_kv(db, "last_summary_push_period"), "weekly:2023-11-06")

    def test_backup_completion_does_not_turn_its_offline_sample_into_current_fault(self):
        world = self.world
        sampled = []
        world.host.run_fn = lambda args: hostio.CommandResult(
            0, '[{"id":"' + ("a1" * 32) + '"}]' if "snapshots" in args else '{"total_size":1}', "")

        class CollectWhileReading(Upload):
            def __iter__(self):
                world.host.clock += 300
                sampled.append(world.host.clock)
                assert self_case.collect()[0] == 0
                during = self_case.read()
                assert during["host"]["couchdb_up"] == 0
                assert self_case.alert(during, "couchdb_down")["state"] == "suppressed"
                yield from super().__iter__()

        self_case = self
        world.restic = CollectWhileReading(world)
        self.assertEqual(_run(world, BACKUP)[0], 0)
        post = self.read()
        page = (world.dashboard / "index.html").read_text()
        self.assertEqual(json.loads(_run(world, ["status", "--json"])[1]), post)
        self.assertEqual((post["sampled_at"], post["host"]["couchdb_up"]), (sampled[0], 0))
        self.assertEqual(post["maintenance"]["active_job"], "none")
        self.assertEqual(post["backup"]["attempt"]["couchdb_restored"], 1)
        self.assertEqual(post["host"]["couchdb_recovery"], "confirmed")
        self.assertIn("已确认恢复", page)
        self.assertEqual((self.alert(post, "couchdb_down")["state"], "存在故障" in page), ("healthy", False))
        with closing(state.open_state(world.state_dir / "ops.db")) as db:
            self.assertEqual(db.execute("SELECT sampled_at,couchdb_up FROM host_samples").fetchall(),
                             [(sampled[0], 0)])
            self.assertIsNone(db.execute(
                "SELECT last_notified_at FROM alert_states WHERE rule_id='couchdb_down'").fetchone()[0])
        world.host.clock += 300
        world.host.probe["/_up"] = 503
        self.assertEqual(self.collect()[0], 0)
        self.assertEqual(self.alert(self.read(), "couchdb_down")["state"], "firing")

    @staticmethod
    def alert(status, rule):
        return next(a for a in status["alerts"] if a["rule_id"] == rule)

    def test_disk_hysteresis_without_webhook_uses_new_observations(self):
        world = self.world
        with world.envfile.open("a") as config:
            config.write("FEISHU_WEBHOOK=\n")
        levels = []
        reopened = []
        pages = []
        for pct in (86, 75, 75, 60, 83):
            world.disk_free_gib = 100 - pct
            world.host.clock += 300
            self.assertEqual(self.collect()[0], 0)
            snapshot = self.read()
            self.assertEqual(json.loads(_run(world, ["status", "--json"])[1]), snapshot)
            levels.append(tuple(self.alert(snapshot, rule)["state"] for rule in ("disk_crit_85", "disk_warn_70")))
            pages.append(next(text for text in ("存在故障", "存在告警", "运行正常")
                              if text in (world.dashboard / "index.html").read_text()))
            with closing(state.open_state(world.state_dir / "ops.db")) as db:
                reopened.append(db.execute(
                    "SELECT rule_id,last_notified_at FROM alert_states WHERE target='disk' ORDER BY rule_id").fetchall())
        self.assertEqual(levels, [("firing", "suppressed"), ("healthy", "firing"), ("healthy", "firing"),
                                  ("healthy", "healthy"), ("healthy", "firing")])
        self.assertEqual(pages, ["存在故障", "存在告警", "存在告警", "运行正常", "存在告警"])
        self.assertEqual(reopened, [[("disk_crit_85", None), ("disk_warn_70", None)]] * 5)
        self.assertEqual(self.world.feishu_calls, [])

    def test_certificate_unknown_keeps_previous_alert_visible_until_recovered(self):
        world = self.world
        world.disk_free_gib = 40
        levels = []
        pages = []
        for days in (13, None, 14, 14):
            world.host.cert_days_left = lambda domain: days
            world.host.clock += 300
            self.assertEqual(self.collect()[0], 0)
            snap = self.read()
            levels.append(snap)
            pages.append((world.dashboard / "index.html").read_text())
            self.assertEqual(json.loads(_run(world, ["status", "--json"])[1]), snap)
        self.assertIsNone(levels[1]["host"]["cert_days_left"])
        self.assertEqual(self.alert(levels[1], "cert_expiring_14d")["state"], "unknown")
        self.assertFalse("运行正常" in pages[1], "证书缺测仍显示运行正常")
        self.assertTrue("待确认" in pages[1], "缺少待确认提示")
        self.assertIn("TLS 证书临近到期", pages[1])
        self.assertIn("运行正常", pages[2])
        sent = [event["content"]["text"].splitlines()[0] for event in world.feishu_calls
                if "cert_expiring_14d" in event["content"]["text"]]
        self.assertEqual(sent, ["ALERT", "RESOLVED"])
        with closing(state.open_state(world.state_dir / "ops.db")) as db:
            self.assertEqual(db.execute("SELECT is_active FROM alert_states WHERE target='cert'").fetchone(), (0,))

    def test_legacy_cert_alert_and_pending_recovery_have_distinct_public_state(self):
        import sqlite3

        world = self.world
        path = world.state_dir / "ops.db"
        path.unlink()
        legacy = "\n".join(line for line in state.SCHEMA_PATH.read_text().splitlines()
                           if "is_firing" not in line and "job_container_id" not in line)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(legacy)
            db.execute("INSERT INTO alert_states(alert_key,rule_id,target,severity,is_active,"
                       " first_triggered_at,last_notified_at,last_alert_at)"
                       " VALUES('cert_expiring_14d|cert','cert_expiring_14d','cert','WARNING',1,?,?,?)",
                       (world.host.clock - 300, world.host.clock - 290, world.host.clock - 290))
        world.disk_free_gib = 40
        world.host.cert_days_left = lambda _: None
        self.assertEqual(self.collect()[0], 0)
        unknown = self.alert(self.read(), "cert_expiring_14d")
        self.assertEqual((unknown["state"], unknown["continuity"]), ("unknown", "awaiting_evidence"))
        self.assertEqual(world.feishu_calls, [])

        world.host.cert_days_left = lambda _: 14
        world.host.clock += 300
        world.feishu = lambda *a, **kw: _FeishuResponse(b'{"code":8}')
        self.assertEqual(self.collect()[0], 0)
        recovered = self.alert(self.read(), "cert_expiring_14d")
        self.assertEqual((recovered["state"], recovered["continuity"]), ("healthy", "resolution_pending"))
        page = (world.dashboard / "index.html").read_text()
        self.assertTrue("运行正常" in page and "通知待重试" in page)
        self.assertIn("通知待重试", _run(world, ["status"])[1])
        with closing(state.open_state(path)) as db:
            self.assertEqual(db.execute("SELECT is_firing,is_active,last_notified_at FROM alert_states WHERE target='cert'"
                                        ).fetchone(), (0, 1, world.host.clock - 590))
            self.assertIn("job_container_id", {row[1] for row in db.execute("PRAGMA table_info(maintenance_state)")})
        world.host.clock += 300
        world.feishu = lambda *a, **kw: _FeishuResponse(b'{"code":0}')
        self.assertEqual(self.collect()[0], 0)
        self.assertNotIn("continuity", self.alert(self.read(), "cert_expiring_14d"))

    def test_backup_couchdb_recovery_does_not_hide_caddy_fault_or_assume_success(self):
        from test_default_cli_flow import FULL

        for recover in (True, False):
            with self.subTest(recover=recover):
                world = self.world = World()
                self.addCleanup(world.tmp.cleanup)
                world.disk_free_gib = 40
                world.host.probe["/ops-status/"] = 503
                world.host.run_fn = lambda args: hostio.CommandResult(
                    0, json.dumps([{"id": FULL}]) if "snapshots" in args else "{}", "")
                case = self

                class CollectWhileStopped(Upload):
                    def __iter__(self):
                        world.host.clock += 300
                        assert case.collect()[0] == 0
                        if not recover:
                            world.host.probe["/_up"] = 503
                        yield from super().__iter__()

                world.restic = CollectWhileStopped(world)
                self.assertEqual(_run(world, BACKUP)[0], 0 if recover else 3)
                snap = self.read()
                self.assertEqual(self.alert(snap, "caddy_down")["state"], "firing")
                self.assertEqual(snap["host"].get("couchdb_recovery"), "confirmed" if recover else None)
                self.assertEqual(snap["backup"]["attempt"]["couchdb_restored"], int(recover))

    def test_collect_crossing_backup_recovery_uses_the_same_couchdb_evidence(self):
        import io
        import threading
        from contextlib import contextmanager
        from unittest.mock import patch

        import ops_engine
        from test_default_cli_flow import FULL, _safety

        for scenario in ("new_failure", "delayed_stop_sample", "inspection_spans_recovery",
                         "http_after_slow_inspection", "failure_before_backup_finalization",
                         "recovery_probe_overlaps_failure"):
            with self.subTest(scenario=scenario):
                self.world = world = World()
                self.addCleanup(world.tmp.cleanup)
                _seed_state(world)
                world.host.databases.add("notes")
                world.disk_free_gib = 40
                start = world.host.clock
                arrived = threading.Event()
                release = threading.Event()
                events = []
                outcomes = []
                errors = []
                couch = world.host.couch
                container_state = world.host.container_state
                https = world.host.https_host_probe

                def collect():
                    try:
                        outcomes.append(ops_engine.main(["collect"], env=world.env, stdin=io.StringIO(),
                                                        stdout=io.StringIO(), isatty=False, euid=0))
                    except BaseException as exc:
                        errors.append(exc)

                collector = threading.Thread(target=collect, daemon=True)

                def block():
                    arrived.set()
                    if not release.wait(5):
                        raise AssertionError("巡检屏障超时")

                def certificate(_):
                    events.append(("collect_started", world.host.clock - start))
                    if scenario == "new_failure":
                        block()
                    return 90

                def inspected(service):
                    observing = threading.current_thread() is collector and service == "couchdb"
                    if (scenario == "failure_before_backup_finalization" and service == "couchdb"
                            and not observing and events == [("backup_200", 409)]):
                        events.append(("final_inspection_started", world.host.clock - start))
                        world.host.clock += 1
                        world.host.probe["/_up"] = 503
                        collector.start()
                        if not arrived.wait(5):
                            raise AssertionError("巡检未抵达 Caddy 屏障")
                        world.host.clock += 1
                        events.append(("final_inspection_running", world.host.clock - start))
                    if observing and scenario == "http_after_slow_inspection":
                        block()
                    result = container_state(service)
                    if observing:
                        events.append((f"observed_{result}", world.host.clock - start))
                        if scenario == "inspection_spans_recovery":
                            block()
                    return result

                def request(method, path, *args, **kwargs):
                    if path != "/_up":
                        return couch(method, path, *args, **kwargs)
                    side = "collect" if threading.current_thread() is collector else "backup"
                    if scenario == "recovery_probe_overlaps_failure" and side == "backup":
                        events.append(("backup_probe_started", world.host.clock - start))
                        world.host.clock += 1
                        world.host.probe["/_up"] = 503
                        collector.start()
                        if not arrived.wait(5):
                            raise AssertionError("巡检未抵达 Caddy 屏障")
                        world.host.clock += 1
                        world.host.probe["/_up"] = 200
                    result = couch(method, path, *args, **kwargs)
                    events.append((f"{side}_{result.status}", world.host.clock - start))
                    return result

                def caddy_probe(*args, **kwargs):
                    if (threading.current_thread() is collector
                            and scenario in ("delayed_stop_sample", "failure_before_backup_finalization",
                                             "recovery_probe_overlaps_failure")):
                        block()
                    return https(*args, **kwargs)

                def runner(args):
                    if "snapshots" in args:
                        return hostio.CommandResult(0, json.dumps([{"id": FULL}]), "")
                    if "stats" in args:
                        # stats 仅在已确认恢复并提交备份收尾之后执行。
                        events.append(("backup_finalized", world.host.clock - start))
                        world.host.clock += 1
                        if scenario in ("new_failure", "http_after_slow_inspection"):
                            world.host.probe["/_up"] = 503
                        release.set()
                        collector.join(5)
                        return hostio.CommandResult(0, '{"total_size":1}', "")
                    return hostio.CommandResult(0, "", "")

                def read_during_upload():
                    world.host.clock += 300
                    collector.start()
                    if not arrived.wait(5):
                        release.set()
                        collector.join(5)
                        raise AssertionError("巡检未抵达屏障")
                    world.host.clock += 2
                    yield json.dumps({"message_type": "summary", "snapshot_id": FULL})

                class UploadWithCollector(Upload):
                    def __iter__(self):
                        if scenario in ("failure_before_backup_finalization", "recovery_probe_overlaps_failure"):
                            yield from super().__iter__()
                        else:
                            yield from read_during_upload()

                world.host.cert_days_left = certificate
                world.host.container_state = inspected
                world.host.couch = request
                world.host.https_host_probe = caddy_probe
                world.host.run_fn = runner
                world.restic = UploadWithCollector(world)

                # 在原 I/O 护栏退出前回收线程，失败路径也不会访问真实边界。
                guard = _safety.blocked_io

                @contextmanager
                def guarded_collection(**kwargs):
                    with guard(**kwargs) as calls:
                        try:
                            yield calls
                        finally:
                            release.set()
                            if collector.ident is not None:
                                collector.join(5)

                with patch.object(_safety, "blocked_io", guarded_collection):
                    code, output = _run(world, BACKUP)
                self.assertFalse(collector.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual((code, outcomes), (0, [0]), output)
                expected_events = [("collect_started", 300)]
                if scenario in ("delayed_stop_sample", "inspection_spans_recovery"):
                    expected_events.append(("observed_exited", 300))
                expected_events.extend([("backup_200", 302), ("backup_finalized", 302)])
                if scenario in ("new_failure", "http_after_slow_inspection"):
                    expected_events.extend([("observed_running", 303), ("collect_503", 303)])
                sampled, probe_started, restored, ended = 300, 302, 302, 302
                if scenario == "failure_before_backup_finalization":
                    sampled, probe_started, restored, ended = 410, 409, 409, 411
                    expected_events = [("backup_200", 409), ("final_inspection_started", 409),
                                       ("collect_started", 410), ("observed_running", 410),
                                       ("collect_503", 410), ("final_inspection_running", 411),
                                       ("backup_finalized", 411)]
                elif scenario == "recovery_probe_overlaps_failure":
                    sampled, probe_started, restored, ended = 410, 409, 411, 411
                    expected_events = [("backup_probe_started", 409), ("collect_started", 410),
                                       ("observed_running", 410), ("collect_503", 410),
                                       ("backup_200", 411), ("backup_finalized", 411)]
                self.assertEqual(events, expected_events)

                with closing(state.open_state(world.state_dir / "ops.db")) as db:
                    self.assertEqual(db.execute("SELECT sampled_at,couchdb_up FROM host_samples").fetchall(),
                                     [(start + sampled, 0)])
                    self.assertEqual(db.execute("SELECT run_id, started_at, ended_at FROM maintenance_windows"
                                                ).fetchone(), (1, start, start + ended))
                    attempt = db.execute("SELECT id,is_complete,couchdb_restored,couchdb_restored_at,"
                                         " couchdb_recovery_probe_started_at FROM backup_runs").fetchone()
                    self.assertEqual(attempt, (1, 1, 1, start + restored, start + probe_started))
                    if sampled == 410:
                        observation = json.loads(state.get_kv(db, "collect_recovery"))
                        self.assertEqual(observation["couchdb_observed_at"], start + 410)
                    self.assertEqual(db.execute("SELECT active_job FROM maintenance_state").fetchone(), ("none",))
                    firing = db.execute("SELECT is_firing FROM alert_states WHERE alert_key='couchdb_down|couchdb'"
                                        ).fetchone()[0]
                notices = [call["content"]["text"].splitlines()[0] for call in world.feishu_calls
                           if call["content"]["text"].splitlines()[1:] == ["couchdb_down", "couchdb"]]
                snapshot = self.read()
                cli_code, cli = _run(world, ["status", "--json"])
                self.assertEqual(cli_code, 0)
                self.assertEqual(json.loads(cli), snapshot)
                page = (world.dashboard / "index.html").read_text()
                self.assertEqual((snapshot["host"]["couchdb_up"], snapshot["sampled_at"]), (0, start + sampled))
                actual = (firing, notices, self.alert(snapshot, "couchdb_down")["state"],
                          "存在故障" in page, "已确认恢复" in page)
                expected = {
                    "new_failure": (1, ["ALERT"], "firing", True, False),
                    "delayed_stop_sample": (0, [], "healthy", False, True),
                    "inspection_spans_recovery": (0, [], "unknown", False, False),
                    "http_after_slow_inspection": (1, ["ALERT"], "firing", True, False),
                    "failure_before_backup_finalization": (1, ["ALERT"], "firing", True, False),
                    "recovery_probe_overlaps_failure": (0, [], "unknown", False, False),
                }
                self.assertEqual(actual, expected[scenario], (restored, ended))
                if scenario in ("inspection_spans_recovery", "recovery_probe_overlaps_failure"):
                    self.assertEqual(snapshot["host"]["couchdb_recovery"], "awaiting_sample")
                    self.assertIn("待采样", page)
