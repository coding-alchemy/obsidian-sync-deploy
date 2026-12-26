"""P0-5：测试进程的默认生产路径隔离与未声明 I/O 记录。

unittest 在 import 测试模块后调用 setUpModule()。本模块把 ops_engine / opslib
里所有默认生产路径改到本次测试的临时树；任何对默认路径的意外访问都落在临时树内，
不可能命中真实主机。需要证明「零副作用」的用例再用 blocked_io() 记录子进程和
网络调用（并让它们失败），最后必须调用 assert_no_calls() 检查调用记录。
"""
from __future__ import annotations

import builtins
import contextlib
import fcntl
import io
import os
import socket
import sqlite3
import subprocess
import tempfile
import sys
import shutil
import urllib.request
import urllib.parse
from pathlib import Path
from unittest.mock import patch

_ORIGINAL = {}
_ROOT = None
_CALLS = []


def install():
    """把导入期缓存的默认路径常量全部重定向到临时树，并强制 DEPLOY_ENV_FILE 缺失。"""
    global _ROOT
    import ops_engine
    from opslib import deploy, hostio, storage

    _ROOT = Path(tempfile.mkdtemp(prefix="obsidian-sync-tests-"))
    _ORIGINAL["ops_engine"] = (ops_engine.DEPLOY_ROOT, ops_engine.DASHBOARD_DIR,
                               ops_engine.STATUS_JSON, ops_engine.LOG_SUMMARY_DIR,
                               ops_engine.CRON_PATH, ops_engine.SUDOERS_PATH)
    ops_engine.DEPLOY_ROOT = str(_ROOT / "opt" / "obsidian-sync-deploy")
    ops_engine.DASHBOARD_DIR = _ROOT / "var" / "lib" / "obsidian-livesync" / "dashboard"
    ops_engine.STATUS_JSON = ops_engine.DASHBOARD_DIR / "status.json"
    ops_engine.LOG_SUMMARY_DIR = ops_engine.DASHBOARD_DIR / "logs"
    ops_engine.CRON_PATH = _ROOT / "etc" / "cron.d" / "obsidian-livesync"
    ops_engine.SUDOERS_PATH = _ROOT / "etc" / "sudoers.d" / "obsidian-livesync"

    _ORIGINAL["deploy.DEPLOY_ENV_FILE"] = deploy.DEPLOY_ENV_FILE
    deploy.DEPLOY_ENV_FILE = str(_ROOT / "missing" / "docker.env")
    _ORIGINAL["hostio"] = (hostio.DEFAULT_ENV_FILE, hostio.DEFAULT_DATA_ROOT,
                           hostio.DEFAULT_PROJECT_ROOT, hostio.DEFAULT_SECRETS_DIR,
                           hostio.DEFAULT_CRON_PATH, hostio.DEFAULT_SUDOERS_PATH,
                           hostio.DEFAULT_LOGROTATE_PATH)
    hostio.DEFAULT_ENV_FILE = deploy.DEPLOY_ENV_FILE
    hostio.DEFAULT_DATA_ROOT = str(_ROOT / "var" / "lib" / "obsidian-livesync")
    hostio.DEFAULT_PROJECT_ROOT = str(_ROOT / "opt" / "obsidian-sync-deploy")
    hostio.DEFAULT_SECRETS_DIR = str(_ROOT / "etc" / "obsidian-backup")
    hostio.DEFAULT_CRON_PATH = str(_ROOT / "etc" / "cron.d" / "obsidian-livesync")
    hostio.DEFAULT_SUDOERS_PATH = str(_ROOT / "etc" / "sudoers.d" / "obsidian-livesync")
    hostio.DEFAULT_LOGROTATE_PATH = str(_ROOT / "etc" / "logrotate.d" / "obsidian-livesync")
    _ORIGINAL["storage"] = (storage.DATA_ROOT_DEFAULT, storage.PROJECT_ROOT_DEFAULT)
    storage.DATA_ROOT_DEFAULT = Path(hostio.DEFAULT_DATA_ROOT)
    storage.PROJECT_ROOT_DEFAULT = Path(hostio.DEFAULT_PROJECT_ROOT)

    _ORIGINAL["env"] = os.environ.copy()
    os.environ.clear()
    for key in ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR"):
        if key in _ORIGINAL["env"]:
            os.environ[key] = _ORIGINAL["env"][key]
    os.environ["HOME"] = str(_ROOT)
    os.environ["DEPLOY_ENV_FILE"] = deploy.DEPLOY_ENV_FILE
    os.environ["CRON_PATH"] = hostio.DEFAULT_CRON_PATH
    os.environ["SUDOERS_PATH"] = hostio.DEFAULT_SUDOERS_PATH
    os.environ["LOGROTATE_PATH"] = hostio.DEFAULT_LOGROTATE_PATH
    os.environ["OBSIDIAN_BACKUP_DIR"] = hostio.DEFAULT_SECRETS_DIR
    return _ROOT


def uninstall():
    global _ROOT
    import ops_engine
    from opslib import deploy, hostio, storage
    if "ops_engine" in _ORIGINAL and isinstance(_ORIGINAL["ops_engine"], tuple):
        (ops_engine.DEPLOY_ROOT, ops_engine.DASHBOARD_DIR, ops_engine.STATUS_JSON,
         ops_engine.LOG_SUMMARY_DIR, ops_engine.CRON_PATH,
         ops_engine.SUDOERS_PATH) = _ORIGINAL["ops_engine"]
    if "deploy.DEPLOY_ENV_FILE" in _ORIGINAL:
        deploy.DEPLOY_ENV_FILE = _ORIGINAL["deploy.DEPLOY_ENV_FILE"]
    if "hostio" in _ORIGINAL:
        (hostio.DEFAULT_ENV_FILE, hostio.DEFAULT_DATA_ROOT, hostio.DEFAULT_PROJECT_ROOT,
         hostio.DEFAULT_SECRETS_DIR, hostio.DEFAULT_CRON_PATH, hostio.DEFAULT_SUDOERS_PATH,
         hostio.DEFAULT_LOGROTATE_PATH) = _ORIGINAL["hostio"]
    if "storage" in _ORIGINAL:
        storage.DATA_ROOT_DEFAULT, storage.PROJECT_ROOT_DEFAULT = _ORIGINAL["storage"]
    if "env" in _ORIGINAL:
        os.environ.clear()
        os.environ.update(_ORIGINAL["env"])
    if _ROOT is not None:
        shutil.rmtree(_ROOT)
        _ROOT = None
    _ORIGINAL.clear()


