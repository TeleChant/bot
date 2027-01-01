"""Exercise shutdown signals with a real terminal and fake ComfyUI processes."""

import os
import signal
import sys
import time

import psutil

import tests
from tests.terminal import TerminalCase, folder
from tests.test_status_screen import action_sheet

from app.host import mascot

FAKE = """
import json, os, signal, socket, subprocess, sys, time
from pathlib import Path

import tests
import psutil
from tests import guard

root = Path.cwd()
signal.alarm(20)

def mark(name, value):
    path = root / name
    path.with_suffix(".tmp").write_text(str(value))
    path.with_suffix(".tmp").replace(path)

def mark_process(name):
    process = psutil.Process()
    mark(name, f"{process.pid} {process.create_time()}")

if sys.argv[1] == "server":
    def interrupted(*_):
        mark("server-int", os.getpgrp())
        sys.exit(130)

    signal.signal(signal.SIGINT, interrupted)
    mark_process("server-pid")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        mark("port", server.getsockname()[1])
        while True:
            conn, _ = server.accept()
            with conn:
                conn.settimeout(1)
                try:
                    if conn.recv(1) == b"x":
                        conn.sendall(b"x")
                except OSError:
                    pass
elif "launch" in sys.argv:
    with (root / "server-log").open("w") as log:
        server = subprocess.Popen(
            [sys.executable, __file__, "server"], stdout=log, stderr=log
        )
    until = time.monotonic() + 4
    while not (root / "port").exists() and time.monotonic() < until:
        time.sleep(0.01)
    if (root / "starting").exists():
        mark_process("launch-pid")
        signal.pause()
    print(json.dumps({"ok": True, "data": {"pid": server.pid}}), flush=True)
else:
    number = len(list(root.glob("run-pid-*"))) + 1

    def interrupted(*_):
        mark("cli-int", os.getpgrp())
        sys.exit(130)

    signal.signal(signal.SIGINT, interrupted)
    mark_process(f"run-pid-{number}")
    port = int((root / "port").read_text())
    def ping():
        with guard.allow_port(port), socket.create_connection(("127.0.0.1", port), 2) as conn:
            conn.sendall(b"x")
            assert conn.recv(1) == b"x"
    ping()
    print(json.dumps({"type": "queued", "prompt_id": str(number)}), flush=True)
    while not (root / "release").exists():
        time.sleep(0.02)
    ping()
    print(json.dumps({"ok": True, "data": {"images": []}}), flush=True)
"""

BOT = """
import signal, time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import tests
from tests import guard
from app import main
from app.comfy import jobs, process, state
from app.host import status_screen

root = Path.cwd()
status_screen.ACTIONS = root
state.DATA = state.COMFY_DIR = root
state.ROOMS_FILE = root / "rooms.json"
state.COMFY_STARTED = root / "owned.json"
state.COMFY_CLI = root / "comfy"
state.TIMEOUT = 140
main.first_start = lambda *args, **kwargs: ("fixture", None, "en", None)
main.comfy_configured = lambda: False
main.check_token_permissions = lambda *args: None
main.startup_issues = lambda stage: []
main.setup_stage = lambda: None
main.next_steps = lambda language: []
main.telegram_transport = nullcontext
main.run_command_updates = lambda *args: None
if (root / "trace-stop").exists():
    stopping = main.status.stopping
    finish_session = main.run_bot_session
    end_polling = main.Delivery.end_polling

    def show_stopping():
        stopping()
        print("Stopping status set", flush=True)

    def trace_session(finish, *args, **kwargs):
        def trace_finish():
            finish()
            print("Polling finished", flush=True)
        return finish_session(trace_finish, *args, **kwargs)

    def trace_cleanup(delivery, *args, **kwargs):
        print("Background cleanup started", flush=True)
        return end_polling(delivery, *args, **kwargs)

    main.status.stopping = show_stopping
    main.run_bot_session = trace_session
    main.Delivery.end_polling = trace_cleanup
process.select_launch = lambda *args, **kwargs: SimpleNamespace(environment={}, args=(), gpu_environment={})
process.use_comfy_folders = lambda: None
process.forget_background = lambda pid: None
jobs.post_comfy = lambda *args: None

def queue():
    path = root / "port"
    if not path.exists():
        return None
    state.COMFY_PORT = path.read_text()
    state.COMFY_RUNNING = True
    return False

process.comfy_queue = main.comfy_queue = queue
comfy = process.comfy
def launch(*args, **kwargs):
    result = comfy(*args, **kwargs)
    state.COMFY_PORT = (root / "port").read_text()
    return result
process.comfy = launch

def render(number):
    progress = SimpleNamespace(
        check=lambda: None, show=lambda *args: None, tr=lambda key: key,
        on_event=lambda event: None,
    )
    try:
        jobs.run_workflow({}, progress)
    except Exception as error:
        print(f"job {number} failed: {type(error).__name__}", flush=True)
    else:
        print(f"job {number} complete", flush=True)

def update(_, groups, create_group, *args):
    group = create_group(-1)
    for number in (1, 2):
        group.idle.jobs.append(group.renderer.submit(render, number))
    return True

def telegram(api, method, fields, **kwargs):
    if method == "getMe":
        return {"result": {"username": "fixture_bot", "id": 123}}
    if method == "getWebhookInfo":
        return {"result": {"url": ""}}
    if method == "getUpdates" and not fields.get("limit"):
        if not fields["offset"]:
            return {"result": [{"update_id": 1}]}
        time.sleep(0.05)
    return {"result": []}

main.handle_update = update
main.telegram_request = telegram
# The launch supplies the only port this fixture may contact.
stop = process.answering_processes
def answering_processes(pid, *args):
    with guard.allow_port(state.COMFY_PORT):
        return stop(pid, *args)
process.answering_processes = answering_processes
if (root / "nohup").exists():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
if (root / "external").exists():
    process.remember_process = lambda *args: None
main.cli([])
"""


