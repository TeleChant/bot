"""Defaults and optional branch from the shipped generation workflow."""

from copy import deepcopy

WORKFLOW = "workflow.local.json"
TAGGER_WORKFLOW = "tagger.local.json"
CHECKPOINT_PLACEHOLDER = "choose-a-checkpoint.safetensors"
UPSCALER_PLACEHOLDER = "choose-an-upscaler.pth"
# IDs used by workflows with a direct high-resolution pass.
HIRES_NODES = range(101, 109)
# A workflow without that pass keeps its upscaler for the Hires button in "extra".
HIRES_UPSCALER = "telecomfy_upscaler"
# 各節點 widgets_values 的欄位順序
WIDGETS = {
    "WDTagger": ["threshold"],
    "CheckpointLoaderSimple": ["ckpt_name"],
    "CLIPTextEncode": ["text"],
    "KSampler": [
        "seed",
        "control_after_generate",
        "steps",
        "cfg",
        "sampler_name",
        "scheduler",
        "denoise",
    ],
    "EmptyLatentImage": ["width", "height", "batch_size"],
    "ImageScale": ["upscale_method", "width", "height", "crop"],
    "UpscaleModelLoader": ["model_name"],
    "ComfySwitchNode": ["switch"],
    "SaveImage": ["filename_prefix"],
}
SHIPPED_NODES = {
    *(WIDGETS.keys() - {"WDTagger"}),
    *("VAEDecode", "VAEEncode", "ImageUpscaleWithModel"),
}


class WorkflowStructureError(ValueError):
    """A node or connection required to edit the generation canvas is unavailable."""


def main_nodes(workflow, name):
    return [
        node
        for node in workflow["nodes"]
        if node["type"] == name and node["id"] not in HIRES_NODES
    ]


def find_node(workflow, name):
    nodes = main_nodes(workflow, name)
    if len(nodes) != 1:
        raise WorkflowStructureError(f"工作流應該只有一個 {name} 節點")
    return nodes[0]


def named_widgets(node, values):
    # Comfy CLI uses named values when the map covers the saved widget layout.
    named = node.get("widgets_values_named")
    if isinstance(named, dict):
        positional = {
            key
            for key, value in zip(WIDGETS[node["type"]], values)
            if value is not None and key != "control_after_generate"
        }
        if positional and all(named.get(key) is not None for key in positional):
            return named
    return {}


def get_widget(node, name):
    values = node["widgets_values"]
    if isinstance(values, dict):
        return values[name]
    if (
        name != "control_after_generate"
        and (named := named_widgets(node, values)).get(name) is not None
    ):
        return named[name]
    return values[WIDGETS[node["type"]].index(name)]


def set_widget(node, name, value):
    """新版 ComfyUI 同時存 widgets_values 與 widgets_values_named，網頁讀後者，兩份都要改。"""
    values = node["widgets_values"]
    if isinstance(values, dict):
        values[name] = value
    else:
        named = named_widgets(node, values)
        index = WIDGETS[node["type"]].index(name)
        values.extend([None] * max(0, index + 1 - len(values)))
        values[index] = value
        if named:
            named[name] = value
        else:
            node.pop("widgets_values_named", None)


def saves_image(workflow):
    """Return whether the main sampler leads to a saved image.

    Nodes that do not come with TeleChant can save images too, so they decide nothing.
    """
    nodes = {node["id"]: node["type"] for node in workflow["nodes"]}
    if set(nodes.values()) - SHIPPED_NODES:
        return True
    pending = [find_node(workflow, "KSampler")["id"]]
    seen = set()
    while pending:
        key = pending.pop()
        if nodes.get(key) == "SaveImage":
            return True
        if key in nodes and key not in seen:
            seen.add(key)
            pending += [link[3] for link in workflow["links"] if link[1] == key]
    return False


def rename_model(node, name, old, new):
    """Replace a model where a node names it, and leave everything else alone."""
    values = node["widgets_values"]
    index = WIDGETS[node["type"]].index(name)
    key = name if isinstance(values, dict) else index
    if (isinstance(values, dict) or index < len(values)) and values[key] == old:
        values[key] = new
    named = node.get("widgets_values_named")
    if isinstance(named, dict) and named.get(name) == old:
        named[name] = new


def rename_upscaler(workflow, old, new):
    for node in upscale_loaders(workflow, include_custom_outputs=True):
        rename_model(node, "model_name", old, new)
    extra = workflow.get("extra")
    if isinstance(extra, dict) and extra.get(HIRES_UPSCALER) == old:
        extra[HIRES_UPSCALER] = new


