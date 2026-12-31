"""Build hires jobs and locate or place ComfyUI output images."""

import logging
from pathlib import Path
from uuid import uuid4

from app.comfy import state
from app.comfy.api import ComfyError
from app.storage.output_folders import EARLIER as EARLIER_OUTPUT_ROOT
from app.storage.output_folders import (
    IMAGE_CODE,
    LOCATION_FILE,
    LOCATION_RECORD,
    PREFIX_CODE,
    current_path,
    find_image,
    has_links,
    location_code,
    place_prefix,
    safe_path,
    split_output,
)
from app.storage.output_folders import ROOT as OUTPUT_ROOT
from app.workflow.canvas import HIRES_RESIZE, HIRES_SWITCH, graph_nodes
from app.workflow.upscale import (
    HIRES_DENOISE,
    apply_upscalers,
    dynamic_upscaler,
    hires_size,
    hires_steps,
)
from app.workflow.workflow_defaults import get_widget, set_widget


def add_hires(graph, path, model=None):
    """從單張的 seed 或批次中選取的原圖開始重繪。"""
    [latent] = graph_nodes(graph, "EmptyLatentImage")
    size = graph[latent]["inputs"]
    if size.get("batch_size", 1) > 1:
        source = str(max(int(key) for key in (*graph, "108") if key.isdecimal()) + 1)
        graph[source] = {
            "class_type": "LoadImage",
            "inputs": {
                "image": f"{path.relative_to(state.OUTPUT).as_posix()} [output]"
            },
        }
        selected = [source, 0]
    else:
        selected = None
    if str(HIRES_SWITCH) in graph:  # 工作流已有高清那組節點，打開開關就好
        apply_upscalers(graph, model)
        graph[str(HIRES_SWITCH)]["inputs"]["switch"] = True
        if selected is not None:
            graph["102"]["inputs"]["image"] = selected
        size = graph[str(HIRES_RESIZE)]["inputs"]
        [scale] = [
            key for key in graph_nodes(graph, "ImageScale") if key != str(HIRES_RESIZE)
        ]
        graph[scale]["inputs"].update(
            width=size["width"] * 2, height=size["height"] * 2
        )
        return graph
    [sampler], [decode], [scale] = (
        graph_nodes(graph, name) for name in ("KSampler", "VAEDecode", "ImageScale")
    )
    width, height = hires_size(size["width"], size["height"])
    vae, settings = graph[decode]["inputs"]["vae"], graph[sampler]["inputs"]

    def add(key, name, **inputs):
        graph[key] = {"class_type": name, "inputs": inputs}
        return [key, 0]

    name = model or dynamic_upscaler(graph)
    if not name:
        raise ComfyError("upscale_model_choose")
    model = add("101", "UpscaleModelLoader", model_name=name)
    image = add(
        "102",
        "ImageUpscaleWithModel",
        upscale_model=model,
        image=selected or [decode, 0],
    )
    image = add(
        "103",
        "ImageScale",
        image=image,
        upscale_method="lanczos",
        width=width,
        height=height,
        crop="disabled",
    )
    samples = add("104", "VAEEncode", pixels=image, vae=vae)
    samples = add(
        "105",
        "KSampler",
        **{
            **settings,
            "latent_image": samples,
            "denoise": HIRES_DENOISE,
            "steps": hires_steps(settings["steps"]),
        },
    )
    image = add("106", "VAEDecode", samples=samples, vae=vae)
    image = add("107", "ImageUpscaleWithModel", upscale_model=model, image=image)
    graph[scale]["inputs"].update(image=image, width=width * 2, height=height * 2)
    return graph


def output_location():
    try:
        return location_code(state.OUTPUT, state.DATA / LOCATION_RECORD)
    except (OSError, ValueError) as error:
        logging.warning("Could not read the image location (%s)", type(error).__name__)
        return None


def output_file(name, *, topic=None, strict=False, workflow_source=False):
    if not workflow_source or any(
        Path(name).is_relative_to(root) for root in (OUTPUT_ROOT, EARLIER_OUTPUT_ROOT)
    ):
        try:
            state.OUTPUT.stat()
        except FileNotFoundError:
            return None
        except OSError:
            pass  # The location check reports unreadable paths.
        code = output_location()
        tagged = IMAGE_CODE.search(name.rsplit("/", 1)[-1])
        if code is None or (tagged[1] if tagged else "") != code:
            if strict:
                raise ComfyError(
                    "image_location_unknown" if code is None else "image_other_location"
                )
            return None
    if topic is not None:
        return find_image(state.OUTPUT, *topic, name)
    name = current_path(name)
    place = split_output(name)
    try:
        path = safe_path(state.OUTPUT, name)
        if path is None or path == state.OUTPUT / OUTPUT_ROOT / LOCATION_FILE:
            return None
        if path.is_file():
            return path
        # The host can rename a folder, as long as its number stays. If the folder is
        # still there, the image was deleted, and another folder's image would be a
        # different one.
        folder = state.OUTPUT.joinpath(*path.relative_to(state.OUTPUT).parts[:3])
        if place is None or folder.is_dir():
            return None
    except OSError:
        return None
    return find_image(state.OUTPUT, *place)


def image_button_name(path):
    """Name an image for its buttons, which can hold only 64 bytes.

    "@" stands for the folder of the topic that the photo was sent to.
    """
    name = path.relative_to(state.OUTPUT).as_posix()
    place = split_output(name)
    return f"@{place[2]}" if place else name


def place_images(workflow, folder, *, fresh=False):
    """Save a job's images in this folder. The workflow file does not change."""

    code = output_location()
    suffix = "-" + uuid4().hex[:12] if fresh else ""

    def place(prefix):
        parent, _, name = place_prefix(prefix, folder).rpartition("/")
        name = PREFIX_CODE.sub("", name) or "ComfyUI"
        placed = f"{parent}/{name}{suffix}" + (f"~~{code}" if code else "")
        if has_links(state.OUTPUT, placed):
            raise ComfyError("output_link")
        return placed

    if "nodes" in workflow:
        for node in workflow["nodes"]:
            if node["type"] == "SaveImage":
                prefix = get_widget(node, "filename_prefix")
                if isinstance(prefix, str):
                    set_widget(node, "filename_prefix", place(prefix))
        return code
    for key in graph_nodes(workflow, "SaveImage"):
        inputs = workflow[key]["inputs"]
        if isinstance(prefix := inputs.get("filename_prefix"), str):
            inputs["filename_prefix"] = place(prefix)
    for key in graph_nodes(workflow, "LoadImage"):
        inputs = workflow[key]["inputs"]
        image = inputs.get("image")
        if isinstance(image, str) and image.endswith(" [output]"):
            name = image.removesuffix(" [output]")
            if (path := output_file(name, strict=True, workflow_source=True)) is None:
                raise ComfyError("image_missing")
            inputs["image"] = f"{path.relative_to(state.OUTPUT).as_posix()} [output]"
    return code
