"""Owner registration in the Bot's real polling loop with a fake Telegram."""

import json
import os
import re
import signal
import sys
import time

import psutil

import tests  # noqa: F401  Install the test guard.
from tests.terminal import TerminalCase, folder

from app.translations import translate

LATE_UPDATES = (
    ("owner opens the old link", "old", 7),
    ("stranger opens the old link", "old", 8),
    ("stranger sends an arbitrary start parameter", "arbitrary", 8),
    ("owner presses the old button", "renew", 7),
    ("stranger presses the old button", "renew", 8),
)

PROGRAM = """
import json, os, signal, time
from contextlib import nullcontext
from pathlib import Path

import tests
from app import main
from app.comfy import state
from app.host.host_screen import Actor
from app.setup import owner
from app.setup.owner import OwnerRegistration
from app.translations import translate

root = Path.cwd()
state.DATA = state.DIRECTORY = root
state.ROOMS_FILE = root / "rooms.json"
main.first_start = lambda *_, **__: ("fixture", Actor(0), "en", None)
main.comfy_configured = lambda: False
main.check_token_permissions = lambda *_: None
main.startup_issues = lambda *_: []
main.setup_stage = lambda: None
main.next_steps = lambda language: ["1. go on"] if (root / "owner.local.json").exists() else []
main.telegram_transport = nullcontext
main.close_terminal_comfy = lambda **_: None
main.run_command_updates = lambda *_: None
sequence = 0
registration = None
first = None
late_reply = late_update = None

class Registration(OwnerRegistration):
    def open(self, username):
        global registration, first
        super().open(username)
        registration, first = self, self.code

class RegistrationClock:
    offset = 0
    strftime = staticmethod(time.strftime)
    localtime = staticmethod(time.localtime)

    def time(self):
        return time.time() + self.offset

    def monotonic(self):
        return time.monotonic()

owner.time = RegistrationClock()

def telegram(api, method, fields, **kwargs):
    global sequence, late_reply, late_update
    if method == "getMe":
        return {"result": {"username": "example_test_bot_with_long_name", "id": 123}}
    if method == "getWebhookInfo":
        return {"result": {"url": ""}}
    if method in ("sendMessage", "editMessageText") and late_update:
        late_reply = fields["text"]
    if method == "sendMessage":
        if fields["text"] == translate("en", "owner_code_invalid"):
            (root / "rejected").touch()
        return {"result": {"message_id": 42}}
    if method == "getUpdates" and not fields.get("limit"):
        if late_update and fields["offset"] > late_update:
            (root / "late-result").write_text(late_reply or "")
            late_reply = late_update = None
        command = root / "late-update"
        if command.exists():
            action, user_id = json.loads(command.read_text())
            command.unlink()
            chat = {"id": user_id, "type": "private"}
            sender = {"id": user_id}
            sequence += 1
            late_update = sequence
            if action == "renew":
                return {"result": [{
                    "update_id": sequence,
                    "callback_query": {
                        "id": str(sequence), "from": sender, "data": "owner:new",
                        "message": {"chat": chat, "message_id": 42},
                    },
                }]}
            payload = first if action == "old" else "any-parameter"
            return {"result": [{
                "update_id": sequence,
                "message": {"chat": chat, "from": sender, "text": "/start " + payload},
            }]}
        if (root / "hold").exists():
            from app.main import StopPolling
            (root / "waiting").touch()
            try:
                time.sleep(30)
            except StopPolling:
                time.sleep(30)
                raise
        time.sleep(0.04)
        if (root / "expire").exists():
            (root / "expire").unlink()
            owner.time.offset += 600
        for task in ("old", "claim"):
            if (root / task).exists():
                (root / task).unlink()
                code = first if task == "old" else registration.code
                chat = {"id": 7, "type": "private"}
                sequence += 1
                return {"result": [{
                    "update_id": sequence,
                    "message": {"chat": chat, "from": {"id": 7}, "text": "/start " + code},
                }]}
    return {"result": []}

main.OwnerRegistration = Registration
main.telegram_request = telegram
while not (root / "start").exists():
    time.sleep(0.02)
try:
    main.main()
except KeyboardInterrupt:
    raise SystemExit(130)
"""