@contextlib.contextmanager
def blocked_io(feishu=None, write_root=None, restic=None):
    """记录并拒绝未声明的子进程/网络调用；业务代码即使吞掉异常，记录仍在。

    用法::

        with blocked_io() as calls:
            ... call production entry ...
        assert calls == [] or assert_no_calls(calls)
    """
    global _CALLS
    calls = []
    _CALLS = calls

    def forbidden(label):
        def f(*args, **kwargs):
            calls.append((label,))
            raise AssertionError(f"unexpected {label}")
        return f

    saved = (subprocess.run, subprocess.Popen, socket.socket, socket.create_connection)
    from opslib import storage as _storage

    saved_defaults = _storage.run_restic.__defaults__
    def launch(argv, *args, **kwargs):
        if restic is not None and argv[:1] == ["restic"]:
            return restic(argv, *args, **kwargs)
        return forbidden("subprocess.Popen")(argv)

    if saved_defaults is not None and saved_defaults and saved_defaults[0] is subprocess.Popen:
        _storage.run_restic.__defaults__ = (launch,) + tuple(saved_defaults[1:])
    subprocess.run = forbidden("subprocess.run")
    subprocess.Popen = launch
    socket.socket = forbidden("socket.socket")
    socket.create_connection = forbidden("socket.create_connection")
    def http(request, *args, **kwargs):
        if feishu is not None and getattr(request, "full_url", "") == "https://example.invalid/hook":
            return feishu(request, *args, **kwargs)
        return forbidden("urllib.request.urlopen")(request)

    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(urllib.request, "urlopen", http))
            if write_root is not None:
                root = Path(write_root).resolve()

                def resolved(value, dir_fd=None):
                    path = Path(os.fsdecode(value))
                    if path.is_absolute() or dir_fd is None:
                        return path.resolve()
                    if sys.platform == "darwin":
                        base = fcntl.fcntl(dir_fd, getattr(fcntl, "F_GETPATH", 50), bytes(1024)).split(b"\0")[0]
                        return (Path(os.fsdecode(base)) / path).resolve()
                    return (Path("/proc/self/fd") / str(dir_fd) / path).resolve()

                def checked(fn, indices):
                    def check(*args, **kwargs):
                        path = kwargs.get("dir_fd")
                        if any(not resolved(args[index], path).is_relative_to(root) for index in indices):
                            return forbidden(fn.__name__)()
                        return fn(*args, **kwargs)
                    return check

                def checked_open(fn):
                    def check(file, mode="r", *args, **kwargs):
                        writes = any(flag in mode for flag in "wax+")
                        if not isinstance(file, int):
                            target = resolved(file)
                            if writes and not target.is_relative_to(root):
                                return forbidden("file.write")()
                            if (not writes and target.name in {".env", "restic.env", "password"}
                                    and not target.is_relative_to(root)):
                                return forbidden("file.read")()
                        return fn(file, mode, *args, **kwargs)
                    return check

                open_fd = os.open

                def checked_fd(path, flags, *args, **kwargs):
                    if (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
                            and not resolved(path, kwargs.get("dir_fd")).is_relative_to(root)):
                        return forbidden("os.open")()
                    return open_fd(path, flags, *args, **kwargs)

                connect = sqlite3.connect

                def checked_db(path, *args, **kwargs):
                    raw = os.fsdecode(path)
                    target = path
                    if raw.startswith("file:") and kwargs.get("uri", False):
                        parsed = urllib.parse.urlsplit(raw)
                        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                        if (parsed.scheme != "file" or parsed.netloc or parsed.fragment
                                or any(k != "mode" or v != "ro" for k, v in pairs)):
                            return forbidden("sqlite3.connect")()
                        file_path = urllib.parse.unquote(parsed.path, errors="strict")
                        if not file_path or "\x00" in file_path:
                            return forbidden("sqlite3.connect")()
                        target = Path(file_path)
                    if not resolved(target).is_relative_to(root):
                        return forbidden("sqlite3.connect")()
                    return connect(path, *args, **kwargs)

                for name, indices in (("mkdir", (0,)), ("unlink", (0,)), ("rmdir", (0,)),
                                      ("chmod", (0,)), ("chown", (0,)), ("replace", (0, 1))):
                    stack.enter_context(patch.object(os, name, checked(getattr(os, name), indices)))
                stack.enter_context(patch.object(os, "open", checked_fd))
                stack.enter_context(patch.object(io, "open", checked_open(io.open)))
                stack.enter_context(patch.object(builtins, "open", checked_open(builtins.open)))
                stack.enter_context(patch.object(sqlite3, "connect", checked_db))
            yield calls
    finally:
        subprocess.run, subprocess.Popen, socket.socket, socket.create_connection = saved
        if saved_defaults is not None:
            _storage.run_restic.__defaults__ = saved_defaults


def assert_no_calls(calls=None):
    actual = _CALLS if calls is None else calls
    assert not actual, f"未声明的进程/网络调用被记录: {actual!r}"
