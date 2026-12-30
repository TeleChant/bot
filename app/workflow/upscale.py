"""Manage hires settings and workflow upscaler assignments."""

from app.workflow.canvas import (
    HIRES_RESIZE,
    HIRES_SAMPLER,
    HIRES_SWITCH,
    graph_nodes,
    hires_node,
)
from app.workflow.tune_graph import link as graph_link
from app.workflow.workflow_defaults import (
    HIRES_UPSCALER,
    UPSCALER_PLACEHOLDER,
    find_node,
    get_widget,
    set_widget,
    upscale_loaders,
)

# 高清重繪：放大後用低強度重畫補細節，再用放大模型輸出成重繪尺寸的 2 倍
HIRES_SCALE, HIRES_DENOISE = 1.5, 0.4


def hires_size(width, height):
    return [round(side * HIRES_SCALE / 8) * 8 for side in (width, height)]


def hires_steps(steps):
    return max(12, steps // 2)


def sync_hires(workflow):
    """直出高清的重繪沿用主要的生圖設定。"""
    if not hires_node(workflow, HIRES_SWITCH):
        return
    sampler, second = find_node(workflow, "KSampler"), hires_node(
        workflow, HIRES_SAMPLER
    )
    for name in ("seed", "cfg", "sampler_name", "scheduler"):
        set_widget(second, name, get_widget(sampler, name))
    set_widget(second, "steps", hires_steps(get_widget(sampler, "steps")))
    latent = find_node(workflow, "EmptyLatentImage")
    for name, value in zip(
        ("width", "height"),
        hires_size(get_widget(latent, "width"), get_widget(latent, "height")),
    ):
        set_widget(hires_node(workflow, HIRES_RESIZE), name, value)


def is_hires(graph):
    if str(HIRES_SWITCH) in graph:
        return graph[str(HIRES_SWITCH)]["inputs"]["switch"]
    samplers = graph_nodes(graph, "KSampler")
    return len(samplers) > 1 or any(
        graph.get(graph_link(graph[key], "latent_image"), {}).get("class_type")
        == "VAEEncode"
        for key in samplers
    )


def upscale_assignments(workflow):
    canvas = "nodes" in workflow
    loaders = {
        id(node) for node in upscale_loaders(workflow, include_custom_outputs=True)
    }
    nodes = (
        ((str(node["id"]), node) for node in workflow["nodes"])
        if canvas
        else workflow.items()
    )
    return {
        key: get_widget(node, "model_name") if canvas else node["inputs"]["model_name"]
        for key, node in nodes
        if id(node) in loaders
    }


def upscale_names(workflow):
    return tuple(dict.fromkeys(upscale_assignments(workflow).values()))


def apply_upscalers(workflow, model):
    if not model:
        return
    for loader in upscale_loaders(workflow, include_custom_outputs=True):
        if "nodes" in workflow:
            set_widget(loader, "model_name", model)
        else:
            loader["inputs"]["model_name"] = model


def dynamic_upscaler(workflow):
    names = tuple(
        name for name in upscale_names(workflow) if name != UPSCALER_PLACEHOLDER
    )
    if len(names) == 1:
        return names[0]
    if not names:
        # A workflow without a hires branch keeps the installed model here.
        name = (workflow.get("extra") or {}).get(HIRES_UPSCALER)
        return None if name == UPSCALER_PLACEHOLDER else name
    return None
