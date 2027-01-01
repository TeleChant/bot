"""Shared runtime state for the bot and its ComfyUI connection."""

import os
import sys
import sysconfig
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from app.comfy.comfy_launch import (
    DEFAULT_ARGS,
    DEFAULT_PORT,
    FOLDERS,
    ComfyListener,
    configured_workspace,
    known_folders,
    parse_launch_args,
)
from app.comfy.desktop import FOLDER_SETTING, SETTING, desktop_folder, selection_folders
from app.paths import HOME
from app.setup.releases import find_program
from app.storage.data_files import DATA
from app.workflow.workflow_defaults import TAGGER_WORKFLOW, WORKFLOW as WORKFLOW_NAME


def load_bot_env(path):
    global EXTERNAL_COMFY, EXTERNAL_TOKEN
    EXTERNAL_COMFY = any(
        key in os.environ
        for key in ("COMFYUI_DIR", "COMFYUI_PORT", SETTING, FOLDER_SETTING)
    )
    key = "TELEGRAM_BOT_TOKEN"
    EXTERNAL_TOKEN = bool(os.environ.get(key, "").strip())
    if not EXTERNAL_TOKEN:
        os.environ.pop(key, None)
    load_dotenv(path)


DIRECTORY = HOME
# Cache the temporary directory before .env can change it.
tempfile.gettempdir()
load_bot_env(DIRECTORY / ".env")


COMFY_DIR = configured_workspace(DIRECTORY, os.environ.get("COMFYUI_DIR"))
WORKFLOW = DATA / WORKFLOW_NAME
TAG_WORKFLOW = DATA / TAGGER_WORKFLOW
ROOMS_FILE = DATA / "rooms.json"
CHECKPOINTS = COMFY_DIR / "models" / "checkpoints"
_COMFY_NAME = "comfy.exe" if os.name == "nt" else "comfy"
COMFY_CLI = Path(sys.executable).with_name(_COMFY_NAME)
if not COMFY_CLI.is_file():
    # Conda on Windows keeps python.exe outside the scripts folder.
    COMFY_CLI = Path(sysconfig.get_path("scripts")) / _COMFY_NAME
if not COMFY_CLI.is_file():
    COMFY_CLI = find_program(_COMFY_NAME)
COMFY_HOST = "127.0.0.1"
COMFY_PORT = DEFAULT_PORT
TIMEOUT = 1800
COMFY_ARGS = parse_launch_args(os.environ.get("COMFY_LAUNCH_ARGS", DEFAULT_ARGS))
_REGISTERED_DESKTOP = (
    COMFY_DIR if os.environ.get("COMFYUI_DIR") and desktop_folder(COMFY_DIR) else None
)
COMFY_FOLDERS = DATA / FOLDERS


def desktop_selected():
    return os.environ.get(SETTING) == "1"


def desktop_mode():
    return (
        desktop_selected()
        or COMFY_DIR == _REGISTERED_DESKTOP
        or desktop_folder(COMFY_DIR)
    )


INPUT, OUTPUT = (
    selection_folders(
        os.environ.get(FOLDER_SETTING),
        COMFY_DIR,
        os.environ.get("COMFYUI_PORT", COMFY_PORT),
    )
    if desktop_selected()
    else None
) or known_folders(
    COMFY_FOLDERS, COMFY_DIR, COMFY_ARGS, COMFY_PORT, desktop=desktop_mode()
)
COMFY_RUNNING = False
COMFY_PROFILE = DATA / "launch-profile.local.json"
COMFY_DIRECT_PROCESS = None
COMFY_STARTED = DATA / "comfy-process.local.json"
COMFY_PROCESS = None
COMFY_LISTENER = ComfyListener()

GPU_NOTICE = None
