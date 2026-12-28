"""Take over settings from versions that kept them in environment variables."""

import json
from pathlib import Path

from comfy_launch import (
    DEFAULT_ARGS,
    FOLDERS,
    comfy_folders,
    configured_workspace,
    parse_launch_args,
    remember_folders,
    write_json,
)
from setup_host import TAGGER_WORKFLOW, WORKFLOW, json_new, replace_workflow
from workflow_defaults import (
    HIRES_UPSCALER,
    fill_models,
    set_widget,
    upscale_loaders,
)

REMOVED = (
    "COMFY_WORKFLOW",
    "COMFY_TAG_WORKFLOW",
    "COMFY_UPSCALE_MODEL",
    "COMFY_SETUP_BACKEND",
    "TELECOMFY_SETUP_ADMINS",
    "TELECOMFY_TELEGRAM_TRANSPORT",
    "COMFY_SETUP_UPSCALER",
    "COMFY_INPUT_DIR",
    "COMFY_OUTPUT_DIR",
)
# What the old version used for each part. A problem with one part, such as a broken
# tagger, must not keep the others from being taken over.
PARTS = {
    WORKFLOW: (
        "COMFY_WORKFLOW",
        "COMFY_UPSCALE_MODEL",
        "COMFY_SETUP_CHECKPOINT",
        "COMFY_SETUP_UPSCALER",
    ),
    TAGGER_WORKFLOW: ("COMFY_TAG_WORKFLOW",),
    FOLDERS: ("COMFY_INPUT_DIR", "COMFY_OUTPUT_DIR"),
}
# Lists the parts that are finished. Their old settings never count again.
DONE = "upgrade.local.json"


def upgrade_settings(root, values):
    """Write what the old version used into this version's files, once.

    Return messages for the host. They contain no paths and no models.
    """
    done, messages, unfinished = read_done(root / DONE), [], set()
    take = {
        WORKFLOW: take_workflow,
        TAGGER_WORKFLOW: take_tagger,
        FOLDERS: take_folders,
    }
    for part, names in PARTS.items():
        if part in done:
            continue
        used, undo = [name for name in names if values.get(name)], []
        try:
            told = take[part](root, values, undo) if used else []
            write_json(root / DONE, sorted({*done, part}))
        except Exception as error:
            for restore in reversed(undo):
                restore()
            unfinished.update(names)
            messages.append(
                f"Could not take over {', '.join(used) or 'the old settings'} into "
                f"{part} ({type(error).__name__}). Nothing changed there. Check the "
                "files, then restart to try again."
            )
        else:
            done.add(part)
            messages += told
    names = [name for name in REMOVED if name in values and name not in unfinished]
    if names:
        messages.append(
            "These settings have no effect any more. You can delete them: "
            f"{', '.join(names)}."
        )
    return messages


def read_done(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    except (OSError, TypeError, ValueError):
        # The upgrade ran before. Never undo later changes because of a broken list.
        return set(PARTS)


def take_workflow(root, values, undo):
    target = root / WORKFLOW
    source = Path(values.get("COMFY_WORKFLOW") or target).expanduser()
    if source == target and not target.exists():
        return []
    workflow = read_canvas(source)
    take_models(workflow, values)
    return replace(target, workflow, undo)


def take_tagger(root, values, undo):
    target = root / TAGGER_WORKFLOW
    source = Path(values["COMFY_TAG_WORKFLOW"]).expanduser()
    return [] if source == target else replace(target, read_canvas(source), undo)


def read_canvas(path):
    workflow = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list):
        raise ValueError("Expected a canvas workflow")
    return workflow


def take_models(workflow, values):
    chosen = values.get("COMFY_UPSCALE_MODEL")
    if chosen:  # It came before every model in the workflow.
        for node in upscale_loaders(workflow, include_custom_outputs=True):
            set_widget(node, "model_name", chosen)
        if HIRES_UPSCALER in (workflow.get("extra") or {}):
            workflow["extra"][HIRES_UPSCALER] = chosen
    missing = values.get("COMFY_SETUP_MISSING_CHECKPOINT")
    fill_models(
        workflow,
        checkpoint=values.get("COMFY_SETUP_CHECKPOINT"),
        missing=(missing,) if missing else (),
        upscaler=chosen or values.get("COMFY_SETUP_UPSCALER"),
    )


def take_folders(root, values, undo):
    """Use these folders until ComfyUI runs and reports its own."""
    named = [values.get(name) for name in PARTS[FOLDERS]]
    if not (root / FOLDERS).exists():
        workspace = configured_workspace(root, values.get("COMFYUI_DIR"))
        args = parse_launch_args(values.get("COMFY_LAUNCH_ARGS", DEFAULT_ARGS) or "")
        folders = [
            Path(old).expanduser().resolve() if old else default
            for old, default in zip(named, comfy_folders(workspace, args))
        ]
        remember_folders(root / FOLDERS, workspace, args, folders)
        undo.append((root / FOLDERS).unlink)
    return []


def replace(target, workflow, undo):
    """Write a workflow and keep another one that has the same name."""
    if not target.exists():
        json_new(target, workflow)
        undo.append(target.unlink)
        return [f"Saved your workflow as {target.name}, which is used from now on."]
    original = target.read_bytes()
    try:
        if json.loads(original) == workflow:
            return []
    except ValueError:
        pass  # Keep a broken file as well.
    kept = replace_workflow(target, workflow, original)
    undo.append(kept.unlink)
    undo.append(lambda: target.write_bytes(original))
    return [f"Updated {target.name}. The previous file is now {kept.name}."]
