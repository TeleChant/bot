"""Run a program in a real pseudo-terminal."""

import codecs
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from app.host import live
from app.paths import PROJECT

try:
    import fcntl
    import pty
    import struct
    import termios
except ImportError:  # Windows
    pty = None

SCREEN = re.compile(r"(\033\[\?1049[hl])")
# This keeps the terminal, which some systems take away when its first program ends.
# It also notes how the terminal was before the program, and how it is afterwards.
HOLDER = """
import fcntl, os, signal, subprocess, sys, termios, time
parent = int(sys.argv[2])
os.setsid()
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
for number in (signal.SIGINT, signal.SIGTSTP, signal.SIGTTOU, signal.SIGHUP):
    signal.signal(number, signal.SIG_IGN)
def usual():
    os.setpgid(0, 0)
    os.tcsetpgrp(0, os.getpid())
    for number in (signal.SIGINT, signal.SIGTSTP, signal.SIGTTOU, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)
note = os.fdopen(int(sys.argv[1]), "w", buffering=1)
before = termios.tcgetattr(0)
program = subprocess.Popen(sys.argv[3:], preexec_fn=usual)
def hangup(*_):
    # Where the tty hangs up its session leader, relay it as a shell would.
    try:
        program.send_signal(signal.SIGHUP)
    except ProcessLookupError:
        pass
signal.signal(signal.SIGHUP, hangup)
print(program.pid, file=note)
while os.getppid() == parent:
    try:
        code = program.wait(timeout=0.2)
        break
    except subprocess.TimeoutExpired:
        continue
else:
    sys.exit()
try:
    os.tcsetpgrp(0, os.getpid())
    same = termios.tcgetattr(0) == before
except (OSError, termios.error):
    same = "closed"
print("ended", code, same, file=note)
while os.getppid() == parent:
    time.sleep(0.2)
"""


@unittest.skipIf(pty is None, "Needs a pseudo-terminal")
class TerminalCase(unittest.TestCase):
    def start(
        self,
        *command,
        columns=80,
        lines=24,
        environment=None,
        folder=None,
    ):
        self.main, side = pty.openpty()
        self.master = os.fdopen(self.main, "rb", buffering=0)
        self.addCleanup(self.master.close)
        self.resize(columns, lines)
        self.output, self.told = "", b""
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.note, note = os.pipe()
        self.addCleanup(os.close, self.note)
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(note), str(os.getpid()), *command],
            stdin=side,
            stdout=side,
            stderr=side,
            pass_fds=(note,),
            cwd=folder,
            env={
                "PATH": os.environ["PATH"],
                "TERM": "xterm-256color",
                "PYTHONPATH": str(PROJECT),
                **(environment or {}),
            },
        )
        os.close(side)
        os.close(note)
        self.holder = holder
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.pid = int(self.tell())
        self.addCleanup(self.kill)

    def kill(self):
        if self.pid is None:
            return
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def resize(self, columns, lines):
        size = struct.pack("HHHH", lines, columns, 0, 0)
        fcntl.ioctl(self.main, termios.TIOCSWINSZ, size)

    def hangup(self):
        self.master.close()
        self.main = None

    def type(self, data):
        os.write(self.main, data)

    def tell(self, seconds=30):
        """Return the next note of the holder, and read the output meanwhile."""
        end = time.monotonic() + seconds
        while b"\n" not in self.told:
            if time.monotonic() > end:
                self.fail(f"Nothing happened. The output is {self.output[-400:]!r}")
            watching = [self.note] if self.main is None else [self.main, self.note]
            for ready in select.select(watching, [], [], 0.1)[0]:
                data = os.read(ready, 65536)
                if ready == self.note:
                    self.told += data
                else:
                    self.output += self.decoder.decode(data)
        line, _, self.told = self.told.partition(b"\n")
        return line.decode()

    def read(self, until=None, seconds=20):
        """Read until this text appears, or for a moment."""
        end = time.monotonic() + (seconds if until else 0.5)
        while time.monotonic() < end and not (until and until in self.output):
            if select.select([self.main], [], [], 0.1)[0]:
                self.output += self.decoder.decode(os.read(self.main, 65536))
        if until and until not in self.output:
            self.fail(f"{until!r} did not appear in {self.output[-400:]!r}")

    def ended(self, seconds=30):
        """Wait for the end, check the terminal, and return the exit code."""
        word, code, same = self.tell(seconds).split()
        self.pid = None
        self.assertEqual((word, same), ("ended", "True"))
        self.read()
        self.assert_restored()
        return int(code)

    def assert_restored(self):
        self.assertEqual(self.screen[1], "")
        for mode, restored, changed in (
            (25, "h", "l"),
            (1049, "l", "h"),
            (2026, "l", "h"),
        ):
            self.assertGreaterEqual(
                self.output.rfind(f"\033[?{mode}{restored}"),
                self.output.rfind(f"\033[?{mode}{changed}"),
            )

    @property
    def screen(self):
        """Return primary history and the current alternate screen's output."""
        history, alternate = [], []
        active = False
        for piece in SCREEN.split(self.output):
            if piece == "\033[?1049h":
                active = True
            elif piece == "\033[?1049l":
                active = False
                alternate.clear()
            else:
                (alternate if active else history).append(piece)
        return live.CONTROL.sub("", "".join(history)), "".join(alternate)

    @property
    def plain(self):
        return live.CONTROL.sub("", self.output)

    @property
    def screen_lines(self):
        """Replay the absolute row and column writes after the last erase."""
        data = live.CONTROL.sub(
            lambda match: match[0] if match[0][-1] in "HG" else "",
            self.screen[1].rsplit("\033[2J", 1)[-1],
        )
        lines = {}
        for row, writes in re.findall(
            r"\033\[(\d+);1H(.*?)(?=\033\[\d+;1H|\Z)", data, re.S
        ):
            line = lines.get(int(row), "")
            for column, text in re.findall(r"\033\[(\d+)G([^\033]*)", writes):
                start = int(column) - 1
                line = line.ljust(start)
                line = line[:start] + text + line[start + len(text) :]
            lines[int(row)] = line
        return [
            lines.get(row, "").rstrip() for row in range(1, max(lines, default=0) + 1)
        ]


def folder(case):
    place = tempfile.TemporaryDirectory()
    case.addCleanup(place.cleanup)
    return Path(place.name)
