"""The drawing at the bottom of a real terminal, run by a real program."""

import os
import signal
import sys
import tempfile
import textwrap
import time
import unittest

import live
from tests.terminal import TerminalCase, folder

PROGRAM = """
import logging, os, signal, sys, time
import live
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

    def test_other_output_goes_above_in_whole_lines(self):
        self.run_code("""
            time.sleep(0.4)
            print("half a ", end="")
            time.sleep(0.4)
            print("line")
            logging.warning("logged")
            time.sleep(0.4)
            drawing.show(lambda *_: None, "DONE\\n", seconds=0)
            drawing.thread.join()
            assert sys.stdout is not drawing
            print("after")
            """)
        self.assertEqual(self.ended(), 0)
        plain = self.plain
        self.assertIn("half a line\r\nlogged\r\n", plain)
        self.assertTrue(plain.endswith("DONE\r\nafter\r\n"), plain[-80:])
        self.assertNotIn("PLAIN TEXT", plain)
        # Only the part that changes is drawn again.
        self.assertGreater(self.output.count("tick"), 5)
        self.assertLess(self.output.count("still"), 5)

    def test_every_way_to_end_restores_the_terminal(self):
        wait = "print('ready')\ntime.sleep(30)\n"
        for name, code, act, expected in (
            ("ctrl+c", wait, b"\x03", None),
            (
                "sigterm",
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(5))\n" + wait,
                signal.SIGTERM,
                5,
            ),
            ("exception", "print('ready')\nraise RuntimeError('problem')\n", None, 1),
            ("exit text", "print('ready')\nraise SystemExit('stopped')\n", None, 1),
        ):
            with self.subTest(name=name):
                self.run_code(code)
                self.read("ready")
                if isinstance(act, bytes):
                    self.type(act)
                elif act:
                    os.kill(self.pid, act)
                code = self.ended()
                if expected is None:
                    self.assertNotEqual(code, 0)
                else:
                    self.assertEqual(code, expected)
                last = self.output[self.output.rfind("\033[J") :]
                self.assertNotIn("SECRET", last)
                if name in ("exception", "exit text"):
                    text = {"exception": "RuntimeError: problem"}.get(name, "stopped")
                    self.assertIn(text, self.plain)

    def test_a_window_that_becomes_too_small_leaves_the_text(self):
        self.run_code("print('ready')\ntime.sleep(2)\nprint('works')\n")
        self.read("ready")
        self.resize(100, 30)
        self.read()
        self.assertNotIn("PLAIN TEXT", self.output)
        self.resize(15, 24)
        self.read("PLAIN TEXT")
        self.read("works")
        self.assertEqual(self.ended(), 0)

    def test_output_that_is_stopped_never_holds_up_the_program(self):
        note = folder(self) / "time"
        self.run_code(
            """
            print("ready")
            time.sleep(1)
            begin = time.monotonic()
            for number in range(9000):
                logging.info("message %05d %s", number, "x" * 60)
            slowest = time.monotonic() - begin
            open(sys.argv[1], "w").write(str(slowest))
            time.sleep(30)
            """,
            str(note),
        )
        self.read("ready")
        self.type(b"\x13")  # Ctrl+S
        end = time.monotonic() + 20
        while not (note.exists() and note.read_text()) and time.monotonic() < end:
            time.sleep(0.1)
        self.assertLess(float(note.read_text()), 5)
        self.type(b"\x11")  # Ctrl+Q
        self.read("messages were not shown")
        os.kill(self.pid, signal.SIGINT)
        self.assertNotEqual(self.ended(), 0)

    def test_ctrl_z_gives_the_terminal_back_and_draws_again(self):
        self.run_code("print('ready')\ntime.sleep(4)\nprint('works')\n")
        self.read("ready")
        self.read()
        self.type(b"\x1a")
        self.stopped()
        self.carry_on()
        self.read("SECRET")
        self.read("works")
        self.assertEqual(self.ended(), 0)


OWNER = """
import logging, os, pathlib, signal, sys, threading, time
logging.basicConfig(level=logging.INFO, format="%(message)s")
import host_screen, live, owner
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
    def run_code(self, code, *, before=(), environment=None, tostop=False):
        self.place = folder(self)
        self.notes = self.place / "notes"
        command = [sys.executable, "-c", OWNER + textwrap.dedent(code)]
        self.start(
            *before,
            *command,
            str(self.place),
            str(self.notes),
            columns=150,
            lines=40,
            environment={"COLORTERM": "truecolor", **(environment or {})},
            tostop=tostop,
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
        for environment in ({}, {"COLORTERM": "", "TERM": "xterm"}):
            with self.subTest(environment=environment):
                self.run_code(
                    """
                    registration.open("test_bot")
                    time.sleep(0.6)
                    note("READY")
                    time.sleep(2)
                    begin = time.monotonic()
                    say("/start " + registration.code)
                    logging.info("logged meanwhile")
                    note("LINKED", registration.owner, time.monotonic() - begin < 1)
                    time.sleep(30)
                    """,
                    environment=environment,
                )
                self.read("test_bot")
                self.noted("READY")
                self.type(b"\x13")  # Ctrl+S
                self.assertIn("LINKED 7 True", self.noted("LINKED"))
                self.type(b"\x11")  # Ctrl+Q
                self.read("1. go on")
                self.read("logged meanwhile")
                os.kill(self.pid, signal.SIGINT)
                self.assertNotEqual(self.ended(), 0)

    def test_a_stopped_terminal_never_keeps_the_program(self):
        for name, stop in (("ctrl+s", True), ("nobody reads", False)):
            with self.subTest(name=name):
                self.run_code("""
                    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
                    registration.open("test_bot")
                    note("READY")
                    time.sleep(60)
                    """)
                self.noted("READY")
                if stop:
                    self.read()
                    self.type(b"\x13")
                time.sleep(2)
                begin = time.monotonic()
                os.kill(self.pid, signal.SIGTERM)
                if stop:
                    self.assertEqual(self.ended(), 0)
                else:
                    while self.running() and time.monotonic() < begin + 15:
                        time.sleep(0.05)
                    self.assertEqual(self.tell().split()[:2], ["ended", "0"])
                self.assertLess(time.monotonic() - begin, 6)

    def test_a_new_code_appears_after_any_failure(self):
        """One part cannot be drawn, or one write fails, and then the code changes."""
        for name, failure in (
            ("draw", "live.redraw = once(live.redraw, ValueError('SECRET'))"),
            ("full", "live.os.write = once(live.os.write, BlockingIOError())"),
            ("write", "live.os.write = once(live.os.write, OSError(5, 'SECRET'))"),
            ("often", "live.os.write = often(live.os.write)"),
        ):
            with self.subTest(name=name):
                self.run_code(f"""
                    def once(real, error):
                        failed = []
                        def call(*arguments):
                            mine = threading.current_thread().name == "terminal"
                            if mine and not failed:
                                failed.append(True)
                                raise error
                            return real(*arguments)
                        return call
                    def often(real):
                        turns = []
                        def call(*arguments):
                            if threading.current_thread().name == "terminal":
                                turns.append(True)
                                if len(turns) % 3 == 0:
                                    raise OSError(5, "SECRET")
                            return real(*arguments)
                        return call
                    registration.open("test_bot")
                    time.sleep(0.4)
                    {failure}
                    for number in range(40):
                        logging.info("<line %d>", number)
                        time.sleep(0.02)
                    [say("/start wrong") for _ in range(5)]
                    time.sleep(0.5)
                    note(registration.code)
                    """)
                self.assertEqual(self.ended(), 0)
                self.assertIn(self.notes.read_text().strip(), self.plain)
                for number in range(40):
                    self.assertIn(f"<line {number}>", self.plain)
                self.assertNotIn("SECRET", self.plain)

    def test_the_background_shows_text_and_the_foreground_draws_again(self):
        for tostop in (False, True):
            with self.subTest(tostop=tostop):
                self.go_behind_and_back(tostop)

    def go_behind_and_back(self, tostop):
        code = """
            registration.open("test_bot")
            time.sleep(1)
            note("READY")
            for word in ("BEHIND", "FRONT"):
                while live.in_front(sys.stdout) == (word == "BEHIND"):
                    time.sleep(0.05)
                time.sleep(0.6)
                note("MOVED", word)
                while f"GO {word}" not in open(sys.argv[2]).read():
                    time.sleep(0.05)
                time.sleep(0.6)
                [say("/start wrong") for _ in range(5)]
                time.sleep(0.6)
                note("CODE", registration.code)
            """
        self.run_code(code, tostop=tostop)
        self.noted("READY")
        for word in ("BEHIND", "FRONT"):
            self.move()
            self.noted(f"MOVED {word}")
            self.read()  # What was drawn before the move does not count.
            self.output = ""
            with self.notes.open("a") as notes:
                notes.write(f"GO {word}\n")
            end = time.monotonic() + 20
            codes = 1 if word == "BEHIND" else 2
            while self.notes.read_text().count("CODE") < codes:
                self.read()
                self.assertLess(time.monotonic(), end)
            self.read()
            code = self.notes.read_text().split()[-1]
            self.assertIn(code, self.plain)
            self.assertEqual("▀" in self.output, word == "FRONT")
            if word == "BEHIND":  # The shell has the terminal, so nothing is removed.
                self.assertNotIn("\033[J", self.output)
        self.assertEqual(self.ended(), 0)


if __name__ == "__main__":
    unittest.main()
