"""Draw changing lines in a terminal's alternate screen.

One thread writes everything. The rest of the program only leaves text for it, so a
terminal that stops taking output, for example after Ctrl+S, never holds up the Bot.
"""

import atexit
import io
import logging
import os
import re
import select
import signal
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from itertools import islice
from queue import Empty, SimpleQueue
from unicodedata import category, east_asian_width, normalize

FRAME = 0.125
POLL = 0.2
WINDOWS = os.name == "nt"
VT_OUTPUT = 0x0001 | 0x0004
VT_INPUT = 0x0200
# Without line input, Ctrl+S cannot stop the output of a console either.
KEY_INPUT_OFF = VT_INPUT | 0x0004 | 0x0002
WRITE_FAILURES = 5  # Rounds of three tries before the text version takes over.
_windows_text = False
MAX_WAITING = 2000  # Pieces of output that wait for a stopped terminal.
RESET = "\033[0m"
SYNC, UNSYNC = "\033[?2026h", "\033[?2026l"
ENTER, LEAVE = "\033[?1049h\033[?25l", "\033[?1049l\033[?25h"
CLEAR = "\033[2J"
CONTROL = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI, including colors and cursor moves
    r"|(?:\x1b\]|\x9d)[\s\S]*?(?:\x07|\x1b\\|\x9c)"  # OSC, including hyperlinks
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[\s\S]*?(?:\x1b\\|\x9c)"
    r"|\x1b[ -/]*[0-~]"
)
SINGLE_COLUMN = re.compile(r"[\x00-\x7f\u2500-\u259f]*")
JOINER = "\u200d"
ELLIPSIS = "…"


def emoji_format(char):
    """Return whether a format character can be part of an emoji."""
    return char == JOINER or "\U000e0020" <= char <= "\U000e007f"


def regional_indicator(char):
    return "🇦" <= char <= "🇿"


def clusters(text):
    """Group accents, variation selectors, emoji modifiers, flags and joined emoji."""
    group = ""
    for char in text:
        kind = category(char)
        if not group or (
            kind.startswith("M")
            or emoji_format(char)
            or "🏻" <= char <= "🏿"
            or (
                group.endswith(JOINER)
                and category(group[0]).startswith("S")
                and kind.startswith("S")
            )
            or (
                len(group) == 1
                and regional_indicator(group)
                and regional_indicator(char)
            )
        ):
            group += char
        else:
            yield group
            group = char
    if group:
        yield group


def group_width(group):
    """Return the column count of one nonempty cluster."""
    base = group[0]
    if category(base).startswith("M") or emoji_format(base):
        return 0
    if (
        east_asian_width(base) in "WF"
        or "\ufe0f" in group
        or "\u20e3" in group
        or (
            len(group) >= 2
            and regional_indicator(base)
            and regional_indicator(group[1])
        )
        or JOINER in group.rstrip(JOINER)
    ):
        return 2
    return 1


def width(text):
    """Return how many columns a text uses."""
    if text.isascii() and "\x1b" not in text:
        return len(text)
    text = CONTROL.sub("", text)
    if SINGLE_COLUMN.fullmatch(text):
        return len(text)
    return sum(map(group_width, clusters(text)))


def fitting_groups(groups, columns):
    """Count how many consecutive clusters fit, in iteration order."""
    count = 0
    for count, group in enumerate(groups, 1):
        columns -= group_width(group)
        if columns < 0:
            return count - 1
    return count


def line_end(groups, start, columns, *, words=False, literal=False, closing=()):
    """Return where the line from `start` ends and where the next one starts."""
    total = len(groups)
    end = start + fitting_groups((groups[n] for n in range(start, total)), columns)
    if end == total:
        return end, end
    if end == start:
        return start, start + 1  # Not even one cluster fits.
    if literal:
        return end, end
    if words or (
        words is None and groups[end - 1][-1].isascii() and groups[end][0].isascii()
    ):
        end = next((n for n in range(end, start, -1) if groups[n] == " "), end)

    def skip(number):
        while number < total and groups[number].isspace():
            number += 1
        return number

    following = skip(end)
    while (
        end > start + 1
        and (groups[following][0] if following < total else "") in closing
    ):
        end -= 1
        following = following if groups[end].isspace() else end
    while end > start and groups[end - 1].isspace():
        end -= 1
    return end, following


