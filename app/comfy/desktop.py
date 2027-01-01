"""Identify Desktop installations and verify an existing local Desktop listener."""

import json
import os
import platform
from dataclasses import dataclass
from pathlib import Path

import psutil

from app.comfy import comfy_launch
from app.comfy.comfy_launch import (
    comfy_folders,
    listens_locally,
    local_json,
    local_work_count,
    process_main,
    same_workspace,
)
from app.storage.files import SetupError

SETTING = "COMFYUI_DESKTOP"
OPEN_DESKTOP = "comfy_desktop_start"


class DesktopError(SetupError):
    def __init__(self, key=OPEN_DESKTOP, **values):
        super().__init__(key)
        self.values = values


def bundled_resources(workspace):
    resources = workspace.parent
    if workspace.name.casefold() != "comfyui" or resources.name.lower() != "resources":
        return None
    if (workspace / "web_custom_versions/desktop_app").is_dir() or (
        (resources / "app.asar").is_file()
        and (
            (resources.parent / "ComfyUI.exe").is_file()
            or resources.parent.name == "Contents"
            and resources.parent.parent.name.casefold() == "comfyui.app"
        )
    ):
        return resources
    return None


def desktop_workspace(workspace):
    """Check markers at the source root or its immediate managed wrapper."""
    return (
        bundled_resources(workspace) is not None
        or (workspace / ".comfyui-desktop-2").is_file()
        or (workspace.parent / ".comfyui-desktop-2").is_file()
    )


def registration_files():
    """Locate the files Desktop uses for its installation paths."""
    home = Path.home()
    system = platform.system()
    if system == "Windows":
        config = Path(os.environ.get("APPDATA") or home / "AppData/Roaming")
        modern = config / "Comfy Desktop"
    elif system == "Darwin":
        config = home / "Library/Application Support"
        modern = config / "comfyui-desktop-2"
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        modern = (
            Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
            / "comfyui-desktop-2"
        )
    modern_dirs = (
        (modern, config / "comfyui-desktop-2") if system == "Windows" else (modern,)
    )
    return (
        (config / "ComfyUI/config.json", ("basePath",)),
        *(
            (directory / "installations.json", ("installPath", "adoptedBaseDir"))
            for directory in modern_dirs
        ),
    )


def registered_roots():
    """Read only the known registry files, and use their paths for exact matches."""
    for file, keys in registration_files():
        try:
            with file.open(encoding="utf-8") as stream:
                records = json.loads(stream.read(1024 * 1024))
            for record in records if isinstance(records, list) else [records]:
                if isinstance(record, dict):
                    for key in keys:
                        value = record.get(key)
                        if isinstance(value, str) and Path(value).is_absolute():
                            yield Path(value).resolve()
        except (OSError, ValueError, RuntimeError):
            continue


def desktop_folder(path):
    """Recognize an explicitly selected app, program folder, or data root."""
    candidates = (
        path,
        path / "ComfyUI",
        path / "resources/ComfyUI",
        path / "Contents/Resources/ComfyUI",
    )
    if any(desktop_workspace(candidate) for candidate in candidates):
        return True
    # A legacy data root also has installation-specific configuration and data.
    return any(path in (root, root / "ComfyUI") for root in registered_roots())


def node_options(catalog, node, field):
    try:
        entry = catalog[node]["input"]["required"][field]
        names = entry[0] if isinstance(entry[0], list) else entry[1]["options"]
        if isinstance(names, list) and all(
            isinstance(name, str) and name for name in names
        ):
            return tuple(dict.fromkeys(names))
    except (KeyError, IndexError, TypeError):
        pass
    return ()


def tagger_available(catalog):
    try:
        tagger = catalog["WDTagger"]
        required = tagger["input"]["required"]
        return (
            required["image"][0] == "IMAGE"
            and required["threshold"][0] == "FLOAT"
            and required.keys() <= {"image", "threshold"}
            and tagger["output"][0] == "STRING"
            and "source" in catalog["PreviewAny"]["input"]["required"]
        )
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


@dataclass(frozen=True)
class DesktopInstance:
    process: psutil.Process
    workspace: Path
    port: str
    folders: tuple[Path, Path]

    def verify(self):
        try:
            if (
                self.process.is_running()
                and self.process.username() == psutil.Process().username()
                and same_workspace(self.workspace, process_main(self.process)) is True
                and any(
                    listens_locally(connection, int(self.port))
                    for connection in self.process.net_connections(kind="tcp")
                )
            ):
                return
        except (psutil.Error, OSError, ValueError, RuntimeError):
            pass
        raise DesktopError()

    def catalog(self):
        self.verify()
        info = local_json(self.port, "/object_info", 2)
        self.verify()
        if not isinstance(info, dict) or not info:
            raise DesktopError()
        return info


def running_desktop(workspace, port):
    """Confirm the same-user listener, its script and the API's effective folders."""
    try:
        process = comfy_launch.listener_process(int(port))
        script = process_main(process) if process is not None else None
        if script is not None and same_workspace(workspace, script) is False:
            raise DesktopError("comfy_other_workspace")
        if same_workspace(workspace, script) is not True:
            raise DesktopError()
        if local_work_count(port, 2) is None:
            raise DesktopError()
        args = local_json(port, "/system_stats", 2)["system"]["argv"]
        if (
            not isinstance(args, list)
            or not args
            or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in args)
        ):
            raise DesktopError()
        reported = Path(args[0])
        if not reported.is_absolute():
            reported = Path(process.cwd()) / reported
        if same_workspace(workspace, reported) is not True:
            raise DesktopError()
        folders = comfy_folders(workspace, args[1:], strict=True)
        resources = bundled_resources(workspace)
        if any(
            (resources is not None and folder.is_relative_to(resources))
            or not folder.is_dir()
            for folder in folders
        ):
            raise DesktopError()
        instance = DesktopInstance(process, workspace, str(port), folders)
        instance.verify()
        return instance
    except (
        psutil.Error,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
    ) as error:
        if isinstance(error, DesktopError):
            raise
        raise DesktopError() from None
