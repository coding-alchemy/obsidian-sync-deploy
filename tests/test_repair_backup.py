"""通过默认 CLI 验证备份中断、原子收尾、实际采样与失败记账。"""
import json
import os
import unittest
from contextlib import closing

from opslib import hostio, state
import test_default_cli_flow as flow
from test_default_cli_flow import FULL, World, _run

BACKUP = ["backup", "--window-minutes", "30"]


class Upload:
    def __init__(self, world, fault=None, exit_status=None):
        self.world = world
        self.fault = fault
        self.exit_status = exit_status
        self.events = []
        self.stdout = self

    def __call__(self, argv, *, pass_fds, env, **kwargs):
        self.events.append("spawn")
        assert len(pass_fds) == 1 and os.get_inheritable(pass_fds[0])
        assert "AWS_PROFILE" not in env and env["RESTIC_PASSWORD_FILE"] == str(self.world.secrets / "password")
        assert len(argv[4:argv.index("--tag")]) == 8
        if self.fault == "spawn":
            raise FileNotFoundError()
        return self

    def __iter__(self):
        self.events.append("read")
        self.world.host.clock += 409
        if self.fault not in (None, "spawn"):
            raise self.fault()
        yield json.dumps({"message_type": "summary", "snapshot_id": FULL})

    def wait(self):
        self.events.append("wait")
        return 0

    def poll(self):
        self.events.append("poll")
        return self.exit_status

    def close(self):
        self.events.append("close")