def split_line(text, columns, **options):
    """Split plain text without control codes at a cluster boundary.

    `words` None keeps only ASCII words together.
    """
    groups = list(clusters(text))
    end, following = line_end(groups, 0, columns, **options)
    return "".join(groups[:end]), "".join(groups[following:])


def shorten(text, columns, *, words=False):
    """Add an ellipsis when text is too wide, cutting only between clusters."""
    if columns <= 0:
        return ""
    if width(text) <= columns:
        return text
    line, _ = split_line(CONTROL.sub("", text), columns - 1, words=words)
    return line + ELLIPSIS


def display_name(text):
    """Clean a Telegram name for terminal display. An empty result is allowed."""
    text = "".join(
        char
        for char in CONTROL.sub("", text)
        if emoji_format(char) or category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
    )
    text = "".join(
        group.rstrip(JOINER) for group in clusters(text) if group_width(group)
    )
    return normalize("NFC", text.strip())


def wrapped(text, columns, **options):
    if not text:
        yield ""
    groups, start = list(clusters(text)), 0
    while start < len(groups):
        end, following = line_end(groups, start, columns, **options)
        if end > start:
            yield "".join(groups[start:end])
        start = following


def text_page(items, columns, rows):
    """Wrap messages in priority order and keep the rows that fit."""
    if columns < 1 or rows < 1:
        return []
    lines = (
        line for text in items if text for line in wrapped(text, columns, words=None)
    )
    return list(islice(lines, rows)) or [""]


def pad(text, columns):
    return text + " " * (columns - width(text))


def parts(line):
    return [(1, line)] if isinstance(line, str) else line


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
        if WINDOWS and not isinstance(sys.stdout, Live):
            encoding = getattr(sys.stdout, "encoding", None)
            if encoding:
                # The text fallback may have a stricter codec than the raw console.
                with suppress(LookupError):
                    text = text.encode(encoding, "backslashreplace").decode(encoding)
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


def draws():
    if os.environ.get("TELECHANT_TEXT") == "1":
        return False
    if not WINDOWS:
        return True
    if _windows_text or not os.environ.get("WT_SESSION"):
        return False
    try:
        return console_window_class() == "PseudoConsoleWindow"
    except Exception:
        return False


def console_window_class():
    import ctypes
    from ctypes import wintypes

    window = ctypes.windll.kernel32.GetConsoleWindow
    window.argtypes = ()
    window.restype = wintypes.HWND
    handle = window()
    if not handle:
        return None

    name = ctypes.windll.user32.GetClassNameW
    name.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    name.restype = ctypes.c_int
    buffer = ctypes.create_unicode_buffer(256)
    count = name(handle, buffer, len(buffer))
    return buffer.value if 0 < count < len(buffer) - 1 else None


def windows_fallback(error):
    global _windows_text
    _windows_text = True
    say(f"Could not draw ({type(error).__name__})\n")


def console_mode(stream):
    from app.host.windows_console import console_mode

    return console_mode(stream)


def change_console_mode(stream, *, enable=0, disable=0):
    if WINDOWS and enable & VT_OUTPUT and isinstance(stream, Live):
        raise OSError("The previous drawing still owns the console output mode")
    console, handle, before = console_mode(stream)
    after = (before | enable) & ~disable
    if before == after:
        return None
    if not console.SetConsoleMode(handle, after):
        raise OSError("SetConsoleMode")

    def restore():
        for attempt in range(3):
            with suppress(Exception):
                if console.SetConsoleMode(handle, before):
                    return
            if attempt < 2:
                time.sleep(0.03)
        logging.warning("Could not restore the console mode")

    return restore


