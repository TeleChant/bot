"""First startup and explicit setup with isolated host files and fake Telegram."""

import errno
import io
import json
import os
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from contextlib import nullcontext
from unittest.mock import patch

from dotenv import dotenv_values
import psutil

import tests  # noqa: F401  Install the test guard.
from tests.terminal import TerminalCase, folder
from tests.process_helpers import kill_tree
from app import main as bot
from app.comfy import state
from app.paths import PROJECT
from app.host import live
from app.host.host_screen import Actor, halves
from app.host.mascot import characters
from app.host.live import CONTROL, extent, parts, redraw, width
from app.host.setup_layout import PEOPLE
from app.host.playback import Actions, PICTURE, WIDTH
from app.setup import comfy_screen
from app.setup.first_start import LanguageScreen, runtime_lock
from app.setup.private_screen import CHOICES, TIMES, PrivateScreen, private_step
from app.setup.token_screen import BotIdentity
from app.translations import LANGUAGES, translate

PROGRAM = """
import os, runpy, signal, sys, threading, time
from contextlib import contextmanager, nullcontext
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
import tests
from tests.guard import allow_port
from app.comfy import comfy_launch
from app.setup import comfy_screen
from app.setup import folder_picker
import psutil
from app import main as bot
from app.setup import startup_checks
from app.comfy import state
from app.paths import PROJECT
from app.storage import files as storage_files
from app.setup import owner_language
from app.setup import token_screen
from app.setup import private_screen
if os.environ.get("FAIL_LANGUAGE_SAVE"):
    def fail_language_save(*_):
        raise PermissionError
    owner_language.write_json = fail_language_save
from types import SimpleNamespace
from app.setup.owner import OwnerRegistration
if os.environ.get("SPLIT_KEY"):
    select = token_screen.select.select
    def wait_for_escape(*args):
        os.write(1, b"Escape prefix read\\n")
        return select(*args)
    token_screen.select = SimpleNamespace(select=wait_for_escape)
    token_screen.ESC_WAIT = 30
root = Path(sys.argv[1])
if os.environ.get("WINDOWS_ENV_CASE"):
    from app.setup import setting_files
    setting_files.platform = SimpleNamespace(system=lambda: "Windows")
if os.environ.get("WATCH_ENV_TEMP"):
    import errno, stat
    open_file, publish_file = os.open, os.replace
    replace_path = Path.replace

    def checked_open(path, flags, *args, **kwargs):
        fd = open_file(path, flags, *args, **kwargs)
        if isinstance(path, (str, Path)) and flags & os.O_EXCL:
            path = Path(path)
            if path.parent == root and path.name.startswith((".telechant-", ".tmp_")):
                mode = stat.S_IMODE(os.fstat(fd).st_mode)
                assert not mode & ~stat.S_IMODE((root / ".env").stat().st_mode)
                (root / "env-temp-checked").touch()
        return fd

    def check_publish(path, target):
        if Path(target) == root / ".env":
            assert not stat.S_IMODE(Path(path).stat().st_mode) & ~stat.S_IMODE(
                Path(target).stat().st_mode
            )
            if os.environ.get("FAIL_ENV_PUBLISH"):
                raise OSError(errno.ENOSPC, "Test disk is full")

    def publish(path, target, *args, **kwargs):
        check_publish(path, target)
        return publish_file(path, target, *args, **kwargs)

    def publish_path(path, target):
        check_publish(path, target)
        return replace_path(path, target)

    # Python 3.10's pathlib caches os.replace before this fixture patches it.
    os.open, os.replace = checked_open, publish
    Path.replace = publish_path

if os.environ.get("PRIVATE_CLOCK"):
    clock_file = root / "private-clock"
    private_screen.monotonic = lambda: float(clock_file.read_text())
    handle_private = private_screen.PrivateScreen.handle
    def acknowledge_small_window(screen, keys, live, drop):
        result = handle_private(screen, keys, live, drop)
        if "\\t" in keys and os.get_terminal_size(0).columns < 40:
            (root / "small-keys-read").touch()
        return result
    private_screen.PrivateScreen.handle = acknowledge_small_window
picker_bin = root / "bin"
if os.environ.get("FAKE_PICKER"):
    folder_picker.platform = SimpleNamespace(system=lambda: "Darwin")
    os.environ["PATH"] = str(picker_bin) + os.pathsep + os.environ["PATH"]
folder_picker.OSASCRIPT = picker_bin / "osascript"
def guard_picker(event, args):
    if event == "subprocess.Popen" and Path(args[0]).name == "osascript":
        assert Path(args[0]) == picker_bin / "osascript", "Real folder picker"
sys.addaudithook(guard_picker)
if os.environ.get("LINK_ERROR"):
    import errno
    def fail_link(*_):
        code = getattr(errno, os.environ["LINK_ERROR"])
        raise OSError(code, os.strerror(code))
    os.link = fail_link
if os.environ.get("NO_POSIX_MODES"):
    storage_files.fstat = lambda _: SimpleNamespace(st_mode=0o700)
state.DIRECTORY = root
if "EXTERNAL_TEST_TOKEN" in os.environ:
    os.environ["TELEGRAM_BOT_TOKEN"] = os.environ.pop("EXTERNAL_TEST_TOKEN")
if os.environ.get("EXTERNAL_COMFY_TEST"):
    os.environ["COMFYUI_DIR"] = str(root / "external")
state.load_bot_env(root / ".env")
state.DATA = root / "data"
state.ROOMS_FILE = state.DATA / "rooms.json"
state.COMFY_STARTED = state.DATA / "comfy-process.local.json"
state.COMFY_FOLDERS = state.DATA / comfy_launch.FOLDERS
default = root / "ComfyUI"
if not os.environ.get("CHOOSE_COMFY"):
    default.mkdir(exist_ok=True)
    (default / "main.py").touch()
state.COMFY_DIR = comfy_launch.configured_workspace(root, os.environ.get("COMFYUI_DIR"))
pid = os.environ.get("FAKE_PID")
port = os.environ.get("FAKE_PORT")
comfy_launch.psutil.process_iter = lambda: [psutil.Process(int(pid))] if pid else []
occupied = comfy_screen.occupied
comfy_screen.occupied = lambda candidate: (
    (root / "port-occupied").exists() or (candidate == port and occupied(candidate))
)
if os.environ.get("MANY_COMFY"):
    def list_workspaces(deadline, found, workspace=None):
        if workspace is None:
            found.extend((root / f"Running-{i}", str(51000 + i)) for i in range(12))
        else:
            time.sleep(0.3)
    comfy_screen.running_workspaces = list_workspaces
if os.environ.get("NO_PORTRAIT"):
    from app.host import setup_layout
    setup_layout.PEOPLE = root / "missing-people"
bot.use_comfy_folders = lambda: None
bot.comfy_configured = lambda: False
bot.startup_issues = lambda *_: []
real_poll = os.environ.get("REAL_POLL")
failures = os.environ.get("GET_ME_FAILURES", "").split()
def rejected_token(api, code):
    body = ('{"ok": false, "error_code": %d}' % code).encode()
    return HTTPError(api, code, "", {}, BytesIO(body))

def telegram(api, method, fields, **kwargs):
    with (root / "telegram-methods").open("a") as calls:
        print(method, file=calls)
    if method == "getMe":
        if real_poll and api.split("/bot")[-1].startswith("987654321:"):
            raise rejected_token(api, 401)
        if failures:
            failure = failures.pop(0)
            if failure == "offline":
                raise OSError(api)
            if failure == "timeout":
                raise TimeoutError(api)
            if failure == "html404":
                raise HTTPError(api, 404, "", {}, BytesIO(b"<html>Proxy login</html>"))
            if failure.startswith("telegram"):
                raise rejected_token(api, int(failure.removeprefix("telegram")))
            raise HTTPError(api, int(failure), "", {}, None)
        return {"result": {"id": 123456789, "username": "test_bot",
                           "first_name": "Display-Only Bot", "can_join_groups": False}}
    if method == "setMySettings":
        assert fields == {"can_join_groups": False}
        return {"result": True}
    if real_poll:
        if method == "getWebhookInfo":
            return {"result": {"url": ""}}
        if method == "getUpdates":
            if expected := os.environ.get("EXPECTED_COMFY"):
                assert state.COMFY_DIR == Path(expected)
            assert api.endswith(os.environ["TELEGRAM_BOT_TOKEN"])
            from app.comfy.comfy_launch import child_environment
            assert all(os.environ["TELEGRAM_BOT_TOKEN"] not in value
                       for value in child_environment(os.environ).values())
            assert "OLD_ALIAS" not in child_environment(os.environ)
            print("Polling fake Telegram", flush=True)
            signal.getsignal(signal.SIGTERM)()
            return {"result": []}
        if method in {"deleteMyCommands", "setMyCommands"}:
            return {"result": True}
    raise AssertionError(method)
bot.telegram_request = telegram
if os.environ.get("TOKEN_RETRY"):
    def check_token(token):
        if token.startswith("9"):
            return None
        while not (root / "token-checked").exists():
            time.sleep(0.02)
        if not (root / "token-online").exists():
            raise OSError("fake network failure")
        return "test_bot"
    bot.bot_name = check_token
bot.telegram_transport = nullcontext
def poll(api, idle, workers, *, actor=None, language="en", languages=None, access=None, screen=None, stopping=None, on_delivery=None):
    registration = OwnerRegistration(
        api, lambda *_: None, state.DATA / "owner.local.json",
        next_steps=startup_checks.next_steps, actor=actor, language=language, languages=languages,
    )
    workers.callback(registration.screen.close)
    if os.environ.get("EXPECT_OWNER"):
        assert registration.is_owner(42)
    registration.open("test_bot")
    if registration.available and os.environ.get("CLAIM"):
        while not (root / "claim").exists():
            time.sleep(0.02)
        registration.handle_update({"message": {
            "chat": {"type": "private", "id": 42},
            "from": {"id": 42},
            "text": "/start " + registration.code,
        }})
        if registration.screen.live:
            registration.screen.live.thread.join(6)
    print("POLL", language, flush=True)
    if os.environ.get("HOLD"):
        threading.Event().wait()
if real_poll:
    from app.chat import commands
    commands.telegram_request = telegram

    @contextmanager
    def tracked_transport():
        before = set(threading.enumerate())
        try:
            yield
        finally:
            # Delivery waits for its future, then tells the executor to exit.
            for worker in set(threading.enumerate()) - before:
                if worker.name.startswith("telegram-delivery"):
                    worker.join(timeout=1)
            remaining = set(threading.enumerate()) - before
            assert not remaining, f"Polling left threads behind: {remaining}"
            print("Transport closed", flush=True)
    bot.telegram_transport = tracked_transport
    bot.time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: None)
else:
    bot.poll_bot = poll
with allow_port(port, pid=int(pid)) if port else nullcontext():
    sys.argv = [str(PROJECT / "bot.py"), *sys.argv[2:]]
    runpy.run_path(sys.argv[0], run_name="__main__")
"""
TOKEN_ENTRY = b"123456789:" + b"x" * 35 + b"\n"
REJECTED_TOKEN = b"987654321:" + b"y" * 35


