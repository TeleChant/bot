"""Keep each topic's images in its own folder below ComfyUI's output folder.

    TeleChant/<group name> (<group number>)/<topic name> (<topic number>)/

Only the numbers identify a folder, so the host can change the names. Linked folders
are not supported, because they can lead to another topic or out of the output folder.
"""

import filecmp
import os
import posixpath
import re
import stat
import time
import unicodedata
from pathlib import PurePath, PurePosixPath

ROOT = "TeleChant"
EARLIER = "TeleComfy"  # Images can record a path from before the folder was renamed.
GENERAL = 1
NAME_LIMIT = 40
NUMBERED = re.compile(r".*\(([0-9]+)\)\s*", re.DOTALL)
# Not allowed on Windows. ComfyUI also replaces text such as %year%.
UNSAFE = re.compile(r'[<>:"/\\|?*%]')
# Windows reserves these, also with an extension.
RESERVED = re.compile(
    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]) *(?:\..*)?",
    re.IGNORECASE,
)
BIDI_CONTROLS = {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}


def group_number(chat_id):
    """Return the number that links to messages in the group use."""
    number = -chat_id - 10**12
    return number if number > 0 else abs(chat_id)


def topic_number(thread_id):
    return thread_id or GENERAL


def folder_name(name, number):
    """Return a name that every system accepts, with its number."""
    name = unicodedata.normalize("NFC", name)
    name = "".join(
        " " if unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") else char
        for char in UNSAFE.sub(" ", name)
        # These can make the visible order differ from the real name.
        if unicodedata.bidirectional(char) not in BIDI_CONTROLS
    )
    name = " ".join(name.split())[:NAME_LIMIT].strip(" .")
    if RESERVED.fullmatch(name):
        name = f"_{name}"
    return f"{name} ({number})" if name else f"({number})"


def folder_number(name):
    match = NUMBERED.fullmatch(name)
    return int(match[1]) if match else None


def is_link(path):
    """Return whether a path is a link. Never look behind it.

    Raise OSError if that cannot be checked. Such a path must not be skipped, because
    another folder with the same number could then take its place.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except ValueError as error:
        raise OSError(str(error)) from error
    junction = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == junction


def behind_link(path):
    """Return whether a path is a link or below one, checking from the top.

    The output folder had no links when the bot started, but the host can change it.
    """
    return any(is_link(part) for part in (*reversed(path.parents), path))


def safe_path(folder, name):
    """Return a path inside the folder, or None if it leaves it or uses a link.

    Raise OSError if a part cannot be checked.
    """
    parts = PurePath(name)
    if name.startswith("/") or any(
        part == ".." or PurePath(part).anchor for part in parts.parts
    ):
        return None  # On Windows, a drive in any part starts a new path.
    if behind_link(folder):
        return None
    path = folder
    for part in parts.parts:
        path = path / part
        if is_link(path):
            return None
    return path


def has_links(output, name):
    """Return whether an image saved with this prefix would go through a link."""
    now = time.localtime()
    for field, value in (
        ("year", f"{now.tm_year}"),
        ("month", f"{now.tm_mon:02}"),
        ("day", f"{now.tm_mday:02}"),
        ("hour", f"{now.tm_hour:02}"),
        ("minute", f"{now.tm_min:02}"),
        ("second", f"{now.tm_sec:02}"),
    ):
        name = name.replace(f"%{field}%", value)
    try:
        return safe_path(output, posixpath.dirname(name)) is None
    except OSError:
        return True


def find_folders(parent, number):
    """Return the folders with this number. Raise OSError if one cannot be used."""
    if behind_link(parent):
        raise OSError("a linked folder")
    try:
        paths = [p for p in parent.iterdir() if folder_number(p.name) == number]
    except FileNotFoundError:
        return []
    if any(is_link(path) for path in paths):
        raise OSError("a linked folder")
    return sorted(path for path in paths if path.is_dir())


def current_path(name):
    """Return where an image is now that was saved before the folder was renamed."""
    first, slash, rest = name.partition("/")
    return f"{ROOT}/{rest}" if slash and first == EARLIER else name


def split_output(name):
    """Return (group number, topic number, rest) of an image's path, or None."""
    parts = PurePosixPath(name).parts
    if len(parts) < 4 or parts[0] not in (ROOT, EARLIER):
        return None
    group, topic = map(folder_number, parts[1:3])
    if group is None or topic is None:
        return None
    return group, topic, posixpath.join(*parts[3:])


def topic_folder(output, chat_id, thread_id, group_name, topic_name):
    """Return the topic's folder, relative to output. Names are only for new ones."""
    group, topic = group_number(chat_id), topic_number(thread_id)
    groups = find_folders(output / ROOT, group)
    for parent in groups:
        if topics := find_folders(parent, topic):
            return topics[0].relative_to(output).as_posix()
    parent = groups[0].name if groups else folder_name(group_name(), group)
    return posixpath.join(ROOT, parent, folder_name(topic_name(), topic))


def find_image(output, group, topic, rest):
    """Return the topic's image, or None if different images have this name."""
    found = []
    try:
        for parent in find_folders(output / ROOT, group):
            for folder in find_folders(parent, topic):
                path = safe_path(folder, rest)
                if path is None:
                    return None
                if path.is_file():
                    found.append(path)
        # The host may have copied a folder. A changed name can also start a new count.
        if any(not filecmp.cmp(found[0], path, shallow=False) for path in found[1:]):
            return None
    except OSError:  # For example, the host may not allow the bot to read a folder.
        return None
    return found[0] if found else None


def place_prefix(prefix, folder):
    """Move a workflow's filename prefix into a folder, replacing an earlier one."""
    prefix = prefix.replace("\\", "/")
    if earlier := split_output(prefix):
        prefix = earlier[2]
    if prefix == EARLIER:
        prefix = ROOT  # The default of an earlier version, not a name someone chose.
    prefix = posixpath.normpath(prefix)
    if prefix.startswith(("/", "../")) or re.match(r"[A-Za-z]:", prefix):
        prefix = posixpath.basename(prefix)  # Never leave the folder.
    parent, name = posixpath.split(prefix)
    name = re.sub(r"\.{2,}", ".", name)
    return posixpath.join(folder, parent, "ComfyUI" if name in ("", ".") else name)
