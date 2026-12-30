"""Read, apply and validate image generation settings."""

from copy import deepcopy

from app.workflow.canvas import HIRES_SWITCH, hires_node, prompt_node
from app.workflow.prompts import build_workflow
from app.workflow.upscale import apply_upscalers, upscale_names
from app.workflow.workflow_defaults import (
    CHECKPOINT_PLACEHOLDER,
    UPSCALER_PLACEHOLDER,
    find_node,
    get_widget,
    omit_example_hires,
    saves_image,
    set_widget,
)

NUMBERS = {  # 名稱：(節點, 欄位, 型別, 下限, 上限, 建議)
    "Steps": ("KSampler", "steps", int, 1, 150, "20–40"),
    "CFG": ("KSampler", "cfg", float, 1, 30, "4–8"),
    "batch_size": ("EmptyLatentImage", "batch_size", int, 1, 4096, "1–4"),
}
GENERATION_WIDGETS = {
    "ckpt_name": "CheckpointLoaderSimple",
    "sampler_name": "KSampler",
    **{widget: node for node, widget, *_ in NUMBERS.values()},
}


def get_scale(workflow):
    width = get_widget(find_node(workflow, "EmptyLatentImage"), "width")
    return get_widget(find_node(workflow, "ImageScale"), "width") / width


def workflow_size(workflow):
    latent = find_node(workflow, "EmptyLatentImage")
    upscale = find_node(workflow, "ImageScale")
    return [
        get_widget(node, axis)
        for node in (latent, upscale)
        for axis in ("width", "height")
    ]


def set_size(workflow, width, height, scale):
    latent, upscale = find_node(workflow, "EmptyLatentImage"), find_node(
        workflow, "ImageScale"
    )
    set_widget(latent, "width", width)
    set_widget(latent, "height", height)
    set_widget(upscale, "width", round(width * scale))
    set_widget(upscale, "height", round(height * scale))


def fill_settings(workflow, settings, upscaler=None):
    """Write the settings of a group into a workflow."""
    for widget, node_type in GENERATION_WIDGETS.items():
        # A placeholder saved before the installation means the workflow's model.
        if widget in settings and settings[widget] != CHECKPOINT_PLACEHOLDER:
            set_widget(find_node(workflow, node_type), widget, settings[widget])
    apply_upscalers(workflow, upscaler)
    switch = hires_node(workflow, HIRES_SWITCH)
    if (
        switch
        and switch["type"] == "ComfySwitchNode"
        and UPSCALER_PLACEHOLDER in upscale_names(workflow)
    ):
        omit_example_hires(workflow)
    if "size" in settings:
        width, height, output_width, output_height = settings["size"]
        latent = find_node(workflow, "EmptyLatentImage")
        upscale = find_node(workflow, "ImageScale")
        set_widget(latent, "width", width)
        set_widget(latent, "height", height)
        set_widget(upscale, "width", output_width)
        set_widget(upscale, "height", output_height)
    if settings.get("direct") is not None and (
        switch := hires_node(workflow, HIRES_SWITCH)
    ):
        set_widget(switch, "switch", settings["direct"])


def workflow_works(workflow):
    """Return whether the Bot can make images with a workflow, by filling it in."""
    try:
        trial = deepcopy(workflow)
        settings = {
            widget: get_widget(find_node(trial, node), widget)
            for widget, node in GENERATION_WIDGETS.items()
        }
        settings["size"] = workflow_size(trial)
        if switch := hires_node(trial, HIRES_SWITCH):
            settings["direct"] = get_widget(switch, "switch")
        get_widget(prompt_node(trial, "negative"), "text")
        fill_settings(trial, settings)
        build_workflow(trial, "")
        return saves_image(trial)
    except (AttributeError, LookupError, StopIteration, TypeError, ValueError):
        return False
