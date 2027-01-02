"""Check host startup readiness and report the remaining setup steps."""

import json
import os
import platform
from copy import deepcopy
from http.client import HTTPException

from app.comfy import state
from app.comfy.api import ComfyError, request_json
from app.comfy.comfy_launch import LaunchError, interpreter, names_workspace
from app.comfy.desktop import DesktopError, node_options, tagger_available
from app.comfy.folders import verify_desktop
from app.comfy.models import load_workflow
from app.comfy.tagger import (
    startup_model_catalog,
    startup_node_types,
    tag_workflow_configured,
)
from app.messaging.topic_sessions import positive_id
from app.paths import command
from app.setup.assets import missing_file
from app.setup.engine import install_marker
from app.setup.first_start import saved_host_language
from app.translations import DEFAULT_LANGUAGE, translate
from app.workflow.canvas import HIRES_SWITCH, hires_node
from app.workflow.upscale import dynamic_upscaler, upscale_names
from app.workflow.workflow_defaults import (
    CHECKPOINT_PLACEHOLDER,
    UPSCALER_PLACEHOLDER,
    find_node,
    get_widget,
    omit_example_hires,
)


def workspace_gone():
    """Return whether COMFYUI_DIR names a folder that is not there.

    Setup also saves the default folder there, so this was probably in use before.
    """
    return (
        names_workspace(os.environ.get("COMFYUI_DIR")) and not state.COMFY_DIR.is_dir()
    )


def setup_stage():
    """Return how far the first setup is, or None if this host was in use before.

    A problem must not look like a new installation, so anything unclear counts as use.
    """
    try:
        groups = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in state.ROOMS_FILE.parent.glob("rooms*.json")
        ]
        if any(group.get("initialized", True) is not False for group in groups):
            return None
        owner_file = state.DATA / "owner.local.json"
        if owner_file.is_symlink() or owner_file.exists():
            if not positive_id(json.loads(owner_file.read_bytes())["owner_id"]):
                return None
        if install_marker(state.COMFY_DIR).exists():
            return "unfinished"
        if (state.COMFY_DIR / "main.py").is_file():
            return "new"
        return None if workspace_gone() or state.COMFY_DIR.exists() else "new"
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def next_steps(language=DEFAULT_LANGUAGE):
    """Return what comes next in the first setup, or nothing after it."""
    if (stage := setup_stage()) is None:
        return []
    keys = []
    if not (state.DATA / "owner.local.json").exists():
        keys.append("register")
    if not any(state.ROOMS_FILE.parent.glob("rooms*.json")):
        keys.append("group")
    keys.append("continue" if stage == "unfinished" else "start")
    steps = [translate(language, f"host_step_{key}") for key in keys]
    numbered = (f"{number}. {step}" for number, step in enumerate(steps, 1))
    return [translate(language, "host_next"), *numbered]


