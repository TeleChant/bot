"""The Bot's data folder and its format. The settings in .env stay outside."""

import os
import re
import stat
import tempfile

from app.paths import HOME, PROJECT
from app.storage.files import UNSUPPORTED, file_modes_unsupported
from app.translations import system_language, translate

DATA = HOME / "data"
DATA_FORMAT = 1  # Older updaters read this assignment here; keep it a literal.


class DataFolderError(RuntimeError):
    """The folder cannot be used. Nothing falls back to another place."""


def data_folder(root):
    return root / DATA.name


def check_data_format(data):
    path = data / "format.local"
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) != 1 or not re.fullmatch(r"[0-9]+", lines[0].strip()):
            raise ValueError
        if 0 < int(lines[0]) <= DATA_FORMAT:
            return
    except (FileNotFoundError, NotADirectoryError):
        return  # Existing installations have format 1 without a marker.
    except (OSError, ValueError):
        pass
    raise SystemExit(translate(system_language(), "host_data_format_update"))


def private_mode(path, mode):
    if os.name == "nt":
        return
    current = path.stat().st_mode
    if current & 0o077:
        try:
            path.chmod(mode)
        except OSError as error:
            if error.errno not in UNSUPPORTED:
                raise
            folder = path if stat.S_ISDIR(current) else path.parent
            if not file_modes_unsupported(folder):
                raise


def prepare_data(folder=DATA):
    """Create the folder if necessary. Only its owner may read it."""
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        # A shell that writes a log there may have created it with more rights.
        private_mode(folder, 0o700)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except FileExistsError:
        problem = "it is not a folder"
    except OSError as error:
        problem = error.strerror or type(error).__name__
    else:
        return folder
    location = (
        "under TELECHANT_HOME"
        if HOME != PROJECT and folder == DATA
        else "beside bot.py"
    )
    raise DataFolderError(
        f"TeleChant keeps its files in {folder.name}/ {location}, but cannot use "
        f"that place ({problem}). Correct it, then start again."
    )
