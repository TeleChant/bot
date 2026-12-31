"""Exercise the real Windows console APIs in a ConPTY without contacting services."""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from textwrap import dedent

from dotenv import dotenv_values

from app.host.live import CONTROL
from app.paths import PROJECT
from app.translations import LANGUAGES, translate

if sys.platform == "win32" and find_spec("winpty") and find_spec("pyte"):
    import pyte
    import winpty
else:
    winpty = None

TOKEN = "123456789:" + "aB1_2-zY" * 12

BOT = r"""
import ctypes
import errno
import io
import logging
import os
import subprocess
import sys
import time
from contextlib import nullcontext, suppress
from pathlib import Path

from dotenv import dotenv_values
from app.host import live

root, page, failure, token = sys.argv[1:]
root = Path(root)
try:
    console_class = live.console_window_class()
except Exception as error:
    console_class = f"unavailable ({type(error).__name__})"
(root / "console-class").write_text(str(console_class), encoding="utf-8")
assert console_class == "PseudoConsoleWindow", f"Unexpected console window class: {console_class!r}"
subprocess.run(
    [os.environ["COMSPEC"], "/d", "/c", "chcp", page], check=True, timeout=10
)
kernel = ctypes.windll.kernel32
assert kernel.GetConsoleCP() == kernel.GetConsoleOutputCP() == int(page)
if os.environ.get("PYTHONLEGACYWINDOWSSTDIO") == "1":
    assert isinstance(sys.stdout.buffer.raw, io.FileIO)
    assert sys.stdout.encoding == f"cp{page}"

import tests  # Install the network and process guard before importing the Bot.
from app import main as bot
from app.comfy import state
from app.host import owner_screen
from app.setup import comfy_screen
from app.setup.first_start import LanguageScreen
from app.setup.owner import OwnerRegistration

from collections import Counter, deque
from app.host.windows_console import ConsoleInput, KEY_EVENT, VK_MENU

recent = deque(maxlen=12)
read_events = ConsoleInput.events
read_failed = False

def traced_events(console):
    global read_failed
    if failure == "read" and not read_failed:
        read_failed = True
        raise OSError("private failure detail")
    records = read_events(console)
    if not records:
        return records
    counts = Counter()
    for record in records:
        if record.EventType == KEY_EVENT:
            key = record.Event.KeyEvent
            if key.wVirtualKeyCode == 0x0d or key.uChar.UnicodeChar in (10, 13):
                edge = "down" if key.bKeyDown else "up"
                kind = f"Enter {edge}" + (" with character" if key.uChar.UnicodeChar else "")
            elif not key.bKeyDown and key.wVirtualKeyCode == VK_MENU and key.uChar.UnicodeChar:
                kind = "Alt release with character"
            else:
                edge = "down" if key.bKeyDown else "up"
                kind = f"key {edge}" + (" with character" if key.uChar.UnicodeChar else "")
        else:
            kind = {2: "mouse", 4: "resize", 8: "menu", 16: "focus"}.get(
                record.EventType, "other"
            )
        counts[kind] += 1
    recent.append(", ".join(f"{kind}: {count}" for kind, count in sorted(counts.items())))
    with suppress(OSError):
        pending = root / "input-events.next"
        pending.write_text("\n".join(recent), encoding="utf-8")
        pending.replace(root / "input-events.log")
    return records

ConsoleInput.events = traced_events

state.DIRECTORY = root
state.DATA = root / "data"
state.ROOMS_FILE = state.DATA / "rooms.json"
state.COMFY_STARTED = state.DATA / "comfy-process.local.json"
state.COMFY_FOLDERS = state.DATA / "comfy-folders.local.json"
state.COMFY_DIR = root / "ComfyUI"
state.load_bot_env(root / ".env")
comfy_screen.running_workspaces = lambda *_: None
comfy_screen.occupied = lambda _: False
bot.use_comfy_folders = lambda: None
bot.comfy_configured = lambda: False
bot.startup_issues = lambda *_: []
bot.close_terminal_comfy = lambda **_: None
bot.next_steps = lambda *_: []
bot.telegram_transport = nullcontext
owner_screen.SUCCESS_SECONDS = 0

def telegram(api, method, fields, **kwargs):
    assert api == "https://api.telegram.org/bot" + token, "Pasted token changed"
    if method == "getMe":
        return {"result": {"username": "test_bot", "first_name": "Test Bot"}}
    if method == "setMySettings":
        return {"result": True}
    raise AssertionError(method)

bot.telegram_request = telegram

def poll(api, idle, workers, *, actor, language, languages, screen, **kwargs):
    assert dotenv_values(root / ".env")["TELEGRAM_BOT_TOKEN"] == token
    registration = OwnerRegistration(
        api, lambda *_: None, state.DATA / "owner.local.json",
        next_steps=lambda _: [], actor=actor, language=language, languages=languages,
    )
    screen.identity = lambda: ("@test_bot", language)
    screen.counts = lambda _: (False, 0)
    registration.running_screen = lambda *_: (screen, "Bot status in text\n")
    workers.callback(registration.screen.close)
    registration.open("test_bot")
    if failure == "recover":
        while not (root / "renew").exists():
            time.sleep(0.025)
        logging.warning("Console recovery warning")
        registration.deadlines = (0.1, 0.1)
        def fail_registration(*args):
            raise RuntimeError("private failure detail")
        owner_screen.OwnerPage.waiting = fail_registration
        registration.renew()
        (root / "renewed-code").write_text(registration.code, encoding="ascii")
    while not (root / "claim").exists():
        time.sleep(0.025)
    assert registration.handle_update({"message": {
        "chat": {"type": "private", "id": 42},
        "from": {"id": 42},
        "text": "/start " + registration.code,
    }})
    while True:
        time.sleep(0.025)

bot.poll_bot = poll

# Seed modes that exercise both changes, even if the ConPTY defaults vary.
live.change_console_mode(sys.stdin, enable=live.VT_INPUT)
live.change_console_mode(sys.stdout, enable=0x0001, disable=0x0004)
def modes():
    return tuple(live.console_mode(stream)[2] for stream in (sys.stdin, sys.stdout))

before = modes()
print(f"MODES BEFORE {before[0]} {before[1]}", flush=True)

if failure == "frame":
    def draw(*_):
        raise RuntimeError("private failure detail")
    LanguageScreen.__call__ = draw
elif failure in ("write", "recover", "persistent"):
    class Raw:
        remaining = 3
        painted = False
        recovered = False
        injected = False

        def __init__(self, write):
            self.write_real = write

        def write(self, data):
            data = bytes(data)
            frame = (
                isinstance(sys.stdout, live.Live)
                and data.startswith(live.SYNC.encode()) and live.LEAVE.encode() not in data
            )
            if failure == "write" and frame and live.ENTER.encode() in data and self.remaining:
                self.remaining -= 1
                self.injected = True
                raise OSError("private failure detail")
            if failure == "persistent" and frame:
                if self.painted:
                    self.injected = True
                    raise OSError("private failure detail")
                written = self.write_real(data)
                self.painted = True
                return written
            if (
                failure == "recover" and not self.recovered
                and isinstance(sys.stdout, live.Live)
                and b"Console recovery warning" in data
            ):
                self.recovered = self.injected = True
                end = data.index(b"Console recovery warning") + len(b"Console rec")
                written = self.write_real(data[:end])
                raise BlockingIOError(errno.EAGAIN, "private failure detail", written)
            return self.write_real(data)

    raw = sys.stdout.buffer.raw
    assert isinstance(raw, io._WindowsConsoleIO)
    fault = Raw(raw.write)
    raw.write = fault.write
elif failure in ("input", "output"):
    change = live.change_console_mode
    failed_stream = sys.stdin if failure == "input" else sys.stdout
    def fail_mode(stream, **kwargs):
        if stream is failed_stream:
            raise OSError("private failure detail")
        return change(stream, **kwargs)
    live.change_console_mode = fail_mode

try:
    bot.cli([])
except SystemExit as error:
    assert error.code == 130, error.code
else:
    raise AssertionError("Expected Ctrl+C")
finally:
    after = modes()
    print(f"MODES AFTER {after[0]} {after[1]}", flush=True)

assert after == before
if failure in ("write", "recover", "persistent"):
    assert fault.injected, "The raw write fault was not injected"
subprocess.run(
    [sys.executable, "-c", 'print("REUSE READY", flush=True); print("READ", input(), flush=True)'],
    check=True, timeout=12,
)
"""