def understands_colors(stream):
    """Return whether a terminal reads control sequences."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if WINDOWS:
        return console_mode(stream)[2] & VT_OUTPUT == VT_OUTPUT
    return bool(os.environ.get("TERM"))


def terminal_size(stream):
    """Return the columns and lines, but not what COLUMNS and LINES claim."""
    size = os.get_terminal_size(stream.fileno())
    return size.columns, size.lines


def in_front(stream):
    """Return whether this program has the terminal, and is not in the background."""
    if WINDOWS:
        return True
    return os.tcgetpgrp(stream.fileno()) == os.getpgrp()


def has_other_screen():
    """Return whether drawings can stay away from what the terminal showed before."""
    if WINDOWS:
        return True
    if os.environ.get("TMUX") and not os.environ.get("STY"):
        return True  # Whatever name it has for its terminal.
    # GNU Screen ignores it unless its settings turn it on.
    if os.environ.get("STY") or os.environ.get("TERM", "").startswith("screen"):
        return False
    try:
        import curses

        curses.setupterm()
        return curses.tigetstr("smcup") is not None
    except Exception:
        return True  # An unknown terminal is most likely a new one.


def release_output(fd):
    """Let a terminal write again after Ctrl+S."""
    if WINDOWS:
        return
    import termios

    # In the background, this would otherwise stop the whole program.
    held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        termios.tcflow(fd, termios.TCOON)
        settings = termios.tcgetattr(fd)
        if sys.platform == "linux" and settings[0] & termios.IXON:
            # There, only turning Ctrl+S off ends its effect.
            changed = [settings[0] & ~termios.IXON, *settings[1:]]
            termios.tcsetattr(fd, termios.TCSANOW, changed)
            termios.tcsetattr(fd, termios.TCSANOW, settings)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)


def windows_raw(stream):
    try:
        raw = stream.buffer.raw
    except Exception as error:
        raise OSError("Console has no raw output stream") from error
    if not callable(getattr(raw, "write", None)):
        raise OSError("Console has no raw output stream")
    console = getattr(io, "_WindowsConsoleIO", None)
    if (console is None and os.name == "nt") or (
        console is not None and not isinstance(raw, console)
    ):
        raise OSError("Console output is not Unicode")
    return raw


def can_draw(stream, text=""):
    """Return whether changing lines with this text can be shown."""
    try:
        if WINDOWS:
            if not draws() or not stream.isatty():
                return False
            windows_raw(stream)
            return not (os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb")
        text.encode(stream.encoding or "ascii")
        return (
            draws()
            and stream.isatty()
            and in_front(stream)
            and understands_colors(stream)
            and has_other_screen()
        )
    except (AttributeError, OSError, ValueError, LookupError, ImportError):
        return False


@dataclass(frozen=True)
class Timed:
    lines: list | None
    until: float  # In the same elapsed seconds passed to the frame.


class Wake:
    def __init__(self):
        # A signal can interrupt Event.set() and leave its lock held.
        self.queue = SimpleQueue()

    def set(self):
        if self.queue.empty():
            self.queue.put(None)

    def clear(self):
        with suppress(Empty):
            while True:
                self.queue.get_nowait()

    def wait(self, timeout):
        try:
            self.queue.get(timeout=timeout)
        except Empty:
            return False
        self.set()
        return True


class WindowsWriteError(OSError):
    """The console may accept output again on the next poll."""


class Live:
    """Show the lines of `frame(seconds, columns, lines)`.

    While it returns None, for example in a small window, the text `plain` is shown once
    instead. One thread does this until the end, so nothing is ever handed over, and what
    it shows is always the latest. The rest of the program never waits for it.
    """

    def __init__(self, stream, frame, plain="", *, keyboard=None):
        self.stream = stream
        self.keyboard = keyboard
        self.lock = threading.Lock()  # Guards the next three.
        self.waiting, self.lost = deque(), 0
        self.ended = self.stuck = False
        # The latest. The thread always reads it again.
        self.view = frame, plain, None, None
        self.lines, self.size = [], None
        self.failed = self.resumed = self.alternate = self.partial = False
        self.drawing = False  # Whether the lines are shown now, and not the text.
        self.on_drawing = None
        self.wake, self.closing = Wake(), False
        self.suspending, self.suspended = False, threading.Event()
        self.stop_handler = None
        self.quits = False
        self.fd = None
        self.undo = []
        self.restore_mode = deque()
        self.pending_bytes = b""
        self.raw = None
        self.write_failures = 0
        self.cancelled_write = False
        self.page_handles_fallback = False
        self.text_only = False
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
                if WINDOWS or len(self.waiting) < MAX_WAITING:
                    self.waiting.append(text)
                    if WINDOWS and self.stuck:
                        # Keep the newest page and bound the queue until output resumes.
                        while len(self.waiting) > MAX_WAITING:
                            self.waiting.popleft()
                            self.lost += 1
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
            if WINDOWS:
                self.raw = windows_raw(self.stream)
                self.stream.flush()
                restore = change_console_mode(self.stream, enable=VT_OUTPUT)
                if restore is not None:
                    self.restore_mode.append(restore)
                    atexit.register(self.restore_console)
                terminal_size(self.stream)
                if self.keyboard is not None:
                    self.keyboard.prepare(self.accepts_keys)
            else:
                self.stream.flush()
                # Use a separate descriptor so a slow terminal never changes how the
                # shell or other users of stdout write.
                try:
                    self.fd = os.open(
                        os.ttyname(self.fileno()),
                        os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK,
                    )
                except OSError:  # For example, the terminal belongs to another user.
                    self.fd = os.dup(self.fileno())
                if threading.current_thread() is threading.main_thread():
                    previous = signal.getsignal(signal.SIGTSTP)
                    if previous != signal.SIG_IGN:
                        self.stop_handler = signal.signal(signal.SIGTSTP, self.suspend)
                    if signal.getsignal(signal.SIGQUIT) == signal.SIG_DFL:
                        signal.signal(signal.SIGQUIT, self.quit)
                        self.quits = True
            for handler in logging.getLogger().handlers:
                stream = getattr(handler, "stream", None)
                if stream in (sys.stdout, sys.stderr) and self.is_terminal(stream):
                    self.take(handler, "stream")
            for name in ("stdout", "stderr"):
                if self.is_terminal(getattr(sys, name)):
                    self.take(sys, name)
            atexit.register(self.close)
            self.thread.start()
        except BaseException as error:
            self.ended = True
            self.release()
            self.restore_handler()
            if self.fd is not None:
                os.close(self.fd)
            atexit.unregister(self.close)
            if WINDOWS:
                self.stop_keys()
                self.restore_console()
                if isinstance(error, Exception):
                    windows_fallback(
                        error.__cause__
                        if isinstance(error, WindowsWriteError)
                        else error
                    )
                    return None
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

    def resume_output(self):
        """Undo Ctrl+S. The thread can wait in a write that only this ends."""
        if WINDOWS:
            return
        with suppress(Exception):
            if in_front(self.stream):  # The shell has the terminal otherwise.
                release_output(self.fileno())

    def close(self):
        """Remove the drawing, and give the terminal back."""
        self.closing = True
        self.stop_keys()
        self.resume_output()
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join(2)
            if WINDOWS and self.thread.is_alive():
                self.cancelled_write = True
                if os.name == "nt":
                    with suppress(Exception):
                        from app.host.windows_console import cancel_console_write

                        cancel_console_write(self.thread.native_id)
                    self.thread.join(0.4)
        with self.lock:
            # Keep the proxy installed while the writer still owns a stopped terminal.
            alive = self.thread.is_alive()
            self.stuck = alive and (not WINDOWS or not self.ended)
            if not WINDOWS or not self.stuck:
                self.ended = True
        if not alive:
            self.release()
        self.restore_handler()
        atexit.unregister(self.close)

    def stop_keys(self):
        if self.keyboard is not None:
            self.keyboard.restore(close=True)

    def restore_console(self):
        # Claim restoration once, even if shutdown interrupts the terminal writer.
        try:
            restore = self.restore_mode.popleft()
        except IndexError:
            return
        atexit.unregister(self.restore_console)
        with suppress(Exception):
            restore()

    def restore_handler(self):
        if threading.current_thread() is not threading.main_thread():
            return
        if self.stop_handler is not None:
            signal.signal(signal.SIGTSTP, self.stop_handler)
            self.stop_handler = None
        if self.quits:
            signal.signal(signal.SIGQUIT, signal.SIG_DFL)
            self.quits = False

    def quit(self, number, _frame):
        """Ctrl+\\ ends the program at once, but not before the terminal is as it was."""
        self.close()
        os.kill(os.getpid(), number)

    def suspend(self, number, frame):
        if WINDOWS or self.suspending or not in_front(self.stream):
            return
        self.suspending = True
        try:
            if self.keyboard is not None:
                self.keyboard.restore()
            if not self.ended:
                self.resume_output()
                self.suspended.wait(1.5)
            if callable(self.stop_handler):
                self.stop_handler(number, frame)
            else:
                os.kill(os.getpid(), signal.SIGSTOP)
        finally:
            self.resumed = True
            self.suspending = False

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

    def accepts_keys(self):
        return not self.closing and not self.suspending

    def reset_frame(self):
        self.cached, self.watched = None, None
        self.due, self.failed = 0, False

    def pause(self):
        if self.keyboard is not None:
            self.keyboard.restore()
        self.leave()
        self.suspended.set()
        while self.suspending and not self.closing:
            self.wake.wait(POLL)
            self.wake.clear()
        self.suspended.clear()

    def run(self):
        view, previous, text, plain = None, None, "", ""
        told = False
        try:
            # With stty tostop, output from the background would stop the whole Bot.
            if not WINDOWS and hasattr(signal, "SIGTTOU"):
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
            while True:
                self.wake.clear()
                if self.suspending and not self.closing:
                    self.pause()
                    continue
                request = self.view
                if request is not previous:
                    view = previous = request
                    began, told = time.monotonic(), False
                    self.reset_frame()
                frame, plain, limit, following = view
                closing = self.closing
                if closing and limit is None and (WINDOWS or not self.alternate):
                    break
                seconds = time.monotonic() - began
                over = limit is not None and (closing or seconds >= limit)
                shown = not over and self.draw(frame, seconds)
                if self.keyboard is not None:
                    enter = getattr(frame, "enter", None)
                    if not shown or (enter is None and not WINDOWS):
                        self.keyboard.restore()
                    elif (
                        (
                            self.poll_keys()
                            if WINDOWS
                            else self.keyboard.poll(self.accepts_keys)
                        )
                        and enter is not None
                        and self.view is request
                        and self.accepts_keys()
                        and enter()
                    ):
                        self.keyboard.restore()
                        shown = False
                    if WINDOWS and self.text_only:
                        self.keyboard.restore()
                        shown = False
                self.set_drawing(frame, shown)
                if not shown and limit is not None:
                    text = "" if told else plain
                    if following is None:
                        break
                    if WINDOWS:
                        self.output_plain(text)
                    else:
                        self.output(text, [])
                    text = ""
                    view = (*following, None, None)
                    began, told = time.monotonic(), False
                    self.reset_frame()
                    continue
                if not shown:
                    if WINDOWS:
                        text_only = self.text_only and self.page_handles_fallback
                        self.output_plain("" if told or text_only else plain)
                    else:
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
                self.resumed = False
                self.wake.wait(delay)
                self.resumed |= (
                    time.monotonic() - begin > late or time.time() - wall > late
                )
        except (OSError, ValueError) as error:
            if WINDOWS:
                self.fail_drawing(error)
                text = "" if told or self.page_handles_fallback else plain
        except Exception as error:
            if WINDOWS:
                self.fail_drawing(error)
                text = "" if told or self.page_handles_fallback else plain
            else:
                text = f"Could not draw ({type(error).__name__})\n{plain}"
        finally:
            self.stop_keys()
            with suppress(Exception):
                self.leave()
            with suppress(Exception):
                self.set_drawing(None, False)
                self.output(text, [])
            if WINDOWS:
                # Check the queue and hand off under the same lock as write(), so a
                # page arriving during the last raw write still reaches this writer.
                while True:
                    with suppress(Exception):
                        self.output("", [])
                    with self.lock:
                        if not self.waiting:
                            self.ended = True
                            self.stuck = False
                            break
                # Keep stdout in our care until a new page can set its own mode.
                self.restore_console()
                self.release()
            else:
                with self.lock:
                    self.ended = True
                self.release()
                with suppress(Exception):
                    self.output("", [])
                os.close(self.fd)
            self.suspended.set()

    def fail_drawing(self, error):
        self.text_only = True
        windows_fallback(error)

    def poll_keys(self):
        try:
            return self.keyboard.poll(self.accepts_keys)
        except Exception as error:
            if not WINDOWS:
                raise
            self.fail_drawing(error)
            return False

    def output_plain(self, text):
        with suppress(WindowsWriteError):
            self.output(text, [])
        if self.text_only and not self.alternate:
            self.restore_console()

    def draw(self, frame, seconds):
        if WINDOWS and _windows_text:
            self.text_only = True
        if self.failed or (WINDOWS and self.text_only):
            self.due = seconds + POLL
            return False
        try:
            if not in_front(self.stream):
                self.reset_frame()
                self.due = seconds + POLL
                return False
            size = terminal_size(self.stream)
            if self.resumed:
                if (resume := getattr(frame, "resume", None)) is not None:
                    resume()
            resized = size != self.size
            watch = getattr(frame, "watch", None)
            key = watch() if watch is not None else None
            if resized or key != self.watched or seconds >= self.due or self.resumed:
                drawn = frame(seconds, *size)
                if isinstance(drawn, Timed):
                    self.cached, self.due = drawn.lines, drawn.until
                else:
                    self.cached, self.due = drawn, seconds + FRAME
                self.size, self.watched = size, key
            if self.cached is None:
                return False
            if (
                resized
                or self.cached is not self.lines
                or self.waiting
                or (WINDOWS and self.pending_bytes)
            ):
                if self.keyboard is not None and hasattr(frame, "enter"):
                    self.keyboard.prepare(self.accepts_keys)
                self.output("", self.cached, clear=resized)
                self.write_failures = 0
            return bool(self.cached) and not (WINDOWS and self.text_only)
        except OSError as error:
            if WINDOWS:
                self.write_failures += 1
                if (
                    isinstance(error, WindowsWriteError)
                    and self.drawing
                    and self.write_failures < WRITE_FAILURES
                ):
                    self.due = seconds + POLL
                    return bool(self.cached)
                self.fail_drawing(
                    error.__cause__ if isinstance(error, WindowsWriteError) else error
                )
            elif not self.stream.isatty():
                raise
        except Exception as error:
            if WINDOWS:
                self.fail_drawing(error)
            else:
                self.write(f"Could not draw ({type(error).__name__})\n")
                self.failed = True
        self.due = seconds + POLL
        return False

    def leave(self):
        if self.alternate:
            self.send(("\x18" if self.partial else SYNC) + RESET + LEAVE + UNSYNC)
            self.alternate = self.partial = False
        self.lines = []

    def output(self, text, lines, *, clear=False):
        """Print what waits, then the text, then change the drawing to these lines."""
        # A signal handler can be waiting for us while interrupting a write().
        while not self.lock.acquire(timeout=FRAME):
            if self.closing:
                self.leave()
                return
            if self.suspending:
                self.pause()
        try:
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
        finally:
            self.lock.release()
        if WINDOWS:
            self.pending_bytes += self.windows_bytes(printed)
            if not lines or self.partial or self.pending_bytes:
                self.leave()
                self.send_windows(self.pending_bytes, retain=True)
            printed = ""
        if self.partial:
            self.leave()
        if not lines:
            self.leave()
            if printed:
                self.send(printed)
            return
        start = ""
        before = self.lines
        if printed or not self.alternate:
            start = (LEAVE if self.alternate else "") + printed + ENTER
            clear = True
        if clear or len(lines) != len(before):
            start += CLEAR
            before = [None] * len(lines)
        try:
            changed = "".join(
                f"\033[{row};1H{redraw(old, new)}"
                for row, (old, new) in enumerate(zip(before, lines), 1)
                if old != new
            )
        except Exception:
            if not WINDOWS:
                with self.lock:
                    self.waiting.appendleft(printed)
            raise
        if start or changed:
            if WINDOWS and not self.alternate and _windows_text:
                # Keyboard input may have failed while this frame was being built.
                self.text_only = True
                return
            self.alternate = self.partial = True
            self.send(SYNC + start + changed + UNSYNC)
            self.partial = False
        self.lines = lines

    def send(self, data):
        """Write past the buffer of the stream, which would keep its lock meanwhile."""
        if WINDOWS:
            self.send_windows(self.windows_bytes(data))
            return
        data = data.encode(self.stream.encoding or "ascii", "replace")
        deadline = None
        while data:
            try:
                data = data[os.write(self.fd, data) :]
            except BlockingIOError:
                if self.closing or self.suspending:
                    if deadline is None:
                        # Ctrl+S can otherwise prevent even the restore sequence.
                        release_output(self.fd)
                        deadline = time.monotonic() + 0.4
                    elif time.monotonic() >= deadline:
                        raise
                select.select([], [self.fd], [], FRAME)

    def windows_bytes(self, text):
        # The console raw stream expects UTF-8, regardless of the active code page.
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        return text.encode("utf-8", "backslashreplace")

    def send_windows(self, data, *, retain=False):
        """Advance only by bytes accepted by the raw stream."""
        failures = 0
        while data:
            error = None
            try:
                written = self.raw.write(data)
            except OSError as failure:
                written = getattr(failure, "characters_written", 0)
                error = failure
            if written:
                data = data[written:]
                if retain:
                    self.pending_bytes = data
                failures = 0
                continue
            failures += 1
            if self.cancelled_write or failures == 3:
                if error is None:
                    error = OSError("Console write made no progress")
                raise WindowsWriteError from error
            time.sleep(0.03)
