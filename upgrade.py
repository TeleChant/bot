"""Take over settings from versions that kept them in environment variables."""

import json
from pathlib import Path

from setup_host import TAGGER_WORKFLOW, WORKFLOW, json_new, json_replace
from workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    fill_models,
    get_widget,
    upscale_loaders,
)

COPIED = {"COMFY_WORKFLOW": WORKFLOW, "COMFY_TAG_WORKFLOW": TAGGER_WORKFLOW}
REMOVED = (
    *COPIED,
    "COMFY_UPSCALE_MODEL",
    "COMFY_SETUP_BACKEND",
    "TELECOMFY_SETUP_ADMINS",
    "TELECOMFY_TELEGRAM_TRANSPORT",
    "COMFY_SETUP_CHECKPOINT",
    "COMFY_SETUP_MISSING_CHECKPOINT",
    "COMFY_SETUP_UPSCALER",
    "COMFY_INPUT_DIR",
    "COMFY_OUTPUT_DIR",
)
# Marks a workflow whose missing checkpoint was replaced, so it happens only once.
REPLACED = "telecomfy_checkpoint_replaced"


def upgrade_settings(root, values):
    """Copy old workflows and models once. Return messages without any values."""
    names = [name for name in REMOVED if name in values]
    if not names:
        return []
    messages = [
        f"These settings have no effect any more. You can delete them: {', '.join(names)}."
    ]
    for name, target in COPIED.items():
        if values.get(name):
            try:
                messages += copy_workflow(
                    name, Path(values[name]).expanduser(), root / target
                )
            except (OSError, ValueError) as error:
                messages.append(
                    f"Could not copy the file in {name} to {target} "
                    f"({type(error).__name__})."
                )
    path = root / WORKFLOW
    if path.is_file():
        try:
            messages += take_models(path, values)
        except (OSError, LookupError, AttributeError, TypeError, ValueError) as error:
            messages.append(
                f"Could not check the models in {WORKFLOW} ({type(error).__name__})."
            )
    return messages


def copy_workflow(name, source, target):
    if target.exists():
        if source.is_file() and source.read_bytes() != target.read_bytes():
            return [f"{name} is not used. TeleComfy uses {target.name} instead."]
        return []
    workflow = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list):
        raise ValueError("Expected a canvas workflow")
    json_new(target, workflow)
    return [f"Copied the file in {name} to {target.name}, which is used from now on."]


def take_models(path, values):
    original = path.read_bytes()
    workflow = json.loads(original)
    extra = workflow.get("extra") or {}
    missing = values.get("COMFY_SETUP_MISSING_CHECKPOINT")
    missing = (missing,) if missing and not extra.get(REPLACED) else ()
    replaces = missing and missing[0] in checkpoint_names(workflow)
    chosen = values.get("COMFY_UPSCALE_MODEL")
    fill_models(
        workflow,
        checkpoint=values.get("COMFY_SETUP_CHECKPOINT"),
        missing=missing,
        upscaler=chosen or values.get("COMFY_SETUP_UPSCALER"),
    )
    if replaces and missing[0] not in checkpoint_names(workflow):
        workflow["extra"] = {**(workflow.get("extra") or {}), REPLACED: True}
    if workflow != json.loads(original):
        json_replace(path, workflow, original)
    used = {
        get_widget(node, "model_name")
        for node in upscale_loaders(workflow, include_custom_outputs=True)
    } or {(workflow.get("extra") or {}).get(HIRES_UPSCALER)}
    if chosen and used - {chosen, UPSCALER_PLACEHOLDER}:
        return [
            f"COMFY_UPSCALE_MODEL is not used. {path.name} has another upscaler. "
            "Choose the model in the group settings if you want to keep it."
        ]
    return []


def checkpoint_names(workflow):
    return [
        get_widget(node, "ckpt_name")
        for node in workflow["nodes"]
        if node["type"] == "CheckpointLoaderSimple"
    ]
