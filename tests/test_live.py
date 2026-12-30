"""The drawing at the bottom of a real terminal, run by a real program."""

import os
import signal
import sys
import textwrap
import time
import unittest

from tests.terminal import TerminalCase, folder

PROGRAM = """
import logging, os, signal, sys, time
import tests
from app.host import live
logging.basicConfig(level=logging.INFO, format="%(message)s")
def frame(seconds, columns, rows):
    if columns < 20:
        return None
    return ["SECRET code", [(1, "still"), (9, f"tick {int(seconds * 8)}")]]
drawing = live.Live(sys.stdout, frame, "PLAIN TEXT\\n").start()
"""


class DrawingTest(TerminalCase):
    def run_code(self, code, *arguments):
        self.start(sys.executable, "-c", PROGRAM + textwrap.dedent(code), *arguments)

    def test_every_way_to_end_restores_the_terminal(self):
        self.run_code("print('ready')\nraise RuntimeError('problem')\n")
        self.read("ready")
        self.assertEqual(self.ended(), 1)
        self.assertIn("RuntimeError: problem", self.plain)
        self.assertNotIn("SECRET", self.output[self.output.rfind("\033[J") :])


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
            note("READY")
            while not pathlib.Path(sys.argv[1], "claim").exists():
                time.sleep(0.02)
            say("/start " + registration.code)
            logging.info("logged meanwhile")
            note("LINKED", registration.owner)
            threading.Event().wait()
            """)
        self.read("test_bot")
        self.noted("READY")
        self.type(b"\x13")  # Ctrl+S
        (self.place / "claim").touch()
        self.assertIn("LINKED 7", self.noted("LINKED"))
        self.type(b"\x11")  # Ctrl+Q
        self.read("1. go on")
        self.read("logged meanwhile")
        os.kill(self.pid, signal.SIGINT)
        self.assertNotEqual(self.ended(), 0)


if __name__ == "__main__":
    unittest.main()
