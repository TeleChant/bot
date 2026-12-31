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


def drop_windows_keys():
    import msvcrt

    while msvcrt.kbhit():
        msvcrt.getwch()


class EnterKey:
    def __init__(self, stream):
        self.stream = stream
        self.lock = RLock()
        self.settings = None
        self.closed = self.extended = False

    def prepare(self, active):
        """Disable echo before the page becomes visible."""
        with self.lock:
            if self.closed or not active():
                return False
            if live.WINDOWS:
                if self.settings is None:
                    restore = live.change_console_mode(
                        self.stream, disable=live.VT_INPUT
                    )
                    self.settings = (restore,)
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
        import msvcrt

        entered = False
        for _ in range(4096):
            if not msvcrt.kbhit():
                break
            key = msvcrt.getwch()
            if key == "\x03":
                _thread.interrupt_main()
                break
            if self.extended:
                self.extended = False
            elif key in ("\0", "\xe0"):
                self.extended = True
            else:
                entered |= key in ("\r", "\n")
        return entered

    def restore(self, *, close=False):
        with self.lock:
            self.closed |= close
            self._restore()

    def _restore(self):
        self.extended = False
        if self.settings is None:
            return
        if live.WINDOWS:
            (restore,), self.settings = self.settings, None
            with suppress(Exception):
                drop_windows_keys()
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
