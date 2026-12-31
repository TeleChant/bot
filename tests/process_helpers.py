"""Signal and clean up test workers on POSIX and Windows."""

import os
import signal
import threading
import time

import psutil


def watch_ctrl_c(root):
    if os.name != "nt":
        return
    request = root / "ctrl-c.request"

    def deliver():
        while True:
            if request.exists():
                signal.raise_signal(signal.SIGINT)
                request.unlink()
            time.sleep(0.01)

    threading.Thread(target=deliver, daemon=True).start()


def send_ctrl_c(child, root):
    if os.name != "nt":
        child.send_signal(signal.SIGINT)
        return
    request = root / "ctrl-c.request"
    request.touch(exist_ok=False)
    deadline = time.monotonic() + 5
    while request.exists() and child.poll() is None:
        if time.monotonic() >= deadline:
            raise AssertionError("The test worker did not receive Ctrl+C")
        time.sleep(0.01)


def kill_tree(child):
    """Capture descendants before killing the launcher so they can be reaped."""
    try:
        descendants = psutil.Process(child.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        descendants = []
    child.kill()
    for process in reversed(descendants):
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    child.wait(timeout=5)
    _, alive = psutil.wait_procs(descendants, timeout=5)
    if alive:
        raise AssertionError(f"Test processes still alive: {[p.pid for p in alive]}")