class OwnerScreenTest(TerminalCase):
    def boot(self, columns=80, lines=24):
        import termios

        self.root = folder(self)
        self.start(
            sys.executable,
            "-c",
            PROGRAM,
            folder=self.root,
            columns=columns,
            lines=lines,
            environment={"COLORTERM": "truecolor"},
        )
        self.before = termios.tcgetattr(self.main)
        self.mark("start")
        self.read("Ctrl+C")
        self.assertNotEqual(termios.tcgetattr(self.main), self.before)

    def mark(self, name):
        (self.root / name).touch()

    def wait_file(self, name):
        deadline = time.monotonic() + 3
        while not (self.root / name).exists():
            self.assertLess(time.monotonic(), deadline, name)
            time.sleep(0.02)

    def code(self):
        self.read()
        return next(
            line for line in self.screen_lines if re.fullmatch(r"[A-Z2-9]{8}", line)
        )

    def test_expiry_renewal_and_success_handoff_with_enter_or_timeout(self):
        import termios

        for enter in (True, False):
            with self.subTest(enter=enter):
                self.boot(40, 10)
                old = self.code()
                self.assertIn("https://t.me/", "".join(self.screen_lines))
                mark = len(self.output)
                self.type(b"do-not-echo\x1b[A\r")
                self.assertEqual(self.code(), old)
                self.assertNotIn("do-not-echo", self.output[mark:])
                self.resize(80, 24)
                self.read()
                self.assertIn("▀", self.screen[1])
                self.assertIn("Scan with your phone", self.screen[1])
                mark = len(self.output)
                for _ in range(5):
                    self.read()
                    if re.search(r"Time  \d{2}:\d{2}", self.output[mark:]):
                        break
                delta = self.output[mark:]
                self.assertRegex(delta, r"Time  \d{2}:\d{2}")
                self.assertIn("\033[1G", delta)
                self.assertNotIn("\033[37G", delta)  # Left edge of the QR mount.
                self.mark("expire")
                self.read("Time  00:00")
                self.assertIn(translate("en", "host_expired"), self.screen[1])
                self.assertNotIn(old, self.screen_lines[20])
                self.resize(40, 10)
                self.read()
                self.assertNotIn("?start=", "".join(self.screen_lines))
                self.type(b"\r")
                self.read("The previous code no longer works")
                new = self.code()
                self.assertNotEqual(old, new)
                self.mark("old")
                self.wait_file("rejected")
                self.assertFalse((self.root / "owner.local.json").exists())
                self.mark("claim")
                self.read("You're the owner!")
                marked = time.monotonic()
                if enter:
                    self.type(b"\r")
                self.read("Finish the setup in Telegram", seconds=7)
                elapsed = time.monotonic() - marked
                if enter:
                    self.assertLess(elapsed, 3)
                else:
                    self.assertGreater(elapsed, 4)
                self.assertEqual(
                    json.loads((self.root / "owner.local.json").read_text()),
                    {"owner_id": 7},
                )
                self.assertEqual(termios.tcgetattr(self.main), self.before)
                self.assertIn("1. go on", self.screen[0])
                for trigger, action, user_id in LATE_UPDATES:
                    with self.subTest(trigger=trigger):
                        command = self.root / "late-command"
                        command.write_text(json.dumps([action, user_id]))
                        command.replace(self.root / "late-update")
                        self.wait_file("late-result")
                        self.read()
                        result = self.root / "late-result"
                        reply = (
                            "owner_already"
                            if user_id == 7 and action != "renew"
                            else "owner_code_invalid"
                        )
                        self.assertEqual(result.read_text(), translate("en", reply))
                        result.unlink()
                        self.assertEqual(
                            json.loads((self.root / "owner.local.json").read_text()),
                            {"owner_id": 7},
                        )
                        self.assertIn("Finish the setup in Telegram", self.screen_lines)
                self.type(b"\x03")
                self.assertEqual(self.ended(), 130)
                for text in (old, new, "?start="):
                    self.assertNotIn(text, self.screen[0])
                    for name in ("bot.log", "status.local", "owner.local.json"):
                        self.assertNotIn(text, (self.root / name).read_text())

    def test_signals_restore_the_terminal_while_registration_is_open(self):
        import termios

        for action, exit_code in (
            ("interrupt", 130),
            ("force", 130),
            ("hangup signal", 129),
            ("closed window", 129),
            ("term", 0),
            ("suspend", 130),
        ):
            with self.subTest(action=action):
                self.boot()
                if action == "force":
                    self.mark("hold")
                    self.wait_file("waiting")
                    self.type(b"\x03")
                    self.read()
                    self.assertNotEqual(termios.tcgetattr(self.main), self.before)
                    self.type(b"\x03")
                elif action == "hangup signal":
                    os.kill(self.pid, signal.SIGHUP)
                elif action == "closed window":
                    self.hangup()
                    result = self.tell(seconds=7).split()
                    self.pid = None
                    self.assertEqual(result[:2], ["ended", "129"])
                    self.assertIn(result[2], ("True", "closed"))
                    continue
                elif action == "term":
                    os.kill(self.pid, signal.SIGTERM)
                elif action == "suspend":
                    self.type(b"\x1a")
                    self.read("\033[?1049l")
                    deadline = time.monotonic() + 3
                    while psutil.Process(self.pid).status() != psutil.STATUS_STOPPED:
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.02)
                    self.assertEqual(termios.tcgetattr(self.main), self.before)
                    self.output = ""
                    os.kill(self.pid, signal.SIGCONT)
                    self.read("Scan with your phone")
                    self.assertNotEqual(termios.tcgetattr(self.main), self.before)
                    self.type(b"\x03")
                else:
                    self.type(b"\x03")
                self.assertEqual(self.ended(seconds=7), exit_code)
