"""Take over settings from versions that kept them in environment variables."""

import json
from contextlib import suppress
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
    for group in part_groups(root, values):
        parts = [part for part in group if part not in done]
        before, told, undo = set(done), [], []

        def finish(part):
            done.add(part)
            write_json(root / DONE, sorted(done))

        try:
            # Read every old file of the group before the first change.
            sources = {part: read_source(root, values, part) for part in parts}
            for part in parts:
                if isinstance(sources[part], Exception):
                    if len(parts) == 1:
                        raise sources[part]
                    # The other part replaces this unusable file, so it cannot wait.
                    told.append(failure(part, sources[part]))
                elif part == FOLDERS and sources[part]:
                    take_folders(root, values, undo)
                elif sources[part]:
                    told += replace(root / part, sources[part], undo)
                finish(part)
        except Exception as error:
            for restore in reversed(undo):
                restore()
            if done != before:
                done = before
                with suppress(OSError):  # The Bot must start even on a full disk.
                    write_json(root / DONE, sorted(done))
            for part in parts:
                unfinished.update(PARTS[part])
                messages.append(failure(part, error, " Restart to try again."))
        else:
            messages += told
    names = [name for name in REMOVED if name in values and name not in unfinished]
    if names:
        messages.append(
            "These settings have no effect any more. You can delete them: "
            f"{', '.join(names)}."
        )
    return messages


def failure(part, error, then=""):
    return (
        f"Could not take over the old settings into {part} ({type(error).__name__}). "
        f"Nothing changed there. Check {' and '.join(PARTS[part][:2])}.{then}"
    )


def old_path(root, values, part):
    return Path(values.get(PARTS[part][0]) or root / part).expanduser()


def part_groups(root, values):
    """Return the parts in order. Those in one group succeed or fail together.

    An old file can have the name of the other new one. Then the part that reads it
    comes first, and neither may change alone.
    """
    if old_path(root, values, WORKFLOW) == root / TAGGER_WORKFLOW:
        return (WORKFLOW, TAGGER_WORKFLOW), (FOLDERS,)
    if old_path(root, values, TAGGER_WORKFLOW) == root / WORKFLOW:
        return (TAGGER_WORKFLOW, WORKFLOW), (FOLDERS,)
    return (WORKFLOW,), (TAGGER_WORKFLOW,), (FOLDERS,)


def read_done(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    except (OSError, TypeError, ValueError):
        # The upgrade ran before. Never undo later changes because of a broken list.
        return set(PARTS)


def read_source(root, values, part):
    """Return what to write for a part, None for nothing, or the error."""
    if not any(values.get(name) for name in PARTS[part]):
        return None
    if part == FOLDERS:
        return True
    source, target = old_path(root, values, part), root / part
    if source == target and (part == TAGGER_WORKFLOW or not target.exists()):
        return None
    try:
        workflow = json.loads(source.read_bytes())
        if not isinstance(workflow, dict) or not isinstance(
            workflow.get("nodes"), list
        ):
            raise ValueError("Expected a canvas workflow")
        if part == WORKFLOW:
            take_models(workflow, values)
    except Exception as error:
        return error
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
    undo.append(lambda: target.write_bytes(original))
    return [f"Updated {target.name}. The previous file is now {kept.name}."]
