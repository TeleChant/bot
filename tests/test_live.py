"""The drawing at the bottom of a real terminal, run by a real program."""

import ctypes
import io
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from ctypes import wintypes
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psutil

from tests.terminal import TerminalCase, folder
from app.host import live


class TerminalPolicyTest(unittest.TestCase):
    def test_windows_raw_accepts_only_the_unicode_console(self):
        class Console(io.BytesIO):
            pass

        with (
            patch.object(io, "_WindowsConsoleIO", Console, create=True),
            Console() as native,
            io.BytesIO() as legacy,
        ):
            self.assertIs(
                live.windows_raw(SimpleNamespace(buffer=SimpleNamespace(raw=native))),
                native,
            )
            with self.assertRaisesRegex(OSError, "not Unicode"):
                live.windows_raw(SimpleNamespace(buffer=SimpleNamespace(raw=legacy)))

    def test_windows_stalled_writer_keeps_questions_until_the_handoff(self):
        entered = threading.Event()
        stalled = threading.Event()
        resume = threading.Event()
        draining = threading.Event()
        finish = threading.Event()
        order = []
        restore = Mock(side_effect=lambda: order.append("restored"))

        class Raw(io.RawIOBase):
            def __init__(self):
                super().__init__()
                self.data = bytearray()

            def writable(self):
                return True

            def isatty(self):
                return True

            def write(self, data):
                data = bytes(data)
                if b"second frame" in data:
                    stalled.set()
                    if not resume.wait(8):
                        raise OSError("Writer stayed stopped")
                if b"NEXT QUESTION" in data:
                    draining.set()
                    if not finish.wait(8):
                        raise OSError("Writer stayed stopped during handoff")
                self.data.extend(data)
                if live.LEAVE.encode() in data:
                    order.append("left")
                if b"NEXT QUESTION" in data:
                    order.append("question")
                if b"QUESTION DURING HANDOFF" in data:
                    order.append("handoff")
                if b"first frame" in data:
                    entered.set()
                return len(data)

        raw = Raw()
        with io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8") as stream:
            with (
                patch.object(live, "WINDOWS", True),
                patch.object(io, "_WindowsConsoleIO", Raw, create=True),
                patch.object(live, "MAX_WAITING", 3),
                patch.object(live, "change_console_mode", return_value=restore),
                patch.object(live, "terminal_size", return_value=(80, 24)),
                patch.object(sys, "stdout", stream),
            ):
                drawing = live.Live(stream, lambda *_: ["first frame"]).start()
                self.assertIsNotNone(drawing)
                try:
                    self.assertTrue(entered.wait(3))
                    drawing.show(lambda *_: ["second frame"], "")
                    self.assertTrue(stalled.wait(3))
                    drawing.close()
                    self.assertTrue(drawing.stuck)
                    restore.assert_not_called()
                    for line in (
                        "discard me",
                        "keep this",
                        "keep that",
                        "NEXT QUESTION",
                    ):
                        live.say(line + "\n")
                    self.assertEqual(len(drawing.waiting), 3)
                    resume.set()
                    self.assertTrue(draining.wait(3))
                    live.say("QUESTION DURING HANDOFF\n")
                finally:
                    resume.set()
                    finish.set()
                    drawing.thread.join(3)
                self.assertFalse(drawing.thread.is_alive())
                self.assertIs(sys.stdout, stream)
                live.say("Later text\n")

        output = raw.data.decode()
        self.assertNotIn("discard me", output)
        for text in ("NEXT QUESTION", "QUESTION DURING HANDOFF", "Later text"):
            self.assertEqual(output.count(text), 1)
            self.assertLess(output.rfind(live.LEAVE), output.index(text))
        restore.assert_called_once()
        self.assertEqual(order, ["left", "question", "handoff", "restored"])

    def test_windows_stalled_writer_restores_mode_at_process_exit(self):
        program = """
import io
import signal
import sys
import threading
import tests
from app.host import live

stalled = threading.Event()
blocked = threading.Event()

class Raw(io.RawIOBase):
    def writable(self):
        return True

    def isatty(self):
        return True

    def write(self, data):
        if b"stalled frame" in data:
            stalled.set()
            blocked.wait()
        return len(data)

stream = io.TextIOWrapper(io.BufferedWriter(Raw()), encoding="utf-8")
sys.stdout = stream
live.WINDOWS = True
io._WindowsConsoleIO = Raw
live.terminal_size = lambda *_: (80, 24)
live.change_console_mode = lambda *args, **kwargs: lambda: print("restored", file=sys.stderr)
drawing = live.Live(stream, lambda *_: ["stalled frame"]).start()
assert stalled.wait(3)
drawing.close()
assert drawing.stuck
# The exit callback must not wait for the writer's queue lock.
drawing.lock.acquire()
print("exiting", file=sys.stderr)

if sys.argv[1] == "forced":
    from app import main as bot

    def interrupt_twice(*args, **kwargs):
        try:
            signal.raise_signal(signal.SIGINT)
        except KeyboardInterrupt:
            pass
        signal.raise_signal(signal.SIGINT)

    bot.run_bot_session = interrupt_twice
    bot.close_terminal_comfy = lambda **kwargs: None
    bot.run_bot()
"""
        for action, code in (("normal", 0), ("forced", 130)):
            with self.subTest(action=action):
                result = subprocess.run(
                    [sys.executable, "-c", program, action],
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stderr.splitlines(), ["exiting", "restored"])

    def test_windows_next_page_cannot_change_output_mode_during_handoff(self):
        restoring = threading.Event()
        done = threading.Event()
        output_mode = 1
        changes = []

        class Raw(io.BytesIO):
            def isatty(self):
                return True

        def set_mode(handle, mode):
            nonlocal output_mode
            if mode == 1 and not restoring.is_set():
                restoring.set()
                if not done.wait(5):
                    return False
            changes.append(mode)
            output_mode = mode
            return True

        raw = Raw()
        with (
            io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8") as stream,
            patch.object(live, "WINDOWS", True),
            patch.object(io, "_WindowsConsoleIO", Raw, create=True),
            patch.object(live, "terminal_size", return_value=(80, 24)),
            patch.object(live, "draws", return_value=True),
            patch.object(
                live,
                "console_mode",
                side_effect=lambda _: (
                    SimpleNamespace(SetConsoleMode=set_mode),
                    1,
                    output_mode,
                ),
            ),
            patch.object(sys, "stdout", stream),
        ):
            first = live.Live(stream, lambda *_: ["first frame"]).start()
            self.assertIsNotNone(first)
            first.closing = True
            first.wake.set()
            try:
                self.assertTrue(restoring.wait(3))
                self.assertIs(sys.stdout, first)
                self.assertFalse(live.can_draw(sys.stdout))
                with self.assertRaises(OSError):
                    live.change_console_mode(sys.stdout, enable=live.VT_OUTPUT)
                first.restore_console()  # Another shutdown path cannot claim it again.
                live.say("Next page in text mode\n")
            finally:
                done.set()
                first.close()
            self.assertIs(sys.stdout, stream)
            self.assertEqual(output_mode, 1)

            second = live.Live(stream, lambda *_: ["next frame"]).start()
            self.assertIsNotNone(second)
            try:
                first.restore_console()
                self.assertEqual(output_mode, live.VT_OUTPUT)
            finally:
                second.close()
            self.assertEqual(changes, [live.VT_OUTPUT, 1, live.VT_OUTPUT, 1])
            self.assertEqual(raw.getvalue().count(b"Next page in text mode"), 1)

    def test_windows_terminal_requires_wt_session_and_rejects_legacy_console(self):
        window, name = Mock(return_value=0), Mock()

        def class_name(value):
            def read_name(handle, buffer, size):
                self.assertEqual(handle, 1 << 40)
                buffer.value = value
                return len(value)

            return read_name

        libraries = SimpleNamespace(
            kernel32=SimpleNamespace(GetConsoleWindow=window),
            user32=SimpleNamespace(GetClassNameW=name),
        )
        with (
            patch.object(live, "WINDOWS", True),
            patch.object(live, "_windows_text", False),
            patch.object(ctypes, "windll", libraries, create=True),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertFalse(live.draws())
            window.assert_not_called()
            os.environ["WT_SESSION"] = "test"
            self.assertFalse(live.draws())
            self.assertEqual(window.argtypes, ())
            self.assertIs(window.restype, wintypes.HWND)
            name.assert_not_called()

            window.return_value = 1 << 40
            name.side_effect = class_name("ConsoleWindowClass")
            self.assertFalse(live.draws())
            self.assertIs(name.argtypes[0], wintypes.HWND)
            self.assertIs(name.restype, ctypes.c_int)
            name.side_effect = lambda handle, buffer, size: 0
            self.assertFalse(live.draws())
            name.side_effect = OSError
            self.assertFalse(live.draws())
            name.side_effect = class_name("PseudoConsoleWindow")
            self.assertTrue(live.draws())
            os.environ["TELECHANT_TEXT"] = "1"
            self.assertFalse(live.draws())


class TextColumnsTest(unittest.TestCase):
    def test_shortening_keeps_graphemes_intact(self):
        for cluster, columns in (
            ("e\u0301", 1),
            ("👨‍👩‍👧‍👦", 2),
            ("👍🏽", 2),
            ("🇹🇼", 2),
            ("1️⃣", 2),
            ("1\u20e3", 2),
            ("✈️", 2),
        ):
            with self.subTest(cluster=cluster):
                text = f"中あ{cluster}ABC"
                self.assertEqual(live.shorten(text, 4 + columns), "中あ…")
                self.assertEqual(live.shorten(text, 5 + columns), f"中あ{cluster}…")

        styled = "\x1b[31me\x1b[0m\u0301中"
        self.assertEqual(live.shorten(styled, 3), styled)
        self.assertEqual(live.shorten(styled, 2), "e\u0301…")

    def test_display_name_removes_terminal_controls_and_standalone_marks(self):
        for name, text, expected in (
            (
                "SGR and invisible controls",
                "\u202e\x1b[31me\u0301👍🏽\x1b[0m\n\x00",
                "é👍🏽",
            ),
            ("BEL-terminated title", "\x1b]0;title\x07Visible", "Visible"),
            (
                "ST-terminated hyperlink",
                "\x1b]8;;https://example.invalid\x1b\\✈️\x1b]8;;\x1b\\",
                "✈️",
            ),
            ("C1 CSI", "\x9b31mVisible\x9b0m", "Visible"),
            ("standalone combining mark", "\u0301", ""),
        ):
            with self.subTest(name=name):
                self.assertEqual(live.display_name(text), expected)

    def test_wrapping_keeps_graphemes_and_fits_the_window(self):
        from app.setup import comfy_screen

        text = "中あe\u0301👨‍👩‍👧‍👦👍🏽🇹🇼1️⃣"
        self.assertEqual(
            list(live.wrapped(text, 5, literal=True)),
            ["中あe\u0301", "👨‍👩‍👧‍👦👍🏽", "🇹🇼1️⃣"],
        )
        self.assertEqual(list(live.wrapped("aa bbbb", 4, words=None)), ["aa", "bbbb"])
        self.assertEqual(list(live.wrapped("aa 中日", 5, words=None)), ["aa 中", "日"])
        self.assertEqual(list(live.wrapped("aa 中日", 5, words=True)), ["aa", "中日"])
        self.assertEqual(
            list(comfy_screen.wrapped("甲乙 。丙", 5)), ["甲", "乙 。", "丙"]
        )
        self.assertEqual(
            live.text_page(["👨‍👩‍👧‍👦", "ok", "later"], 1, 2), ["o", "k"]
        )

    def test_comfy_confirmation_shows_invisible_path_characters(self):
        from app.setup import comfy_screen

        workspace = PurePosixPath("/workspaces/👨‍👩‍👧‍👦/Comfy\u200dUI")
        page = comfy_screen.Page(
            "host_comfy_confirm",
            tuple,
            lambda key, **values: key,
            confirmation=comfy_screen.Confirmation(
                workspace, "9000", "1.0", "0 models", None, []
            ),
        )
        self.assertIn(
            r"/workspaces/👨\u200d👩\u200d👧\u200d👦/Comfy\u200dUI (9000)",
            page.text_frame(80, 24, plain=True),
        )
        graphical = "".join(
            live.CONTROL.sub("", span)
            for line in page(0, 80, 24).lines
            for _, span in live.parts(line)
        )
        self.assertIn(r"Comfy\u200dUI", graphical)
        self.assertIn("9000", graphical)

    def test_comfy_menu_distinguishes_invisible_path_characters(self):
        from app.setup import comfy_screen
        from app.translations import translate

        parent = PurePosixPath("/workspaces") / ("a" * 30)
        regular = parent / "ComfyUI"
        invisible = parent / "Comfy\u200dUI"
        page = comfy_screen.Page(
            "host_comfy_title",
            lambda: [((regular, "9000"), "Running"), ((invisible, "9001"), "Running")],
            lambda key: translate("en", key),
            current=(invisible, "9001"),
        )
        page.refresh_options()
        for columns, rows, plain in ((80, 24, False), (40, 10, False), (40, 10, True)):
            with self.subTest(columns=columns, plain=plain):
                lines = (
                    page.text_frame(columns, rows, plain=True)
                    if plain
                    else page(0, columns, rows).lines
                )
                text = "\n".join(
                    live.CONTROL.sub("", part)
                    for line in lines
                    for _, part in live.parts(line)
                )
                self.assertIn("ComfyUI (9000)", text)
                self.assertEqual(text.count(r"Comfy\u200dUI (9001)"), 2)
                self.assertTrue(all(live.extent(line) <= columns for line in lines))
        self.assertEqual(
            comfy_screen.path_lines("a👍🏽b📁verylong/末", 12), ["a👍🏽b📁…/末"]
        )
        self.assertEqual(
            comfy_screen.path_lines("aaaaa\u200d", 6), ["aaaaa", r"\u200d"]
        )

    def test_dialogue_box_right_edge_with_long_mixed_text(self):
        from app.host import host_screen

        mixed = "中あe\u0301👨‍👩‍👧‍👦👍🏽🇹🇼1️⃣"
        columns = 46
        top, bottom = host_screen.dialogue_box(
            columns, host_screen.VIOLET, mixed * 30, "Enter", "Esc"
        )
        self.assertEqual(live.CONTROL.sub("", top), f"╭─ {mixed * 3}… ─╮")
        self.assertEqual(live.CONTROL.sub("", bottom)[-1], "╯")
        self.assertEqual([live.extent(row) for row in (top, bottom)], [columns] * 2)


PROGRAM = """
import logging, os, signal, sys, time
import tests
from app.host import live
logging.basicConfig(level=logging.INFO, format="%(message)s")
def frame(seconds, columns, rows):
    if columns < 20:
        return None
    return [f"SECRET code ({columns})", [(1, "still"), (9, f"tick {int(seconds * 8)}")]]
print("original history", flush=True)
"""


class DrawingTest(TerminalCase):
    def start_drawing(self, code):
        self.start(
            sys.executable,
            "-c",
            PROGRAM + textwrap.dedent("""
                import threading

                started = threading.Event()

                def ready_frame(seconds, columns, rows):
                    started.wait()
                    return frame(seconds, columns, rows)

                drawing = live.Live(sys.stdout, ready_frame, "PLAIN TEXT\\n").start()
                # The parent sends input as soon as it sees the first frame.
                started.set()
                sys.stdin.readline()
            """) + textwrap.dedent(code),
        )
        self.read("SECRET code")

    def assert_clean_history(self):
        history, _ = self.screen
        self.assertIn("original history", history)
        self.assertNotIn("SECRET", history)
        return history

    def test_close_restores_the_terminal(self):
        self.start_drawing("""
            drawing.close()
            print("drawing closed", flush=True)
            sys.stdin.readline()
        """)
        self.type(b"\n")
        self.read("drawing closed")
        self.assert_restored()
        self.type(b"\n")
        self.assertEqual(self.ended(), 0)
        self.assertIn("drawing closed", self.assert_clean_history())

    def test_interrupted_close_retries_signal_restoration(self):
        self.start(
            sys.executable,
            "-c",
            PROGRAM + textwrap.dedent("""
                import threading

                stdout, stderr = sys.stdout, sys.stderr
                watched = (signal.SIGTSTP, signal.SIGQUIT)
                before = [signal.getsignal(number) for number in watched]
                drawing = live.Live(sys.stdout, frame).start()
                sys.stdin.readline()
                stop_keys = drawing.stop_keys

                def interrupt_once():
                    stop_keys()
                    if threading.current_thread() is threading.main_thread():
                        drawing.stop_keys = stop_keys
                        raise KeyboardInterrupt

                drawing.stop_keys = interrupt_once
                try:
                    drawing.close()
                except KeyboardInterrupt:
                    drawing.close()
                else:
                    raise AssertionError("First close was not interrupted")
                assert not drawing.thread.is_alive(), "drawing thread still running"
                assert sys.stdout is stdout, "stdout was not restored"
                assert sys.stderr is stderr, "stderr was not restored"
                assert [signal.getsignal(number) for number in watched] == before, (
                    "signal handlers were not restored"
                )
                print("restored signal handlers", flush=True)
            """),
        )
        self.read("SECRET code")
        self.type(b"\n")
        self.assertEqual(self.ended(), 0, self.output)
        self.assertIn("restored signal handlers", self.assert_clean_history())

    def test_process_exit_restores_the_terminal(self):
        for ending, code, message in (
            ("raise SystemExit(0)", 0, None),
            ("raise RuntimeError('problem')", 1, "RuntimeError: problem"),
        ):
            with self.subTest(ending=ending):
                self.start_drawing(ending + "\n")
                self.type(b"\n")
                self.assertEqual(self.ended(), code)
                history = self.assert_clean_history()
                if message:
                    self.assertIn(message, history)

    def test_ctrl_c_restores_the_terminal(self):
        self.start_drawing("")
        self.type(b"\x03")
        self.assertEqual(self.ended(), -signal.SIGINT)
        self.assertIn("KeyboardInterrupt", self.assert_clean_history())

    def test_drawing_error_falls_back_to_plain_text(self):
        self.start_drawing("""
            drawing.show(lambda *_: 1 / 0, "PLAIN TEXT\\n")
            sys.stdin.readline()
        """)
        self.type(b"\n")
        self.read("PLAIN TEXT")
        self.assert_restored()
        self.type(b"\n")
        self.assertEqual(self.ended(), 0)
        history = self.assert_clean_history()
        self.assertIn("Could not draw (ZeroDivisionError)", history)
        self.assertIn("PLAIN TEXT", history)

    def test_resize_and_suspend_keep_one_screen_and_preserve_history(self):
        page = """
drawing = live.Live(sys.stdout, frame, "PLAIN TEXT\\n").start()
try:
    while True:
        signal.pause()
except KeyboardInterrupt:
    raise SystemExit(130)
"""
        self.start(sys.executable, "-c", PROGRAM + page, columns=90)
        for columns in (90, 60, 200):
            self.resize(columns, 24)
            label = f"SECRET code ({columns})"
            self.read(label)
            history, alternate = self.screen
            self.assertEqual(history.strip(), "original history")
            self.assertIn("\033[2J", alternate)
            visible = alternate.rsplit("\033[2J", 1)[1]
            self.assertEqual(re.findall(r"SECRET code \(\d+\)", visible), [label])
            self.assertIn("\033[1;1H\033[1G" + label, visible)
            self.assertIn("still", visible)

        self.type(b"\x1a")
        self.read("\033[?1049l")
        deadline = time.monotonic() + 3
        while psutil.Process(self.pid).status() != psutil.STATUS_STOPPED:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assert_restored()
        mark = len(self.output)
        os.kill(self.pid, signal.SIGCONT)
        self.read()
        resumed = self.output[mark:]
        self.assertEqual(resumed.count("\033[?1049h"), 1)
        self.assertEqual(resumed.count("SECRET code (200)"), 1)
        self.resize(15, 24)
        self.read("PLAIN TEXT")
        self.assert_restored()
        self.assertIn("original history", self.screen[0])
        self.assertNotIn("SECRET", self.screen[0])
        self.type(b"\x03")
        self.assertEqual(self.ended(), 130)


OWNER = """
import logging, os, pathlib, signal, sys, termios, threading, time
import tests
logging.basicConfig(level=logging.INFO, format="%(message)s")
from app.host import owner_screen
from app.setup import owner
owner_screen.SUCCESS_SECONDS = float(os.environ.get("CHANT", "0.3"))
def note(*words):
    with open(sys.argv[2], "a") as file:
        print(*words, file=file)
registration = owner.OwnerRegistration(
    "", lambda *_: None, pathlib.Path(sys.argv[1]) / "o.json",
    next_steps=lambda language: ["1. go on"],
)
def say(text):
    chat = {"id": 7, "type": "private"}
    registration.handle_update(
        {"message": {"chat": chat, "from": {"id": 7}, "text": text}}
    )
"""


class OwnerTerminalTest(TerminalCase):
    def run_code(self, code):
        self.place = folder(self)
        self.notes = self.place / "notes"
        command = [sys.executable, "-c", OWNER + textwrap.dedent(code)]
        self.start(
            *command,
            str(self.place),
            str(self.notes),
            columns=150,
            lines=40,
            environment={"COLORTERM": "truecolor"},
        )

    def noted(self, word, seconds=25):
        """Wait for a note of the program. This does not read the terminal."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.notes.exists() and word in self.notes.read_text():
                return self.notes.read_text()
            time.sleep(0.05)
        self.fail(f"No {word}")

    def test_linking_goes_on_while_the_terminal_is_stopped(self):
        self.run_code("""
            registration.open("test_bot")
            note("READY", registration.code)
            root = pathlib.Path(sys.argv[1])
            def wait_for(name):
                while not (root / name).exists():
                    time.sleep(0.02)
            wait_for("pause")
            termios.tcflow(1, termios.TCOOFF)
            note("PAUSED")
            wait_for("claim")
            say("/start " + registration.code)
            logging.info("logged meanwhile")
            note("LINKED", registration.owner)
            wait_for("resume")
            termios.tcflow(1, termios.TCOON)
            threading.Event().wait()
            """)
        self.read("Scan with your phone")
        code = self.noted("READY").split()[1]
        self.resize(20, 2)
        self.read()
        self.assertIn("The window is too", " ".join(self.screen_lines))
        self.assertNotIn(code, "".join(self.screen_lines))
        self.resize(40, 10)
        self.read()
        lines = self.screen_lines
        self.assertIn(code, lines)
        self.assertIn("https://t.me/test_bot?start=" + code, lines)
        self.assertIn("@test_bot", lines)
        self.assertTrue(any(re.fullmatch(r"Time  \d{2}:\d{2}", line) for line in lines))
        self.assertTrue(all(len(line) <= 40 for line in lines))
        self.assertNotIn(code, self.screen[0])
        mark = len(self.output)
        self.resize(150, 40)
        self.read()
        self.assertIn("Scan with your phone", self.output[mark:])
        (self.place / "pause").touch()
        self.noted("PAUSED")
        (self.place / "claim").touch()
        self.assertIn("LINKED 7", self.noted("LINKED"))
        (self.place / "resume").touch()
        self.read("1. go on")
        self.read("logged meanwhile")
        os.kill(self.pid, signal.SIGINT)
        self.assertNotEqual(self.ended(), 0)
        history, _ = self.screen
        self.assertIn("1. go on", history)
        self.assertIn("logged meanwhile", history)
        self.assertNotIn("?start=", history)
        self.assertNotIn(code, history)


if __name__ == "__main__":
    unittest.main()
