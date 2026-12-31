"""View a running Bot without starting or connecting to it."""

import os
import signal
import sys
from contextlib import ExitStack, suppress
from time import monotonic, sleep

from dotenv.parser import parse_stream

from app.host import live as terminal
from app.host.host_screen import NEEDED
from app.host.live import POLL, Live, can_draw, say
from app.host.status_file import FILE, read_status
from app.host.status_screen import StatusScreen
from app.paths import HOME
from app.setup.token_screen import keyboard, readable
from app.storage.data_files import DATA
from app.translations import system_language


def main():
    def close(*_):
        raise KeyboardInterrupt

    if "TELECHANT_TEXT" not in os.environ:
        with suppress(OSError, UnicodeError):
            with (HOME / ".env").open(encoding="utf-8") as settings:
                text = None
                for binding in parse_stream(settings):
                    if binding.key == "TELECHANT_TEXT":
                        text = binding.value
                if text == "1":
                    os.environ["TELECHANT_TEXT"] = "1"

    language = system_language()
    screen = StatusScreen(source=lambda: read_status(DATA / FILE, language))
    previous = printed = None
    try:
        with ExitStack() as stack:
            names = ("SIGINT", "SIGTERM")
            if not terminal.WINDOWS:
                names += ("SIGHUP", "SIGQUIT")
            for name in names:
                if (number := getattr(signal, name, None)) is not None:
                    stack.callback(signal.signal, number, signal.signal(number, close))
            read = stack.enter_context(keyboard())[0] if sys.stdin.isatty() else sleep
            live = None
            if can_draw(sys.stdout, NEEDED) and (
                not terminal.WINDOWS or sys.stdin.isatty()
            ):
                live = Live(sys.stdout, screen).start()
                if live is not None:
                    stack.callback(live.close)
            while (
                live is None
                or (terminal.WINDOWS and live.text_only)
                or live.thread.is_alive()
            ):
                if (live is None or (terminal.WINDOWS and live.text_only)) and (
                    view := screen.watch()
                ) != previous:
                    previous = view
                    line = " · ".join(
                        filter(None, (*screen.text(monotonic()), screen.running))
                    )
                    if line != printed:
                        say(readable(line, line) + "\n")
                        printed = line
                if "q" in (read(POLL) or ()):
                    break
    except (KeyboardInterrupt, OSError, SystemExit, ValueError):
        pass  # Interrupted or the terminal was closed.