class FirstStartTerminalTest(TerminalCase):
    def launch(self, *args, environment=None, **size):
        environment = dict(environment or {})
        environment["LC_ALL"] = environment.pop("LANG", "en_US.UTF-8")
        self.start(
            sys.executable,
            "-c",
            PROGRAM,
            str(self.root),
            *args,
            environment=environment,
            **size,
        )

    def read_language(self, language):
        self.read(translate(language, "host_language_title"))

    def finish_private(self, language="en"):
        self.read(translate(language, "host_private_title"))
        time.sleep(1.1)  # An earlier Enter does not count.
        self.type(b"\r")

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_first_start_and_restart_without_links_or_posix_modes(self):
        self.root = folder(self)
        environment = {
            "LINK_ERROR": "ENOTSUP",
            "NO_POSIX_MODES": "1",
            "LANG": "en_US.UTF-8",
        }
        self.launch(environment={**environment, "CLAIM": "1"})
        self.read_language("en")
        self.type(b"\n")
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.finish_private()
        self.read(translate("en", "host_scan"))
        (self.root / "claim").touch()
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        warning = translate("en", "host_token_permissions")
        self.assertEqual(self.plain.count(warning), 1)
        self.assert_true_token_saved()
        owner = self.root / "data/owner.local.json"
        self.assertEqual(json.loads(owner.read_bytes()), {"owner_id": 42})

        self.launch(environment={**environment, "EXPECT_OWNER": "1"})
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assertNotIn(translate("en", "host_private_title"), self.plain)
        self.assertEqual(self.plain.count(warning), 1)
        self.assert_true_token_saved()

        (self.root / ".env").unlink()
        self.launch(environment={**environment, "EXPECT_OWNER": "1"})
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assertNotIn(translate("en", "host_private_title"), self.plain)
        self.assert_true_token_saved()

        self.root = folder(self)
        self.launch(environment=environment)
        self.read_language("en")
        self.type(b"\n")
        self.read("BotFather")
        env = self.root / ".env"
        existing = b"TELEGRAM_BOT_TOKEN=external-choice\n"
        env.write_bytes(existing)
        self.type(TOKEN_ENTRY)
        self.read("was not saved")
        self.assertNotEqual(self.ended(), 0)
        self.assertEqual(env.read_bytes(), existing)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_first_start_reports_disk_errors_and_keeps_token_private_on_retry(self):
        self.root = folder(self)
        self.launch(environment={"LINK_ERROR": "EIO", "LANG": "en_US.UTF-8"})
        self.read_language("en")
        self.type(b"\n")
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.read("was not saved")
        self.assertNotEqual(self.ended(), 0)
        self.assertIn(os.strerror(errno.EIO), self.plain)
        env = self.root / ".env"
        self.assertFalse(env.exists())

        self.launch()
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.finish_private()
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assert_true_token_saved()
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertNotIn(translate("en", "host_token_permissions"), self.plain)

    def expect_language(self, owner, language):
        self.assertEqual(
            json.loads((self.root / "data/owner-language.local.json").read_bytes()),
            {"owner_id": owner, "language": language},
        )

    def test_new_host_selects_language_then_token_then_registers(self):
        self.root = folder(self)
        self.launch(
            environment={
                "LANG": "zh_TW.UTF-8",
                "CLAIM": "1",
                "TERM": "xterm",
                "SPLIT_KEY": "1",
            }
        )
        self.read_language("zh-Hant")
        self.read("日本語")
        self.read("↑↓ / 1–4")
        self.assertIn("▀", self.output)
        self.type(b"\x1b")
        self.read("Escape prefix read")
        self.type(b"[A\r")
        self.read(translate("zh-Hans", "host_token_step_1"))
        self.type(TOKEN_ENTRY)
        self.read("Display-Only Bot")
        self.assertEqual(
            (self.root / "telegram-methods").read_text().splitlines(),
            ["getMe", "setMySettings"],
        )
        self.finish_private("zh-Hans")
        self.read(translate("zh-Hans", "host_scan"))
        (self.root / "claim").touch()
        self.read(translate("zh-Hans", "host_done"))
        self.read("POLL zh-Hans")
        self.assertEqual(self.ended(), 0)
        self.assert_true_token_saved()
        self.expect_language(42, "zh-Hans")
        for path in (self.root / "data").iterdir():
            if path.is_file():
                contents = path.read_bytes()
                self.assertNotIn(b"Display-Only Bot", contents)
                self.assertNotIn(TOKEN_ENTRY.strip(), contents)

    def test_private_guide_keeps_playing_and_only_skips_after_two_confirmations(self):
        def read_fresh(start, *texts):
            deadline = time.monotonic() + 10
            while not any(text in self.output[start:] for text in texts):
                self.assertLess(time.monotonic(), deadline, texts)
                if select.select([self.main], [], [], 0.1)[0]:
                    self.output += self.decoder.decode(os.read(self.main, 65536))

        def press_and_read(keys, *texts):
            start = len(self.output)
            self.type(keys)
            read_fresh(start, *texts)

        def set_clock(seconds):
            pending = self.root / "private-clock.next"
            pending.write_text(str(seconds))
            pending.replace(self.root / "private-clock")

        def reaction(suffix):
            return tuple(
                translate("en", f"host_private_{kind}_{suffix}")
                for kind in ("girl", "cat", "butler")
            )

        def hold_enter(seconds, *, through):
            output_start = len(self.output)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                self.type(b"\r")
                if select.select([self.main], [], [], 0.03)[0]:
                    self.output += self.decoder.decode(os.read(self.main, 65536))
                if through and through in self.output[output_start:]:
                    through = None
                    deadline = time.monotonic() + seconds
                time.sleep(0.03)
            self.assertIsNone(through, "Holding Enter did not reach the private guide")
            self.assertNotIn("POLL", self.plain)

        self.root = folder(self)
        set_clock(0)
        self.launch(environment={"PRIVATE_CLOCK": "1"}, columns=40, lines=10)
        self.read_language("en")
        self.type(b"\r")
        self.read("BotFather")
        self.type(TOKEN_ENTRY + b"\r\t")
        self.read("Tab Skip")
        self.assertIn("1/5", "\n".join(self.screen_lines))

        set_clock(144)
        press_and_read(b" ", "2/5")
        self.assertNotIn("POLL", self.plain)
        press_and_read(b"\x1b[D\x1b[D", "5/5")
        self.resize(80, 24)
        self.read("You  ›")
        ask1 = "Let strangers use your bot too?"
        step5 = translate("en", "host_private_step_5")
        press_and_read(b"\t\r\r", ask1)
        press_and_read(b"\r\r\r", *reaction("no"))
        self.assertNotIn("Strangers can use your GPU too.", self.output)
        self.assertNotIn("POLL", self.plain)
        set_clock(146)
        press_and_read(b" ", step5)
        self.assertIn("5/5", "\n".join(self.screen_lines))
        press_and_read(b"\t", ask1)
        ask2 = "Strangers can use your GPU too."
        press_and_read(b"3\r\r", ask2)
        self.resize(39, 9)
        self.read("The window is too small.")
        self.type(b"1\r\t")
        deadline = time.monotonic() + 10
        while not (self.root / "small-keys-read").exists():
            self.assertLess(time.monotonic(), deadline, "Keys not read while small")
            if select.select([self.main], [], [], 0.03)[0]:
                self.output += self.decoder.decode(os.read(self.main, 65536))
        self.resize(40, 10)
        self.read("> 2. No")
        self.type(b"\x1b[A")
        self.read("> 1. Absolutely sure")
        start = len(self.output)
        self.resize(80, 24)
        read_fresh(start, "Absolutely sure")
        self.assertIn("Absolutely sure", "\n".join(self.screen_lines))
        press_and_read(b"\x1b[B\r", *reaction("no"))
        set_clock(148)
        press_and_read(b" ", step5)
        self.assertIn("5/5", "\n".join(self.screen_lines))
        self.assertNotIn("POLL", self.plain)

        press_and_read(b"\t", ask1)
        press_and_read(b"3\r", ask2)
        press_and_read(b"1\r\r", *reaction("yes"))
        set_clock(150)
        press_and_read(b" ", "POLL en")
        self.assertEqual(self.ended(), 0)

        self.root = folder(self)
        self.launch(environment={"TERM": "dumb"})
        self.read_language("en")
        self.type(b"\r")
        self.read("BotFather")
        self.type(TOKEN_ENTRY.strip())
        hold_enter(1.1, through="Tab Skip")
        self.type(b"\t")
        self.read("> 1. No")
        hold_enter(0.3, through="Tab Skip")
        self.assertTrue(self.plain.rstrip().endswith("Tab Skip"))
        time.sleep(1.05)
        self.type(b"\r")
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)

    def test_private_guide_plain_terminal_and_restart_after_interruption(self):
        self.root = folder(self)
        self.launch(environment={"TERM": "dumb"})
        self.read_language("en")
        self.type(b"\r")
        self.read("BotFather")
        self.type(TOKEN_ENTRY)
        self.read("Tab Skip")
        for step in range(1, 6):
            self.assertIn(translate("en", f"host_private_step_{step}"), self.plain)
        self.type(b"\t")
        self.read("> 1. No")
        self.type(b"3\r")
        self.read("> 2. No")
        self.read("if others may add it to groups.")
        self.assert_true_token_saved()
        os.kill(self.pid, signal.SIGTERM)
        self.assertEqual(self.ended(), 128 + signal.SIGTERM)

        self.launch()
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assertNotIn(translate("en", "host_private_title"), self.plain)

    def launch_comfy(self, *args, **environment):
        self.launch(*args, environment={"CHOOSE_COMFY": "1", **environment})
        self.read_language("en")
        self.type(b"\r")
        self.read("Choose your ComfyUI folder")

    def workspace(self, name):
        path = self.root / name
        (path / ".venv/bin").mkdir(parents=True)
        (path / ".venv/bin/python").touch()
        (path / "main.py").touch()
        (path / "comfyui_version.py").write_text('__version__ = "1.2.3"\n')
        return path

    def enter_comfy_path(self, number, text):
        self.type(f"{number}\r".encode())
        self.read("Type or drag")
        self.type(f"{text}\r".encode())

    def test_language_departure_discards_a_second_enter(self):
        for delay in (0.05, 0.3):
            with self.subTest(delay=delay):
                self.root = folder(self)
                self.launch("--setup", environment={"CHOOSE_COMFY": "1"})
                self.read_language("en")
                self.read()
                self.assertTrue(self.screen[1])
                self.type(b"\r")
                time.sleep(delay)
                self.type(b"\r")
                self.read("Choose your ComfyUI folder")
                self.read()
                self.assertIn("Keep the current location", "\n".join(self.screen_lines))
                self.type(b"\r")
                self.assertEqual(self.ended(), 0)

    def test_first_start_accepts_a_dragged_parent_path(self):
        self.root = folder(self)
        workspace = self.workspace('測試 # "space"/Portable/ComfyUI')
        self.launch_comfy(TOKEN_RETRY="1")
        dragged = (
            str(workspace.parent)
            .replace(" ", "\\ ")
            .replace('"', '\\"')
            .replace("#", "\\#")
        )
        self.enter_comfy_path(1, dragged)
        self.read("Use this ComfyUI?")
        self.read("8188")
        self.read("Your files, models and nodes stay intact.")
        self.read("Could not verify it is running")
        self.read("Images will be saved to")
        self.read("Use folder")
        self.assertNotIn("temp files and settings", self.plain)
        self.assertNotIn("Bot launch settings may change", self.plain)
        self.type(b"\r")
        self.read(translate("en", "host_token_step_1"))

        def masked(prefix, state=None):
            if state is not None:
                self.read(translate("en", f"host_token_{state}"))
            self.read(prefix + "•••••")
            self.assertFalse("56789:" in self.output)
            self.assertFalse("x" * 12 in self.output)

        self.type(b"9" + TOKEN_ENTRY[1:-1])
        masked("9234")
        self.type(b"\r")
        masked("9234", "bad")
        self.type(TOKEN_ENTRY)
        masked("1234", "checking")
        (self.root / "token-checked").touch()
        masked("1234", "offline")
        (self.root / "token-online").touch()
        self.type(b"\r")
        masked("1234", "success")
        self.type(b"\r\r")
        self.finish_private()
        self.read("POLL en")
        self.assertEqual(self.ended(), 0)
        self.assert_true_token_saved()
        settings = dotenv_values(self.root / ".env")
        self.assertEqual(settings["COMFYUI_DIR"], str(workspace.resolve()))
        self.assertNotIn("COMFYUI_PORT", settings)

    def test_setup_small_start_and_resize_preserve_scroll_and_typed_path(self):
        self.root = folder(self)
        workspace = self.workspace("👧\u200d👦/Tiny-ComfyUI")
        self.launch(
            "--setup",
            environment={"CHOOSE_COMFY": "1", "MANY_COMFY": "1"},
            columns=40,
            lines=10,
        )

        def shown():
            return "\n".join(self.screen_lines)

        def shrink_and_press_enter(page, language="en", *, restore=(80, 24)):
            self.resize(30, 8)
            self.read()
            with self.subTest(page=page, check="only the enlargement prompt"):
                self.assertEqual(
                    "".join(shown().split()),
                    "".join(translate(language, "host_setup_enlarge").split()),
                )
            self.type(b"\r")
            self.read()
            with self.subTest(page=page, check="no settings saved"):
                self.assertFalse((self.root / ".env").exists())
            self.resize(*restore)
            self.read()

        self.read_language("en")
        self.assertNotIn("▀", self.output)
        self.type(b"\x1b[B")
        self.read_language("ja")
        shrink_and_press_enter("language", "ja")
        self.assertIn("TeleChant", self.screen_lines[3])
        self.assertRegex("".join(line[:35] for line in self.screen_lines), "[▀▄]")
        self.assertIn(translate("ja", "host_language_title"), shown())
        self.type(b"1")
        self.resize(40, 10)
        self.read()
        self.type(b"\r")
        self.read("Choose your ComfyUI folder")
        self.type(b"14")
        self.read("> 14. Type another path…")
        shrink_and_press_enter("menu")
        self.assertIn("Choose your ComfyUI folder", shown())
        self.assertTrue(
            any("14. Type another path…" in line for line in self.screen_lines)
        )
        self.type(b"15")
        self.read("15.")
        self.read()
        self.assertTrue(
            any("15. Install a new ComfyUI" in line for line in self.screen_lines)
        )
        self.type(b"14")
        self.resize(40, 10)
        self.read()
        self.assertIn("> 14. Type another path…", shown())
        self.type(b"\r")
        self.read("Type or drag")
        self.type(str(workspace).encode() + "👨‍👩‍👧‍👦".encode() + b"\x7f\x1b[A")
        self.read("Tiny-ComfyUI")
        shrink_and_press_enter("path entry")
        with self.subTest(page="path entry", check="the same input is still open"):
            self.assertIn("╭─ Path", shown())
            self.assertIn(r"👧\u200d👦/Tiny-ComfyUI", shown())
        # Continue the flow even if an unexpected Enter already submitted the path.
        if "╭─ Path" in shown():
            self.type(b"\r")
        self.read("Use this ComfyUI?")
        self.read("Use folder")
        self.resize(40, 10)
        self.read()
        confirmation = "".join(line.strip() for line in self.screen_lines)
        self.assertIn(r"👧\u200d👦/Tiny-ComfyUI", confirmation)
        self.assertIn("(8188)", confirmation)
        self.assertTrue(all(width(line) <= 40 for line in self.screen_lines))
        shrink_and_press_enter("confirmation", restore=(40, 10))
        self.assertEqual(
            "".join(line.strip() for line in self.screen_lines), confirmation
        )
        self.type(b"\r")
        self.assertEqual(self.ended(), 0)
        self.assertEqual(
            dotenv_values(self.root / ".env")["COMFYUI_DIR"], str(workspace.resolve())
        )

    def test_setup_confirms_and_goes_back_with_unreadable_portrait(self):
        self.root = folder(self)
        workspace = self.workspace("No-Portrait")
        self.launch_comfy("--setup", NO_PORTRAIT="1")
        self.assertIn("TeleChant", self.plain)
        self.enter_comfy_path(2, workspace)
        self.read("Use this ComfyUI?")
        self.read("Use folder")
        (models,) = (line for line in self.screen_lines if "Checkpoint models" in line)
        self.assertTrue(all(width(line) <= 80 for line in self.screen_lines))
        # At column one, a loaded character would occupy the left pane.
        self.assertEqual(models[:35], " " * 35)
        self.output = ""
        self.type(b"\x1b")
        self.read("Choose your ComfyUI folder")
        self.type(b"\x1b")
        self.read_language("en")
        self.output = ""
        self.type(b"\r")
        self.read("Keep the current location")
        self.type(b"1\r")
        self.assertEqual(self.ended(), 0)
        self.assertFalse((self.root / ".env").exists())

    def fake_picker(self, script):
        executable = self.root / "bin" / "osascript"
        executable.parent.mkdir(exist_ok=True)
        executable.write_text(f"#!{sys.executable}\n" + script)
        executable.chmod(0o755)

    def test_comfy_layout_fits_four_languages_and_scrolls_to_the_selected_workspace(
        self,
    ):
        self.root = folder(self)
        workspaces = [
            self.workspace("long-parent-" * 4 + f"/{middle}/portable/ComfyUI")
            for middle in ("tools-2025-old", "tools-2026-new")
        ]
        output = self.root / "reported-output"
        with patch("pathlib.Path.home", return_value=self.root):
            self.assertEqual(
                comfy_screen.full_path(self.root / "ComfyUI", 30, " (8188)"),
                ["~/ComfyUI (8188)"],
            )
            self.assertEqual(
                comfy_screen.full_path(self.root / "ComfyUI/output", 30),
                ["~/ComfyUI/output"],
            )
            self.assertEqual(
                "".join(comfy_screen.full_path(workspaces[0], 30)),
                f"~/{workspaces[0].relative_to(self.root)}",
            )
        running = [(workspaces[i % 2], str(51001 + i)) for i in range(30)]
        ready = Event()
        actors = {character.kind: i for i, character in enumerate(characters())}

        def discover(deadline, found, workspace=None):
            found.extend(running)
            ready.set()

        def rendered(screen, columns, rows, *, art):
            frame = screen(0, columns, rows).lines
            self.assertLessEqual(len(frame), rows)
            self.assertTrue(all(extent(line) <= columns for line in frame))
            self.assertEqual(any(not isinstance(line, str) for line in frame), art)
            return "\n".join(
                CONTROL.sub("", text)
                for line in frame
                for column, text in parts(line)
                if isinstance(line, str) or column > 1
            )

        for plain in (False, True):
            live = SimpleNamespace(stream=None, drawing=not plain)
            for batches in ((["4", "\r"],), (["4"], ["\r"]), (["\033[A", "\r"],)):
                with self.subTest(plain=plain, batches=batches):
                    options = tuple((i, f"Option {i}") for i in range(1, 15))
                    page = comfy_screen.Page(
                        "host_comfy_title",
                        lambda: options,
                        lambda key, **values: translate("en", key, **values),
                    )
                    page.refresh_options()
                    with patch.object(
                        comfy_screen, "terminal_size", return_value=(80, 10)
                    ):
                        draw = (
                            (lambda: page.plain) if plain else (lambda: page(0, 80, 10))
                        )
                        draw()
                        for batch in batches:
                            self.assertIsNone(page.handle(batch, live, None))
                        draw()
                        self.assertEqual(
                            page.handle(["\r"], live, None),
                            14 if batches[0][0] == "\033[A" else 4,
                        )
                    with patch.object(
                        comfy_screen, "terminal_size", return_value=(80, 24)
                    ):
                        self.assertIsNone(page.handle(["2"], live, None))
                        if plain:
                            _ = page.plain
                        else:
                            page(0, 80, 24)
                        self.assertEqual(page.handle(["\r"], live, None), 2)

        for language in LANGUAGES:

            def tr(key, **values):
                return translate(language, key, **values)

            for notes, checking in (
                ((), False),
                ((tr("host_comfy_path_invalid"),), False),
                ((tr("host_comfy_folder_failed"),), False),
                ((), True),
            ):
                path_page = comfy_screen.Page(
                    "host_comfy_checking" if checking else "host_comfy_paste",
                    tuple,
                    tr,
                    entry=not checking,
                    notes=notes,
                    checking=checking,
                    checked_path="~/My workspace" if checking else None,
                )
                if path_page.entry:
                    path_page.entry.text = "~/My workspace"
                for cols, rows, art in ((80, 24, True), (40, 10, False)):
                    shown = rendered(path_page, cols, rows, art=art)
                    key = "host_comfy_checking" if checking else "host_setup_check"
                    self.assertIn(tr(key), shown)
                    self.assertIn("~/My workspace", shown)
                    for note in notes:
                        self.assertIn("".join(note.split()), "".join(shown.split()))
            too_small = rendered(
                comfy_screen.Page("host_comfy_paste", tuple, tr, entry=True),
                20,
                24,
                art=False,
            )
            self.assertEqual(
                "".join(too_small.split()), "".join(tr("host_setup_enlarge").split())
            )
            for kind, number in actors.items():
                with self.subTest(language=language, actor=kind):
                    actor = Actor(number)
                    calls = []
                    ready.clear()

                    def page(screen, *_, **__):
                        if len(calls) == 4:
                            return ""
                        calls.append("confirm" if screen.confirmation else "menu")
                        self.assertTrue(ready.wait(2))
                        screen.refresh_options()
                        if not screen.confirmation:
                            number = "30" if len(calls) == 1 else "31"
                            screen.choose(
                                list(number), [key for key, _ in screen.selection[0]]
                            )
                            for columns, rows, art in ((80, 24, True), (40, 10, False)):
                                shown = rendered(screen, columns, rows, art=art)
                                self.assertIn(f"{number}.", shown)
                                self.assertIn("ComfyUI", shown)
                                self.assertIn(f"({51000 + int(number) - 1})", shown)
                                self.assertEqual(
                                    screen.presented, running[int(number) - 2]
                                )
                            return running[int(number) - 2]
                        shown = rendered(
                            screen, 80, 24, art=screen.confirmation_rows() is not None
                        )
                        selected = (len(calls) - 2) // 2
                        rendered_path = shown.replace("\n", "")
                        port = running[-2 + selected][1]
                        self.assertEqual(
                            screen.confirmation.workspace, workspaces[selected]
                        )
                        self.assertIn(
                            f"{workspaces[selected].parent.parent.name}/portable/ComfyUI",
                            rendered_path,
                        )
                        self.assertTrue(
                            f"{tr('host_comfy_port')}  {port}" in rendered_path
                            or f"({port})" in rendered_path
                        )
                        self.assertIn(str(output.resolve()), rendered_path)
                        self.assertIn(tr("host_comfy_count", count=0), rendered_path)
                        self.assertIn(
                            "".join(tr("host_comfy_old_images").split()),
                            "".join(shown.split()),
                        )
                        self.assertNotIn(
                            workspaces[1 - selected].parent.parent.name, rendered_path
                        )
                        self.assertIn(translate(language, "host_comfy_yes"), shown)
                        warning = translate(language, "host_comfy_args")
                        self.assertIn("".join(warning.split()), "".join(shown.split()))
                        return ""

                    with (
                        patch.object(comfy_screen, "running_workspaces", discover),
                        patch.object(
                            comfy_screen,
                            "local_json",
                            return_value={
                                "system": {
                                    "argv": [
                                        "main.py",
                                        "--output-directory",
                                        str(output),
                                    ]
                                }
                            },
                        ),
                        patch.object(comfy_screen, "picker_command", return_value=None),
                        patch.object(comfy_screen, "run_page", side_effect=page),
                        patch.object(
                            comfy_screen, "occupied", side_effect=AssertionError
                        ),
                    ):
                        self.assertIs(
                            comfy_screen.choose_comfy(
                                self.root,
                                self.root / "Old",
                                "51000",
                                language,
                                None,
                                None,
                                setup=True,
                                external=False,
                                revisit=False,
                                stop=None,
                                owns_port=None,
                                actor=actor,
                            ),
                            False,
                        )
                    self.assertEqual(calls, ["menu", "confirm"] * 2)

    def test_setup_folder_picker_selects_cancels_and_falls_back(self):
        self.root = folder(self)
        place = self.workspace('A "quoted" folder')
        env = self.root / ".env"
        self.fake_picker("print()\n")
        self.launch_comfy("--setup", FAKE_PICKER="1", TERM="dumb")
        self.read("2. Choose a folder")

        self.output = ""
        self.type(b"2\r")
        self.read("Choose your ComfyUI folder")
        self.assertNotIn("Could not use the folder picker", self.output)
        self.assertFalse(env.exists())

        self.fake_picker("raise SystemExit(1)\n")
        self.type(b"2\r")
        self.read("Could not use the folder picker")
        self.read("Type or drag")
        self.assertFalse(env.exists())

        self.fake_picker(f"print({str(place)!r})\n")
        self.output = ""
        self.type(b"\x1b")
        self.read("Choose your ComfyUI folder")
        self.type(b"2\r")
        self.read("Use this ComfyUI?")
        self.type(b"\r")
        self.assertEqual(self.ended(), 0)
        self.assertEqual(dotenv_values(env)["COMFYUI_DIR"], str(place.resolve()))

    def test_setup_folder_picker_esc_closes_dialog_and_ssh_hides_it(self):
        self.root = folder(self)
        started = self.root / "picker.pid"
        self.fake_picker(
            "import os, time\n"
            "from pathlib import Path\n"
            f"Path({str(started)!r}).write_text(str(os.getpid()))\n"
            "time.sleep(15)\n"
        )
        self.launch_comfy("--setup", FAKE_PICKER="1", TERM="dumb")
        self.read("2. Choose a folder")
        self.output = ""
        self.type(b"2\r")
        self.read("The folder picker is open")
        deadline = time.monotonic() + 3
        while not (started.exists() and started.read_text()):
            self.assertLess(time.monotonic(), deadline, "The fake picker did not start")
            time.sleep(0.02)
        pid = int(started.read_text())

        self.type(b"\x1b")
        self.read("Choose your ComfyUI folder")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.type(b"1\r")
        self.assertEqual(self.ended(), 0)

        self.launch_comfy("--setup", FAKE_PICKER="1", SSH_TTY="/dev/pts/1", TERM="dumb")
        self.read("2. Type another path…")
        self.assertNotIn("Choose a folder", self.output)
        self.type(b"1\r")
        self.assertEqual(self.ended(), 0)

    def test_setup_chooses_a_running_comfyui_on_its_port(self):
        self.root = folder(self)
        workspace = self.workspace("Running")
        script = workspace / "main.py"
        script.write_text("""
import tests
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

class Comfy(BaseHTTPRequestHandler):
    def do_GET(self):
        fixture = Path(__file__).parent
        with (fixture / "requests").open("a") as log:
            print(self.path, file=log)
        stats = fixture / "stats.json"
        if self.path == "/prompt":
            payload = b'{"exec_info":{"queue_remaining":0}}'
        elif self.path == "/system_stats" and stats.exists():
            payload = stats.read_bytes()
        else:
            self.send_error(503)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(payload)

server = HTTPServer(("127.0.0.1", 0), Comfy)
print(server.server_port, flush=True)
server.serve_forever()
""")
        child = subprocess.Popen(
            [sys.executable, str(script)],
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": str(PROJECT)},
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        port = child.stdout.readline().strip()
        self.assertTrue(port and port != "8188")
        output = self.root / "reported-output"
        stats = workspace / "stats.json"
        env = self.root / ".env"
        for args in (
            ["main.py", "--output-directory", str(output)],
            ["main.py", "--output-directory", "relative"],
            ["main.py", "--output-directory"],
            None,
        ):
            with self.subTest(args=args):
                env.unlink(missing_ok=True)
                if args is None:
                    stats.unlink()
                else:
                    stats.write_text(json.dumps({"system": {"argv": args}}))
                self.launch_comfy(
                    "--setup", FAKE_PID=str(child.pid), FAKE_PORT=port, TERM="dumb"
                )
                self.read(f"({port})")
                self.type(b"2\r")
                self.read("Use this ComfyUI?")
                self.read("Use folder")
                confirmation = self.plain.split("Use this ComfyUI?", 1)[1]
                self.assertRegex(
                    "".join(confirmation.splitlines()),
                    re.escape(str(workspace.resolve())) + rf" ?\({port}\)",
                )
                if args and args[-1] == str(output):
                    self.assertIn("Images will be saved to", confirmation)
                    self.assertIn(
                        str(output.resolve()), "".join(confirmation.splitlines())
                    )
                    self.output = ""
                    self.resize(80, 3)
                    self.read("The window is too small.")
                    self.type(b"\r")
                    self.read()
                    self.assertFalse(env.exists())
                    self.output = ""
                    self.resize(80, 24)
                    self.read("Use folder")
                else:
                    self.assertNotIn("Images will be saved to", confirmation)
                self.type(b"\r")
                self.assertEqual(self.ended(), 0)
                self.assertEqual(
                    dotenv_values(env),
                    {"COMFYUI_DIR": str(workspace.resolve()), "COMFYUI_PORT": port},
                )
        self.assertEqual(
            set((workspace / "requests").read_text().splitlines()),
            {"/prompt", "/system_stats"},
        )
        self.assertIsNone(child.poll())

    def test_setup_keeps_or_changes_location_after_an_invalid_path(self):
        self.root = folder(self)
        old = self.workspace("Old")
        new = self.workspace("New")
        env = self.root / ".env"
        original = f"COMFYUI_DIR={old}\nOTHER=keep\n"
        env.write_text(original)
        self.launch_comfy("--setup")
        self.read("Keep the current location")
        self.type(b"\r")
        self.assertEqual(self.ended(), 0)
        self.assertEqual(env.read_text(), original)

        self.launch_comfy("--setup")
        bad = new.with_name("Nex")
        self.enter_comfy_path(2, bad)
        self.read("ComfyUI not found. Try another path.")
        self.read("The folder does not exist.")
        self.read()
        self.assertIn("Nex", self.screen_lines[12])
        self.type(b"\x7fw\r")
        self.read("Use this ComfyUI?")
        self.output = ""
        self.type(b"\x1b")
        self.read("Choose your ComfyUI folder")
        self.assertNotIn("The folder does not exist", self.output)
        self.enter_comfy_path(2, new)
        self.read("Use this ComfyUI?")
        self.read("Use folder")
        self.resize(40, 3)
        self.read("The window is too small.")
        self.type(b"\r")
        self.read()
        self.assertEqual(env.read_text(), original)
        self.output = ""
        self.resize(80, 24)
        self.read("Use folder")
        self.type(b"\r")
        self.assertEqual(self.ended(), 0)
        self.assertEqual(
            dotenv_values(env), {"COMFYUI_DIR": str(new.resolve()), "OTHER": "keep"}
        )

    def test_small_invalid_path_retains_text_and_esc_clears_error(self):
        for term in ("xterm-256color", "dumb"):
            with self.subTest(term=term):
                self.root = folder(self)
                self.launch(
                    "--setup",
                    environment={"CHOOSE_COMFY": "1", "TERM": term},
                    columns=40,
                    lines=10,
                )
                self.read_language("en")
                self.type(b"\r")
                self.read("Choose your ComfyUI folder")
                self.type(b"2\r")
                self.read("Type or drag")
                self.type(str(self.root / "MissingPlace").encode())
                self.read("MissingPlace")
                self.output = ""
                self.type(b"\r")
                self.read("ComfyUI not found. Try another path.")
                self.read("The folder does not exist")
                self.read("MissingPlace" if term == "dumb" else "Enter Check")
                if term != "dumb":
                    self.assertIn("MissingPlace", self.plain)
                self.output = ""
                self.type(b"\x1b")
                self.read("Keep the current location")
                self.assertNotIn("The folder does not exist", self.output)
                self.type(b"1\r")
                self.assertEqual(self.ended(), 0)

    def test_configured_token_skips_comfyui_selection(self):
        self.root = folder(self)
        data = self.root / "data"
        data.mkdir()
        files = {
            self.root / ".env": b"TELEGRAM_BOT_TOKEN=fixture\nCOMFYUI_DIR=missing\n",
            data / "owner.local.json": b'{"owner_id":42}\n',
            data / "bot.lock": b"",
        }
        for path, contents in files.items():
            path.write_bytes(contents)
        self.launch(environment={"CHOOSE_COMFY": "1", "REAL_POLL": "1"})
        self.finish_connection()
        self.assertEqual(
            [method for method in self.telegram_methods() if method.startswith("get")],
            ["getMe", "getWebhookInfo", "getUpdates"],
        )
        self.assertEqual(self.telegram_methods().count("getMe"), 1)
        self.assertNotIn("Choose your ComfyUI folder", self.output)
        self.assertNotIn("Welcome! Choose a language.", self.output)
        self.assertNotIn(translate("en", "host_private_title"), self.plain)
        log = data / "bot.log"
        self.assertEqual(
            set(data.iterdir()),
            (set(files) - {self.root / ".env"}) | {log, data / "status.local"},
        )
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        for path, contents in files.items():
            self.assertEqual(path.read_bytes(), contents)

    def telegram_methods(self):
        return (self.root / "telegram-methods").read_text().splitlines()

    def finish_connection(self):
        self.read("Polling fake Telegram")
        self.assertEqual(self.ended(), 0, self.plain[-1200:])

    def token_fixture(self, *, token=REJECTED_TOKEN):
        self.root = folder(self)
        path = self.root / ".env"
        path.write_bytes(
            b"# keep\r\nexport TELEGRAM_BOT_TOKEN = '"
            + token
            + b"'  # inline\r\nMIXED=other\nLAST=value"
        )
        path.chmod(0o640)
        return path

    def assert_tokens_private(self):
        contents = [self.output.encode()]
        contents.extend(
            path.read_bytes()
            for path in (self.root / "data").iterdir()
            if path.is_file()
        )
        for token in (REJECTED_TOKEN, TOKEN_ENTRY.strip()):
            self.assertTrue(all(token not in data for data in contents))

    def test_configured_token_with_no_owner(self):
        cases = (
            ("choose", False),
            ("choose_private", False),
            ("disk_full", False),
            ("env_changed", False),
            ("env_case", False),
            ("workspace_gone", False),
            ("port_occupied", False),
            ("external_comfy", False),
            ("replace", False),
            ("replace_private", False),
            ("read_only", False),
            ("read_only", True),
            ("linked", False),
            ("linked", True),
        )
        for mode, saved_language in cases:
            with self.subTest(mode=mode, saved_language=saved_language):
                replacing = mode in ("replace", "replace_private")
                save_fails = mode in ("disk_full", "env_changed", "env_case")
                invalid = mode in ("workspace_gone", "port_occupied")
                choosing = mode in ("choose", "choose_private") or save_fails or invalid
                path = self.token_fixture(
                    token=REJECTED_TOKEN if replacing else TOKEN_ENTRY.strip()
                )
                file_mode = (
                    0o600 if mode in ("choose_private", "replace_private") else 0o640
                )
                path.chmod(file_mode)
                if mode == "env_case":
                    with path.open("ab") as file:
                        file.write(b"\ncomfyui_dir=old\n")
                original = path.read_bytes()
                environment = {"REAL_POLL": "1", "TERM": "dumb"}
                if choosing or replacing:
                    environment["WATCH_ENV_TEMP"] = "1"
                if mode in ("read_only", "linked"):
                    environment["CHOOSE_COMFY"] = "1"
                    if mode == "read_only":
                        path.chmod(0o440)
                    else:
                        target = path.with_name("linked.env")
                        path.rename(target)
                        path.symlink_to(target)
                    if saved_language:
                        data = self.root / "data"
                        data.mkdir()
                        (data / "host-language.local.json").write_text(
                            '{"language":"en"}'
                        )
                clock = self.root / "private-clock"
                if replacing:
                    environment["PRIVATE_CLOCK"] = "1"
                    clock.write_text("0")

                def advance_clock(seconds):
                    pending = clock.with_suffix(".next")
                    pending.write_text(str(seconds))
                    pending.replace(clock)

                if mode == "external_comfy":
                    environment.update(CHOOSE_COMFY="1", EXTERNAL_COMFY_TEST="1")
                elif choosing:
                    environment["CHOOSE_COMFY"] = "1"
                    workspace = self.workspace("Chosen")
                    if save_fails:
                        environment["EXPECTED_COMFY"] = str(workspace.resolve())
                        if mode == "disk_full":
                            environment["FAIL_ENV_PUBLISH"] = "1"
                        if mode == "env_case":
                            environment["WINDOWS_ENV_CASE"] = "1"
                self.launch(environment=environment)
                if not saved_language:
                    self.read_language("en")
                    self.type(b"\r")
                if choosing:
                    title = translate("en", "host_comfy_title")
                    self.read(title)
                    self.enter_comfy_path(1, workspace)
                    self.read("Use this ComfyUI?")
                    if mode in ("env_changed", "workspace_gone", "port_occupied"):
                        original += b"\n# user edit during confirmation\n"
                        path.write_bytes(original)
                    if mode == "workspace_gone":
                        workspace.rename(workspace.with_name("Moved"))
                    if mode == "port_occupied":
                        (self.root / "port-occupied").touch()
                    if invalid:
                        self.output = ""
                    self.type(b"\r")
                    if invalid:
                        self.read(
                            "The folder does not exist"
                            if mode == "workspace_gone"
                            else "Port 8188 is in use."
                        )
                        self.read(title)
                        self.type(b"\x03")
                        self.assertEqual(self.ended(), 130)
                        self.assertNotIn("Bot owner code", self.output)
                        self.assertTrue(path.read_bytes() == original)
                        self.assertFalse(list(self.root.glob(".telechant-*")))
                        continue
                    if save_fails:
                        key = (
                            "host_comfy_env_case"
                            if mode == "env_case"
                            else "host_comfy_save_failed"
                        )
                        warning = translate("en", key)
                        self.read(f"WARNING {warning}")
                        self.read(f"\r\n{warning}")
                if replacing:
                    self.read("Invalid token")
                    self.read("9876••••")
                    self.assertIn("Transport closed", self.output)
                    self.assertTrue(path.read_bytes() == original)
                    self.type(TOKEN_ENTRY)
                    self.read("Tab Skip")
                    self.assertEqual(
                        self.telegram_methods(), ["getMe", "getMe", "setMySettings"]
                    )
                    advance_clock(2)
                    self.type(b"\r")
                    self.read(translate("en", "host_private_next"))
                    advance_clock(4)
                self.read("Bot owner code (valid until")
                self.finish_connection()
                self.assertEqual(
                    self.telegram_methods().count("getMe"), 3 if replacing else 1
                )
                if replacing:
                    self.assertTrue(
                        path.read_bytes()
                        == original.replace(REJECTED_TOKEN, TOKEN_ENTRY.strip())
                    )
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), file_mode)
                else:
                    self.assertNotIn("BotFather", self.output)
                    self.assertNotIn(translate("en", "host_private_title"), self.output)
                if mode == "external_comfy":
                    self.assertNotIn(
                        translate("en", "host_comfy_external"), self.output
                    )
                    self.assertNotIn(translate("en", "host_comfy_title"), self.output)
                if mode in ("choose", "choose_private"):
                    self.assertEqual(
                        dotenv_values(path)["COMFYUI_DIR"], str(workspace.resolve())
                    )
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), file_mode)
                if mode in ("read_only", "linked"):
                    self.assertNotIn(translate("en", "host_comfy_title"), self.output)
                    self.assertNotIn(
                        translate("en", "host_comfy_save_failed"), self.output
                    )
                    self.assertTrue(path.read_bytes() == original)
                    self.assertEqual(path.is_symlink(), mode == "linked")
                    self.assertEqual(
                        stat.S_IMODE(path.stat().st_mode),
                        0o440 if mode == "read_only" else 0o640,
                    )
                if saved_language:
                    self.assertNotIn(
                        translate("en", "host_language_title"), self.output
                    )
                self.assert_tokens_private()
                if replacing or choosing:
                    self.assertTrue((self.root / "env-temp-checked").is_file())
                    self.assertFalse(list(self.root.glob(".telechant-*")))
                if save_fails:
                    self.assertTrue(path.read_bytes() == original)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), file_mode)
                    self.assertTrue((self.root / "env-temp-checked").is_file())
                    self.assertFalse(list(self.root.glob(".telechant-*")))
                    path.chmod(0o640)
                    self.launch(
                        environment={
                            "REAL_POLL": "1",
                            "TERM": "dumb",
                            "CHOOSE_COMFY": "1",
                        }
                    )
                    self.read("Choose your ComfyUI folder")
                    self.type(b"\x03")
                    self.assertEqual(self.ended(), 130)
                if replacing:
                    self.launch(environment={"REAL_POLL": "1", "TERM": "dumb"})
                    self.read("Bot owner code (valid until")
                    self.finish_connection()
                    self.assertNotIn(
                        translate("en", "host_language_title"), self.output
                    )
                    self.assertNotIn(translate("en", "host_comfy_title"), self.output)
                    self.assertEqual(self.telegram_methods().count("getMe"), 4)

    def test_replaces_token_for_existing_owner_without_setup(self):
        path = self.token_fixture()
        original = path.read_bytes()
        data = self.root / "data"
        data.mkdir()
        records = {
            data / "owner.local.json": b'{"owner_id":42}\n',
            data / "rooms.-123.json": b'{"initialized":false}\n',
        }
        for file, content in records.items():
            file.write_bytes(content)
        self.launch(
            environment={
                "REAL_POLL": "1",
                "CHOOSE_COMFY": "1",
                "OLD_ALIAS": REJECTED_TOKEN.decode(),
            }
        )
        self.read("Invalid token")
        self.read("9876••••")
        self.assertIn("Transport closed", self.output)
        with runtime_lock(data) as held:
            self.assertFalse(held)
        self.type(TOKEN_ENTRY)
        self.read(translate("en", "host_token_success"))
        self.type(b"\r")
        self.finish_connection()
        with runtime_lock(data) as held:
            self.assertTrue(held)
        self.assertTrue(
            path.read_bytes() == original.replace(REJECTED_TOKEN, TOKEN_ENTRY.strip())
        )
        for file, content in records.items():
            self.assertEqual(file.read_bytes(), content)
        self.assertEqual(self.telegram_methods().count("getMe"), 3)
        self.assertNotIn("setMySettings", self.telegram_methods())
        for key in (
            "host_private_title",
            "host_scan",
            "host_language_title",
            "host_comfy_title",
        ):
            self.assertNotIn(translate("en", key), self.output)
        self.assert_tokens_private()

    def test_initial_telegram_outages_retry_without_token_entry(self):
        self.token_fixture(token=TOKEN_ENTRY.strip())
        self.launch(
            environment={
                "REAL_POLL": "1",
                "TERM": "dumb",
                "GET_ME_FAILURES": "timeout offline 429 503 html404 401",
            }
        )
        self.read_language("en")
        self.type(b"\r")
        self.read("Bot owner code (valid until")
        self.finish_connection()
        self.assertEqual(self.telegram_methods().count("getMe"), 7)
        self.assertNotIn("BotFather", self.output)
        self.assert_tokens_private()

        for code in (401, 404):
            with self.subTest(code=code):
                path = self.token_fixture(token=TOKEN_ENTRY.strip())
                (self.root / "data").mkdir()
                (self.root / "data/owner.local.json").write_text('{"owner_id": 42}')
                original = path.read_bytes()
                self.launch(
                    environment={
                        "REAL_POLL": "1",
                        "TERM": "dumb",
                        "GET_ME_FAILURES": f"telegram{code} html404",
                    }
                )
                self.read("Invalid token")
                self.type(TOKEN_ENTRY)
                self.read(translate("en", "host_token_offline"))
                self.assertTrue(path.read_bytes() == original)
                self.type(b"\r")
                self.finish_connection()
                self.assertEqual(self.telegram_methods().count("getMe"), 4)
                self.assert_tokens_private()

    def test_rejected_token_without_input_or_interrupted_replacement(self):
        for mode in (
            "redirected",
            "external",
            "interrupt",
            "changed",
            "complex",
            "disk",
        ):
            with self.subTest(mode=mode):
                path = self.token_fixture(
                    token=TOKEN_ENTRY.strip() if mode == "external" else REJECTED_TOKEN
                )
                if mode == "complex":
                    with path.open("ab") as file:
                        file.write(b"\nTELEGRAM_BOT_TOKEN=" + REJECTED_TOKEN)
                original = path.read_bytes()
                environment = {"REAL_POLL": "1", "TERM": "dumb"}
                if mode == "disk":
                    environment.update(WATCH_ENV_TEMP="1", FAIL_ENV_PUBLISH="1")
                if mode == "redirected":
                    result = subprocess.run(
                        [sys.executable, "-c", PROGRAM, str(self.root)],
                        env={**os.environ, **environment},
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.output = result.stdout.decode()
                    self.assertEqual(
                        self.output.count(
                            translate("en", "host_token_replace_terminal")
                        ),
                        1,
                    )
                else:
                    if mode == "external":
                        environment["EXTERNAL_TEST_TOKEN"] = REJECTED_TOKEN.decode()
                    self.launch(environment=environment)
                    self.read_language("en")
                    self.type(b"\r")
                    if mode == "external":
                        self.read(translate("en", "host_token_replace_external"))
                        self.assertNotEqual(self.ended(), 0)
                    else:
                        self.read("9876••••")
                        self.assertNotIn("Esc Back", self.output)
                        if mode == "interrupt":
                            self.type(TOKEN_ENTRY[:12] + b"\x03")
                            self.assertEqual(self.ended(), 130)
                        else:
                            if mode == "changed":
                                original += b"\n# changed during replacement"
                                path.write_bytes(original)
                            self.type(TOKEN_ENTRY)
                            message = {
                                "changed": ".env changed during setup",
                                "complex": "Could not read the token back without changing other .env settings.",
                                "disk": "Test disk is full",
                            }
                            self.read(message[mode])
                            self.assertNotEqual(self.ended(), 0)
                if mode in ("redirected", "external"):
                    self.assertNotIn("BotFather", self.output)
                    self.assertEqual(self.telegram_methods(), ["getMe"])
                self.assertTrue(path.read_bytes() == original)
                if mode == "disk":
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
                    self.assertTrue((self.root / "env-temp-checked").is_file())
                    self.assertFalse(list(self.root.glob(".telechant-*")))
                self.assert_tokens_private()

    def test_path_input_does_not_show_an_accidentally_pasted_token(self):
        for term in ("xterm-256color", "dumb"):
            with self.subTest(term=term):
                self.root = folder(self)
                self.launch_comfy("--setup", TERM=term)
                secret = secrets.token_urlsafe(25)
                self.type(b"2\r")
                self.read("Type or drag")
                self.read("Check")
                path_screen = self.plain.split("Type or drag", 1)[1]
                self.assertNotIn("↑↓ /", path_screen)
                self.type(f"123456789:{secret}".encode())
                self.read("******")
                self.type(b"\r")
                self.read("This looks like a Bot token")
                self.type(b"1\r")
                self.assertEqual(self.ended(), 0)
                self.assertFalse((self.root / ".env").exists())
                transcript = "".join(self.plain.split())
                self.assertFalse(
                    any(
                        secret[index : index + 6] in transcript
                        for index in range(len(secret) - 5)
                    ),
                    "The terminal output contained part of the token",
                )

    def assert_true_token_saved(self):
        self.assertTrue(
            b"TELEGRAM_BOT_TOKEN=" + TOKEN_ENTRY in (self.root / ".env").read_bytes()
        )
        self.assertNotIn("x" * 20, self.output)


WINDOWS_CONSOLE = """
import atexit, codecs, ctypes, logging, select, signal, termios, tty
from collections import deque
from ctypes import wintypes
from types import SimpleNamespace
from app.host import live

live.WINDOWS = True
original = termios.tcgetattr(0)
restore_pty = termios.tcsetattr
tty.setraw(0)
stream = sys.stdout
root = Path(sys.argv[1])
failure = os.environ.get("CONSOLE_FAILURE")
modes = {0: live.VT_INPUT | 7, 1: 4}
changed = []
duplicate = []
handle_base = 1 << 40
ready = select.poll()
ready.register(0, select.POLLIN)
decode = codecs.getincrementaldecoder("utf-8")()
from app.host.windows_console import ARROWS, INPUT_RECORD

keys = deque()
events = deque()
wide_scan = None
cursor_keys = {sequence: vk for vk, sequence in ARROWS.items()}

def read_pty():
    return decode.decode(os.read(0, 8192)) if ready.poll(0) else ""

def kbhit():
    if wide_scan is not None:
        return False
    if not keys:
        keys.extend(read_pty())
    return bool(keys)

def getwch():
    global wide_scan
    if wide_scan is not None:
        scan, wide_scan = wide_scan, None
        return scan
    assert kbhit(), "getwch would block"
    key = keys.popleft()
    if key in ("\\0", "\\xe0"):
        wide_scan = keys.popleft()
    return key

def key_event(char="", vk=0, down=True, repeat=1):
    record = INPUT_RECORD()
    record.EventType = 1
    key = record.Event.KeyEvent
    key.bKeyDown, key.wRepeatCount, key.wVirtualKeyCode = down, repeat, vk
    key.uChar.UnicodeChar = ord(char) if char else 0
    return record

def count_events(handle, count):
    assert handle == handle_base
    if not events:
        typed = read_pty()
        while typed:
            if typed[:3] in cursor_keys and not modes[0] & live.VT_INPUT:
                events.append(key_event(vk=cursor_keys[typed[:3]]))
                typed = typed[3:]
                continue
            char, typed = typed[0], typed[1:]
            units = char.encode("utf-16-le")
            for i in range(0, len(units), 2):
                unit = chr(int.from_bytes(units[i:i+2], "little"))
                if "\\u4e00" <= char <= "\\u9fff":
                    events.extend((key_event(vk=0x12), key_event(unit, vk=0x12, down=False)))
                else:
                    events.append(key_event(unit))
    count._obj.value = len(events)
    return True

def read_events(handle, records, length, count):
    assert handle == handle_base and 0 < length <= len(events)
    for i in range(length):
        records[i] = events.popleft()
    count._obj.value = length
    return True

def flush_events(handle):
    assert handle == handle_base
    events.clear()
    while read_pty():
        pass
    return True


def get_mode(handle, mode):
    assert get_mode.argtypes[0] is wintypes.HANDLE
    mode._obj.value = modes[handle - handle_base]
    return True

def set_mode(handle, mode):
    assert set_mode.argtypes == (wintypes.HANDLE, wintypes.DWORD)
    fd = handle - handle_base
    if (failure, fd) in (("input", 0), ("output", 1)):
        raise RuntimeError("fake secret in an exception")
    if modes[fd] == mode:
        duplicate.append((fd, mode))
    modes[fd] = mode
    changed.append((fd, mode))
    return True

def check_console():
    restore_pty(0, termios.TCSANOW, original)
    assert modes == {0: live.VT_INPUT | 7, 1: 4} and not duplicate, changed
    if failure is None and os.environ.get("EXPECT_DRAW"):
        assert (0, 1) in changed and (1, live.VT_OUTPUT) in changed, changed
    assert not events and wide_scan is None and not kbhit(), "Keys left for the shell"
    stream.write("Console modes and input restored\\n")
    stream.flush()

atexit.register(check_console)
def window_class(handle, buffer, size):
    buffer.value = "PseudoConsoleWindow"
    return len(buffer.value)

sys.modules["msvcrt"] = SimpleNamespace(
    kbhit=kbhit, getwch=getwch, get_osfhandle=lambda fd: handle_base + fd,
)
ctypes.windll = SimpleNamespace(kernel32=SimpleNamespace(
    GetConsoleWindow=lambda: 7, GetConsoleMode=get_mode, SetConsoleMode=set_mode,
    GetNumberOfConsoleInputEvents=count_events, ReadConsoleInputW=read_events,
    FlushConsoleInputBuffer=flush_events,
), user32=SimpleNamespace(GetClassNameW=window_class))

def forbidden(*_):
    raise AssertionError("POSIX terminal API on Windows")

class WindowsSignals(type(signal)):
    def __getattribute__(self, name):
        if name in ("SIGTSTP", "SIGQUIT", "SIGHUP"):
            forbidden()
        return super().__getattribute__(name)

signal.__class__ = WindowsSignals
signal.pthread_sigmask = select.select = os.ttyname = forbidden
sys.modules["termios"] = sys.modules["curses"] = None
original_write = os.write
def write(fd, data):
    assert not os.isatty(fd), "Raw bytes written to the Windows console"
    return original_write(fd, data)
os.write = write
"""

WINDOWS_BOT = """
from app.host import owner_screen
owner_screen.SUCCESS_SECONDS = 0
if os.environ.get("EXPECT_DRAW"):
    def poll(api, idle, workers, *, actor=None, language="en", languages=None,
             screen=None, **kwargs):
        registration = OwnerRegistration(
            api, lambda *_: None, state.DATA / "owner.local.json",
            next_steps=lambda _: [], actor=actor, language=language, languages=languages,
        )
        screen.identity = lambda: ("@test_bot", language)
        screen.counts = lambda _: (False, 0)
        registration.running_screen = lambda *_: (screen, "Status in text\\n")
        workers.callback(registration.screen.close)
        registration.open("test_bot")
        while not (root / "claim").exists():
            time.sleep(0.02)
        assert registration.handle_update({"message": {
            "chat": {"type": "private", "id": 42},
            "from": {"id": 42},
            "text": "/start " + registration.code,
        }})
        while True:
            time.sleep(0.02)
    bot.poll_bot = poll
"""


class WindowsTerminalTest(TerminalCase):
    def launch_windows(self, code="", *, bot=True, **environment):
        self.root = folder(self)
        script = (
            "\nimport os, sys, time\nfrom pathlib import Path\nimport tests\n"
            + f"windows_environment = {environment!r}\n"
            + "os.environ.update(windows_environment)\n"
            + WINDOWS_CONSOLE
        )
        if bot:
            program, launch = PROGRAM.split("\nwith allow_port(port, pid=int(pid))", 1)
            # Load the normal bot and fixtures, then run its real CLI with the fake console.
            script = (
                program
                + script
                + WINDOWS_BOT
                + code
                + ("\nwith allow_port(port, pid=int(pid))" + launch)
            )
        else:
            script += code
        self.start(
            sys.executable,
            "-c",
            script,
            str(self.root),
            columns=100,
            lines=30,
            environment={
                "LC_ALL": "en_US.UTF-8",
                "CHOOSE_COMFY": "1",
            },
        )

    def assert_console_restored(self, code):
        self.assertEqual(self.ended(), code)
        self.assertIn("Console modes and input restored", self.plain)

    def test_windows_keyboard_records_and_crt_fallback(self):
        self.launch_windows(
            """
from app.host.enter_key import EnterKey, drop_windows_keys
from app.setup.token_screen import keyboard

assert ctypes.sizeof(INPUT_RECORD) == 20
with keyboard() as (read, drop):
    mouse, focus = INPUT_RECORD(), INPUT_RECORD()
    mouse.EventType, focus.EventType = 2, 16
    events.extend((mouse, key_event(vk=0x28), key_event("à"), focus,
                   key_event("x", repeat=2), key_event(vk=0x12),
                   key_event("中", vk=0x12, down=False), key_event("q", down=False),
                   key_event(chr(0xd83d))))
    assert read(0) == ["\\x1b[B", "à", "x", "x", "中"]
    events.extend((focus, key_event(chr(0xde00)), key_event("\\r")))
    assert read(0) == ["😀", "\\r"]
    events.append(key_event("x"))
    drop()
    assert not read(0)
    events.append(key_event("\\x03"))
    try:
        read(0)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("Ctrl+C was not delivered")
    ctypes.windll.kernel32.ReadConsoleInputW = lambda *_: False
    events.append(key_event("x"))
    keys.extend(("\\xe0", "H", "z", "\\r"))
    assert read(0) == ["\\x1b[A", "z", "\\r"]
    events.clear()

enter = EnterKey(sys.stdin)
ctypes.windll.kernel32.ReadConsoleInputW = read_events
events.extend((key_event(vk=0x28), key_event("\\r", down=False)))
assert not enter.poll(lambda: True)
events.append(key_event("\\r"))
assert enter.poll(lambda: True)
events.append(key_event("x"))
drop_windows_keys()
assert not events
enter.restore(close=True)
""",
            bot=False,
        )
        self.assert_console_restored(0)
        self.assertIn("Could not draw (OSError)", self.plain)

    def test_windows_first_start_and_status(self):
        self.launch_windows(WT_SESSION="test", EXPECT_DRAW="1")
        workspace = self.root / "測試 空間 àx 😀"
        (workspace / ".venv/bin").mkdir(parents=True)
        (workspace / ".venv/bin/python").touch()
        (workspace / "main.py").touch()
        (workspace / "comfyui_version.py").write_text('__version__ = "1.2.3"\n')
        self.read(translate("en", "host_language_title"))
        self.assertIn(live.ENTER, self.output)
        self.type(b"\x1b[B")
        second = next(code for code in LANGUAGES if code != "en")
        self.read(translate(second, "host_language_title"))
        self.type(b"\x1b[A\r")
        self.read("Choose your ComfyUI folder")
        self.type(b"\x1b[B\x1b[A\r")
        self.read("Type or drag")
        self.type(f"{workspace}\r".encode())
        self.read("Use this ComfyUI?")
        self.type(b"\r")
        self.read(translate("en", "host_token_step_1"))
        token = "123456789:" + "aB1_2-zY" * 12
        self.type((token + "\r").encode())
        self.read(translate("en", "host_private_title"))
        self.read(translate("en", "host_private_step_2"))
        self.type(b"\r")
        self.read(translate("en", "host_scan"))
        (self.root / "claim").touch()
        self.read("ComfyUI off")
        self.assertTrue(self.screen[1])
        self.type(b"discard me\x03leftover")
        self.assert_console_restored(130)
        self.assertNotIn(token, self.plain)
        saved = dotenv_values(self.root / ".env")
        self.assertEqual(saved["TELEGRAM_BOT_TOKEN"], token)
        self.assertEqual(saved["COMFYUI_DIR"], str(workspace.resolve()))
        owner = json.loads((self.root / "data/owner.local.json").read_bytes())
        self.assertEqual(owner, {"owner_id": 42})

    def test_windows_uses_text_without_wt_session_or_with_dotenv_override(self):
        for environment, code in (
            ({}, ""),
            (
                {"WT_SESSION": "test"},
                '\n(root / ".env").write_text("TELECHANT_TEXT=1\\n")\n'
                'state.load_bot_env(root / ".env")\n',
            ),
        ):
            with self.subTest(environment=environment):
                self.launch_windows(code, **environment)
                self.read(translate("en", "host_language_title"))
                self.type(b"\x03")
                self.assert_console_restored(130)
                self.assertNotIn(live.ENTER, self.output)

    def test_windows_retries_and_keeps_queued_console_text(self):
        self.launch_windows(
            """
class Raw:
    failures = 0
    split = False

    def write(self, data):
        if not self.split and "警告".encode() in data:
            offset = data.index("警告".encode()) + 1
            self.split = True
            return stream.buffer.raw.write(data[:offset])
        if self.split and not (root / "recover").exists():
            self.failures += 1
            if self.failures == 4:
                # Do not interleave the retry marker with a split UTF-8 character.
                (root / "retried").touch()
            raise OSError("private")
        return stream.buffer.raw.write(data)

class Console:
    buffer = SimpleNamespace(raw=Raw())

    def __getattr__(self, name):
        return getattr(stream, name)

sys.stdout = Console()
logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
drawing = live.Live(sys.stdout, lambda _, columns, rows: [f"動畫 {columns}"]).start()
assert drawing is not None
while not drawing.drawing:
    time.sleep(0.02)
while not (root / "warn").exists():
    time.sleep(0.02)
logging.warning("警告 😀")
logging.warning("cannot encode %s", chr(0xdc80))
drawing.show(lambda *_: None, "登記代碼 CODE\\n")
while not (root / "finish").exists():
    time.sleep(0.02)
drawing.close()
""",
            bot=False,
            WT_SESSION="test",
        )
        self.read("動畫 100")
        self.resize(85, 30)
        self.read("動畫 85")
        (self.root / "warn").touch()
        deadline = time.monotonic() + 10
        while not (self.root / "retried").exists():
            self.read(seconds=0.1)
            self.assertLess(time.monotonic(), deadline, "The write was not retried")
        (self.root / "recover").touch()
        self.read("登記代碼 CODE")
        (self.root / "finish").touch()
        self.assert_console_restored(0)
        self.assertEqual(self.screen[0].count("警告 😀"), 1)
        self.assertEqual(self.screen[0].count(r"cannot encode \udc80"), 1)
        self.assertEqual(self.screen[0].count("登記代碼 CODE"), 1)
        self.assertNotIn("\r\r\n", self.output)

    def test_windows_initialization_error_continues_in_text(self):
        for failure in ("input", "output"):
            with self.subTest(failure=failure):
                self.launch_windows(WT_SESSION="test", CONSOLE_FAILURE=failure)
                self.read("Could not draw (RuntimeError)")
                self.read(translate("en", "host_language_title"))
                self.type(b"\r")
                self.read("Choose your ComfyUI folder")
                self.type(b"\x03")
                self.assert_console_restored(130)
                self.assertNotIn("fake secret", self.plain)
                self.assertNotIn(live.ENTER, self.output)

        self.launch_windows(
            """
from app.setup.first_start import LanguageScreen
draw_language = LanguageScreen.__call__
def draw(screen, *args):
    if (root / "fail-frame").exists():
        raise RuntimeError("fake secret in a frame")
    return draw_language(screen, *args)
LanguageScreen.__call__ = draw
""",
            WT_SESSION="test",
        )
        self.read(translate("en", "host_language_title"))
        self.assertTrue(self.screen[1])
        (self.root / "fail-frame").touch()
        self.read("Could not draw (RuntimeError)")
        self.assert_restored()
        self.type(b"\r")
        self.read("Choose your ComfyUI folder")
        self.type(b"\x03")
        self.assert_console_restored(130)
        self.assertNotIn("fake secret", self.plain)


class PrivateFrameTest(unittest.TestCase):
    def test_private_layouts_fit_and_preserve_the_guide_and_answer_on_resize(self):
        name = "長い採用名\u202e\x1b[31m👩‍👧か\u3099" * 25
        actors = [
            Actor(
                next(
                    i
                    for i, character in enumerate(characters())
                    if character.kind == kind
                )
            )
            for kind in ("girl", "cat", "butler")
        ]
        for language in LANGUAGES:
            notice = translate(language, "host_private_group_notice").splitlines()
            self.assertEqual(len(notice), 2)
            self.assertTrue(all(width(line) <= 35 for line in notice))
            for actor in actors:
                with (
                    self.subTest(language=language, actor=actor.character.kind),
                    patch(
                        "app.setup.private_screen.monotonic", return_value=0
                    ) as clock,
                    patch(
                        "app.setup.private_screen.layout.can_choose", return_value=True
                    ),
                ):
                    screen = PrivateScreen(
                        actor, language, BotIdentity("test_bot", name)
                    )
                    live = SimpleNamespace(fd=None, thread=SimpleNamespace(ident=None))

                    def check(now, columns, rows, *, screen=screen):
                        clock.return_value = now
                        lines = screen(0, columns, rows).lines
                        self.assertEqual(len(lines), rows)
                        self.assertTrue(all(extent(line) <= columns for line in lines))
                        visible = CONTROL.sub(
                            "",
                            "\n".join(
                                "".join(text for _, text in parts(line))
                                for line in lines
                            ),
                        )
                        self.assertNotIn("\u202e", visible)
                        return visible

                    for step, begin in enumerate(TIMES[:-1]):
                        for columns, rows in ((80, 24), (40, 10)):
                            visible = check(begin, columns, rows)
                            self.assertIn(f"{step + 1}/5", visible)
                            for key in ("access", "limit", f"step_{step + 1}"):
                                expected = translate(language, f"host_private_{key}")
                                self.assertIn(
                                    "".join(expected.split()), "".join(visible.split())
                                )
                            for key in ("← →", "Enter", "Tab"):
                                self.assertIn(key, visible)
                        self.assertNotIn("test_bot", visible)

                    # Freeze the phone halfway through step 5, including across
                    # both questions and the answer animation.
                    clock.return_value = TIMES[4] + 0.75
                    screen.handle(["\t"], live, lambda: None)
                    for question, selection in (("ask1", 3), ("ask2", 2)):
                        screen.handle([str(selection)], live, lambda: None)
                        for columns, rows in ((40, 10), (80, 24)):
                            visible = check(18, columns, rows)
                            self.assertEqual(screen.question, question)
                            self.assertEqual(screen.index, selection - 1)
                            for item in (*CHOICES[question], *notice):
                                self.assertIn(item, visible)
                        screen.handle(["\r"], live, lambda: None)
                    self.assertEqual(screen.pose, "ask_no")
                    for columns, rows in ((40, 10), (80, 24)):
                        visible = check(18.1, columns, rows)
                        self.assertIn(screen.reaction(language), visible)
                        self.assertNotIn("Enter", visible)
                    check(18.2, 39, 9)
                    check(25, 40, 10)
                    self.assertEqual(screen.pose, "ask_no")
                    clock.return_value = 30
                    screen.handle([], live, lambda: None)
                    self.assertEqual(
                        private_step(screen.clock(False) - screen.guide_at), (4, 0.75)
                    )
                    screen.enter("ask2", screen.clock(False))
                    screen.handle(["1", "\r"], live, lambda: None)
                    self.assertEqual(screen.pose, "ask_yes")
                    for columns, rows in ((80, 24), (40, 10)):
                        visible = check(30.1, columns, rows)
                        self.assertIn(screen.reaction(language), visible)
                        self.assertIn("Absolutely sure", visible)


class FirstStartTest(unittest.TestCase):
    def test_gpu_install_confirmation_keeps_portrait_at_80_by_24(self):
        from app.setup import gpus

        root = Path(Path.cwd().anchor) / "telechant-fixture"
        workspace = root / "ComfyUI"
        cards = gpus.GPUResult(
            (
                gpus.GPU("nvidia", "NVIDIA GeForce RTX 3060", 12 * gpus.GIB),
                gpus.GPU("intel", "Intel(R) UHD Graphics 770", reason="intel"),
            )
        )
        expected = {
            "en": "Using NVIDIA GeForce RTX 3060 (12 GB)",
            "ja": "使用：NVIDIA GeForce RTX 3060（12 GB）",
            "zh-Hant": "使用 NVIDIA GeForce RTX 3060（12 GB）",
            "zh-Hans": "使用 NVIDIA GeForce RTX 3060（12 GB）",
        }
        for language in LANGUAGES:
            with self.subTest(language=language):
                seen = []

                def page(screen, *args, **kwargs):
                    if screen.confirmation is None:
                        return "" if seen else "new"
                    frame = screen(0, 80, 24).lines
                    seen.append(frame)
                    self.assertTrue(any(not isinstance(line, str) for line in frame))
                    self.assertTrue(
                        any(
                            column < 30
                            for row in frame
                            if not isinstance(row, str)
                            for column, _ in parts(row)
                        )
                    )
                    self.assertTrue(all(extent(line) <= 80 for line in frame))
                    text = "\n".join(
                        CONTROL.sub("", value)
                        for line in frame
                        for column, value in parts(line)
                    )
                    self.assertIn(expected[language], text.splitlines())
                    for item in (
                        str(workspace),
                        str(workspace / "output"),
                        "Intel UHD Graphics 770",
                        translate(language, "host_comfy_output"),
                        translate(language, "host_comfy_installs"),
                    ):
                        self.assertIn(item, text)
                    self.assertNotIn(translate(language, "gpu_unavailable"), text)
                    return ""

                with (
                    io.TextIOWrapper(io.BytesIO(), encoding="utf-8") as console,
                    patch.object(sys, "stdout", console),
                    patch.object(
                        comfy_screen.platform, "system", return_value="Windows"
                    ),
                    patch.object(comfy_screen, "picker_command", return_value=None),
                    patch.object(comfy_screen, "running_workspaces"),
                    patch.object(comfy_screen, "check_gpus", return_value=cards),
                    patch.object(comfy_screen, "run_page", side_effect=page),
                    patch.object(comfy_screen, "occupied", return_value=False),
                    patch.object(comfy_screen, "page_can_draw", return_value=False),
                    patch.object(comfy_screen, "say"),
                ):
                    self.assertIs(
                        comfy_screen.choose_comfy(
                            root,
                            workspace,
                            "8188",
                            language,
                            None,
                            None,
                            setup=True,
                            external=False,
                            revisit=True,
                            stop=None,
                            owns_port=None,
                            actor=Actor(0),
                        ),
                        False,
                    )
                self.assertEqual(len(seen), 1)

    def test_setup_portrait_matches_cropped_action_pixels(self):
        actor = Actor(2)
        actions = Actions.load(PEOPLE / f"{actor.character.id}.xz")
        tr = lambda key: translate("en", key)
        for screen, state, shift, end in (
            (LanguageScreen(actor, "en"), "welcome", 5, 38),
            (
                comfy_screen.Page("host_comfy_title", tuple, tr, actor=actor),
                "find",
                6,
                35,
            ),
            (
                comfy_screen.Page(
                    "host_comfy_paste", tuple, tr, actor=actor, entry=True
                ),
                "search",
                6,
                36,
            ),
        ):
            with self.subTest(state=state):
                screen(0, 80, 24)
                # Compare a loop frame after the common neutral entrance.
                clock = (
                    screen.portrait.player.began
                    + len(actions.states[state]["in"].rows[0]) * 0.1
                    + 0.36
                )
                with patch("app.host.setup_layout.monotonic", return_value=clock):
                    lines = screen(0.36, 80, 24).lines
                frame = actions.states[state]["loop"].rows[0][2]
                self.assertFalse(
                    any(column == 1 for line in lines[:2] for column, _ in parts(line))
                )
                for row in (5, 8, 10, 16, 20, 21):
                    start = PICTURE * frame + (row - 2) * 2 * WIDTH + shift
                    grid = [
                        [
                            actions.colors[i]
                            for i in actions.pixels[start + delta : start + delta + end]
                        ]
                        for delta in (0, WIDTH)
                    ]
                    span = dict(parts(lines[row]))[1]
                    self.assertEqual(span, halves(grid)[0])
                    self.assertEqual(width(span), end)

    def test_setup_path_border_survives_animation_updates(self):
        screen = comfy_screen.Page(
            "host_comfy_paste",
            tuple,
            lambda key: translate("en", key),
            actor=Actor(2),
            entry=True,
        )
        rows = (11, 12, 13)
        output = {row: "" for row in rows}
        previous = [[] for _ in range(24)]
        with patch("app.host.setup_layout.monotonic", return_value=0) as clock:
            for step in range(24):
                clock.return_value = step / 10
                current = screen(step / 10, 80, 24).lines
                for row in rows:
                    output[row] += redraw(previous[row], current[row])
                previous = current
        for row, border in zip(rows, "╭│╰"):
            with self.subTest(row=row):
                writes = CONTROL.sub(
                    lambda match: match[0] if match[0].endswith("G") else "",
                    output[row],
                )
                self.assertGreater(writes.count("\033[1G"), 1)
                cells = [" "] * 80
                for column, text in re.findall(r"\033\[(\d+)G([^\033]*)", writes):
                    start = int(column) - 1
                    cells[start : start + len(text)] = text
                self.assertEqual(cells[35], border)
                self.assertEqual(cells[77], {"╭": "╮", "│": "│", "╰": "╯"}[border])

    def test_setup_paths_escape_invisible_characters_in_both_layouts(self):
        tr = lambda key, **values: translate("en", key, **values)
        family = "👨‍👩‍👧‍👦"
        path = Path("/" + "long-parent/" * 3 + f"{family}/Parent\u200b/ComfyUI")
        output = path / "Out\u202eput"
        review = comfy_screen.Page(
            "host_comfy_confirm",
            tuple,
            tr,
            confirmation=comfy_screen.Confirmation(
                path, "51000", "1.0", "0 models", output, []
            ),
        )
        entry = comfy_screen.Page("host_comfy_paste", tuple, tr, entry=True)
        raw = f"/Work\u200b{family}"
        keys = [*raw, "\x1b[A", "\x9b", "e", "\u0301", "\x7f"]
        self.assertIsNone(entry.handle(keys, None, None))
        self.assertEqual(entry.entry.text, raw)
        checking = comfy_screen.Page(
            "host_comfy_checking", tuple, tr, checking=True, checked_path=raw
        )
        for columns, rows in ((40, 10), (80, 24)):
            for screen, snippets in (
                (
                    review,
                    (rf"Parent\u200b{os.sep}ComfyUI", r"Out\u202eput", "51000"),
                ),
                (entry, (r"👨\u200d👩\u200d👧\u200d👦",)),
                (checking, (r"👨\u200d👩\u200d👧\u200d👦",)),
            ):
                with self.subTest(columns=columns, title=screen.title):
                    lines = screen(0, columns, rows).lines
                    self.assertTrue(all(extent(line) <= columns for line in lines))
                    shown = "\n".join(
                        CONTROL.sub("", text)
                        for line in lines
                        for _, text in parts(line)
                    )
                    for snippet in snippets:
                        self.assertIn(snippet, shown.replace("\n", ""))
                    self.assertNotIn("\u200b", shown)
                    self.assertNotIn("\u202e", shown)

    def test_confirmation_requires_both_complete_paths_in_four_languages(self):
        workspace = Path("/" + "a" * 71 + "/ComfyUI")
        output = Path("/" + "b" * 72 + "/output")
        for language in LANGUAGES:
            with self.subTest(language=language):
                screen = comfy_screen.Page(
                    "host_comfy_confirm",
                    lambda: [("yes", "")],
                    lambda key, **values: translate(language, key, **values),
                    confirmation=comfy_screen.Confirmation(
                        workspace, "12345", "1.0", "0 models", output, []
                    ),
                )
                screen.refresh_options()
                live = SimpleNamespace(drawing=True, stream=None)
                screen(0, 40, 6)
                self.assertIsNone(screen.handle(["\r"], live, None))
                self.assertIsNone(screen.small_confirmation(39, 6))
                for plain in (False, True):
                    lines = (
                        screen.text_frame(39, 9, plain=True)
                        if plain
                        else screen(0, 40, 10).lines
                    )
                    self.assertIn(str(workspace), "".join(lines))
                    self.assertIn(str(output), "".join(lines))
                    self.assertIn("(12345)", "".join(lines))
                    limit = 39 if plain else 40
                    label = translate(language, "host_comfy_output")
                    self.assertEqual(lines[lines.index(label) + 1], str(output)[:limit])
                    start = lines.index(str(workspace)[:limit])
                    self.assertEqual(
                        lines[start + 1], str(workspace)[limit : 2 * limit]
                    )
                    self.assertEqual(
                        lines[start + 2],
                        "UI (12345)" if plain else "(12345)",
                    )
                    live.drawing = not plain
                    self.assertEqual(screen.handle(["\r"], live, None), "yes")
                screen.confirmation.output = Path("/" + "b" * 200)
                enlarged = screen(0, 40, 10).lines
                self.assertIn(
                    "".join(translate(language, "host_setup_enlarge").split()),
                    "".join("".join(enlarged).split()),
                )
                live.drawing = True
                self.assertIsNone(screen.handle(["\r"], live, None))

    def test_language_order_and_preselection_follow_the_computer(self):
        common = ("en", "ja", "zh-Hant", "zh-Hans")
        self.assertEqual(tuple(LANGUAGES), common)
        english = dict(
            zip(
                common,
                ("English", "Japanese", "Traditional Chinese", "Simplified Chinese"),
            )
        )

        def check_choice(preferred, saved=None):
            screen = LanguageScreen(None, saved)
            order = (preferred, *(code for code in common if code != preferred))
            numbered = [
                f"{number}. {LANGUAGES[code]}" for number, code in enumerate(order, 1)
            ]
            frame = screen(0, 80, 24).lines
            for index, number in enumerate(numbered):
                row = dict(frame[9 + 2 * index])
                self.assertEqual(
                    " ".join(CONTROL.sub("", row[x]) for x in (45, 48)), number
                )
            with (
                io.TextIOWrapper(io.BytesIO(), encoding="utf-8") as console,
                patch.object(sys, "stdout", console),
            ):
                self.assertEqual(screen.plain.splitlines()[1:5], numbered)
            with io.TextIOWrapper(io.BytesIO(), encoding="ascii") as console:
                with patch.object(sys, "stdout", console):
                    fallback = screen.plain
            self.assertEqual(
                fallback.splitlines()[1:5],
                [f"{number}. {english[code]}" for number, code in enumerate(order, 1)],
            )
            selected = saved or preferred
            arrow = dict(frame[9 + 2 * order.index(selected)])[41]
            self.assertIn("▄", arrow)
            self.assertEqual(screen.handle(["\r"], None, None), selected)

        for locale_name, preferred in (
            ("en_US.UTF-8", "en"),
            ("ja_JP.UTF-8", "ja"),
            ("zh_HK.UTF-8", "zh-Hant"),
            ("zh_SG.UTF-8", "zh-Hans"),
            ("fr_FR.UTF-8", "en"),
        ):
            with (
                self.subTest(locale=locale_name),
                patch.dict(
                    os.environ,
                    {"LC_ALL": locale_name, "LANG": "ja_JP.UTF-8"},
                    clear=True,
                ),
            ):
                check_choice(preferred)
                check_choice(
                    preferred, saved="zh-Hans" if preferred != "zh-Hans" else "en"
                )

        command = ["/usr/bin/defaults", "read", "-g", "AppleLanguages"]
        with (
            patch.object(sys, "platform", "darwin"),
            patch.dict(os.environ, {"LANG": "ja_JP.UTF-8"}, clear=True),
            patch("app.translations.subprocess.run") as defaults,
        ):
            defaults.return_value.stdout = '(\n    "zh-Hant-XX",\n    "en-US"\n)\n'
            check_choice("zh-Hant")
            self.assertEqual(defaults.call_args.args[0], command)
            with patch.dict(os.environ, {"LC_ALL": "zh-Hans-XX"}):
                defaults.reset_mock()
                check_choice("zh-Hans")
                defaults.assert_not_called()
            for error in (OSError(), subprocess.TimeoutExpired(command, 0.3)):
                defaults.side_effect = error
                check_choice("ja")

    def test_existing_owner_groups_or_corrupt_owner_do_not_prompt(self):
        from app.setup.first_start import first_start

        for owner, groups in (
            ('{"owner_id":42}', False),
            (None, True),
            ("broken", False),
        ):
            with self.subTest(owner=owner, groups=groups):
                root = folder(self)
                path = root / "owner.local.json"
                if owner is not None:
                    path.write_text(owner)
                if groups:
                    (root / "rooms.-100.json").touch()
                with (
                    patch("app.setup.first_start.ask_language") as ask,
                    patch("app.setup.first_start.ask_token") as token,
                ):
                    first_start(
                        root,
                        path,
                        "configured",
                        None,
                        interactive=True,
                        select_comfy=None,
                    )
                ask.assert_not_called()
                token.assert_not_called()
                self.assertFalse(path.with_name("owner-language.local.json").exists())

    def test_noninteractive_without_token_exits(self):
        from app.setup.first_start import first_start

        root = folder(self)
        with (
            patch("app.setup.first_start.ask_language") as ask,
            self.assertRaisesRegex(SystemExit, "Set TELEGRAM_BOT_TOKEN"),
        ):
            first_start(
                root,
                root / "owner.local.json",
                "",
                None,
                interactive=False,
                select_comfy=None,
            )
        ask.assert_not_called()
        path = root / "owner.local.json"
        path.write_text("broken")
        with (
            patch("app.setup.first_start.ask_token") as token,
            self.assertRaisesRegex(SystemExit, "owner record"),
        ):
            first_start(root, path, "", None, interactive=True, select_comfy=None)
        token.assert_not_called()
        env = root / ".env"
        env.write_text("TELEGRAM_BOT_TOKEN=fixture\nOTHER=from-file\n")
        for external, expected in (
            ("", "fixture"),
            ("  ", "fixture"),
            (" other ", " other "),
        ):
            with patch.dict(
                os.environ, {"TELEGRAM_BOT_TOKEN": external, "OTHER": " "}, clear=True
            ):
                state.load_bot_env(env)
                self.assertTrue(os.environ["TELEGRAM_BOT_TOKEN"] == expected)
                self.assertEqual(os.environ["OTHER"], " ")

        with (
            patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": " padded "}),
            patch.object(
                bot, "first_start", return_value=("fixture", None, None, None)
            ) as start,
            patch.object(bot, "comfy_configured", return_value=False),
            patch.object(bot, "next_steps", return_value=[]),
            patch.object(bot, "startup_issues", return_value=[]),
            patch.object(bot, "telegram_transport", side_effect=nullcontext),
            patch.object(bot, "poll_bot", return_value=None),
        ):
            bot.run_bot()
        self.assertTrue(start.call_args.args[2] == " padded ")

    def test_setup_refuses_a_running_bot_and_can_reopen_a_stale_lock(self):
        from app.setup.first_start import runtime_lock

        root = folder(self)
        with (
            runtime_lock(root) as held,
            patch.object(state, "DATA", root),
            patch.dict(os.environ, {"LC_ALL": "en_US.UTF-8"}),
            patch("app.main.interactive_terminal", return_value=True),
            patch("app.setup.first_start.ask_language") as ask,
            patch.object(sys, "stdout", io.StringIO()) as output,
        ):
            self.assertTrue(held)
            with self.assertRaises(SystemExit):
                bot.cli(["--setup"])
            self.assertIn("running", output.getvalue())
        ask.assert_not_called()
        if os.name != "nt":
            with (
                patch.object(state, "DATA", root),
                patch("app.main.interactive_terminal", return_value=True),
                patch("fcntl.flock", side_effect=OSError(errno.ENOLCK, "no locks")),
                patch("app.main.run_bot") as run,
                patch("app.main.setup_language") as setup,
                patch.object(sys, "stdout", io.StringIO()) as output,
            ):
                bot.cli([])
                bot.cli(["--setup"])
                run.assert_called_once()
                (screen,), keywords = run.call_args
                self.assertEqual((screen.data, keywords), (root, {}))
                setup.assert_called_once_with(
                    root / "owner.local.json", state.DIRECTORY, bot.select_host_comfy
                )
                self.assertEqual(output.getvalue().count("unsupported"), 2)
            for target, error in (
                ("fcntl.flock", OSError(errno.EIO, "disk error")),
                ("pathlib.Path.open", OSError(errno.EACCES, "permission denied")),
                (
                    "app.setup.first_start.open_lock_file",
                    OSError(errno.ENOLCK, "no locks"),
                ),
                ("pathlib.Path.mkdir", OSError(errno.ENOTSUP, "unsupported")),
            ):
                with (
                    self.subTest(target=target),
                    patch.object(state, "DATA", root),
                    patch("app.main.interactive_terminal", return_value=True),
                    patch(target, side_effect=error),
                    patch("app.main.run_bot") as run,
                    patch("app.main.setup_language") as setup,
                ):
                    for args in ([], ["--setup"]):
                        with self.assertRaisesRegex(SystemExit, "lock"):
                            bot.cli(args)
                    run.assert_not_called()
                    setup.assert_not_called()
        script = """
import runpy, subprocess, sys
from pathlib import Path
from time import monotonic, sleep
import tests
from app import main as bot
from app.comfy import state
from app.paths import PROJECT
state.DATA = Path(sys.argv[1])
def run(screen=None):
    if screen is not None:
        until = monotonic() + 5
        while not (state.DATA / "status.local").exists():
            assert monotonic() < until
            sleep(0.02)
    child = subprocess.Popen([sys.executable, "-c", "import threading; threading.Event().wait()"],
                             stdout=subprocess.DEVNULL, close_fds=False)
    print(child.pid, flush=True)
    child.wait()
if sys.argv[2] == "setup":
    bot.interactive_terminal = lambda: True
    bot.setup_language = lambda *_: run()
    sys.argv = [str(PROJECT / "bot.py"), "--setup"]
else:
    bot.run_bot = run if sys.argv[2] == "hold" else lambda screen: print("started")
    sys.argv = [str(PROJECT / "bot.py")]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        for mode in ("hold", "setup"):
            with self.subTest(mode=mode):
                root = folder(self)
                command = [sys.executable, "-c", script, str(root)]
                environment = {**os.environ, "LC_ALL": "en_US.UTF-8"}
                with subprocess.Popen(
                    [*command, mode], stdout=subprocess.PIPE, text=True, env=environment
                ) as bot_process:
                    child = int(bot_process.stdout.readline())
                    self.assertTrue(psutil.pid_exists(child))
                    try:
                        other = subprocess.run(
                            [*command, "try"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            env=environment,
                        )
                        self.assertNotEqual(other.returncode, 0)
                        self.assertIn("already running", other.stdout + other.stderr)
                        expected = (
                            {"bot.lock", "status.local"}
                            if mode == "hold"
                            else {"bot.lock"}
                        )
                        self.assertEqual(set(os.listdir(root)), expected)
                        if os.name == "nt":
                            kill_tree(bot_process)
                        else:
                            bot_process.kill()
                        bot_process.wait(timeout=5)
                        if os.name != "nt":
                            self.assertTrue(psutil.pid_exists(child))
                        restarted = subprocess.run(
                            [*command, "try"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            env=environment,
                        )
                        self.assertEqual(restarted.returncode, 0, restarted.stderr)
                        self.assertIn("started", restarted.stdout)
                    finally:
                        if bot_process.poll() is None:
                            kill_tree(bot_process)
                        try:
                            fixture = psutil.Process(child)
                            fixture.terminate()
                            fixture.wait(timeout=5)
                        except psutil.NoSuchProcess:
                            pass
