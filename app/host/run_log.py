"""Keep a private copy of logs sent to the terminal."""

import logging
import os
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler


class PrivateFile(RotatingFileHandler):
    drawing = False

    def _open(self):
        if os.name != "nt":
            with suppress(FileNotFoundError):
                os.chmod(self.baseFilename, 0o600)
        return open(
            self.baseFilename,
            self.mode,
            encoding=self.encoding,
            errors=self.errors,
            opener=lambda path, flags: os.open(path, flags, 0o600),
        )

    def handleError(self, record):
        pass  # A failed write must never print the record or interrupt the Bot.

    def terminal_record(self, record):
        return not self.drawing or record.levelno >= logging.WARNING


@contextmanager
def run_log(path):
    root = logging.getLogger()
    console = [
        handler
        for handler in root.handlers
        if getattr(getattr(handler, "stream", None), "isatty", lambda: False)()
    ]
    if not console:
        yield
        return
    file = PrivateFile(
        path,
        maxBytes=5 * 1024 * 1024,
        backupCount=1,
        delay=True,
        encoding="utf-8",
        errors="backslashreplace",
    )
    file.setFormatter(console[0].formatter)
    root.addHandler(file)
    for handler in console:
        handler.addFilter(file.terminal_record)
    try:
        yield
    finally:
        root.removeHandler(file)
        for handler in console:
            handler.removeFilter(file.terminal_record)
        with suppress(OSError):
            file.close()


def drawing(shown):
    for handler in logging.getLogger().handlers:
        if isinstance(handler, PrivateFile):
            handler.drawing = shown