class TerminalShutdownTest(TerminalCase):
    def boot(self, *flags, screen=False):
        self.root = root = folder(self)
        (root / "owner.local.json").write_text('{"owner_id": 42}')
        (root / "owner.local.json").chmod(0o600)
        fake = root / "comfy"
        fake.write_text(f"#!{sys.executable}\n" + FAKE)
        fake.chmod(0o700)
        for flag in flags:
            (root / flag).touch()
        if screen:
            for actor in mascot.characters():
                action_sheet(root / f"{actor.id}.xz")
        self.addCleanup(self.clean_children, root)
        self.start(
            sys.executable,
            "-c",
            BOT,
            folder=root,
            environment={
                "TERM": "xterm-256color" if screen else "dumb",
                "COLORTERM": "truecolor",
            },
        )
        self.await_file("launch-pid" if "starting" in flags else "run-pid-1")

    def await_file(self, name, seconds=7):
        path = self.root / name
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return path.read_text()
            time.sleep(0.02)
        self.read()
        self.fail(f"Missing {name}: {self.output}")

    def clean_children(self, root):
        for path in (*root.glob("run-pid-*"), root / "launch-pid", root / "server-pid"):
            if not path.exists():
                continue
            try:
                pid, started = path.read_text().split()
                child = psutil.Process(int(pid))
                if child.create_time() == float(started) and self.running(child):
                    child.kill()
                    self.wait_stopped(child)
            except psutil.NoSuchProcess:
                pass

    @staticmethod
    def running(child):
        try:
            return child.is_running() and child.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    def wait_stopped(self, child):
        deadline = time.monotonic() + 2
        while self.running(child):
            if time.monotonic() >= deadline:
                raise AssertionError(f"Test process {child.pid} is still running")
            time.sleep(0.02)

    def child(self, name):
        pid, started = self.await_file(name).split()
        child = psutil.Process(int(pid))
        self.assertEqual(child.create_time(), float(started))
        return child

    def test_ctrl_c_finishes_only_the_running_job_then_stops_comfy(self):
        self.boot("trace-stop")
        server, cli = self.child("server-pid"), self.child("run-pid-1")
        self.type(b"\x03")
        self.read("Shutting down", seconds=2)
        self.assertLess(
            self.output.index("Stopping status set"),
            self.output.index("Background cleanup started"),
        )
        self.assertLess(
            self.output.index("Polling finished"),
            self.output.index("Background cleanup started"),
        )
        self.assertTrue(self.running(server))
        self.assertTrue(self.running(cli))
        self.assertFalse((self.root / "run-pid-2").exists())
        (self.root / "release").touch()
        self.assertEqual(self.ended(seconds=6), 130)
        self.assertIn("job 1 complete", self.output)
        self.assertNotIn("job 2 complete", self.output)
        self.assertNotIn("\033[?", self.output)
        self.wait_stopped(server)
        self.wait_stopped(cli)

    def test_second_ctrl_c_stops_running_cli_and_comfy_without_draining(self):
        for flags, cli_name in (((), "run-pid-1"), (("starting",), "launch-pid")):
            self.boot(*flags, screen=True)
            self.read("\033[?1049h")
            server, cli = self.child("server-pid"), self.child(cli_name)
            self.type(b"\x03")
            self.read("Stopping", seconds=2)
            self.read("Press Ctrl+C again to exit immediately", seconds=2)
            self.assertTrue(self.running(server))
            self.assertTrue(self.running(cli))
            if flags:
                self.assertFalse((self.root / "owned.json").exists())
                self.assertEqual(os.getpgid(server.pid), cli.pid)
            else:
                self.type(b"\x13")  # Ctrl+S must not prevent terminal cleanup.
            self.type(b"\x03")
            self.assertEqual(self.ended(seconds=5), 130)
            self.assertIn("Connected to Telegram", self.screen[0])
            self.assertFalse((self.root / "run-pid-2").exists())
            self.assertNotIn("job 1 complete", self.output)
            self.assertNotIn("Could not verify the Bot's ComfyUI", self.output)
            self.wait_stopped(cli)
            self.wait_stopped(server)

    def test_hangup_stops_comfy_and_term_hands_it_over(self):
        self.boot()
        server, cli = self.child("server-pid"), self.child("run-pid-1")
        self.hangup()
        self.assertEqual(self.tell(seconds=5).split()[:2], ["ended", "129"])
        self.pid = None
        self.assertFalse((self.root / "run-pid-2").exists())
        self.wait_stopped(cli)
        self.wait_stopped(server)
        self.boot(screen=True)
        self.read("\033[?1049h")
        server, cli = self.child("server-pid"), self.child("run-pid-1")
        os.kill(self.pid, signal.SIGHUP)
        self.assertEqual(self.ended(seconds=5), 129)
        self.assertIn("Connected to Telegram", self.screen[0])
        self.wait_stopped(cli)
        self.wait_stopped(server)
        for signum, flags, exit_code in (
            (signal.SIGTERM, ("nohup",), 0),
            (signal.SIGINT, ("external",), 130),
        ):
            self.boot(*flags)
            server = self.child("server-pid")
            if signum == signal.SIGTERM:
                os.kill(self.pid, signal.SIGHUP)
                self.read()
                os.kill(self.pid, signum)
            else:
                self.type(b"\x03")
            self.read("Shutting down", seconds=2)
            (self.root / "release").touch()
            self.assertEqual(self.ended(seconds=6), exit_code)
            self.assertIn("job 1 complete", self.output)
            self.assertNotIn("job 2 complete", self.output)
            self.assertTrue(self.running(server))
