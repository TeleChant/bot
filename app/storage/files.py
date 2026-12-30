"""Publish files atomically and preserve settings when replacing environment files."""

import errno
import io
import json
import os
import stat
from os import fstat
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile

from dotenv.parser import parse_stream
from dotenv.variables import parse_variables

UNSUPPORTED = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)


class SetupError(RuntimeError):
    pass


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


def write_file(path, write):
    """Replace a text file atomically with a private file on the same filesystem."""
    temp = None
    try:
        with NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=".telechant-",
            encoding="utf-8",
            delete=False,
        ) as file:
            temp = Path(file.name)
            write(file)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def write_json(path, value):
    write_file(path, lambda file: json.dump(value, file))


def atomic_new(target, write):
    """Publish on the same filesystem and fail if another file already exists."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(
            dir=target.parent, prefix=".telechant-", delete=False
        ) as file:
            temp = Path(file.name)
            write(file)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "nt":
            temp.rename(target)  # Windows rename fails if the destination exists.
        else:
            try:
                os.link(temp, target)
            except OSError as error:
                if error.errno not in UNSUPPORTED:
                    raise
                # EPERM can also mean a policy denied the link on a regular disk.
                if error.errno == errno.EPERM and not file_modes_unsupported(
                    target.parent
                ):
                    raise
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.close(fd)
                    os.replace(temp, target)
                except BaseException:
                    target.unlink(missing_ok=True)
                    raise
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def keeps_settings(bindings, updated, updates):
    new_bindings = [
        (binding.key, binding.value)
        for binding in parse_stream(io.StringIO(updated))
        if binding.key is not None
    ]
    before = dict(bindings) | updates
    after = dict(new_bindings)
    # The running process may already have loaded these keys from the old file.
    # Resolve both versions against the same environment without those copies.
    environment = {key: value for key, value in os.environ.items() if key not in before}

    def resolved(pairs):
        values = {}
        for key, value in pairs:
            values[key] = (
                None
                if value is None
                else "".join(
                    atom.resolve(values | environment)
                    for atom in parse_variables(value)
                )
            )
        return values

    return after == before and resolved(new_bindings) == (resolved(bindings) | updates)


def replace_env(path, original, data, change=lambda temp: None, *, before_replace=None):
    """Write .env in one step, if it still has the original content."""
    temp = None
    try:
        # Git ignores this name, because a copy that stays behind has the token.
        with NamedTemporaryFile(
            dir=path.parent, prefix=".telechant-", delete=False
        ) as file:
            temp = Path(file.name)
            file.write(data)
        change(temp)
        changed = SetupError(".env changed during setup. Review it and retry.")

        def check_original():
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise changed
            if (path.read_bytes() if path.exists() else None) != original:
                raise changed

        check_original()
        if before_replace:
            before_replace()
            check_original()
        if original is None:
            try:
                atomic_new(path, lambda file: file.write(temp.read_bytes()))
            except FileExistsError:
                raise changed from None
        else:
            temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
