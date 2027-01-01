"""Identify Desktop installations and verify an existing local Desktop listener."""

import json
import os
import platform
import plistlib
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

import psutil

from app.comfy import comfy_launch
from app.comfy.comfy_launch import (
    input_output_folders,
    launch_folders,
    listens_locally,
    local_json,
    local_work_count,
    process_main,
    same_workspace,
)
from app.storage.files import SetupError
from app.workflow.canvas import HIRES_SWITCH, hires_node
from app.workflow.tune_graph import reference
from app.workflow.workflow_defaults import get_widget, omit_example_hires

SETTING = "COMFYUI_DESKTOP"
FOLDER_SETTING = "COMFYUI_DESKTOP_FOLDERS"
OPEN_DESKTOP = "comfy_desktop_start"
DESKTOP_TAGGER = "WDTagger + PreviewAny"
MAC_BUNDLE_IDS = {
    "com.todesktop.241012ess7yxs0e",
    "org.comfy.comfyui-desktop-2",
    "org.comfy.comfyui-launcher",
}
METADATA_LIMIT = 1024 * 1024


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
        modern = config / "Comfy Desktop"
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        modern = (
            Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
            / "comfyui-desktop-2"
        )
    modern_dirs = (
        (modern, config / "comfyui-desktop-2")
        if system in {"Darwin", "Windows"}
        else (modern,)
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
        if file.name == "installations.json":
            yield file.parent
        try:
            if file.is_symlink() or not file.is_file():
                continue
            with file.open("rb") as stream:
                data = stream.read(METADATA_LIMIT + 1)
            if len(data) > METADATA_LIMIT:
                continue
            records = json.loads(data)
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
    return packaged_mac_app(path) or any(
        path in (root, root / "ComfyUI") for root in registered_roots()
    )


def packaged_mac_app(path):
    contents = path / "Contents"
    if (
        platform.system() != "Darwin"
        or path.suffix.casefold() != ".app"
        or not (contents / "Resources/app.asar").is_file()
    ):
        return False
    info_file = contents / "Info.plist"
    try:
        if info_file.is_symlink() or not info_file.is_file():
            return False
        with info_file.open("rb") as stream:
            data = stream.read(METADATA_LIMIT + 1)
        if len(data) > METADATA_LIMIT or b"<!ENTITY" in data:
            return False
        info = plistlib.loads(data)
        identifier = info.get("CFBundleIdentifier") if isinstance(info, dict) else None
        return isinstance(identifier, str) and identifier in MAC_BUNDLE_IDS
    except (
        OSError,
        ValueError,
        TypeError,
        OverflowError,
        ExpatError,
        plistlib.InvalidFileException,
    ):
        return False


@dataclass(frozen=True)
class DesktopSelection:
    workspace: Path
    port: str
    base: Path
    user: Path
    input: Path
    output: Path

    @property
    def folders(self):
        return self.input, self.output

    def encode(self):
        return json.dumps(
            [
                str(self.workspace),
                self.port,
                str(self.input),
                str(self.output),
                str(self.base),
                str(self.user),
            ]
        )

    def connect(self):
        instance = running_desktop(self.workspace, self.port)
        if instance.selection != self:
            raise DesktopError()
        return instance


def read_selection(value, workspace, port):
    """Decode the approved Desktop selection for this exact workspace and port."""
    try:
        selection = json.loads(value)
        if not isinstance(selection, list):
            return None
        source, selected_port, input_dir, output_dir, base, user = selection
        if (
            selected_port == str(port)
            and all(
                isinstance(path, str) and "\0" not in path and Path(path).is_absolute()
                for path in (source, input_dir, output_dir, base, user)
            )
            and Path(source) == workspace
        ):
            return DesktopSelection(
                workspace,
                selected_port,
                Path(base),
                Path(user),
                Path(input_dir),
                Path(output_dir),
            )
    except (TypeError, ValueError, RecursionError):
        pass
    return None


def selection_folders(value, workspace, port):
    approved = read_selection(value, workspace, port)
    return approved.folders if approved is not None else None


def selected_desktop(workspace, port, value):
    approved = read_selection(value, workspace, port)
    if approved is None:
        raise DesktopError()
    return approved.connect()


def without_inactive_hires(workflow):
    """Return the ordinary workflow when its recognized Hires switch is off."""
    if "nodes" not in workflow:
        return without_inactive_api_hires(workflow)
    try:
        switch = hires_node(workflow, HIRES_SWITCH)
        if (
            switch
            and switch["type"] == "ComfySwitchNode"
            and switch.get("mode", 0) == 0
            and get_widget(switch, "switch") is False
            and not any(
                slot.get("name") == "switch" and slot.get("link") is not None
                for slot in switch["inputs"]
            )
        ):
            plain = deepcopy(workflow)
            omit_example_hires(plain)
            return plain
    except (AttributeError, LookupError, TypeError, ValueError):
        pass
    return workflow


def without_inactive_api_hires(graph):
    """Bypass the shipped switch and keep Hires nodes used elsewhere."""
    switch = str(HIRES_SWITCH)
    chain = {
        "101": ("UpscaleModelLoader", {}),
        "102": ("ImageUpscaleWithModel", {"upscale_model": "101"}),
        "103": ("ImageScale", {"image": "102"}),
        "104": ("VAEEncode", {"pixels": "103"}),
        "105": ("KSampler", {"latent_image": "104"}),
        "106": ("VAEDecode", {"samples": "105"}),
        "107": ("ImageUpscaleWithModel", {"image": "106", "upscale_model": "101"}),
    }

    def upstream(nodes, pending):
        kept = set()
        while pending:
            key = pending.pop()
            if key in kept:
                continue
            kept.add(key)
            for value in nodes[key]["inputs"].values():
                if (parent := reference(value)) is not None:
                    pending.append(parent)
        return kept

    try:
        inputs = graph[switch]["inputs"]
        ordinary = inputs["on_false"]
        source = reference(ordinary)
        if (
            graph[switch]["class_type"] != "ComfySwitchNode"
            or inputs["switch"] is not False
            or inputs["on_true"] != ["107", 0]
            or ordinary[1] != 0
            or source in chain
            or graph[source]["class_type"] != "VAEDecode"
            or graph[reference(graph[source]["inputs"]["samples"])]["class_type"]
            != "KSampler"
            or switch in upstream(graph, [source, "107"])
        ):
            return graph
        for key, (kind, links) in chain.items():
            if graph[key]["class_type"] != kind or any(
                graph[key]["inputs"].get(name) != [parent, 0]
                for name, parent in links.items()
            ):
                return graph

        plain = deepcopy(graph)
        del plain[switch]
        for node in plain.values():
            for name, value in node["inputs"].items():
                if reference(value) == switch:
                    if value[1] != 0:
                        return graph
                    node["inputs"][name] = ordinary.copy()

        # Walk from every retained node, including custom outputs.
        kept = upstream(plain, list(plain.keys() - chain.keys()))
        return {key: node for key, node in plain.items() if key in kept}
    except (AttributeError, LookupError, TypeError):
        return graph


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
    selection: DesktopSelection

    @property
    def folders(self):
        return self.selection.folders

    def verify(self):
        try:
            if (
                self.process.is_running()
                and self.process.username() == psutil.Process().username()
                and same_workspace(self.selection.workspace, process_main(self.process))
                is True
                and any(
                    listens_locally(connection, int(self.selection.port))
                    for connection in self.process.net_connections(kind="tcp")
                )
            ):
                return
        except (psutil.Error, OSError, ValueError, RuntimeError):
            pass
        raise DesktopError()

    def catalog(self):
        self.verify()
        info = local_json(self.selection.port, "/object_info", 2)
        self.verify()
        if not isinstance(info, dict) or not info:
            raise DesktopError()
        return info


def running_desktop(workspace, port):
    """Confirm the same-user listener, its script and the API's effective folders."""
    try:
        workspace = workspace.resolve(strict=True)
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
        start, base, chosen = launch_folders(workspace, args[1:], desktop=True)
        base = Path(os.path.abspath(base)).resolve(strict=True)
        user = Path(os.path.abspath(chosen.user_directory or base / "user")).resolve(
            strict=True
        )
        folders = input_output_folders(start, base, chosen)
        resources = bundled_resources(workspace)
        if not all(root.is_dir() and os.access(root, os.R_OK) for root in (base, user)):
            raise DesktopError()
        if any(
            not folder.is_dir()
            or (resources is not None and folder.is_relative_to(resources))
            for folder in folders
        ):
            raise DesktopError()
        selection = DesktopSelection(workspace, str(port), base, user, *folders)
        instance = DesktopInstance(process, selection)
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
