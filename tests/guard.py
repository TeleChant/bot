"""Keep tests away from the network, a running ComfyUI and the files of the Bot.

A test that forgets to replace a request must fail, and not only on a computer where
something answers. The program handles most errors itself, so this one is no Exception,
and the test also fails if something caught it.
"""

import os
import socket
import sys
import unittest
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from weakref import WeakSet

from tests import __path__ as tests_path

ROOT = Path(tests_path[0]).resolve().parent
DATA = ROOT / "data"
ENV = ROOT / ".env"
configured_home = Path(os.environ.get("TELECHANT_HOME", ""))
EXTRA_SETTINGS = (
    tuple(
        (home / ".env", home / "data")
        for home in {
            Path(os.path.abspath(configured_home)),
            Path(os.path.realpath(configured_home)),
        }
    )
    if configured_home.is_absolute()
    else ()
)
LOCAL = ("127.0.0.1", "::1", "localhost", "0.0.0.0", "::", "")
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
CHANGES = {
    *("os.mkdir", "os.rename", "os.link", "os.symlink", "os.remove"),
    *("os.rmdir", "os.truncate", "os.chmod", "shutil.copyfile"),
}
found = []  # What was stopped since the last test.
ports = set()  # Servers that belong to a test.
servers = WeakSet()
listener_pids = {}


class Blocked(BaseException):
    pass


def block(text):
    found.append(text)
    raise Blocked(text)


@contextmanager
def allow_port(port, *, pid=None):
    """Let a test reach a server that it started in another process."""
    port = int(port)
    if port == 8188:
        block("A test tried to allow port 8188")
    ports.add(port)
    if pid is not None:
        listener_pids[port] = pid
    try:
        yield
    finally:
        ports.discard(port)
        listener_pids.pop(port, None)


def permitted_port(port):
    return port != 8188 and (
        port in ports
        or any(
            server.fileno() != -1 and server.getsockname()[1] == port
            for server in list(servers)
        )
    )


def check(address):
    if not isinstance(address, tuple):
        return  # Such as a Unix socket.
    host, port = address[:2]
    if host not in LOCAL or not permitted_port(int(port)):
        block(f"A test connected to {host}:{port}")


def protected_path(path, *, resolve=False, directory=True):
    try:
        path = Path(os.path.abspath(os.fsdecode(path)))
        if resolve:
            path = path.resolve()
    except (TypeError, ValueError, OSError, RuntimeError):
        return False
    for env, data in ((ENV, DATA), *EXTRA_SETTINGS):
        if path == env or (path.is_relative_to(data) and (directory or path != data)):
            return True
    return False


def audit(event, args):
    if event == "open":
        path, _, flags = args
        writing = bool((flags or 0) & WRITES)
        protected = protected_path(path, directory=writing) or protected_path(
            path, resolve=True, directory=writing
        )
        if not protected:
            return
        if writing:
            block("A test opened real Bot settings for writing")
        # Product startup has a normal path for absent settings.
        raise FileNotFoundError("Real Bot settings are hidden from tests")
    elif event in CHANGES:
        paths = [path for path in args[:2] if isinstance(path, (str, bytes, Path))]
        if args[-1] != -1 and isinstance(args[-1], int):
            # The name belongs to an open folder, as when a whole folder is removed.
            paths = [path for path in paths if os.path.isabs(path)]
    else:
        return
    for path in paths:
        if protected_path(path) or protected_path(path, resolve=True):
            block(f"A test changed data/ of this checkout ({event})")


def install():
    for key in list(os.environ):
        if key.startswith(("COMFY", "TELEGRAM_", "TELECHANT_")):
            del os.environ[key]

    import psutil

    from app.comfy import comfy_launch, desktop

    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    bind, find, run = socket.socket.bind, socket.getaddrinfo, unittest.TestCase.run

    def guarded_listener(port):
        # Fixtures declare who owns their server. Never enumerate host listeners.
        pid = listener_pids.get(port)
        return psutil.Process(pid) if pid is not None else None

    def guarded_process_iter(*args, **kwargs):
        block("A test tried to enumerate host processes")

    def guarded_connect(self, address):
        check(address)
        return connect(self, address)

    def guarded_connect_ex(self, address):
        check(address)
        return connect_ex(self, address)

    def guarded_bind(self, address):
        if isinstance(address, tuple):
            host, port = address[:2]
            if host not in ("127.0.0.1", "::1", "localhost") or int(port) == 8188:
                block(f"A test tried to bind to {host}:{port}")
        result = bind(self, address)
        if isinstance(address, tuple):
            servers.add(self)
        return result

    def guarded_find(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name is not None and name not in LOCAL:
            if name.endswith(".invalid"):
                raise socket.gaierror("This name never exists")
            try:
                socket.inet_pton(
                    socket.AF_INET6 if ":" in name else socket.AF_INET, name
                )
            except OSError:
                block(f"A test looked for {name}")
        return find(host, *args, **kwargs)

    def guarded_run(self, result=None):
        found.clear()
        result = run(self, result)
        if found and result is not None:
            text = "; ".join(dict.fromkeys(found))
            result.addFailure(self, (AssertionError, AssertionError(text), None))
        return result

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
    socket.socket.bind = guarded_bind
    socket.getaddrinfo = guarded_find
    comfy_launch.listener_process = guarded_listener

    @wraps(desktop.registration_files)
    def guarded_registration_files():
        return ()  # Only synthetic Desktop registrations.

    desktop.registration_files = guarded_registration_files
    psutil.process_iter = guarded_process_iter
    unittest.TestCase.run = guarded_run
    sys.addaudithook(audit)
