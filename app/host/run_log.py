"""Keep a private copy of logs sent to the terminal."""

import logging
import os
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler

from app.host.live import Live, can_draw
from app.storage.data_files import DATA

INSTALL_LOG = "install.log"
WARNING_SECONDS = 20


class PrivateFile(RotatingFileHandler):
    drawing = False
    warning = None  # When the latest one came, and its text.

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
        if record.levelno >= logging.WARNING:
            self.warning = time.monotonic(), " ".join(record.getMessage().split())
        return not self.drawing or record.levelno >= logging.WARNING


@contextmanager
def run_log(path):
    root = logging.getLogger()
    console = [
        handler
        for handler in root.handlers
        if getattr(getattr(handler, "stream", None), "isatty", lambda: False)()
    ]
    # Without a drawing, the terminal shows everything, or it already goes to a file.
    if not console or not can_draw(sys.stdout):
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
    except Exception as error:  # Its text can contain the token.
        location = traceback.extract_tb(error.__traceback__)[-1]
        logging.error(
            "Unhandled %s at %s:%s (%s)",
            type(error).__name__,
            os.path.basename(location.filename),
            location.lineno,
            location.name,
        )
        raise
    finally:
        root.removeHandler(file)
        for handler in console:
            handler.removeFilter(file.terminal_record)
        with suppress(OSError):
            file.close()


def recent_warning():
    """Return the end of the time to show the latest warning, and its text."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, PrivateFile) and handler.warning is not None:
            came, text = handler.warning
            if time.monotonic() < came + WARNING_SECONDS:
                return came + WARNING_SECONDS, text
    return None


def drawing(shown):
    for handler in logging.getLogger().handlers:
        if isinstance(handler, PrivateFile):
            handler.drawing = shown


@contextmanager
def installer_output(folder=DATA):
    """Return where an installer writes. On the terminal it would break the drawing."""
    if not isinstance(sys.stdout, Live):
        yield {}
        return
    with open(
        folder / INSTALL_LOG,
        "wb",
        opener=lambda path, flags: os.open(path, flags, 0o600),
    ) as log:
        yield {"stdout": log, "stderr": subprocess.STDOUT}
