"""Take over settings from versions that kept them in environment variables."""

import json
from pathlib import Path

from comfy_launch import (
    DEFAULT_ARGS,
    FOLDERS,
    comfy_folders,
    configured_workspace,
    parse_launch_args,
    folder_record,
    write_json,
)
from setup_host import TAGGER_WORKFLOW, WORKFLOW, json_new, keep_copy, replace_workflow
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
    "COMFY_SETUP_CHECKPOINT",
    "COMFY_SETUP_MISSING_CHECKPOINT",
    "COMFY_SETUP_UPSCALER",
    "COMFY_SETUP_WITH_UPSCALE",
    "COMFY_SETUP_WITH_TAGGER",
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
# What is left to write for each part, or null for a finished one. Its old settings
# never count again. Nothing may log this, because workflows contain prompts.
DONE = "upgrade.local.json"


def upgrade_settings(root, values, files):
    """Write what the old version used into this version's files, once.

    The program is in the root folder, and its files are in another one.

    Everything is read and saved in one step before the first change. A failure or a
    stop then needs no undo: the next start continues with what was saved.
    Return messages for the host. They contain no paths and no models.
    """
    try:
        keep_other_files(files)
        state = read_state(files / DONE)
    except OSError as error:
        return [
            f"Could not check the upgrade from an older version ({type(error).__name__}). "
            f"Nothing changed. Make {DONE} and {FOLDERS} readable, then restart."
        ]
    messages, unfinished = [], set()

    def failed(part, error, then):
        unfinished.add(part)
        messages.append(
            f"Could not take over the old settings into {part} "
            f"({type(error).__name__}). Check {' and '.join(PARTS[part][:2])}.{then}"
        )

    if new := [part for part in PARTS if part not in state]:
        found, errors = {}, {}
        for part in new:
            try:
                found[part] = read_old(root, values, part, files)
            except Exception as error:
                errors[part] = error
        for part, error in errors.items():
            if any(found.get(p) and reads(files, values, part, p) for p in found):
                # The other part replaces this unusable file, so it cannot wait.
                found[part] = None
                failed(part, error, "")
                unfinished.discard(part)
            else:
                failed(part, error, " Then restart to try again.")
        try:
            write_json(files / DONE, {**state, **found})
        except Exception as error:
            for part, content in found.items():
                if content is not None:
                    failed(part, error, " Then restart to try again.")
        else:
            state.update(found)
    for part in PARTS:
        if (content := state.get(part)) is None:
            continue
        try:
            if part == FOLDERS:
                if not has_folders(files):  # ComfyUI can have reported since.
                    write_json(files / FOLDERS, content)
            else:
                messages += replace(files / part, content)
            write_json(files / DONE, {**state, part: None})
            state[part] = None
        except Exception as error:
            failed(part, error, " Then restart to try again.")
    waiting = {name for part in unfinished for name in PARTS[part]}
    if names := [name for name in REMOVED if name in values and name not in waiting]:
        messages.append(
            "These settings have no effect any more. You can delete them: "
            f"{', '.join(names)}."
        )
    return messages


def keep_other_files(files):
    """Keep copies of files of the user that have the names of these two files."""
    path = files / FOLDERS
    if path.exists() and not has_folders(files):
        original = path.read_bytes()
        if original.strip() not in (b"", b"{}"):
            keep_copy(path, original)
    path = files / DONE
    if path.exists():
        original = path.read_bytes()
        try:
            content = json.loads(original)
        except ValueError:
            return  # Nothing writes this file then. See read_state.
        if isinstance(content, dict) and content and not content.keys() & PARTS.keys():
            keep_copy(path, original)


def has_folders(files):
    """Return whether the file of the folders is there and has this format."""
    try:
        content = json.loads((files / FOLDERS).read_bytes())
    except (FileNotFoundError, ValueError):
        return False
    return valid(FOLDERS, content) is not None


def read_state(path):
    """Return the saved state, with every part finished if the file is damaged.

    The upgrade ran before in that case, so later changes must not be undone.
    """
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        state = None
    if not isinstance(state, dict):
        return dict.fromkeys(PARTS)
    return {part: valid(part, state[part]) for part in PARTS if part in state}


def valid(part, content):
    """Return what to write for a part, or None if that is not usable."""
    if not isinstance(content, dict):
        return None
    if part == FOLDERS:
        return content if {"for", "input", "output"} <= content.keys() else None
    return content if isinstance(content.get("nodes"), list) else None


def unfinished_upgrade(files, values, parts):
    """Return whether a later start still writes one of these files."""
    try:
        state = read_state(files / DONE)
    except OSError:
        return True
    # A part that waits for one of these files would take the new one for its own.
    parts = {
        part
        for part in PARTS
        if any(p == part or reads(files, values, part, p) for p in parts)
    }
    return any(
        (
            state[part] is not None
            if part in state
            else any(values.get(name) for name in PARTS[part])
        )
        for part in parts
    )


def old_path(files, values, part):
    return Path(values.get(PARTS[part][0]) or files / part).expanduser()


def reads(files, values, part, other):
    """Return whether a part's old file is the new file of another part."""
    if part == other or FOLDERS in (part, other):
        return False
    try:
        return old_path(files, values, part).resolve() == (files / other).resolve()
    except (OSError, RuntimeError):
        return False


def read_old(root, values, part, files):
    """Return what to write for a part, or None if there is nothing to take over."""
    if not any(values.get(name) for name in PARTS[part]):
        return None
    if part == FOLDERS:
        return None if has_folders(files) else old_folders(root, values)
    source, target = old_path(files, values, part), files / part
    if source.resolve() == target.resolve() and (
        part == TAGGER_WORKFLOW or not target.exists()
    ):
        return None
    workflow = json.loads(source.read_bytes())
    if not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list):
        raise ValueError("Expected a canvas workflow")
    if part == WORKFLOW:
        take_models(workflow, values)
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


def old_folders(root, values):
    """Use these folders until ComfyUI runs and reports its own."""
    named = [values.get(name) for name in PARTS[FOLDERS]]
    workspace = configured_workspace(root, values.get("COMFYUI_DIR"))
    args = parse_launch_args(values.get("COMFY_LAUNCH_ARGS", DEFAULT_ARGS) or "")
    return folder_record(
        workspace,
        args,
        [
            Path(old).expanduser().resolve() if old else default
            for old, default in zip(named, comfy_folders(workspace, args))
        ],
    )


def replace(target, workflow):
    """Write a workflow and keep another one that has the same name."""
    if not target.exists():
        json_new(target, workflow)
        return [f"Saved your workflow as {target.name}, which is used from now on."]
    original = target.read_bytes()
    try:
        if json.loads(original.decode("utf-8")) == workflow:
            return []
    except ValueError:
        pass  # The Bot cannot read this file. Keep it as well.
    kept = replace_workflow(target, workflow, original)
    return [f"Updated {target.name}. The previous file is now {kept.name}."]
