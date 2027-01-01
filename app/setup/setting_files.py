"""Read and safely replace host settings and workflow files."""

import io
import json
import os
import platform
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import set_key
from dotenv.main import DotEnv
from dotenv.parser import parse_stream

from app.comfy.desktop import FOLDER_SETTING, SETTING
from app.storage.files import SetupError, atomic_new, keeps_settings, replace_env


def read_settings(path, *, case_insensitive=(), include_environment=True):
    """Return the settings as the Bot gets them, also if they name other variables."""

    def canonical(source):
        return (
            (key.upper() if key.upper() in case_insensitive else key, value)
            for key, value in source.items()
        )

    values = {}
    for key, value in canonical(DotEnv(path, encoding="utf-8", override=False).dict()):
        if value is None and key in case_insensitive:
            continue
        values.setdefault(key, value)  # As load_dotenv: the first spelling counts.
    if include_environment:
        values.update(canonical(os.environ))
    return values


class EnvCaseError(SetupError):
    """Windows cannot distinguish differently cased environment keys."""


def write_env(path, original, updates, *, before_replace=None):
    updates = {key: str(value) for key, value in updates.items() if value is not None}
    data = original or b""
    saved = data

    def change(temp):
        nonlocal saved
        for key, value in updates.items():
            set_key(str(temp), key, value)
        if original is not None:
            shutil.copymode(path, temp)
        if before_replace is None:
            return
        saved = temp.read_bytes()
        try:
            # Match the universal newline handling used when loading .env.
            old_text = io.StringIO(data.decode("utf-8"), newline=None)
            bindings = [
                (binding.key, binding.value)
                for binding in parse_stream(old_text)
                if binding.key is not None
            ]
            if platform.system() == "Windows" and any(
                key.upper() in {"COMFYUI_DIR", "COMFYUI_PORT", SETTING, FOLDER_SETTING}
                and key != key.upper()
                for key, _ in bindings
            ):
                raise EnvCaseError(
                    "ComfyUI configuration keys must be uppercase on Windows."
                )
            new_text = io.StringIO(saved.decode("utf-8"), newline=None).read()
            if keeps_settings(bindings, new_text, updates):
                return
        except UnicodeError:
            pass
        raise SetupError(
            "Could not read the settings back without changing other .env settings."
        )

    replace_env(path, original, data, change, before_replace=before_replace)
    return saved if before_replace is not None else None


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def json_new(path, value):
    atomic_new(path, lambda file: file.write(json_bytes(value)))


def json_replace(path, value, original):
    replace_bytes(path, json_bytes(value), original)


def linked_files(path):
    """Return the other settings beside a path that are the same file by a link.

    The file system compares them, because it may ignore the case of a name. Raise
    OSError if the folder cannot be listed.
    """
    with os.scandir(path.parent) as entries:
        entries = {
            entry.name: Path(entry.path)
            for entry in entries
            if entry.name.lower().endswith(".json") or entry.name.lower() == ".env"
        }
    if path.name not in entries:  # The folder may list it in another case.
        for name in [name for name in entries if name.lower() == path.name.lower()]:
            del entries[name]
    entries.pop(path.name, None)
    # The token is in the folder of the program, above the one with the files.
    return [
        other
        for other in (*entries.values(), path.parent.parent / ".env")
        if (other.is_symlink() or path.is_symlink()) and leads_to(other, path)
    ]


def leads_to(other, path):
    """Return whether another file is this one, also if this one does not exist yet."""
    try:
        if path.exists():
            return os.path.samefile(other, path)
        target = other.resolve()
        return target.name.lower() == path.name.lower() and os.path.samefile(
            target.parent, path.parent
        )
    except (OSError, RuntimeError):  # Its target is missing, or it goes in a circle.
        return False


def replace_bytes(path, data, original):
    """Replace a file at once if nobody changed it since it was read."""
    try:
        shared = bool(linked_files(path))
    except OSError:  # Then no link may lead to anything else in this folder.
        shared = path.is_symlink() and os.path.samefile(
            path.resolve().parent, path.parent
        )
    if not shared:
        path = path.resolve()  # A link stays a link, unless it leads to a file in use.
    if not os.access(path, os.W_OK):
        raise SetupError(f"{path.name} is read-only.")
    with NamedTemporaryFile(
        dir=path.parent, prefix=".telechant-", delete=False
    ) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.close()
            if path.read_bytes() != original:
                raise SetupError(f"{path.name} changed during setup. Retry.")
            shutil.copymode(path, temp)
            temp.replace(path)
        finally:
            file.close()
            temp.unlink(missing_ok=True)


def keep_copy(path, original):
    """Keep a file under another name. Nothing here ever deletes it."""
    stem, number = path.name.removesuffix(".local.json"), 1
    while os.path.lexists(kept := path.with_name(f"{stem}.old-{number}.local.json")):
        # An earlier attempt may have kept it already. A link is not a copy.
        if not kept.is_symlink() and kept.is_file() and kept.read_bytes() == original:
            break
        number += 1
    else:
        atomic_new(kept, lambda file: file.write(original))
    return kept


def replace_workflow(path, value, original):
    """Write a workflow and keep the previous file."""
    keep_copy(path, original)
    json_replace(path, value, original)
