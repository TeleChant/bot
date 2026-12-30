"""Resolve the input and output folders for the configured ComfyUI."""

import logging
import os
from http.client import HTTPException

from app.comfy import state
from app.comfy.api import request_json
from app.comfy.comfy_launch import (
    comfy_folders,
    configured_port,
    configured_workspace,
    known_folders,
    parse_launch_args,
    remember_folders,
    same_workspace,
)


def comfy_configured():
    return (
        state.COMFY_CLI
        and (state.COMFY_DIR / "main.py").is_file()
        and state.WORKFLOW.is_file()
    )


def apply_setup_config(values, idle):
    workspace, args, port = state.COMFY_DIR, state.COMFY_ARGS, state.COMFY_PORT
    if "COMFYUI_DIR" in values:
        workspace = configured_workspace(state.DIRECTORY, str(values["COMFYUI_DIR"]))
    if "COMFY_LAUNCH_ARGS" in values:
        args = parse_launch_args(values["COMFY_LAUNCH_ARGS"])
    if "COMFYUI_PORT" in values:
        port = configured_port(values["COMFYUI_PORT"])
    updated = workspace, args, port
    if (
        idle is not None
        and updated != (state.COMFY_DIR, state.COMFY_ARGS, state.COMFY_PORT)
        and idle.pending()
    ):
        return False
    state.COMFY_DIR, state.COMFY_ARGS, state.COMFY_PORT = updated
    state.CHECKPOINTS = state.COMFY_DIR / "models" / "checkpoints"
    if idle is None:
        state.INPUT, state.OUTPUT = known_folders(
            state.COMFY_FOLDERS, state.COMFY_DIR, state.COMFY_ARGS, state.COMFY_PORT
        )
    else:
        use_comfy_folders()
    os.environ.update({key: str(value) for key, value in values.items()})
    return True


def use_comfy_folders():
    """Use the folders of the running ComfyUI. The Bot may not have started it."""
    known = known_folders(
        state.COMFY_FOLDERS, state.COMFY_DIR, state.COMFY_ARGS, state.COMFY_PORT
    )
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/system_stats", timeout=2
        )
        if (
            same_workspace(state.COMFY_DIR, state.COMFY_LISTENER.main(state.COMFY_PORT))
            is False
        ):
            state.INPUT, state.OUTPUT = known
            return
        args = info["system"]["argv"]
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("Unexpected launch arguments")
        folders = comfy_folders(state.COMFY_DIR, args[1:])
    except (HTTPException, OSError, KeyError, TypeError, ValueError):
        folders = known
    state.INPUT, state.OUTPUT = folders
    if folders != known:
        try:
            remember_folders(
                state.COMFY_FOLDERS,
                state.COMFY_DIR,
                state.COMFY_ARGS,
                folders,
                state.COMFY_PORT,
            )
        except OSError as error:
            logging.warning(
                "Could not save the ComfyUI folders (%s)", type(error).__name__
            )
