"""Read Enter while a live page owns the terminal."""

import _thread
import os
import select
import signal
import sys
from contextlib import suppress
from threading import RLock

from app.host import live
from app.host.live import in_front


class WindowsKeys:
    """Read a batch of complete keys, using the CRT if console events fail."""

    def __init__(self, stream):
        self.high = ""
        self.console = None
        try:
            from app.host.windows_console import ConsoleInput

            self.console = ConsoleInput(stream)
        except Exception as error:
            live.windows_fallback(error)

    def units(self):
        if self.console is not None:
            try:
                return self.console.read()
            except Exception as error:
                self.console = None
                live.windows_fallback(error)
        import msvcrt

        keys = []
        arrows = {"H": "\033[A", "P": "\033[B", "K": "\033[D", "M": "\033[C"}
        for _ in range(4096):
            if not msvcrt.kbhit():
                break
            typed = msvcrt.getwch()
            if typed in ("\0", "\xe0"):
                typed = arrows.get(msvcrt.getwch(), "")
            if typed:
                keys.append(typed)
            if typed == "\x03":
                break
        return keys

    def read(self):
        keys = []
        for unit in self.units():
            if unit in ("\x11", "\x13"):
                continue
            if len(unit) == 1 and "\ud800" <= unit <= "\udbff":
                self.high = unit
                continue
            if self.high and len(unit) == 1 and "\udc00" <= unit <= "\udfff":
                unit = chr(
                    0x10000 + ((ord(self.high) - 0xD800) << 10) + ord(unit) - 0xDC00
                )
            self.high = ""
            keys.append(unit)
        return keys

    def drop(self):
        self.high = ""
        if self.console is not None:
            try:
                self.console.drop()
                return
            except Exception as error:
                self.console = None
                live.windows_fallback(error)
        import msvcrt

        while msvcrt.kbhit():
            if msvcrt.getwch() in ("\0", "\xe0"):
                msvcrt.getwch()


def drop_windows_keys(keys=None):
    (WindowsKeys(sys.stdin) if keys is None else keys).drop()


class EnterKey:
    def __init__(self, stream):
        self.stream = stream
        self.lock = RLock()
        self.settings = None
        self.closed = False
        self.keys = None

    def prepare(self, active):
        """Disable echo before the page becomes visible."""
        with self.lock:
            if self.closed or not active():
                return False
            if live.WINDOWS:
                if self.settings is None:
                    restore = live.change_console_mode(
                        self.stream, disable=live.KEY_INPUT_OFF
                    )
                    self.settings = (restore,)
                    self.keys = self.keys or WindowsKeys(self.stream)
                return True
            try:
                if self.stream.isatty() and in_front(self.stream):
                    return self._enable_posix()
            except (AttributeError, OSError, ValueError):
                pass
            self._restore()
            return False

    def _enable_posix(self):
        import termios

        if self.settings is None:
            fd = self.stream.fileno()
            try:
                before = termios.tcgetattr(fd)
                silent = [*before[:6], before[6].copy()]
                silent[0] &= ~termios.IXON
                silent[3] &= ~(
                    termios.ICANON | termios.ECHO | termios.ECHONL | termios.IEXTEN
                )
                silent[6][termios.VMIN] = silent[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, silent)
            except termios.error:
                return False
            self.settings = fd, before
        return True

    def poll(self, active):
        if not self.prepare(active):
            return False
        with self.lock:
            if self.closed or not active():
                return False
            if live.WINDOWS:
                return self._windows()
            try:
                return self._posix()
            except (OSError, ValueError):
                return False

    def _posix(self):
        fd = self.stream.fileno()
        # If the foreground group changes between the two checks, the read must
        # neither suspend the Bot nor wait for more input.
        held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTIN})
        try:
            if select.select([fd], [], [], 0)[0] and in_front(self.stream):
                typed = os.read(fd, 4096)
                return b"\r" in typed or b"\n" in typed
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, held)
        return False

    def _windows(self):
        entered = False
        for key in self.keys.read():
            if key == "\x03":
                _thread.interrupt_main()
                return False
            entered |= key in ("\r", "\n")
        return entered

    def restore(self, *, close=False):
        with self.lock:
            self.closed |= close
            self._restore()

    def _restore(self):
        if self.settings is None:
            return
        if live.WINDOWS:
            (restore,), self.settings = self.settings, None
            with suppress(Exception):
                drop_windows_keys(self.keys)
            if restore is not None:
                with suppress(Exception):
                    restore()
            return
        import termios

        fd, before = self.settings
        held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
        try:
            with suppress(OSError, termios.error):
                # Discard keys which arrived after the last read.
                termios.tcflush(fd, termios.TCIFLUSH)
            with suppress(OSError, termios.error):
                termios.tcsetattr(fd, termios.TCSANOW, before)
                if sys.platform == "darwin":
                    import fcntl

                    # Canonical input sets PENDIN even after a flush. The queue
                    # size query clears it, including on a disconnected PTY.
                    fcntl.ioctl(fd, termios.FIONREAD, bytes(4))
                self.settings = None
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, held)
