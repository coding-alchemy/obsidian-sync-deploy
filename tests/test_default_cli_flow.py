"""从 ops_engine.main 进入默认 HANDLERS 的业务流成功用例（离线替身边界）。

这些用例不使用 handlers 注入：只把宿主机外部边界（hostio.Host 的进程/HTTP 端口）
换成有状态的本地替身，数据库、文件和状态机都走真实代码。
"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import ops_engine
import _safety
from opslib import commands, hostio, state, storage

FULL = "a1" * 32
HASH = "b" * 64


class SimHost(hostio.Host):
    """有状态的宿主机边界替身：不访问真实进程、网络或系统目录。"""

    def __init__(self, env):
        super().__init__(env)
        self.clock = 1700000000
        self.services = {"couchdb": "running", "caddy": "running"}
        self.calls = []
        self.databases = set()
        self.users = {}
        self.security = {}
        self.probe = {"/_up": 200, "/": 401, "/ops-status/": 401}
        self.run_fn = None

    def values(self):
        data = hostio.parse_env_text(Path(self.env_file).read_text(encoding="utf-8"))
        for key, value in self.env.items():
            if isinstance(value, str):
                data.setdefault(key, value)
        return data

    @property
    def meminfo_path(self):
        return self.state_dir / "meminfo"

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += int(seconds)

    def compose(self, *args, timeout=120):
        self.calls.append(("compose", args))
        words = list(args)
        if words == ["config", "--images"]:
            refs = [line.split(":", 1)[1].strip() for line in self.compose_file.read_text().splitlines()
                    if line.strip().startswith("image:")]
            return hostio.CommandResult(0, "\n".join(refs), "")
        if "stop" in words:
            for name in ("couchdb", "caddy"):
                if name in words:
                    self.services[name] = "exited"
        if "up" in words or "restart" in words:
            for name in ("couchdb", "caddy"):
                if name in words:
                    self.services[name] = "running"
        return hostio.CommandResult(0, "", "")

    def compose_ps(self, service=None):
        rows = [{"Service": k, "Name": k, "State": v} for k, v in self.services.items()]
        if service:
            rows = [r for r in rows if r["Service"] == service]
        return rows

    def container_state(self, service):
        return self.services.get(service)

    def https_host_probe(self, domain, timeout=5, path="/_up"):
        return self.probe.get(path, 200)

    def cert_days_left(self, domain):
        return 90

    def run(self, argv, timeout=60, cwd=None, env=None, pass_fds=None, input=None):
        self.calls.append(("run", tuple(str(x) for x in argv)))
        if self.run_fn is not None:
            return self.run_fn(list(argv))
        if argv and str(argv[0]) == "id":
            return hostio.CommandResult(0, "0\n", "")
        return hostio.CommandResult(0, "", "")

    def couch(self, method, path, payload=None, timeout=5, *, auth=None):
        if auth is not None:
            user, password = auth
            self.calls.append(("member", method, path, user))
            doc = self.users.get(user, {})
            if not password or doc.get("password") != password:
                return hostio.HttpResult(401, {"error": "unauthorized", "reason": "Invalid fixture credentials"})
            if path == "/_session":
                return hostio.HttpResult(200, {"ok": True, "userCtx": {"name": user, "roles": doc["roles"]}})
            db = path.strip("/").split("/")[0]
            if user not in self.security.get(db, {}).get("members", {}).get("names", []):
                return hostio.HttpResult(403, {})
            if method == "GET":
                return hostio.HttpResult(200, {"db_name": db, "doc_count": 0, "update_seq": 0})
            if method == "POST" and payload == {"docs": []}:
                return hostio.HttpResult(201, [])
            return hostio.HttpResult(400, {})
        self.calls.append(("couch", method, path))
        if path == "/_up":
            return hostio.HttpResult(self.probe.get("/_up", 200), {"ok": True})
        if path == "/_session":
            return hostio.HttpResult(200, {"ok": True, "userCtx": {"name": "admin",
                                                                  "roles": ["_admin"]}})
        if path == "/_active_tasks":
            return hostio.HttpResult(200, [])
        if path.startswith("/_users/org.couchdb.user:"):
            user = path.rsplit(":", 1)[1]
            if method == "GET":
                if user in self.users:
                    return hostio.HttpResult(200, self.users[user])
                return hostio.HttpResult(404, {"error": "not_found"})
            if method == "PUT":
                body = dict(payload or {})
                body.setdefault("_rev", "1-a")
                self.users[user] = body
                return hostio.HttpResult(201, {"ok": True})
        if path.endswith("/_security") and method == "GET":
            name = path[1:-len("/_security")]
            if name in self.security:
                return hostio.HttpResult(200, self.security[name])
            return hostio.HttpResult(404, {"error": "not_found"})
        if path.endswith("/_security") and method == "PUT":
            name = path[1:-len("/_security")]
            self.security[name] = payload
            return hostio.HttpResult(201, {"ok": True})
        name = path.lstrip("/")
        if method == "GET":
            if name in self.databases:
                return hostio.HttpResult(200, {"db_name": name})
            return hostio.HttpResult(404, {"error": "not_found"})
        if method == "PUT":
            self.databases.add(name)
            return hostio.HttpResult(201, {"ok": True})
        if method == "POST":
            return hostio.HttpResult(202, {"ok": True})
        return hostio.HttpResult(400, {"error": "bad"})


def _write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)


class World:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.base = base
        self.project = base / "opt" / "obsidian-sync-deploy"
        self.data = base / "var" / "lib" / "obsidian-livesync"
        self.secrets = base / "etc" / "obsidian-backup"
        self.state_dir = self.data / "state"
        self.dashboard = self.data / "dashboard"
        self.caddylogs = self.data / "caddy-logs"
        self.cron = base / "etc" / "cron.d" / "obsidian-livesync"
        self.sudoers = base / "etc" / "sudoers.d" / "obsidian-livesync"
        self.logrotate = base / "etc" / "logrotate.d" / "obsidian-livesync"
        for d in (self.state_dir, self.dashboard, self.caddylogs, self.secrets):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700 if d is self.secrets or d is self.state_dir else 0o755)

        compose = ("services:\n"
                   "  couchdb:\n    image: couchdb:3.5.1@sha256:" + "c" * 64 + "\n"
                   "  couchdb-init:\n    image: obsidian-init:1.0@" + "sha256:" + "d" * 64 + "\n"
                   "  caddy:\n    image: caddy:2.10.2@sha256:" + "e" * 64 + "\n")
        _write(self.project / "docker" / "docker-compose.yml", compose)
        _write(self.project / "docker" / "config" / "Caddyfile",
               "vault.example.test {\n  reverse_proxy <VAULT_ALT>\n}\n")
        _write(self.project / "docker" / "config" / "livesync.ini", "x=1\n")
        _write(self.project / "docker" / "scripts" / "couchdb-init.sh", "#!/bin/bash\nexit 0\n")
        _write(self.project / "DEPLOYED_COMMIT", "a" * 40 + "\n")
        _write(self.project / "docker" / "DEPLOYED_IMAGES.txt",
               "couchdb:3.5.1@sha256:" + "c" * 64 + "\n"
               "obsidian-init:1.0@sha256:" + "d" * 64 + "\n"
               "caddy:2.10.2@sha256:" + "e" * 64 + "\n")
        (self.data / "couchdb-data").mkdir(exist_ok=True)
        (self.data / "couchdb-config").mkdir(exist_ok=True)
        _write(self.data / "couchdb-data" / "doc.txt", "abc")
        _write(self.data / "couchdb-config" / "local.ini", "x")
        _write(self.caddylogs / "access.log", "")

        _write(self.secrets / "restic.env",
               "RESTIC_REPOSITORY=s3:https://example.invalid/bucket\n"
               "AWS_ACCESS_KEY_ID=x\nAWS_SECRET_ACCESS_KEY=y\n", 0o600)
        _write(self.secrets / "password", "pw\n", 0o600)

        mappings = json.dumps([{"db_name": "notes", "user_name": "sync-notes"}])
        envfile = self.project / "docker" / ".env"
        _write(envfile,
               "COUCHDB_USER=admin\nCOUCHDB_PASSWORD=pw\nCOUCHDB_DOMAIN=example.test\n"
               "ACME_EMAIL=ops@example.test\nDASHBOARD_USER=dash\nDASHBOARD_PASSWORD_HASH=$2b$12$" + "a" * 53 + "\n"
               "VAULT_MAPPINGS=" + mappings + "\n"
               "BACKUP_WINDOW_SEC=3600\nFEISHU_WEBHOOK=https://example.invalid/hook\n"
               "ACTIVE_MONITOR_VAULTS=notes\n", 0o600)
        self.envfile = envfile
        self.env = {
            "DEPLOY_ENV_FILE": str(envfile),
            "OPS_PROJECT_ROOT": str(self.project),
            "DATA_ROOT": str(self.data),
            "STATE_DIR": str(self.state_dir),
            "DASHBOARD_DIR": str(self.dashboard),
            "CADDY_LOG_DIR": str(self.caddylogs),
            "OBSIDIAN_BACKUP_DIR": str(self.secrets),
            "RESTIC_ENV_FILE": str(self.secrets / "restic.env"),
            "RESTIC_PASSWORD_FILE": str(self.secrets / "password"),
            "CRON_PATH": str(self.cron), "SUDOERS_PATH": str(self.sudoers),
            "LOGROTATE_PATH": str(self.logrotate),
            "VAULT_MAPPINGS": mappings,
        }
        self.host = SimHost(self.env)
        _write(self.host.meminfo_path, "MemAvailable: 1024 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
        self.feishu_calls = []
        self.feishu = lambda request, **kwargs: _FeishuResponse(b'{"code":0}')
        self.restic = None
        self.disk_free_gib = 20


class _FeishuResponse(io.BytesIO):
    status = 200

    def getcode(self):
        return self.status


def _run(world, argv, isatty=True, internal=False, stdin=None, euid=0, sudo_user=None):
    out = io.StringIO()
    env = dict(world.env)
    if sudo_user:
        env["SUDO_USER"] = sudo_user

    def feishu(request, **kwargs):
        world.feishu_calls.append(json.loads(request.data))
        return world.feishu(request, **kwargs)

    with contextlib.ExitStack() as stack:
        env_fixture = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TMPDIR") if key in os.environ}
        env_fixture["HOME"] = str(world.base)
        stack.enter_context(mock.patch.dict(os.environ, env_fixture, clear=True))
        stack.enter_context(mock.patch("os.chown"))
        calls = stack.enter_context(_safety.blocked_io(
            feishu=feishu, write_root=world.base, restic=world.restic))
        for attr, val in {
            "DEFAULT_ENV_FILE": str(world.envfile), "DEFAULT_PROJECT_ROOT": str(world.project),
            "DEFAULT_DATA_ROOT": str(world.data), "DEFAULT_SECRETS_DIR": str(world.secrets),
            "DEFAULT_CRON_PATH": str(world.cron), "DEFAULT_SUDOERS_PATH": str(world.sudoers),
            "DEFAULT_LOGROTATE_PATH": str(world.logrotate),
        }.items():
            stack.enter_context(mock.patch.object(hostio, attr, val))
        for attr, val in {
            "DASHBOARD_DIR": world.dashboard, "STATUS_JSON": world.dashboard / "status.json",
            "LOG_SUMMARY_DIR": world.dashboard / "logs", "DEPLOY_ROOT": str(world.project),
            "CRON_PATH": world.cron, "SUDOERS_PATH": world.sudoers,
        }.items():
            stack.enter_context(mock.patch.object(ops_engine, attr, val))
        try:
            stack.enter_context(mock.patch.object(commands, "_host", lambda call, host=None: world.host))
            free_bytes = getattr(world, "disk_free_bytes", world.disk_free_gib * 1024**3)
            stack.enter_context(mock.patch("os.statvfs", return_value=SimpleNamespace(
                f_blocks=100 * 1024**3, f_frsize=1, f_bavail=free_bytes)))
            code = ops_engine.main(list(argv), env=env,
                                   stdin=stdin if hasattr(stdin, "readline") else io.StringIO(stdin or ""),
                                   stdout=out, isatty=isatty, euid=euid)
        finally:
            _safety.assert_no_calls(calls)
    return code, out.getvalue()


def _seed_state(world):
    conn = state.open_state(world.state_dir / "ops.db")
    conn.close()


def _backup_process(argv, *, pass_fds, env, **kwargs):
    assert argv[0] == "restic" and len(pass_fds) == 1 and os.get_inheritable(pass_fds[0])
    assert env["RESTIC_PASSWORD_FILE"].endswith("/password")
    summary = json.dumps({"message_type": "summary", "snapshot_id": FULL}) + "\n"
    return mock.Mock(stdout=io.StringIO(summary), wait=mock.Mock(return_value=0))


class DefaultCliFlowTests(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.tmp.cleanup)

    def test_deploy_default_main_success(self):
        code, out = _run(self.world, ["deploy"])
        self.assertEqual(code, 0, out)
        self.assertIn("部署完成", out)
        self.assertIn("notes", self.world.host.databases)

    def test_rotate_password_default_main_success(self):
        _seed_state(self.world)
        self.world.host.users["sync-notes"] = {"_rev": "1-a", "name": "sync-notes",
                                                "type": "user", "roles": []}
        code, out = _run(self.world, ["rotate-password", "notes"])
        self.assertEqual(code, 0, out)

    def test_start_default_main_success(self):
        _seed_state(self.world)
        code, out = _run(self.world, ["start"])
        self.assertEqual(code, 0, out)

    def test_stop_default_main_success(self):
        _seed_state(self.world)
        code, out = _run(self.world, ["stop"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.world.host.services["couchdb"], "exited")

    def test_restart_default_main_success(self):
        _seed_state(self.world)
        code, out = _run(self.world, ["restart"])
        self.assertEqual(code, 0, out)

    def test_backup_default_main_success(self):
        _seed_state(self.world)
        self.world.host.run_fn = self._backup_run

        self.world.restic = _backup_process
        code, out = _run(self.world, ["backup", "--window-minutes", "30"])
        self.assertEqual(code, 0, out)

    def _backup_run(self, argv):
        if "snapshots" in argv:
            return hostio.CommandResult(0, json.dumps([{"id": FULL, "short_id": FULL[:8]}]), "")
        if "stats" in argv:
            return hostio.CommandResult(0, json.dumps({"total_size": 1234}), "")
        if "cat" in argv:
            return hostio.CommandResult(0, "config", "")
        return hostio.CommandResult(0, "", "")

    def test_scheduled_backup_default_main_success(self):
        _seed_state(self.world)
        conn = state.open_state(self.world.state_dir / "ops.db")
        state.set_kv(conn, "backup_schedule_enabled", "1", 1)
        conn.commit()
        conn.close()
        self.world.host.run_fn = self._backup_run

        self.world.restic = _backup_process
        code, out = _run(self.world, ["scheduled-backup"], isatty=False, internal=True)
        self.assertEqual(code, 0, out)

    def test_enable_backup_schedule_default_main_success(self):
        _seed_state(self.world)
        conn = state.open_state(self.world.state_dir / "ops.db")
        conn.execute("INSERT INTO backup_runs (started_at, is_complete, couchdb_restored) "
                     "VALUES (1, 1, 1)")
        conn.commit()
        conn.close()
        code, out = _run(self.world, ["enable-backup-schedule"])
        self.assertEqual(code, 0, out)

    def test_pause_resume_backup_default_main_success(self):
        _seed_state(self.world)
        code, out = _run(self.world, ["pause-backup"])
        self.assertEqual(code, 0, out)
        code, out = _run(self.world, ["resume-backup"])
        self.assertEqual(code, 0, out)

    def test_test_alert_default_main_success(self):
        self.world.host.calls = []
        code, out = _run(self.world, ["test-alert"])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.world.feishu_calls), 1)

    def test_collect_default_main_success(self):
        self.world.disk_free_gib = 1
        _seed_state(self.world)
        self.world.host.couch = lambda method, path, payload=None, timeout=5: (
            hostio.HttpResult(200, {"db_name": "notes", "doc_count": 1, "doc_del_count": 0,
                                    "update_seq": 1, "sizes": {"active": 10, "file": 20,
                                                               "external": 0}})
            if path == "/notes" else hostio.HttpResult(200, {"ok": True}))
        code, out = _run(self.world, ["collect"], isatty=False, internal=True)
        self.assertEqual(code, 0, out)

    def test_compact_default_main_success(self):
        _seed_state(self.world)
        world = self.world

        def couch(method, path, payload=None, timeout=5):
            if path == "/_active_tasks":
                return hostio.HttpResult(200, [])
            if path == "/notes" and method == "GET":
                return hostio.HttpResult(200, {"db_name": "notes", "compact_running": False,
                                               "sizes": {"active": 0}})
            if path == "/notes/_compact" and method == "POST":
                return hostio.HttpResult(202, {"ok": True})
            return hostio.HttpResult(404, {})

        world.host.couch = couch

        class Clock:
            def now(self): return 0.0
            def unix_now(self): return 1700000000
            def sleep(self, seconds): pass

        with mock.patch.object(storage, "SystemClock", Clock):
            code, out = _run(world, ["compact", "notes"])
        self.assertEqual(code, 0, out)

    def test_all_default_handlers_reachable(self):
        names = ("deploy", "rotate-password", "start", "stop", "restart", "backup",
                 "scheduled-backup", "enable-backup-schedule", "pause-backup", "resume-backup",
                 "test-alert", "collect", "compact", "restore-verify", "restore-drill")
        for name in names:
            self.assertTrue(callable(ops_engine.HANDLERS[name]))


if __name__ == "__main__":
    unittest.main()
