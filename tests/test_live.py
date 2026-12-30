"""The drawing at the bottom of a real terminal, run by a real program."""

import os
import re
import signal
import sys
import textwrap
import time
import unittest

import psutil

from tests.terminal import TerminalCase, folder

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
    def run_code(self, code, *arguments):
        self.start(
            sys.executable,
            "-c",
            PROGRAM
            + 'drawing = live.Live(sys.stdout, frame, "PLAIN TEXT\\n").start()\n'
            + textwrap.dedent(code),
            *arguments,
        )

    def test_every_way_to_end_restores_the_terminal(self):
        for ending, code, message in (
            ("drawing.close()", 0, ""),
            ("raise SystemExit(0)", 0, ""),
            ("raise RuntimeError('problem')", 1, "RuntimeError: problem"),
            (
                "os.kill(os.getpid(), signal.SIGINT)",
                -signal.SIGINT,
                "KeyboardInterrupt",
            ),
            (
                "drawing.show(lambda *_: 1 / 0, 'PLAIN TEXT\\n'); time.sleep(0.5)",
                0,
                "Could not draw (ZeroDivisionError)",
            ),
        ):
            with self.subTest(ending=ending):
                self.run_code("time.sleep(0.4)\n" + ending + "\n")
                self.read("SECRET code")
                self.assertEqual(self.ended(), code)
                history, _ = self.screen
                self.assertIn("original history", history)
                self.assertIn(message, history)
                self.assertNotIn("SECRET", history)

        self.run_code("""
            def interrupt(*_):
                raise SystemExit(129)

            def hangup():
                drawing.resume_output = resume_output
                os.kill(os.getpid(), signal.SIGHUP)

            signal.signal(signal.SIGHUP, interrupt)
            resume_output = drawing.resume_output
            time.sleep(0.4)
            drawing.resume_output = hangup
            try:
                drawing.close()
            except SystemExit as error:
                assert error.code == 129
            else:
                raise AssertionError("close was not interrupted")
            drawing.close()
            """)
        self.read("SECRET code")
        self.assertEqual(self.ended(seconds=5), 0)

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
import logging, os, pathlib, signal, sys, threading, time
import tests
logging.basicConfig(level=logging.INFO, format="%(message)s")
from app.host import host_screen, live
from app.setup import owner
host_screen.CHANT_SECONDS = float(os.environ.get("CHANT", "0.3"))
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
            while not pathlib.Path(sys.argv[1], "claim").exists():
                time.sleep(0.02)
            say("/start " + registration.code)
            logging.info("logged meanwhile")
            note("LINKED", registration.owner)
            threading.Event().wait()
            """)
        self.read("https://t.me/test_bot?start=")
        code = self.noted("READY").split()[1]
        self.resize(20, 2)
        self.read()
        self.assertEqual(self.screen_lines[0], code)
        self.assertNotIn("https://", "".join(self.screen_lines))
        self.resize(20, 8)
        self.read()
        lines = self.screen_lines
        self.assertEqual(lines[0], code)
        self.assertEqual("".join(lines[1:3]), "https://t.me/test_bot?start=" + code)
        self.assertEqual(lines[3], "@test_bot")
        self.assertRegex(lines[4], r"^\d+:\d{2}$")
        self.assertTrue(all(len(line) <= 20 for line in lines))
        self.assertNotIn(code, self.screen[0])
        mark = len(self.output)
        self.resize(150, 40)
        self.read()
        self.assertIn("https://t.me/test_bot?start=", self.output[mark:])
        self.type(b"\x13")  # Ctrl+S
        (self.place / "claim").touch()
        self.assertIn("LINKED 7", self.noted("LINKED"))
        self.type(b"\x11")  # Ctrl+Q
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