if winpty is not None:

    class ConsoleScreen(pyte.Screen):
        """Track the alternate buffer, which pyte's default Screen does not model."""

        alternate = False
        enters = 0
        leaves = 0

        def set_mode(self, *modes, **options):
            if options.get("private") and 1049 in modes:
                self.alternate = True
                self.enters += 1
                self.erase_in_display(2)
                self.cursor_position()
            super().set_mode(*modes, **options)

        def reset_mode(self, *modes, **options):
            if options.get("private") and 1049 in modes:
                self.alternate = False
                self.leaves += 1
                self.erase_in_display(2)
                self.cursor_position()
            super().reset_mode(*modes, **options)


@unittest.skipIf(winpty is None, "Requires Windows, pywinpty and pyte")
class WindowsTerminalTest(unittest.TestCase):
    @contextmanager
    def session(
        self,
        *,
        page=65001,
        language="en",
        wt=True,
        text=False,
        failure="",
        timeout=90,
        legacy=False,
    ):
        with tempfile.TemporaryDirectory() as directory:
            self.root = Path(directory)
            if text:
                (self.root / ".env").write_text("TELECHANT_TEXT=1\n", encoding="utf-8")
            script = self.root / "bot-fixture.py"
            script.write_text(dedent(BOT), encoding="utf-8")
            env = dict(os.environ)
            for name in ("WT_SESSION", "NO_COLOR", "PYTHONLEGACYWINDOWSSTDIO"):
                env.pop(name, None)
            env.update(LC_ALL=language, TERM="xterm-256color")
            env["PYTHONPATH"] = os.pathsep.join(
                filter(None, (str(PROJECT), env.get("PYTHONPATH")))
            )
            if wt:
                env["WT_SESSION"] = "test-conpty"
            if legacy:
                env["PYTHONLEGACYWINDOWSSTDIO"] = "1"
                # The fixture sets the console code page after Python has started.
                env["PYTHONIOENCODING"] = f"cp{page}"
            self.terminal = winpty.PTY(100, 30, backend=winpty.Backend.ConPTY)
            self.screen = ConsoleScreen(100, 30)
            self.screen.write_process_input = self.type
            self.stream = pyte.Stream(self.screen)
            self.output = ""
            self.deadline = time.monotonic() + timeout
            spawned = False
            try:
                args = [str(script), str(self.root), str(page), failure, TOKEN]
                spawned = self.terminal.spawn(
                    sys.executable,
                    cmdline=" " + subprocess.list2cmdline(args),
                    cwd=str(self.root),
                    env="\0".join(f"{key}={value}" for key, value in env.items())
                    + "\0",
                )
                self.assertTrue(spawned)
                yield
            except Exception:
                trace = self.root / "input-events.log"
                try:
                    events = trace.read_text(encoding="utf-8")
                except OSError:
                    events = "(none)"
                print(f"Recent console input batches:\n{events}", file=sys.stderr)
                raise
            finally:
                try:
                    console_class = (self.root / "console-class").read_text(
                        encoding="utf-8"
                    )
                except OSError:
                    console_class = "(unavailable)"
                print(f"GetConsoleWindow class: {console_class}", file=sys.stderr)
                terminal, self.terminal = self.terminal, None
                if spawned and terminal.isalive():
                    try:
                        os.kill(terminal.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                del terminal

    @property
    def visible(self):
        return "\n".join(self.screen.display)

    def wait_for(self, condition, description):
        end = min(self.deadline, time.monotonic() + 18)
        while time.monotonic() < end:
            try:
                chunk = self.terminal.read(blocking=False)
            except winpty.WinptyError:
                if self.terminal.isalive():
                    raise
                chunk = ""
            if chunk:
                self.output += chunk
                self.stream.feed(chunk)
                recent = self.output[-(len(chunk) + 4096) :]
                self.assertFalse(
                    TOKEN in "".join(CONTROL.sub("", recent).split()),
                    "The full token appeared in terminal output",
                )
                self.assertFalse(
                    TOKEN in "".join(self.visible.split()),
                    "The full token appeared on screen",
                )
            if condition():
                return
            if not self.terminal.isalive() and not chunk:
                break
            if not chunk:
                time.sleep(0.025)
        rows = [
            re.sub(r"[─-▓⠀-⣿]", " ", line)
            for line in self.screen.display
            if any(char.isalnum() for char in line)
        ]
        text = "\n".join(" ".join(line.split()) for line in rows)
        redacted = re.sub(r"\s*".join(map(re.escape, TOKEN)), "[token redacted]", text)
        self.fail(f"Did not see {description}. Screen text:\n{redacted}")

    def see(self, key, language="en"):
        value = translate(language, key)
        self.wait_for(lambda: value in self.visible, value)

    def type(self, text):
        self.terminal.write(text)

    def stop_and_reuse(self, animated=False):
        self.type("\x03")
        self.wait_for(lambda: "REUSE READY" in self.visible, "second process")
        self.assertFalse(self.screen.alternate)
        self.assertFalse(self.screen.cursor.hidden)
        if animated:
            self.assertGreater(self.screen.leaves, 0)
        self.type("fresh input\r")
        self.wait_for(lambda: "READ fresh input" in self.visible, "reused input")
        self.wait_for(lambda: not self.terminal.isalive(), "exit")
        self.assertEqual(self.terminal.get_exitstatus(), 0)
        before = re.search(r"MODES BEFORE (\d+ \d+)", self.output)
        after = re.search(r"MODES AFTER (\d+ \d+)", self.output)
        self.assertIsNotNone(before)
        self.assertIsNotNone(after)
        self.assertEqual(before[1], after[1])

    def test_traditional_chinese_at_both_code_pages(self):
        for page in (950, 65001):
            with self.subTest(page=page), self.session(page=page, language="zh-TW"):
                self.see("host_language_title", "zh-Hant")
                self.wait_for(
                    lambda: self.screen.alternate
                    and any(c in self.visible for c in "▀▄"),
                    "alternate screen with character art",
                )
                self.assertFalse(
                    "\ufffd" in self.output, "Unexpected replacement character"
                )
                self.stop_and_reuse(animated=True)

    def test_first_run_keys_paste_resize_and_shutdown(self):
        with self.session():
            workspace = self.root / "測試 空間"
            (workspace / ".venv/Scripts").mkdir(parents=True)
            (workspace / ".venv/Scripts/python.exe").touch()
            (workspace / "main.py").touch()
            (workspace / "comfyui_version.py").write_text(
                '__version__ = "1.2.3"\n', encoding="utf-8"
            )
            self.see("host_language_title")
            self.type("\x1b[B")
            self.see(
                "host_language_title", next(code for code in LANGUAGES if code != "en")
            )
            self.type("\x1b[A")
            self.see("host_language_title")
            self.type("\r")
            self.see("host_comfy_title")
            self.type("1\r")
            self.see("host_comfy_paste")
            self.type("\x1b")
            self.see("host_comfy_title")
            self.type("1\r")
            self.see("host_comfy_paste")
            self.type(str(workspace) + "\r")
            self.see("host_comfy_confirm")
            self.type("\r")
            self.see("host_token_step_1")
            self.type(TOKEN + "\r")
            self.see("host_private_title")
            self.type("\t")
            self.see("host_private_ask1")
            self.type("1\r")
            self.see("host_private_limit")
            self.see("host_private_step_2")
            self.type("\r")
            self.see("host_scan")
            (self.root / "claim").touch()
            self.see("host_status_off")
            count = len(self.output)
            self.screen.resize(lines=12, columns=32)
            self.terminal.set_size(32, 12)
            self.wait_for(
                lambda: len(self.output) > count
                and self.screen.display[0].strip()
                == translate("en", "host_status_off"),
                "compact status after resize",
            )
            self.stop_and_reuse(animated=True)
            saved = dotenv_values(self.root / ".env")
            self.assertEqual(saved["COMFYUI_DIR"], str(workspace.resolve()))
            self.assertTrue(
                saved["TELEGRAM_BOT_TOKEN"] == TOKEN, "The saved token changed"
            )
            self.assertEqual(
                json.loads((self.root / "data/owner.local.json").read_bytes()),
                {"owner_id": 42},
            )

    def test_ctrl_s_keeps_the_animation_running(self):
        with self.session():
            self.see("host_language_title")
            self.assertTrue(self.screen.alternate)
            self.type("\x13")
            for _ in range(2):
                before = self.visible
                self.wait_for(lambda: self.visible != before, "updated animation")
            self.stop_and_reuse(animated=True)

    def test_recovers_from_partial_raw_write_without_repeating_text(self):
        with self.session(failure="recover"):
            self.prepare_default_workspace()
            self.complete_private_setup(animated=True)
            self.see("host_scan")
            (self.root / "renew").touch()
            code_path = self.root / "renewed-code"
            self.wait_for(code_path.exists, "replacement registration code issued")
            code = code_path.read_text(encoding="ascii")
            self.wait_for(
                lambda: f"start={code}" in self.output and not self.screen.alternate,
                "replacement registration link",
            )
            self.stop_and_reuse()
            primary = []
            alternate = False
            for piece in re.split(r"(\x1b\[\?1049[hl])", self.output):
                if piece == "\x1b[?1049h":
                    alternate = True
                elif piece == "\x1b[?1049l":
                    alternate = False
                elif not alternate:
                    primary.append(piece)
            history = CONTROL.sub("", "".join(primary))
            self.assertEqual(history.count("Console recovery warning"), 1)
            self.assertEqual(history.count(f" {code} "), 1)
            self.assertEqual(history.count(f"start={code}"), 1)

    def prepare_default_workspace(self):
        (self.root / "ComfyUI").mkdir()
        (self.root / "ComfyUI/main.py").touch()

    def complete_private_setup(self, *, animated=False):
        self.see("host_language_title")
        self.type("\r")
        self.see("host_token_step_1")
        self.type(TOKEN + "\r")
        self.see("host_private_title")
        self.type("\t")
        self.see("host_private_ask1")
        self.type("1\r")
        if animated:
            self.see("host_private_limit")
            self.see("host_private_step_2")
        else:
            # In text mode the guide prints all steps after the No reaction.
            self.wait_for(
                lambda: self.output.count(translate("en", "host_private_title")) >= 2,
                "private guide after No",
            )
        self.type("\r")

    def test_text_mode(self):
        for options in ({"wt": False}, {"text": True}):
            with self.subTest(options=options), self.session(**options):
                self.see("host_language_title")
                self.stop_and_reuse()
                self.assertEqual(self.screen.enters, 0)

    def test_legacy_console_code_page_950_shows_traditional_chinese_in_text_mode(self):
        with self.session(page=950, language="zh-TW", legacy=True):
            self.see("host_language_title", "en")
            self.wait_for(
                lambda: "1. Traditional Chinese" in self.visible,
                "English language menu",
            )
            self.assertNotIn("\ufffd", self.visible)
            self.assertNotRegex(self.visible, r"\\(?:u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})")
            self.type("1\r")
            self.see("host_comfy_title", "zh-Hant")
            self.stop_and_reuse()
            self.assertEqual(self.screen.enters, 0)

    def test_failures_finish_setup_in_text_mode(self):
        for failure in ("frame", "write", "input", "read", "output", "persistent"):
            with (
                self.subTest(failure=failure),
                self.session(failure=failure, timeout=40),
            ):
                self.prepare_default_workspace()
                error = "RuntimeError" if failure == "frame" else "OSError"
                self.wait_for(
                    lambda: f"Could not draw ({error})" in self.output
                    and not self.screen.alternate,
                    "sanitized fallback diagnostic on the primary screen",
                )
                enters = self.screen.enters
                if failure == "persistent":
                    self.assertGreater(enters, 0)
                    self.assertGreater(self.screen.leaves, 0)
                elif failure != "read":
                    self.assertEqual(enters, 0)
                self.complete_private_setup()
                self.wait_for(
                    lambda: "Bot owner code" in self.output
                    or "Become the owner" in self.visible,
                    "owner registration in text mode",
                )
                (self.root / "claim").touch()
                self.wait_for(
                    lambda: "Bot status in text" in self.output, "text status"
                )
                self.stop_and_reuse()
                if failure == "read":
                    self.assertLessEqual(self.screen.enters, 1)
                    self.assertEqual(self.screen.enters, self.screen.leaves)
                    self.assertFalse(self.screen.alternate)
                else:
                    self.assertEqual(self.screen.enters, enters)
                self.assertFalse("private failure detail" in self.output)