def startup_issues(stage=None):
    """Return the problems of the host. A first setup lacks some parts as expected."""
    required, optional = [], []
    installed = (state.COMFY_DIR / "main.py").is_file()
    desktop = state.desktop_mode()
    catalog = None
    if desktop:
        language = saved_host_language(state.DATA / "owner.local.json")
        try:
            catalog = verify_desktop().catalog()
        except (ComfyError, DesktopError) as error:
            required.append(translate(language, str(error)))
        else:
            if not node_options(catalog, "CheckpointLoaderSimple", "ckpt_name"):
                required.append(translate(language, "setup_desktop_models"))
    if not state.COMFY_CLI:
        required.append(
            "comfy-cli executable missing. Run uv sync --locked in TeleChant and start from that environment."
        )
    if not desktop and not installed and (stage is None or workspace_gone()):
        required.append(
            "ComfyUI workspace missing. Set COMFYUI_DIR to its workspace, or let the Bot owner send /start in a group."
        )
    if not desktop and installed and stage != "unfinished":
        try:
            interpreter(state.COMFY_DIR, platform.system(), os.environ)
        except LaunchError:
            required.append(
                "ComfyUI Python is unavailable. Restore its .venv or Windows Portable Python."
            )

    workflow = None
    try:
        workflow = load_workflow()
        if not isinstance(workflow["nodes"], list) or not isinstance(
            workflow["links"], list
        ):
            raise TypeError("Expected a canvas workflow")
    except (OSError, KeyError, TypeError, ValueError):
        workflow = None
        if stage is None or not missing_file(state.WORKFLOW):
            required.append(
                "Generation workflow is missing or unreadable. Restore workflow.local.json, or use /start to prepare the default."
            )

    if (
        not desktop
        and installed
        and (workflow is not None or state.TAG_WORKFLOW.is_file())
    ):
        try:
            info = request_json(
                f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info", timeout=2
            )
            if isinstance(info, dict) and info:
                catalog = info
        except (HTTPException, OSError, ValueError):
            pass

    if (
        not desktop
        and workflow is None
        and stage is None
        and not any(
            path.is_file() and path.suffix.lower() in (".safetensors", ".ckpt")
            for path in state.CHECKPOINTS.rglob("*")
        )
    ):
        required.append(
            "No checkpoint found in the default folder. Check any extra model folders or use /start to prepare the default model."
        )
    if workflow is not None:
        try:
            checkpoint = get_widget(
                find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name"
            )
            if not isinstance(checkpoint, str) or not checkpoint:
                raise ValueError("Expected a checkpoint name")
        except (KeyError, IndexError, StopIteration, TypeError, ValueError):
            required.append(
                "Generation workflow has no usable checkpoint selection. Set the model in its CheckpointLoaderSimple node."
            )
        else:
            known = startup_model_catalog(
                catalog, "CheckpointLoaderSimple", "ckpt_name"
            )
            if desktop:
                if known and checkpoint not in known:
                    required.append(translate(language, "setup_desktop_models"))
            elif checkpoint == CHECKPOINT_PLACEHOLDER or (
                known is not None and checkpoint not in known
            ):
                required.append(
                    f"Generation checkpoint {checkpoint!r} is unavailable. Install it in a configured ComfyUI checkpoint folder or select an installed model."
                )
            elif known is None and not (state.CHECKPOINTS / checkpoint).is_file():
                required.append(
                    f"Generation checkpoint {checkpoint!r} could not be verified. Check the configured checkpoint folders, including extra_model_paths.yaml, then start ComfyUI to verify."
                )

        try:
            upscalers = set(upscale_names(workflow)) - {UPSCALER_PLACEHOLDER}
            if not upscalers and (default := dynamic_upscaler(workflow)):
                upscalers.add(default)
            known_upscalers = startup_model_catalog(
                catalog, "UpscaleModelLoader", "model_name"
            )
            if desktop:
                if catalog and (not known_upscalers or upscalers - known_upscalers):
                    optional.append(
                        translate(
                            language,
                            "setup_desktop_option",
                            option=translate(language, "setup_upscaler"),
                        )
                    )
            elif not upscalers:
                if stage is None:  # Before that, /start offers it.
                    optional.append(
                        f"No hires upscaler selected. Choose one in the group settings or install one with {command('install')} --upscale."
                    )
            elif known_upscalers is None:
                optional.append(
                    "Selected hires models could not be verified. Start ComfyUI and check its upscaler catalog."
                )
            elif upscalers - known_upscalers:
                names = ", ".join(
                    repr(name) for name in sorted(upscalers - known_upscalers)
                )
                optional.append(
                    f"Hires models unavailable: {names}. Select an installed upscaler or run {command('install')} --upscale."
                )
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            optional.append(
                "Hires model wiring could not be read. Check the custom workflow's upscale branch."
            )

        if catalog is None:
            if not desktop:
                required.append(
                    "Workflow node registration could not be checked while the API is unavailable. Open ComfyUI and check the workflow's nodes."
                )
        else:
            try:
                all_nodes = startup_node_types(workflow)
                regular = all_nodes
                hires = set()
                switch = hires_node(workflow, HIRES_SWITCH)
                if switch and switch.get("type") == "ComfySwitchNode":
                    plain = deepcopy(workflow)
                    try:
                        omit_example_hires(plain)
                    except (
                        AttributeError,
                        KeyError,
                        IndexError,
                        TypeError,
                        ValueError,
                    ):
                        missing = ", ".join(
                            repr(name) for name in sorted(all_nodes - catalog.keys())
                        )
                        optional.append(
                            "Hires branch could not be separated. Check the switch and its model links in ComfyUI."
                            + (
                                f" Unregistered workflow nodes: {missing}."
                                if missing
                                else ""
                            )
                        )
                        regular = set()
                    else:
                        regular = startup_node_types(plain)
                        hires = all_nodes - regular
                for issue_list, missing, label in (
                    (required, regular - catalog.keys(), "Generation"),
                    (optional, hires - catalog.keys(), "Hires"),
                ):
                    if missing:
                        names = ", ".join(repr(name) for name in sorted(missing))
                        issue_list.append(
                            f"{label} nodes are missing: {names}. Install and enable their ComfyUI nodes, or edit the workflow."
                        )
            except (
                ComfyError,
                DesktopError,
                AttributeError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
            ):
                required.append(
                    "Workflow node registration could not be checked. Verify the canvas in ComfyUI and check the comfy-cli installation."
                )

    if desktop and catalog and not tagger_available(catalog):
        optional.append(
            translate(language, "setup_desktop_option", option="WDTagger + PreviewAny")
        )
    elif desktop and catalog is None:
        pass  # The Desktop connection diagnostic already explains how to check.
    elif stage is not None and missing_file(state.TAG_WORKFLOW):
        pass  # Nobody chose it yet.
    elif not tag_workflow_configured():
        optional.append(
            f"WDTagger workflow is missing or invalid. Run {command('install')} --tagger or correct tagger.local.json."
        )
    elif catalog is None:
        optional.append(
            "WDTagger registration could not be checked. Start ComfyUI after installing the tagger."
        )
    else:
        try:
            node_types = startup_node_types(load_workflow(state.TAG_WORKFLOW))
            missing = (node_types | {"WDTagger", "PreviewAny"}) - catalog.keys()
            if missing:
                names = ", ".join(repr(name) for name in sorted(missing))
                optional.append(
                    f"WDTagger nodes are missing: {names}. Run {command('install')} --tagger and check custom-node settings."
                )
        except (
            OSError,
            ComfyError,
            DesktopError,
            AttributeError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
        ):
            optional.append(
                "WDTagger workflow nodes could not be checked. Verify the tagger workflow in ComfyUI."
            )
    return [
        *(f"Required: {issue}" for issue in required),
        *(f"Optional: {issue}" for issue in optional),
    ]
