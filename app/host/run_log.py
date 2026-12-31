"""Keep a private copy of logs sent to the terminal."""

import logging
import os
import stat
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler

from app.host.live import CONTROL, Live, can_draw
from app.storage.data_files import DATA

INSTALL_LOG = "install.log"
_install_folder = ContextVar("install_folder", default=None)
WARNING_SECONDS = 20
HOME = os.path.expanduser("~").rstrip("/")


def without_home(text):
    """Shorten the home folder, which names the user of this computer."""
    return text.replace(HOME, "~") if HOME else text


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

    def format(self, record):
        return without_home(super().format(record))

    def handleError(self, record):
        pass  # A failed write must never print the record or interrupt the Bot.

    def terminal_record(self, record):
        # A record can say that it must, or need not, appear on the drawing.
        notice = getattr(record, "notice", record.levelno >= logging.WARNING)
        return not self.drawing or notice or record.levelno >= logging.WARNING


class Warnings(logging.Handler):
    latest = None

    def emit(self, record):
        if getattr(record, "notice", record.levelno >= logging.WARNING):
            expires = time.monotonic() + WARNING_SECONDS
            text = without_home(" ".join(CONTROL.sub("", record.getMessage()).split()))
            text = "".join(char for char in text if char.isprintable())
            self.latest = (expires, text) if text else None


@contextmanager
def run_log(path):
    root = logging.getLogger()
    warnings = Warnings()
    root.addHandler(warnings)
    try:
        with terminal_log(path, root):
            yield
    finally:
        root.removeHandler(warnings)
        warnings.close()


@contextmanager
def terminal_log(path, root):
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
        if isinstance(handler, Warnings):
            warning = handler.latest
            if warning is not None and time.monotonic() < warning[0]:
                return warning
    return None


def drawing(shown):
    for handler in logging.getLogger().handlers:
        if isinstance(handler, PrivateFile):
            handler.drawing = shown


def rotate_install_log(folder):
    previous = folder / INSTALL_LOG
    try:
        if not stat.S_ISREG(previous.lstat().st_mode):
            return
        if os.name != "nt":
            previous.chmod(0o600)
        previous.replace(folder / "install.old.log")
    except OSError:
        pass


@contextmanager
def installation_log(folder):
    rotate_install_log(folder)
    token = _install_folder.set(folder)
    try:
        yield
    finally:
        _install_folder.reset(token)


@contextmanager
def installer_output(folder=None):
    """Return where an installer writes. On the terminal it would break the drawing."""
    current = _install_folder.get()
    folder = folder or current or DATA
    if current != folder:
        rotate_install_log(folder)
    if not isinstance(sys.stdout, Live):
        yield {}
        return
    try:
        log = open(
            folder / INSTALL_LOG,
            "ab" if current == folder else "wb",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        )
    except OSError as error:
        logging.warning("Could not write install.log (%s)", type(error).__name__)
        log = open(os.devnull, "wb")
    else:
        if os.name != "nt":
            with suppress(OSError):
                os.fchmod(log.fileno(), 0o600)
        logging.info(
            "Installation details: data/%s", INSTALL_LOG, extra={"notice": True}
        )
    with log:
        output = {"stdout": log}
        if isinstance(sys.stderr, Live):
            output["stderr"] = subprocess.STDOUT
        yield output
