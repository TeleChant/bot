"""Update an installed TeleChant without stopping the Bot."""

import re
import shutil

from app.paths import HOME, PROJECT
from app.setup import releases
from app.setup.first_start import LOCK_FILE, runtime_lock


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
                if not releases.unmodified(folder):
                    print(releases.message("kept_modified", path=folder))
                    continue
            elif folder.stat().st_mtime_ns >= cutoff:
                continue
            shutil.rmtree(releases.version_folder(versions, folder.name))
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

    data = home / "data"
    running = bot_running(data)
    previous = releases.switch_release(home, release, launcher, manifest, current)
    if not running and previous is not None:
        try:
            remove_older(previous, {current, release.version, PROJECT.name})
        except (OSError, KeyboardInterrupt):
            print(releases.message("cleanup_failed", path=previous.parent))
    print(releases.message("updated_running" if running else "ready"))


def main():
    return releases.run_installer(update, HOME)
