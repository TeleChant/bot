"""Resolve an output image to its editable ComfyUI sampler and dependencies."""

from copy import deepcopy
from dataclasses import dataclass
from math import isfinite
import re

MAX_SEED = 2**64 - 1
FIELDS = (
    "positive",
    "negative",
    "ckpt_name",
    "sampler_name",
    "steps",
    "cfg",
    "seed",
    "size",
)
SAMPLER_FIELDS = ("sampler_name", "steps", "cfg", "seed")


class MissingSelectedImage(ValueError):
    pass


IMAGE_INPUTS = {
    "SaveImage": "images",
    "VAEDecode": "samples",
    "VAEEncode": "pixels",
    "KSampler": "latent_image",
    "ImageScale": "image",
    "ImageScaleBy": "image",
    "ImageUpscaleWithModel": "image",
}


def reference(value):
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], str)
        and type(value[1]) is int
    ):
        return value[0]


def link(node, name):
    return reference(node["inputs"].get(name))


def image_input(node):
    kind = node["class_type"]
    if kind == "ComfySwitchNode":
        switch = node["inputs"].get("switch")
        if type(switch) is bool:
            return "on_true" if switch else "on_false"
    return IMAGE_INPUTS.get(kind)


def batch_count(graph, key, seen=frozenset()):
    if key not in graph or key in seen:
        return None
    seen = seen | {key}
    node = graph[key]
    kind = node["class_type"]
    if kind == "EmptyLatentImage":
        count = node["inputs"].get("batch_size", 1)
        return count if type(count) is int and count > 0 else None
    if kind == "LoadImage":
        return 1
    if kind == "ImageBatch":
        left = batch_count(graph, link(node, "image1"), seen)
        right = batch_count(graph, link(node, "image2"), seen)
        return left + right if left is not None and right is not None else None
    return batch_count(graph, link(node, image_input(node)), seen)


def choose_batch_input(graph, node, index, count):
    if index is None:
        raise ValueError("Output index unknown")
    left = link(node, "image1")
    right = link(node, "image2")
    left_count = batch_count(graph, left)
    right_count = batch_count(graph, right)
    if count is not None and left_count is None and right_count is not None:
        left_count = count - right_count
    if left_count is None or left_count <= 0:
        raise ValueError("Image branch size unknown")
    if index < left_count:
        return "image1", index, left_count
    index -= left_count
    if right_count is not None and index >= right_count:
        raise ValueError("Image branch index out of bounds")
    return "image2", index, right_count


def trace(graph, root, index, count):
    paths, bypass = [], {}
    key = root
    while key in graph and key not in paths:
        paths.append(key)
        node = graph[key]
        kind = node["class_type"]
        if kind in ("EmptyLatentImage", "LoadImage"):
            return paths, bypass
        if kind == "ImageBatch":
            field, index, count = choose_batch_input(graph, node, index, count)
        else:
            field = image_input(node)
        source = link(node, field)
        if kind in ("ComfySwitchNode", "ImageBatch"):
            bypass[key] = node["inputs"][field]
        key = source
    raise ValueError("Image pipeline unknown")


def retain_output(graph, root, bypass):
    reduced = {}
    pending = [root]
    while pending:
        key = pending.pop()
        if key in reduced:
            continue
        node = deepcopy(graph[key])
        for name, value in node["inputs"].items():
            source = reference(value)
            hops = set()
            while source in bypass and source not in hops:
                hops.add(source)
                value = bypass[source]
                source = reference(value)
            if source in hops:
                raise ValueError("Image pipeline cycle")
            node["inputs"][name] = value
            if source is not None:
                pending.append(source)
        reduced[key] = node
    return reduced


def has_standby_hires(graph, bypass):
    if "108" not in bypass or graph["108"]["inputs"].get("switch") is not False:
        return False
    pipeline = (
        ("107", "ImageUpscaleWithModel", "image", "106"),
        ("106", "VAEDecode", "samples", "105"),
        ("105", "KSampler", "latent_image", "104"),
        ("104", "VAEEncode", "pixels", "103"),
        ("103", "ImageScale", "image", "102"),
        ("102", "ImageUpscaleWithModel", "image", link(graph["108"], "on_false")),
    )
    if link(graph["108"], "on_true") != "107":
        return False
    for key, kind, field, source in pipeline:
        node = graph.get(key)
        if node is None or node["class_type"] != kind or link(node, field) != source:
            return False
    return graph.get("101", {}).get("class_type") == "UpscaleModelLoader"


def parsed_value(field, value):
    if field == "seed":
        return value if type(value) is int and 0 <= value <= MAX_SEED else None
    if field == "steps":
        return value if type(value) is int and value > 0 else None
    if field == "cfg":
        return (
            value
            if type(value) in (int, float) and isfinite(value) and value >= 0
            else None
        )
    if field in ("ckpt_name", "sampler_name"):
        return value if isinstance(value, str) and value else None
    return value if isinstance(value, str) else None


def dimensions(node):
    size = tuple(node["inputs"].get(axis) for axis in ("width", "height"))
    return size if all(type(side) is int and side > 0 for side in size) else None


