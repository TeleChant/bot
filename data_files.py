"""The place of every file that TeleChant writes. The settings in .env stay outside."""

import errno
import os
import stat
import tempfile
from os import fstat
from pathlib import Path
from tempfile import TemporaryFile

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UNSUPPORTED = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


class DataFolderError(RuntimeError):
    """The folder cannot be used. Nothing falls back to another place."""


def data_folder(root):
    return root / DATA.name


def file_modes_unsupported(folder):
    if os.name == "nt":
        return False
    try:
        with TemporaryFile(dir=folder) as probe:
            try:
                os.fchmod(probe.fileno(), 0o600)
            except OSError:
                pass  # Only the resulting mode establishes what the filesystem enforces.
            return bool(stat.S_IMODE(fstat(probe.fileno()).st_mode) & ~0o600)
    except OSError:
        return False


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
    raise DataFolderError(
        f"TeleChant keeps its files in {folder.name}/ beside bot.py, but cannot use "
        f"that place ({problem}). Correct it, then start again."
    )
