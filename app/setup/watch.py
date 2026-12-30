"""View a running Bot without starting or connecting to it."""

import signal
import sys
from contextlib import ExitStack
from time import monotonic, sleep

from app.host.host_screen import NEEDED
from app.host.live import POLL, Live, can_draw, say
from app.host.status_file import FILE, read_status
from app.host.status_screen import StatusScreen
from app.setup.token_screen import keyboard, readable
from app.storage.data_files import DATA
from app.translations import system_language


def main():
    def close(*_):
        raise KeyboardInterrupt

    language = system_language()
    screen = StatusScreen(source=lambda: read_status(DATA / FILE, language))
    previous = printed = None
    try:
        with ExitStack() as stack:
            for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"):
                if (number := getattr(signal, name, None)) is not None:
                    stack.callback(signal.signal, number, signal.signal(number, close))
            read = stack.enter_context(keyboard())[0] if sys.stdin.isatty() else sleep
            live = None
            if can_draw(sys.stdout, NEEDED):
                live = Live(sys.stdout, screen).start()
                stack.callback(live.close)
            while live is None or live.thread.is_alive():
                if live is None and (view := screen.watch()) != previous:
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