class RepairBackupTests(unittest.TestCase):
    def world(self):
        world = World()
        self.addCleanup(world.tmp.cleanup)
        world.host.run_fn = flow.DefaultCliFlowTests()._backup_run
        return world

    def db(self, world):
        return closing(state.open_state(world.state_dir / "ops.db"))

    def collect(self, world):
        return _run(world, ["collect"], isatty=False)

    def test_upload_exit_evidence_controls_restart(self):
        for fault, status, restart in ((KeyboardInterrupt, None, False), (OSError, None, False),
                                       (OSError, 1, True), ("spawn", None, True)):
            with self.subTest(fault=fault, status=status):
                world = self.world()
                world.restic = Upload(world, fault, status)
                if fault is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        _run(world, BACKUP)
                else:
                    self.assertNotEqual(_run(world, BACKUP)[0], 0)
                self.assertEqual(world.host.services["couchdb"], "running" if restart else "exited")
                with self.db(world) as db:
                    job = db.execute("SELECT active_job FROM maintenance_state").fetchone()[0]
                    self.assertEqual(job, "none" if restart else "backup")

    def test_backup_atomic_finalization_and_retry(self):
        for update in ("UPDATE OF couchdb_restored ON backup_runs",
                       "UPDATE OF ended_at ON maintenance_windows",
                       "UPDATE OF stop_duration_sec ON backup_runs",
                       "UPDATE OF active_job ON maintenance_state WHEN NEW.active_job='none'"):
            with self.subTest(update=update):
                world = self.world()
                world.restic = Upload(world)
                with self.db(world) as db, db:
                    db.execute("INSERT INTO maintenance_windows(kind,started_at) VALUES ('manual_stop', 10)")
                    db.execute("CREATE TRIGGER reject_finalize BEFORE " + update +
                               " BEGIN SELECT RAISE(ABORT,'fixture'); END")
                self.assertNotEqual(_run(world, BACKUP)[0], 0)
                with self.db(world) as db, db:
                    self.assertEqual(db.execute(
                        "SELECT started_at,finished_at,is_complete,couchdb_restored,stop_duration_sec FROM backup_runs"
                    ).fetchone(), (1700000000, 1700000409, 1, None, None))
                    self.assertEqual(db.execute("SELECT active_job,job_target FROM maintenance_state").fetchone(),
                                     ("backup", "1"))
                    self.assertEqual(db.execute("SELECT ended_at FROM maintenance_windows ORDER BY id").fetchall(),
                                     [(None,), (None,)])
                    db.execute("DROP TRIGGER reject_finalize")
                self.assertEqual(self.collect(world)[0], 0)
                with self.db(world) as db:
                    self.assertEqual(db.execute(
                        "SELECT is_complete,couchdb_restored,stop_duration_sec FROM backup_runs"
                    ).fetchall(), [(1, 1, 409)])
                    self.assertEqual(db.execute("SELECT ended_at FROM maintenance_windows ORDER BY id").fetchall(),
                                     [(None,), (1700000409,)])
                self.assertEqual(world.restic.events.count("spawn"), 1)

    def test_preflight_records_failure_without_stopping(self):
        world = self.world()
        (world.project / "DEPLOYED_COMMIT").unlink()
        self.assertNotEqual(_run(world, BACKUP)[0], 0)
        self.assertFalse(any(call[0] == "compose" for call in world.host.calls))
        with self.db(world) as db:
            self.assertEqual(db.execute(
                "SELECT is_complete,error_summary FROM backup_runs").fetchone(),
                (0, "stage=source category=source_read exit=1"))
            self.assertEqual(db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    def test_recovery_publishes_fresh_health_and_does_not_repeat_start(self):
        world = self.world()
        world.restic = Upload(world)
        real_compose = world.host.compose
        recover = False

        def compose(*args, **kwargs):
            if args[0] == "up" and not recover:
                offline = hostio.CommandResult(1, "", "")
                world.host.calls.append(("compose", args))
                return offline
            result = real_compose(*args, **kwargs)
            if args[0] == "up":
                world.host.probe["/_up"] = 200
            return result

        world.host.compose = compose
        world.host.probe["/_up"] = 503
        world.feishu = lambda *a, **kw: (_ for _ in ()).throw(OSError("network fixture"))
        self.assertNotEqual(_run(world, BACKUP)[0], 0)
        self.assertEqual(self.collect(world)[0], 0)
        recover = True
        world.host.clock += 10
        self.assertEqual(self.collect(world)[0], 0)
        status = json.loads((world.dashboard / "status.json").read_text())
        self.assertEqual(status["host"]["couchdb_up"], 1)
        self.assertFalse(any(a["rule_id"] == "couchdb_down" and a["state"] == "firing"
                             for a in status["alerts"]))
        before = world.host.calls.count(("compose", ("up", "-d", "--no-deps", "couchdb")))
        world.host.clock += 10
        self.assertEqual(self.collect(world)[0], 0)
        self.assertEqual(world.host.calls.count(("compose", ("up", "-d", "--no-deps", "couchdb"))), before)
        with self.db(world) as db:
            self.assertEqual(db.execute("SELECT is_complete,couchdb_restored FROM backup_runs").fetchone(), (1, 1))
            self.assertEqual(db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "none")

    def test_reader_lock_remains_held_across_parent_return(self):
        world = self.world()
        upload = Upload(world, OSError)
        retained = []

        def hold_descriptor(argv, *, pass_fds, **kwargs):
            retained.append(os.dup(pass_fds[0]))
            return upload(argv, pass_fds=pass_fds, **kwargs)

        world.restic = hold_descriptor
        self.assertNotEqual(_run(world, BACKUP)[0], 0)
        try:
            self.assertEqual(self.collect(world)[0], 0)
            self.assertEqual(world.host.services["couchdb"], "exited")
            self.assertFalse(any(c[:2] == ("compose", ("up", "-d", "--no-deps", "couchdb"))
                                 for c in world.host.calls))
            with self.db(world) as db:
                self.assertEqual(db.execute("SELECT active_job FROM maintenance_state").fetchone()[0], "backup")
        finally:
            os.close(retained[0])
        self.assertEqual(self.collect(world)[0], 0)
        self.assertEqual(world.host.services["couchdb"], "running")

    def test_stop_failure_and_original_manual_stop_never_start_service(self):
        for manually_stopped in (False, True):
            with self.subTest(manually_stopped=manually_stopped):
                world = self.world()
                world.restic = Upload(world)
                if manually_stopped:
                    self.assertEqual(_run(world, ["stop"])[0], 0)
                else:
                    world.host.compose = lambda *args, **kw: hostio.CommandResult(1, "", "fixture")
                result = _run(world, BACKUP)[0]
                self.assertEqual(result, 0 if manually_stopped else 3)
                self.assertFalse(any(c[0] == "compose" and c[1][0] == "up" for c in world.host.calls))
                self.assertEqual(world.host.services["couchdb"], "exited" if manually_stopped else "running")
                with self.db(world) as db:
                    self.assertEqual(db.execute("SELECT stop_mode FROM maintenance_state").fetchone()[0],
                                     "manual_stop" if manually_stopped else "none")

    def test_expired_during_preflight_does_not_stop_or_replace_complete_record(self):
        world = self.world()
        world.restic = Upload(world)
        self.assertEqual(_run(world, BACKUP)[0], 0)
        self.assertEqual(_run(world, ["enable-backup-schedule"])[0], 0)
        with world.envfile.open("a") as handle:
            handle.write("BACKUP_WINDOW_SEC=1\n")
        original = world.host.run_fn

        def slow_repository(argv):
            if "cat" in argv:
                world.host.clock += 4
            return original(argv)

        world.host.run_fn = slow_repository
        world.host.calls.clear()
        self.assertEqual(_run(world, ["scheduled-backup"], isatty=False)[0], 3)
        self.assertFalse(any(c[0] == "compose" and c[1][0] == "stop" for c in world.host.calls))
        with self.db(world) as db:
            self.assertEqual(db.execute("SELECT snapshot_id,is_complete FROM backup_runs ORDER BY id").fetchall(),
                             [(FULL, 1), (None, 0)])

    def test_cos_failure_keeps_previous_published_size_and_marks_stale(self):
        world = self.world()
        world.restic = Upload(world)
        old = world.host.run_fn
        stats = iter((hostio.CommandResult(0, '{"total_size":9216}', ""), hostio.CommandResult(1, "", "")))
        world.host.run_fn = lambda argv: next(stats) if "stats" in argv else old(argv)
        for stale in ("0", "1"):
            self.assertEqual(_run(world, BACKUP)[0], 0)
            with self.db(world) as db:
                self.assertEqual(state.get_kv(db, "cos_ref_dedup_bytes"), "9216")
                self.assertEqual(state.get_kv(db, "cos_stats_stale"), stale)
            status = json.loads((world.dashboard / "status.json").read_text())
            self.assertEqual(status["cos"], {"ref_dedup_bytes": 9216, "stale": stale})

    def test_schedule_idempotence_pause_receipt_and_resume(self):
        from opslib import storage

        world = self.world()
        world.restic = Upload(world)
        self.assertEqual(_run(world, ["pause-backup"])[0], 0)
        with self.db(world) as db:
            self.assertIsNone(storage.pause_receipt(db))
            self.assertEqual(state.get_kv(db, "backup_paused"), "1")
        self.assertEqual(_run(world, ["resume-backup"])[0], 0)
        self.assertEqual(_run(world, BACKUP)[0], 0)
        for _ in range(2):
            self.assertEqual(_run(world, ["enable-backup-schedule"])[0], 0)
        self.assertEqual(sum(line.startswith("20 3 * * * ") for line in world.cron.read_text().splitlines()), 1)
        self.assertEqual(_run(world, ["pause-backup"])[0], 0)
        with self.db(world) as db:
            self.assertEqual(storage.pause_receipt(db)["full_id"], FULL)
        world.host.calls.clear()
        self.assertEqual(_run(world, BACKUP)[0], 3)
        self.assertEqual(_run(world, ["scheduled-backup"], isatty=False)[0], 3)
        self.assertEqual(world.host.calls, [])
        self.assertEqual(_run(world, ["resume-backup"])[0], 0)
        with self.db(world) as db:
            self.assertIsNone(storage.pause_receipt(db))
            self.assertEqual(state.get_kv(db, "backup_paused"), "0")

    def test_deadline_rechecked_after_first_dashboard_replace(self):
        from pathlib import Path
        from unittest.mock import patch

        for delay in (4, 1, 0):
            with self.subTest(delay=delay):
                world = self.world()
                world.restic = Upload(world)
                base = world.host.clock
                with world.envfile.open("a") as cfg:
                    cfg.write("BACKUP_WINDOW_SEC=1\n")
                with self.db(world) as db, db:
                    db.execute("INSERT INTO backup_runs(started_at,finished_at,is_complete,snapshot_id)"
                               " VALUES(1,2,1,?)", (FULL,))
                    state.set_kv(db, "backup_schedule_enabled", "1", base)
                original = os.replace
                delayed = False
                stops = []
                compose = world.host.compose

                def replace(source, target, *args, **kwargs):
                    nonlocal delayed
                    if not delayed and Path(target) == world.dashboard / "status.json":
                        world.host.clock += delay
                        delayed = True
                    return original(source, target, *args, **kwargs)

                def mark_stop(*args, **kwargs):
                    if args[0] == "stop":
                        stops.append(world.host.clock - base)
                    return compose(*args, **kwargs)

                world.host.compose = mark_stop
                with patch.object(os, "replace", side_effect=replace):
                    rc = _run(world, ["scheduled-backup"], isatty=False)[0]
                with self.db(world) as db:
                    attempts = db.execute("SELECT is_complete,couchdb_restored FROM backup_runs ORDER BY id").fetchall()
                    windows = db.execute("SELECT count(*) FROM maintenance_windows").fetchone()[0]
                    marker = db.execute("SELECT active_job FROM maintenance_state").fetchone()[0]
                ups = sum(c[0] == "compose" and c[1][0] == "up" for c in world.host.calls)
                if delay:
                    self.assertEqual((rc, stops, ups, world.restic.events, windows, marker, attempts),
                                     (3, [], 0, [], 0, "none", [(1, None), (0, None)]))
                else:
                    self.assertEqual((rc, stops, windows, marker), (0, [0], 1, "none"))

    def test_failed_stop_running_requires_health_before_clearing_job(self):
        for status in (503, 200):
            with self.subTest(status=status):
                world = self.world()
                world.restic = Upload(world)
                world.host.probe["/_up"] = status
                compose = world.host.compose
                actions = []

                def fail_stop(*args, **kwargs):
                    actions.append(args[0])
                    if args[0] == "stop":
                        return hostio.CommandResult(1, "", "")
                    return compose(*args, **kwargs)

                world.host.compose = fail_stop
                self.assertEqual(_run(world, BACKUP)[0], 3)
                with self.db(world) as db:
                    before = db.execute(
                        "SELECT is_complete,couchdb_restored,active_job FROM backup_runs,maintenance_state"
                    ).fetchone()
                self.assertEqual(before, (0, 0, "backup") if status == 503 else (0, 1, "none"))
                if status == 503:
                    self.assertEqual(self.collect(world)[0], 0)
                    world.host.probe["/_up"] = 200
                    self.assertEqual(self.collect(world)[0], 0)
                    with self.db(world) as db:
                        self.assertEqual(db.execute(
                            "SELECT backup_runs.id,is_complete,couchdb_restored,active_job "
                            "FROM backup_runs, maintenance_state").fetchall(), [(1, 0, 1, "none")])
                self.assertEqual(sum(action == "up" for action in actions), 0)
                self.assertFalse(world.restic.events)

    def test_manual_stop_conflicting_with_running_rejects_both_backups(self):
        for flags in ([], ["--all"]):
            with self.subTest(flags=flags):
                world = self.world()
                world.restic = Upload(world)
                with self.db(world) as db, db:
                    state.set_kv(db, "backup_schedule_enabled", "1", world.host.clock)
                self.assertEqual(_run(world, ["stop", *flags])[0], 0)
                world.host.probe["/"] = 503
                self.assertEqual(_run(world, ["start", *flags])[0], 3)
                self.assertEqual(world.host.services["couchdb"], "running")
                world.host.calls.clear()
                observed = [_run(world, BACKUP)[0],
                            _run(world, ["scheduled-backup"], isatty=False)[0]]
                forbidden = [c[1][0] for c in world.host.calls
                             if c[0] == "compose" and c[1][0] in ("up", "stop")]
                self.assertEqual((observed, forbidden, world.restic.events), ([3, 3], [], []))
                with self.db(world) as db:
                    self.assertEqual(db.execute("SELECT stop_mode,active_job FROM maintenance_state").fetchone(),
                                     ("manual_stop_all" if flags else "manual_stop", "none"))
                    self.assertEqual(db.execute("SELECT kind,ended_at FROM maintenance_windows").fetchall(),
                                     [("manual_stop", None)])
                world.host.probe["/"] = 401
                self.assertEqual(_run(world, ["start", *flags])[0], 0)

    def test_deadline_abort_sql_failure_rolls_back_and_keeps_takeover_marker(self):
        from pathlib import Path
        from unittest.mock import patch

        world = self.world()
        now = world.host.clock
        with world.envfile.open("a") as config:
            config.write("BACKUP_WINDOW_SEC=1\n")
        with self.db(world) as db, db:
            state.set_kv(db, "backup_schedule_enabled", "1", now)
            db.execute("CREATE TRIGGER fail_clear BEFORE UPDATE OF active_job ON maintenance_state"
                       " WHEN OLD.active_job='backup' AND NEW.active_job='none'"
                       " BEGIN SELECT RAISE(ABORT,'fixture'); END")
        world.restic = Upload(world)
        original = os.replace

        def replace(source, target, *args, **kwargs):
            if Path(target) == world.dashboard / "status.json":
                world.host.clock = now + 4
            return original(source, target, *args, **kwargs)

        with patch.object(os, "replace", side_effect=replace):
            self.assertEqual(_run(world, ["scheduled-backup"], isatty=False)[0], 3)
        self.assertFalse(world.restic.events)
        self.assertFalse(any(c[0] == "compose" and c[1][0] in ("stop", "up") for c in world.host.calls))
        with self.db(world) as db, db:
            self.assertEqual(db.execute("SELECT id,finished_at,couchdb_restored FROM backup_runs").fetchall(),
                             [(1, None, None)])
            self.assertEqual(db.execute("SELECT active_job,job_target FROM maintenance_state").fetchone(),
                             ("backup", "1"))
            self.assertEqual(db.execute("SELECT count(*) FROM maintenance_windows").fetchone(), (0,))
            db.execute("DROP TRIGGER fail_clear")
        self.assertEqual(self.collect(world)[0], 0)
        with self.db(world) as db:
            self.assertEqual(db.execute("SELECT id,is_complete FROM backup_runs").fetchall(), [(1, 0)])
            self.assertEqual(db.execute("SELECT active_job FROM maintenance_state").fetchone(), ("none",))

    def test_stop_exit_17_is_retained_when_status_query_fails(self):
        world = self.world()
        world.restic = Upload(world)
        compose = world.host.compose
        container_state = world.host.container_state
        lost_state = False
        actions = []

        def stop_failed(*args, **kwargs):
            nonlocal lost_state
            actions.append(args[0])
            if args[0] == "stop":
                lost_state = True
                return hostio.CommandResult(17, "", "fixture diagnostic to redact")
            return compose(*args, **kwargs)

        def uncertain(service):
            if service == "couchdb" and lost_state:
                raise hostio.HostError("fixture cannot inspect service")
            return container_state(service)

        def read_state():
            with self.db(world) as db:
                return db.execute(
                    "SELECT run.id, run.finished_at, run.restic_exit_code,run.error_summary,"
                    " run.is_complete,run.couchdb_restored,maintenance.active_job"
                    " FROM backup_runs run, maintenance_state maintenance"
                ).fetchone()

        world.host.compose = stop_failed
        world.host.container_state = uncertain
        self.assertEqual(_run(world, BACKUP)[0], 3)
        before = read_state()
        lost_state = False
        world.host.clock += 30
        self.assertEqual(self.collect(world)[0], 0)
        after = read_state()
        diagnosis = "stage=stop category=unknown exit=17"
        self.assertEqual(before, (1, world.host.clock - 30, 17, diagnosis, 0, 0, "backup"))
        self.assertEqual(after, (*before[:5], 1, "none"))
        self.assertEqual([action for action in actions if action in ("up", "stop")], ["stop"])
        self.assertEqual(world.restic.events, [])
