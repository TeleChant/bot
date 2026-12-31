"""Update an installed TeleChant without stopping the Bot."""

import ast
import json
import os
import re
import shutil
import stat
from datetime import datetime, timezone

from app.paths import HOME, PROJECT
from app.setup import releases
from app.setup.first_start import LOCK_FILE, runtime_lock


def data_format(path, *, program=False):
    try:
        if releases.is_link(path):
            raise ValueError
        source = path.read_text(encoding="utf-8")
        if program:
            value = next(
                ast.literal_eval(item.value)
                for item in ast.parse(source).body
                if isinstance(item, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "DATA_FORMAT"
                    for target in item.targets
                )
            )
        else:
            value = int(source.strip())
        if type(value) is int and value > 0:
            return value
    except FileNotFoundError:
        if not program:
            return 1
    except (OSError, ValueError, SyntaxError, StopIteration):
        pass
    raise releases.InstallError(releases.message("format_invalid", path=path))


def copy_private(source, destination):
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or releases.is_link(source):
        raise OSError("Not a regular file")
    fd = os.open(
        source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(fd, "rb") as incoming:
        if not os.path.samestat(info, os.fstat(incoming.fileno())):
            raise OSError("Source changed before copying")
        fd = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)


def copy_data(source, destination):
    if releases.is_link(source):
        raise OSError("Not a regular data directory")
    destination.mkdir(mode=0o700)
    for path in source.iterdir():
        if releases.is_link(path) or path.name == LOCK_FILE:
            continue
        if path.is_dir():
            copy_data(path, destination / path.name)
        elif path.is_file():
            copy_private(path, destination / path.name)


def backup(home):
    backups = home / "backups"
    destination = backups / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%fZ")
    created = False
    try:
        if releases.is_link(backups):
            raise OSError("Not a regular backup directory")
        backups.mkdir(mode=0o700, exist_ok=True)
        destination.mkdir(mode=0o700)
        created = True
        data, env = home / "data", home / ".env"
        if not releases.is_link(data) and data.is_dir():
            copy_data(data, destination / "data")
        if not releases.is_link(env) and env.is_file():
            copy_private(env, destination / ".env")
    except BaseException as error:
        if created:
            shutil.rmtree(destination, ignore_errors=True)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        raise releases.InstallError(
            releases.message("backup_failed", path=destination)
        ) from None
    print(releases.message("backup_saved", path=destination))


def version_folder(versions, name):
    if (
        not name
        or any(separator in name for separator in "/\\:")
        or name in (".", "..")
    ):
        raise releases.InstallError(releases.message("occupied", path=versions / name))
    folder = versions / name
    if releases.is_link(versions) or releases.is_link(folder) or not folder.is_dir():
        raise releases.InstallError(releases.message("occupied", path=folder))
    return folder


def unmodified(folder):
    complete = folder / ".complete"
    try:
        if releases.is_link(complete) or not complete.is_file():
            return False
        saved = json.loads(complete.read_text(encoding="utf-8"))
        return saved["version"] == folder.name and saved[
            "files"
        ] == releases.file_hashes(folder)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def remove_older(previous, keep):
    versions = previous.parent
    cutoff = (previous / ".complete").lstat().st_mtime_ns
    for folder in versions.iterdir():
        if folder.name in keep or releases.is_link(folder) or not folder.is_dir():
            continue
        if releases.version_key(folder.name) is None and not re.fullmatch(
            r"test-[0-9a-f]{12}", folder.name
        ):
            continue
        try:
            marker = folder / ".complete"
            if marker.exists() or releases.is_link(marker):
                if marker.lstat().st_mtime_ns >= cutoff:
                    continue
                if not unmodified(folder):
                    print(releases.message("kept_modified", path=folder))
                    continue
            elif folder.stat().st_mtime_ns >= cutoff:
                continue
            shutil.rmtree(version_folder(versions, folder.name))
        except (OSError, releases.InstallError):
            print(releases.message("cleanup_failed", path=folder))


def bot_running(data):
    if not (data / LOCK_FILE).exists():
        return False
    with runtime_lock(data) as held:
        return held is not True


def update(home, uv):
    launcher = releases.find_launcher(uv)
    prepared = releases.prepare_release(home, uv, launcher, updating=True)
    if prepared is None:
        return
    release, current, manifest = prepared
    if current == release.version:
        print(releases.message("latest", version=releases.display_version(current)))
        return

    versions = home / "versions"
    previous = version_folder(versions, current)
    directory = version_folder(versions, release.version)
    modified = not unmodified(previous)
    new_format = data_format(directory / "app/storage/data_files.py", program=True)
    if new_format > data_format(home / "data/format.local"):
        backup(home)

    data = home / "data"
    running = bot_running(data)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    releases.switch(home, release, launcher, manifest)
    if modified:
        print(releases.message("kept_modified", path=previous))
    if not running:
        try:
            remove_older(previous, {current, release.version, PROJECT.name})
        except (OSError, KeyboardInterrupt):
            print(releases.message("cleanup_failed", path=versions))
    print(releases.message("updated_running" if running else "ready"))


def main():
    return releases.run_installer(update, HOME)