def parse_input(field, text):
    if field in ("positive", "negative"):
        return "" if text == "-" else text
    if field == "size":
        match = re.fullmatch(r"([0-9]{1,4})\s*[x×X]\s*([0-9]{1,4})", text)
        if match:
            size = tuple(map(int, match.groups()))
            if all(64 <= side <= 4096 and side % 8 == 0 for side in size):
                return size
    elif field == "seed":
        if re.fullmatch(r"[0-9]{1,20}", text):
            return parsed_value(field, int(text))
    elif field == "steps":
        if re.fullmatch(r"[0-9]{1,3}", text) and 1 <= int(text) <= 150:
            return int(text)
    elif field == "cfg":
        try:
            number = float(text)
        except ValueError:
            return None
        return number if 0 <= number <= 30 else None
    return None


@dataclass
class Source:
    graph: dict
    sampler: str
    checkpoint: str
    size_node: str
    output_scales: tuple
    prompt_nodes: dict
    values: dict
    batch: bool
    selected_image: str | None
    hires: bool
    standby_hires: bool

    def workflow(self, values):
        graph = deepcopy(self.graph)
        graph[self.checkpoint]["inputs"]["ckpt_name"] = values["ckpt_name"]
        graph[self.sampler]["inputs"].update(
            {name: values[name] for name in SAMPLER_FIELDS}
        )
        for field, nodes in self.prompt_nodes.items():
            for node in nodes:
                graph[node]["inputs"]["text"] = values[field]
        size_node = graph[self.size_node]["inputs"]
        old_size = dimensions(graph[self.size_node])
        size_node.update(zip(("width", "height"), values["size"]))
        if old_size and old_size != values["size"]:
            for node in self.output_scales:
                size = graph[node]["inputs"]
                for axis, old, new in zip(
                    ("width", "height"), old_size, values["size"]
                ):
                    size[axis] = max(8, round(size[axis] * new / old / 8) * 8)
        for node in graph.values():
            if node["class_type"] == "EmptyLatentImage":
                node["inputs"]["batch_size"] = 1
        return graph


def inspect_output(graph, base_prompts, output_ref, selected_available):
    if output_ref is None:
        roots = [
            key for key, node in graph.items() if node["class_type"] == "SaveImage"
        ]
        if len(roots) != 1:
            raise ValueError("Output node unknown")
        root, index, count = roots[0], None, None
    else:
        root, index, count = output_ref
        if graph[root]["class_type"] != "SaveImage" or not 0 <= index < count:
            raise ValueError("Output node unknown")
    paths, bypass = trace(graph, root, index, count)
    leaf = graph[paths[-1]]
    selected = leaf["inputs"]["image"] if leaf["class_type"] == "LoadImage" else None
    if selected is not None and not selected_available(selected):
        raise MissingSelectedImage
    standby_hires = has_standby_hires(graph, bypass)
    if standby_hires:
        del bypass["108"]
    graph = retain_output(graph, root, bypass)
    paths = [key for key in paths if key not in bypass]
    samplers = [key for key in paths if graph[key]["class_type"] == "KSampler"]
    sampler = samplers[0]
    primary = graph[sampler]
    checkpoint = link(primary, "model")
    if graph[checkpoint]["class_type"] != "CheckpointLoaderSimple":
        raise ValueError("Checkpoint source unknown")
    size_node = next(
        key
        for key in paths[paths.index(sampler) + 1 :]
        if graph[key]["class_type"] in ("EmptyLatentImage", "ImageScale")
    )
    if (
        graph[size_node]["class_type"] == "ImageScale"
        and graph[link(primary, "latent_image")]["class_type"] != "VAEEncode"
    ):
        raise ValueError("Sampler resolution unknown")
    values = {
        name: parsed_value(name, primary["inputs"].get(name)) for name in SAMPLER_FIELDS
    }
    values["ckpt_name"] = parsed_value(
        "ckpt_name", graph[checkpoint]["inputs"].get("ckpt_name")
    )
    values["size"] = dimensions(graph[size_node])
    prompt_nodes = {}
    for field in ("positive", "negative"):
        nodes = {link(graph[key], field) for key in samplers}
        if any(graph[key]["class_type"] != "CLIPTextEncode" for key in nodes):
            raise ValueError("Prompt source unknown")
        prompt_nodes[field] = nodes
        original = {base_prompts.get(key) for key in nodes}
        values[field] = original.pop() if len(original) == 1 else None
    if prompt_nodes["positive"] & prompt_nodes["negative"]:
        raise ValueError("Prompt inputs overlap")
    scales = tuple(
        key
        for key in paths[: paths.index(sampler)]
        if graph[key]["class_type"] == "ImageScale" and dimensions(graph[key])
    )
    batch = (batch_count(graph, paths[-1]) or 1) > 1
    return Source(
        graph,
        sampler,
        checkpoint,
        size_node,
        scales,
        prompt_nodes,
        values,
        batch,
        selected,
        len(samplers) > 1 or selected is not None,
        standby_hires,
    )
