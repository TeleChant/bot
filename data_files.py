"""The place of every file that TeleChant writes. The settings in .env stay outside."""

import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"


class DataFolderError(RuntimeError):
    """The folder cannot be used. Nothing falls back to another place."""


def data_folder(root):
    return root / DATA.name


def prepare_data(folder=DATA):
    """Create the folder if necessary. Only its owner may read it."""
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        # A shell that writes a log there may have created it with more rights.
        if os.name != "nt" and folder.stat().st_mode & 0o077:
            folder.chmod(0o700)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except FileExistsError:
        problem = "it is not a folder"
    except OSError as error:
        problem = type(error).__name__
    else:
        return folder
    raise DataFolderError(
        f"TeleChant keeps its files in {folder.name}/ beside bot.py, but cannot use "
        f"that place ({problem}). Correct it, then start again."
    )