def fill_models(workflow, *, checkpoint=None, missing=(), upscaler=None):
    """Write chosen models into a workflow. Models that the user chose stay."""
    if checkpoint:
        node = find_node(workflow, "CheckpointLoaderSimple")
        if get_widget(node, "ckpt_name") in (CHECKPOINT_PLACEHOLDER, *missing):
            set_widget(node, "ckpt_name", checkpoint)
    if not upscaler:
        return
    loaders = upscale_loaders(workflow, include_custom_outputs=True)
    for node in loaders:
        if get_widget(node, "model_name") == UPSCALER_PLACEHOLDER:
            set_widget(node, "model_name", upscaler)
    if not loaders:
        workflow["extra"] = {
            HIRES_UPSCALER: upscaler,
            **(workflow.get("extra") or {}),
        }


def upscale_loaders(workflow, *, include_custom_outputs=False):
    """Resolve model loaders connected to the hires switch or custom outputs."""
    canvas = "nodes" in workflow
    if canvas:
        kind = "type"
        nodes = {str(node["id"]): node for node in workflow["nodes"]}
        links = {link[0]: str(link[1]) for link in workflow["links"]}

        def upstream(node):
            return {
                slot["name"]: links[slot["link"]]
                for slot in node.get("inputs", ())
                if slot.get("link") in links
            }

    else:
        kind = "class_type"
        nodes = workflow

        def upstream(node):
            return {
                name: value[0]
                for name, value in node.get("inputs", {}).items()
                if isinstance(value, list)
                and len(value) == 2
                and isinstance(value[0], str)
                and type(value[1]) is int
            }

    switch = nodes.get("108", {})
    if switch.get(kind) != "ComfySwitchNode":
        loaders = [
            node for node in nodes.values() if node.get(kind) == "UpscaleModelLoader"
        ]
        if len(loaders) <= 1:
            return loaders
        if not include_custom_outputs:
            return []
        roots = [key for key, node in nodes.items() if node.get(kind) == "SaveImage"]
    else:
        roots = [upstream(switch).get("on_true")]
    pending, seen, loaders = roots, set(), []
    while pending:
        key = pending.pop()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        node = nodes[key]
        if node.get(kind) == "UpscaleModelLoader":
            loaders.append(node)
        else:
            pending.extend(upstream(node).values())
    return loaders


def earlier_example(example):
    """Return the example as versions before the project's new name had it."""
    workflow = deepcopy(example)
    for node in workflow["nodes"]:
        if node["type"] == "SaveImage":
            rename_model(node, "filename_prefix", "TeleChant", "TeleComfy")
    return workflow


def omit_example_hires(workflow):
    """Keep the switch's normal path and remove the exclusive hires path."""
    nodes = {node["id"]: node for node in workflow["nodes"]}
    switch = nodes.get(108, {})
    if switch.get("type") != "ComfySwitchNode":
        raise ValueError("The workflow has no recognized optional hires switch.")
    links = workflow["links"]
    link_by_id = {link[0]: link for link in links}
    branches = {
        slot["name"]: link_by_id[slot["link"]]
        for slot in switch["inputs"]
        if slot["name"] in ("on_false", "on_true")
    }
    original = branches["on_false"]

    def upstream(starts, edges):
        parents = {}
        for edge in edges:
            parents.setdefault(edge[3], []).append(edge[1])
        pending, seen = list(starts), set()
        while pending:
            key = pending.pop()
            if key not in seen:
                seen.add(key)
                pending.extend(parents.get(key, ()))
        return seen

    candidate = upstream([branches["on_true"][1]], links) - upstream(
        [original[1]], links
    )
    if 108 in candidate or original[1] == 108:
        raise ValueError("The optional hires switch is cyclic.")
    rewired = [
        [link[0], original[1], original[2], *link[3:]] if link[1] == 108 else link
        for link in links
        if link[3] != 108
    ]
    protected = upstream(nodes.keys() - candidate - {108}, rewired)
    discarded = (candidate - protected) | {108}
    placeholder_loaders = {
        node["id"]
        for node in upscale_loaders(workflow)
        if UPSCALER_PLACEHOLDER in (node.get("widgets_values_named") or {}).values()
        or any(
            value == UPSCALER_PLACEHOLDER
            for value in (
                node["widgets_values"].values()
                if isinstance(node["widgets_values"], dict)
                else node["widgets_values"]
            )
        )
    }
    if placeholder_loaders - discarded:
        raise ValueError("Other nodes need the missing upscaler.")
    kept = [
        link
        for link in rewired
        if link[1] not in discarded and link[3] not in discarded
    ]
    workflow["links"] = kept
    workflow["nodes"] = [
        node for node in workflow["nodes"] if node["id"] not in discarded
    ]
    output_links = {}
    for link in kept:
        output_links.setdefault((link[1], link[2]), []).append(link[0])
    for node in workflow["nodes"]:
        for index, slot in enumerate(node.get("outputs", [])):
            if (
                isinstance(slot.get("links"), list)
                or (node["id"], index) in output_links
            ):
                slot["links"] = output_links.get((node["id"], index), [])
