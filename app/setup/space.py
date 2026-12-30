"""Check disk space for host setup."""

import math
import os
import shutil
from itertools import combinations
from pathlib import Path

from app.storage.files import SetupError

GIB = 1024**3
SPARE_SPACE = GIB


class SpaceError(SetupError):
    """There is not enough free disk space for the next downloads."""

    def __init__(self, folder, missing):
        # Round up, so freeing this much is always enough.
        self.missing = f"{math.ceil(missing * 10 / GIB) / 10:.1f} GiB"
        super().__init__(f"Free at least {self.missing} more in {folder}, then retry.")


def check_space(sizes):
    """Stop before any download if a disk cannot hold everything that is missing.

    A disk that cannot be read is not checked. The download itself reports the problem.
    """
    disks = {}
    for folder, size in sizes:
        try:
            folder = Path(folder)
            while not folder.exists():
                if folder.parent == folder:
                    raise SetupError("The disk for this setup is not available.")
                folder = folder.parent
            disk = disks.setdefault(folder.stat().st_dev, [folder, 0])
        except OSError:
            continue
        disk[1] += size
    for folder, size in disks.values():
        # Leave a little room, but do not refuse small files because of it.
        needed = size + min(SPARE_SPACE, size // 10)
        try:
            missing = needed - shutil.disk_usage(folder).free
        except OSError:
            continue
        if size and missing > 0:
            raise SpaceError(folder, missing)


def options_without_space(base, options):
    """Check the base, then return the options that do not fit on the disk after it."""
    check_space(base)
    failures, needed = {}, list(base)
    for name, sizes in options.items():
        try:
            check_space([*needed, *sizes])
        except SetupError as error:
            failures[name] = error
        else:
            needed += sizes
    return failures


def missing_space(base, options):
    """Return the error for each choice of options that does not fit, or None."""
    result = {}
    for count in range(len(options) + 1):
        for names in combinations(options, count):
            error = None
            try:
                check_space(
                    [*base, *(size for name in names for size in options[name])]
                )
            except SetupError as problem:
                error = problem
            result[frozenset(names)] = error
    return result


def folder_size(folder, *skip):
    total = 0
    for path, folders, files in os.walk(folder):
        folders[:] = [name for name in folders if Path(path) / name not in skip]
        for name in files:
            try:
                total += os.lstat(Path(path) / name).st_size
            except OSError:
                continue  # It can disappear while another program runs.
    return total
