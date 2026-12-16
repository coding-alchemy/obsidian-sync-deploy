"""本轮 P0-1/P0-2 定向回归：读输出异常状态与超窗接管。"""
import tempfile
import unittest
from pathlib import Path

from opslib import commands, hostio, state, storage


class _BadStdout:
    def __iter__(self):
        raise OSError("read failed")

    def close(self):
        pass


class _Proc:
    def __init__(self, poll=None):
        self.stdout = _BadStdout()
        self._poll = poll

    def poll(self):
        return self._poll

    def wait(self):
        raise AssertionError("must not wait after stream read failure")


class RunResticStateTests(unittest.TestCase):
    def test_read_error_without_exit_evidence_is_unknown(self):
        with tempfile.TemporaryFile() as f:
            result = storage.run_restic(["restic", "backup"], f.fileno(),
                                        popen=lambda *a, **k: _Proc(None))
        self.assertEqual(result.process_state, "unknown")
        self.assertEqual(result.exit_code, 1)

    def test_read_error_with_poll_exit_is_exited(self):
        with tempfile.TemporaryFile() as f:
            result = storage.run_restic(["restic", "backup"], f.fileno(),
                                        popen=lambda *a, **k: _Proc(0))
        self.assertEqual(result.process_state, "exited")
        self.assertEqual(result.exit_code, 0)


class _RecoverHost:
    def __init__(self):
        self.up = 200

    def container_state(self, service):
        return "running"

    def now(self):
        return 100

    def compose(self, *args, **kwargs):
        return hostio.CommandResult(0, "", "")

    def couch(self, method, path):
        return hostio.HttpResult(self.up, {"ok": self.up == 200}, {})


class RecoverResidualTests(unittest.TestCase):
    def test_timeout_keeps_mark_then_health_200_clears_and_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = state.open_state(Path(tmp) / "ops.db")
            try:
                now = 100
                conn.execute("INSERT INTO backup_runs(id,started_at,trigger_source,finished_at) VALUES(1,1,'manual',NULL)")
                conn.execute("UPDATE maintenance_state SET active_job='backup',job_target='1',"
                             "job_prev_couchdb_up=1,job_started_at=1,job_deadline_at=5,job_pid=NULL WHERE id=1")
                conn.execute("INSERT INTO maintenance_windows(kind,run_id,started_at,deadline_at) VALUES('backup',1,1,5)")
                conn.commit()
                host = _RecoverHost()
                host.up = 503
                first = commands._recover_residual(conn, host, now)
                self.assertEqual(first, "backup_timeout")
                row = conn.execute("SELECT active_job FROM maintenance_state WHERE id=1").fetchone()
                self.assertEqual(row[0], "backup")
                host.up = 200
                second = commands._recover_residual(conn, host, now)
                self.assertIn(second, ("backup_timeout", "backup_recovered"))
                row = conn.execute("SELECT active_job FROM maintenance_state WHERE id=1").fetchone()
                self.assertIn(row[0], (None, "none"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
