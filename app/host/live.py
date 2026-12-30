"""Keep some changing lines at the bottom of a terminal, below all other output.

One thread writes everything. The rest of the program only leaves text for it, so a
terminal that stops taking output, for example after Ctrl+S, never holds up the Bot.
"""

import atexit
import logging
import os
import re
import signal
import sys
import threading
import time
import unicodedata
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from functools import partial

FRAME = 0.125
POLL = 0.2
# Drawing is not reliable enough yet in a Windows console. WSL counts as Linux.
DRAWS = os.name != "nt"
MAX_WAITING = 2000  # Pieces of output that wait for a stopped terminal.
RESET = "\033[0m"
CONTROL = re.compile(r"\033\[[0-9;?]*[A-Za-z]")
SINGLE_COLUMN = re.compile(r"[\x00-\x7f\u2500-\u259f]*")


def width(text):
    """Return how many columns a text uses."""
    text = CONTROL.sub("", text)
    if SINGLE_COLUMN.fullmatch(text):
        return len(text)
    return len(text) + sum(unicodedata.east_asian_width(char) in "WF" for char in text)


def pad(text, columns):
    return text + " " * (columns - width(text))


def parts(line):
    return [(1, line)] if isinstance(line, str) else line


def beside(*blocks, gap=3):
    """Return lines that show blocks of (lines, columns) next to each other.

    A line is a text, or a list of (column, text). Only the parts that change are drawn
    again, so a QR code is never touched while the words beside it change.
    """
    count = max(len(lines) for lines, _ in blocks)
    result = [[] for _ in range(count)]
    start = 0
    for lines, columns in blocks:
        for number, line in enumerate(lines, (count - len(lines)) // 2):
            result[number] += [(start + c, text) for c, text in parts(line) if text]
        start += columns + gap
    return result


def extent(line):
    """Return the last column that a line uses."""
    return max((column - 1 + width(text) for column, text in parts(line)), default=0)


def redraw(old, new):
    """Return what changes one shown line into another."""
    before, after = dict(parts(old or [])), dict(parts(new))
    gone = "".join(
        f"\033[{column}G{' ' * width(text)}"
        for column, text in before.items()
        if column not in after
    )
    return gone + "".join(
        f"\033[{column}G{pad(text, width(before.get(column, '')))}{RESET}"
        for column, text in after.items()
        if before.get(column) != text
    )


def say(text):
    """Print a text. The Bot also works if nobody can read it."""
    try:
        print(text, end="", flush=True)
    except (OSError, ValueError) as error:
        logging.info("Could not write to the screen (%s)", type(error).__name__)


@atexit.register
def finish():
    """Drop what still cannot be written, or Python would end with an error."""
    try:
        if sys.stdout is not None:
            sys.stdout.flush()
    except (OSError, ValueError):
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass


def understands_colors(stream):
    """Return whether a terminal reads control sequences. Windows must turn them on."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if os.name != "nt":
        return bool(os.environ.get("TERM"))
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(stream.fileno())
    mode = ctypes.c_uint32()
    console = ctypes.windll.kernel32
    if not console.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    if not mode.value & 0x0004:
        if not console.SetConsoleMode(handle, mode.value | 0x0004):
            return False
        atexit.register(console.SetConsoleMode, handle, mode.value)
    return True


def terminal_size(stream):
    """Return the columns and lines, but not what COLUMNS and LINES claim."""
    size = os.get_terminal_size(stream.fileno())
    return size.columns, size.lines


def in_front(stream):
    """Return whether this program has the terminal, and is not in the background."""
    if os.name == "nt":
        return True
    return os.tcgetpgrp(stream.fileno()) == os.getpgrp()


def can_draw(stream, text=""):
    """Return whether changing lines with this text can be shown."""
    try:
        text.encode(stream.encoding or "ascii")
        return (
            DRAWS
            and stream.isatty()
            and in_front(stream)
            and understands_colors(stream)
        )
    except (AttributeError, OSError, ValueError, LookupError, ImportError):
        return False


@dataclass(frozen=True)
class Timed:
    lines: list | None
    until: float  # In the same elapsed seconds passed to the frame.


class Live:
    """Show the lines of `frame(seconds, columns, lines)`.

    While it returns None, for example in a small window, the text `plain` is shown once
    instead. One thread does this until the end, so nothing is ever handed over, and what
    it shows is always the latest. The rest of the program never waits for it.
    """

    def __init__(self, stream, frame, plain=""):
        self.stream = stream
        self.lock = threading.Lock()  # Guards the next three.
        self.waiting, self.lost = deque(), 0
        self.ended = self.stuck = False
        # The latest. The thread always reads it again.
        self.view = frame, plain, None, None
        self.lines, self.size = [], None
        self.failed = self.paused = self.resumed = False
        self.drawing = False  # Whether the lines are shown now, and not the text.
        self.on_drawing = None
        self.wake, self.closing = threading.Event(), threading.Event()
        self.undo = []
        self.thread = threading.Thread(target=self.run, name="terminal", daemon=True)

    # What the rest of the program uses in place of the terminal.

    encoding = property(lambda self: self.stream.encoding)
    errors = property(lambda self: self.stream.errors)

    def isatty(self):
        return True

    def fileno(self):
        return self.stream.fileno()

    def flush(self):
        pass

    def write(self, text):
        with self.lock:
            if not self.ended:
                if len(self.waiting) < MAX_WAITING:
                    self.waiting.append(text)
                else:
                    self.lost += 1
                self.wake.set()
                return len(text)
        if self.stuck:
            return len(text)  # The terminal takes nothing any more.
        written = self.stream.write(text)
        self.stream.flush()
        return written

    # Only the main thread uses these. None of them waits for the terminal, but close().

    def start(self):
        """Take over the terminal. After an error, everything is as it was before."""
        try:
            self.stream.flush()
            for handler in logging.getLogger().handlers:
                stream = getattr(handler, "stream", None)
                if stream in (sys.stdout, sys.stderr) and self.is_terminal(stream):
                    self.take(handler, "stream")
            for name in ("stdout", "stderr"):
                if self.is_terminal(getattr(sys, name)):
                    self.take(sys, name)
            atexit.register(self.close)
            self.thread.start()
        except BaseException:
            self.ended = True
            self.release()
            atexit.unregister(self.close)
            raise
        return self

    def take(self, owner, name):
        self.undo.append(partial(setattr, owner, name, getattr(owner, name)))
        setattr(owner, name, self)

    @staticmethod
    def is_terminal(stream):
        return stream is not None and stream.isatty()

    def show(self, frame, plain, *, seconds=None, then=None):
        """After the time limit, print the plain text and go to the next view, if any."""
        self.view = frame, plain, seconds, then
        self.wake.set()

    def close(self):
        """Remove the drawing, and give the terminal back."""
        self.closing.set()
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join(2)
        with self.lock:
            # Nothing may use a terminal that still takes nothing, or the program could
            # not end. This object stays in its place then, and drops the output.
            self.stuck = self.thread.is_alive()
            self.ended = True
        if not self.stuck:
            self.release()
        atexit.unregister(self.close)

    def release(self):
        while self.undo:
            self.undo.pop()()

    # Everything below runs in the thread.

    def set_drawing(self, frame, shown):
        self.drawing = shown
        callback = getattr(frame, "drawing", None) if shown else None
        if callback != self.on_drawing:
            if self.on_drawing is not None:
                self.on_drawing(False)
            self.on_drawing = callback
            if callback is not None:
                callback(True)

    def reset_frame(self):
        self.cached, self.watched = None, None
        self.due, self.failed = 0, False

    def run(self):
        view, previous, text, plain = None, None, "", ""
        try:
            # With stty tostop, output from the background would stop the whole Bot.
            if hasattr(signal, "SIGTTOU"):
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
            while True:
                self.wake.clear()
                request = self.view
                if request is not previous:
                    view = previous = request
                    began, told = time.monotonic(), False
                    self.reset_frame()
                frame, plain, limit, following = view
                closing = self.closing.is_set()
                seconds = time.monotonic() - began
                over = limit is not None and (closing or seconds >= limit)
                shown = not over and self.draw(frame, seconds)
                self.set_drawing(frame, shown)
                if not shown and limit is not None:
                    text = "" if told else plain
                    if following is None:
                        break
                    self.output(text, [])
                    text = ""
                    view = (*following, None, None)
                    began, told = time.monotonic(), False
                    self.reset_frame()
                    continue
                if not shown:
                    self.output("" if told else plain, [])
                    told = True
                if closing:
                    break
                deadline = self.due if limit is None else min(self.due, limit)
                delay = max(0, min(POLL, began + deadline - time.monotonic()))
                # A long wait means that the program was stopped, for example with
                # Ctrl+Z. While the computer sleeps, only the other clock may go on. The
                # lines are still where they were then, also with a slow terminal.
                begin, wall, late = time.monotonic(), time.time(), delay + 3 * FRAME
                self.wake.wait(delay)
                self.paused = time.monotonic() - begin > late
                self.resumed = self.paused or time.time() - wall > late
        except (OSError, ValueError):
            pass  # The terminal is gone.
        except Exception as error:
            text = f"Could not draw ({type(error).__name__})\n{plain}"
        finally:
            with suppress(Exception):
                self.set_drawing(None, False)
                self.output(text, [])
            with self.lock:
                self.ended = True
            self.release()
            with suppress(Exception):
                self.output("", [])

    def draw(self, frame, seconds):
        if self.failed:
            self.due = seconds + POLL
            return False
        try:
            if not in_front(self.stream):
                self.lines = []  # The shell has the place where they were.
                self.reset_frame()
                self.due = seconds + POLL
                return False
            size = terminal_size(self.stream)
            if self.paused and self.lines:
                self.lines = []  # Other text can be here now.
                self.output("\n", [])
            if self.resumed:
                if (resume := getattr(frame, "resume", None)) is not None:
                    resume()
            if size != self.size and self.lines:
                self.output("", [])  # The terminal may have wrapped the lines.
            watch = getattr(frame, "watch", None)
            key = watch() if watch is not None else None
            if (
                size != self.size
                or key != self.watched
                or seconds >= self.due
                or self.resumed
            ):
                drawn = frame(seconds, *size)
                if isinstance(drawn, Timed):
                    self.cached, self.due = drawn.lines, drawn.until
                else:
                    self.cached, self.due = drawn, seconds + FRAME
                self.size, self.watched = size, key
            if self.cached is None:
                return False
            if self.cached is not self.lines or self.waiting:
                self.output("", self.cached)
            return True
        except OSError:
            if not self.stream.isatty():
                raise
        except Exception as error:
            self.write(f"Could not draw ({type(error).__name__})\n")
            self.failed = True
        self.due = seconds + POLL
        return False

    def output(self, text, lines):
        """Print what waits, then the text, then change the drawing to these lines."""
        with self.lock:
            printed = "".join(self.waiting)
            self.waiting.clear()
            if self.lost:
                printed += f"({self.lost} messages were not shown)\n"
                self.lost = 0
            printed += text
            if printed and not printed.endswith("\n") and lines:
                printed, newline, rest = printed.rpartition("\n")
                printed += newline
                self.waiting.appendleft(rest)
        up = f"\033[{len(self.lines) - 1}A" if len(self.lines) > 1 else ""
        if printed or len(lines) != len(self.lines):
            start = f"\r{up}\033[J{printed}" if self.lines else printed
            before = [None] * len(lines)
        else:
            start, before = f"\r{up}", self.lines
        if lines and lines != before:
            try:
                changed = "\r\n".join(
                    "" if old == new else redraw(old, new)
                    for old, new in zip(before, lines)
                )
            except Exception:
                with self.lock:
                    self.waiting.appendleft(printed)  # The caller prints it later.
                raise
            # The first and last sequences keep a terminal from showing half of it. The
            # cursor stays visible, so there is nothing to restore, however this ends.
            self.send(f"\033[?2026h{start}{changed}\033[?2026l")
        elif not lines and (self.lines or printed):
            self.send(f"{start}{RESET}")
        self.lines = lines

    def send(self, data):
        """Write past the buffer of the stream, which would keep its lock meanwhile."""
        if os.name == "nt":
            self.stream.write(data)
            self.stream.flush()
            return
        data = data.encode(self.stream.encoding or "ascii", "replace")
        while data:
            try:
                data = data[os.write(self.stream.fileno(), data) :]
            except OSError:  # For example, another program changed it, and it is full.
                if not self.stream.isatty():
                    raise  # The terminal is gone.
                if self.closing.is_set():
                    return
                time.sleep(FRAME)
