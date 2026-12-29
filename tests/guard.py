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
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
LOCAL = ("127.0.0.1", "::1", "localhost", "0.0.0.0", "::", "")
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
CHANGES = {
    *("os.mkdir", "os.rename", "os.link", "os.symlink", "os.remove"),
    *("os.rmdir", "os.truncate", "os.chmod", "shutil.copyfile"),
}
found = []  # What was stopped since the last test.
ports = set()  # Servers that belong to a test.


class Blocked(BaseException):
    pass


def block(text):
    found.append(text)
    raise Blocked(text)


@contextmanager
def allow_port(port):
    """Let a test reach a server that it started in another process."""
    ports.add(int(port))
    try:
        yield
    finally:
        ports.discard(int(port))


def check(address):
    if not isinstance(address, tuple):
        return  # Such as a Unix socket.
    host, port = address[:2]
    if host not in LOCAL or int(port) not in ports:
        block(f"A test connected to {host}:{port}")


def within_data(path):
    try:
        path = os.path.abspath(os.fsdecode(path))
    except (TypeError, ValueError):  # A file that is open already.
        return False
    return path == str(DATA) or path.startswith(str(DATA) + os.sep)


def audit(event, args):
    if event == "open":
        path, _, flags = args
        paths = (path,) if (flags or 0) & WRITES else ()
    elif event in CHANGES:
        paths = [path for path in args[:2] if isinstance(path, (str, bytes, Path))]
        if args[-1] != -1 and isinstance(args[-1], int):
            # The name belongs to an open folder, as when a whole folder is removed.
            paths = [path for path in paths if os.path.isabs(path)]
    else:
        return
    for path in paths:
        if within_data(path):
            block(f"A test changed data/ of this checkout ({event})")


def install():
    import comfy_launch

    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    bind, find, run = socket.socket.bind, socket.getaddrinfo, unittest.TestCase.run
    listener = comfy_launch.listener_process

    def guarded_listener(port):
        # A mocked API reply can use the default port. Only inspect test listeners.
        return listener(port) if port in ports else None

    def guarded_connect(self, address):
        check(address)
        return connect(self, address)

    def guarded_connect_ex(self, address):
        check(address)
        return connect_ex(self, address)

    def guarded_bind(self, address):
        result = bind(self, address)
        if isinstance(address, tuple):
            ports.add(self.getsockname()[1])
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
    unittest.TestCase.run = guarded_run
    sys.addaudithook(audit)
