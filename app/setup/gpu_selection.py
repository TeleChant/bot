"""Shared presentation and compatibility checks for GPU selection."""

import json
import os
import platform

from app.comfy.comfy_launch import (
    LaunchError,
    interpreter,
    launch_environment,
    parse_launch_args,
    probe_backend,
)
from app.setup.engine import COMFY_COMMIT, GPU_FLAGS, install_marker
from app.setup import gpus
from app.setup.setting_files import read_settings


def configured_override(root, fallback_args):
    system = platform.system()
    try:
        values = read_settings(
            root / ".env",
            case_insensitive=(
                gpus.WINDOWS_DEVICE_SETTINGS if system == "Windows" else ()
            ),
        )
        args = values.get("COMFY_LAUNCH_ARGS")
        return gpus.device_override(
            parse_launch_args(args) if args is not None else fallback_args,
            {key: value for key, value in values.items() if value is not None},
            system,
        )
    except (OSError, ValueError):
        return gpus.device_override(fallback_args, os.environ, system)


def result_text(result):
    if result.reason:
        return f"gpu_{result.reason}"
    return "gpu_unsupported" if result.cards else "gpu_empty"


def needs_linux_driver_hint(result):
    return platform.system() == "Linux" and any(
        card.reason == "driver" for card in result.cards
    )


def result_notes(result, tr, language):
    notes = [tr("gpu_driver_linux")] if needs_linux_driver_hint(result) else []
    unavailable = [card for card in result.cards if card.reason]
    if unavailable:
        notes.append(tr("gpu_unavailable"))
        notes.extend(
            f"• {card.label(language)} — {tr('gpu_' + card.reason)}"
            for card in unavailable
        )
    if result.incomplete:
        notes.append(tr("gpu_partial"))
    return notes


def installed_backend(workspace, args, *, build=False):
    try:
        path = install_marker(workspace)
        if not path.is_symlink():
            marker = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(marker, dict)
                and marker.get("commit") == COMFY_COMMIT
                and marker.get("backend") in GPU_FLAGS
            ):
                return marker["backend"]
    except (OSError, ValueError):
        pass
    try:
        if not (workspace / "main.py").is_file():
            return None
        python, environment, portable = interpreter(
            workspace, platform.system(), os.environ
        )
        cwd = workspace.parent if portable else workspace
        env = launch_environment(os.environ, environment, workspace=workspace)
        if build:
            return probe_backend(python, cwd, args, env, build=True)
        return probe_backend(python, cwd, args, env)
    except (LaunchError, OSError, ValueError):
        return None
