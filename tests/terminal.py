"""Run a program in a real pseudo-terminal."""

import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import live

try:
    import fcntl
    import pty
    import struct
    import termios
except ImportError:  # Windows
    pty = None

HIDE = "\033[?25l"
# This keeps the terminal, which some systems take away when its first program ends.
# It also notes how the terminal was before the program, and how it is afterwards.
HOLDER = """
import fcntl, os, signal, subprocess, sys, termios
os.setsid()
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
for number in (signal.SIGINT, signal.SIGTSTP, signal.SIGTTOU, signal.SIGHUP):
    signal.signal(number, signal.SIG_IGN)
def usual():
    os.setpgid(0, 0)
    os.tcsetpgrp(0, os.getpid())
    for number in (signal.SIGINT, signal.SIGTSTP, signal.SIGTTOU, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)
signal.signal(signal.SIGUSR1, lambda *_: None)
front = [True]
def move(*_):
    front[0] = not front[0]
    os.tcsetpgrp(0, program.pid if front[0] else os.getpid())
signal.signal(signal.SIGUSR2, move)
note = os.fdopen(int(sys.argv[1]), "w", buffering=1)
before = termios.tcgetattr(0)
program = subprocess.Popen(sys.argv[2:], preexec_fn=usual)
print(program.pid, file=note)
while True:
    _, status = os.waitpid(program.pid, os.WUNTRACED)
    os.tcsetpgrp(0, os.getpid())
    if os.WIFSTOPPED(status):
        print("stopped", file=note)
        signal.pause()
        os.tcsetpgrp(0, program.pid)
        os.kill(program.pid, signal.SIGCONT)
        continue
    same = termios.tcgetattr(0) == before
    print("ended", os.waitstatus_to_exitcode(status), same, file=note)
    signal.pause()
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
        tostop=False,
    ):
        self.main, side = pty.openpty()
        if tostop:  # A program in the background that writes is stopped.
            modes = termios.tcgetattr(side)
            modes[3] |= termios.TOSTOP
            termios.tcsetattr(side, termios.TCSANOW, modes)
        self.addCleanup(os.close, self.main)
        self.resize(columns, lines)
        self.output, self.told = "", b""
        self.note, note = os.pipe()
        self.addCleanup(os.close, self.note)
        root = str(Path(live.__file__).parent)
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(note), *command],
            stdin=side,
            stdout=side,
            stderr=side,
            pass_fds=(note,),
            cwd=folder,
            env={
                "PATH": os.environ["PATH"],
                "TERM": "xterm-256color",
                "PYTHONPATH": root,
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
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def resize(self, columns, lines):
        size = struct.pack("HHHH", lines, columns, 0, 0)
        fcntl.ioctl(self.main, termios.TIOCSWINSZ, size)

    def type(self, data):
        os.write(self.main, data)

    def tell(self, seconds=30):
        """Return the next note of the holder, and read the output meanwhile."""
        end = time.monotonic() + seconds
        while b"\n" not in self.told:
            if time.monotonic() > end:
                self.fail(f"Nothing happened. The output is {self.output[-400:]!r}")
            for ready in select.select([self.main, self.note], [], [], 0.1)[0]:
                data = os.read(ready, 65536)
                if ready == self.note:
                    self.told += data
                else:
                    self.output += data.decode("utf-8", "replace")
        line, _, self.told = self.told.partition(b"\n")
        return line.decode()

    def read(self, until=None, seconds=20):
        """Read until this text appears, or for a moment."""
        end = time.monotonic() + (seconds if until else 0.5)
        while time.monotonic() < end and not (until and until in self.output):
            if select.select([self.main], [], [], 0.1)[0]:
                self.output += os.read(self.main, 65536).decode("utf-8", "replace")
        if until and until not in self.output:
            self.fail(f"{until!r} did not appear in {self.output[-400:]!r}")

    def ended(self):
        """Wait for the end, check the terminal, and return the exit code."""
        word, code, same = self.tell().split()
        self.assertEqual((word, same), ("ended", "True"))
        self.read()
        self.assertNotIn(HIDE, self.output)
        return int(code)

    def running(self):
        """Return whether the program still runs, without reading the terminal."""
        return not select.select([self.note], [], [], 0)[0]

    def stopped(self):
        self.assertEqual(self.tell(), "stopped")
        self.read()
        self.assertNotIn(HIDE, self.output)

    def carry_on(self):
        self.output = ""
        os.kill(self.holder.pid, signal.SIGUSR1)

    def move(self):
        """Move the program to the background, or back to the foreground."""
        os.kill(self.holder.pid, signal.SIGUSR2)

    @property
    def plain(self):
        return live.CONTROL.sub("", self.output)


def folder(case):
    place = tempfile.TemporaryDirectory()
    case.addCleanup(place.cleanup)
    return Path(place.name)
