"""Read workflow canvases and recover graphs from image metadata."""

import json
import re

from PIL import Image

from app.workflow.workflow_defaults import WorkflowStructureError, find_node

HIRES_RESIZE, HIRES_SAMPLER, HIRES_SWITCH = 103, 105, 108
BASE_PROMPT = "telecomfy_base_prompt"
TUNE_PROMPT = "telecomfy_verified_prompt"
TUNE_RESULT = "telecomfy_tuned"


def hires_node(workflow, node_id):
    """工作流沒有直出高清那組節點時回傳 None。"""
    return next((node for node in workflow["nodes"] if node["id"] == node_id), None)


def canvas_sources(workflow, *, validate_link=False):
    """Resolve input links, with optional destination checks for diagnostics."""
    nodes = {node["id"]: node for node in workflow["nodes"]}
    links = {link[0]: link for link in workflow["links"]}

    def source(node, name):
        index, slot = next(
            (index, slot)
            for index, slot in enumerate(node["inputs"])
            if slot["name"] == name
        )
        link_id = slot["link"]
        if link_id is None:
            return None
        link = links[link_id]
        if validate_link:
            indexed_id, _, _, target_id, target_slot, *_ = link
            if (
                type(link_id) is not type(indexed_id)
                or target_id != node["id"]
                or target_slot != index
            ):
                raise ValueError("Invalid canvas input link")
        return nodes[link[1]]

    return source


def prompt_node(workflow, side, sampler=None):
    """找出接到 KSampler 的 positive 或 negative 的 CLIP 節點。"""
    if sampler is None:
        sampler = find_node(workflow, "KSampler")
    node = canvas_sources(workflow)(sampler, side)
    if node is None or node["type"] != "CLIPTextEncode":
        raise WorkflowStructureError(
            f"The KSampler {side} input must come from CLIPTextEncode"
        )
    return node


# Comfy CLI removes these comments when it converts a workflow.
PROMPT_COMMENT = re.compile(r"/\*[\s\S]*?\*/|//.*")


def load_graph_with_base(path):
    """讀取 PNG 的工作設定，還原附加群組提示詞之前的文字。"""
    with Image.open(path) as image:
        graph = json.loads(image.info["prompt"])
        canvas = image.info.get("workflow", "")
        extra = (
            (json.loads(canvas).get("extra") or {})
            if BASE_PROMPT in canvas or TUNE_PROMPT in canvas or TUNE_RESULT in canvas
            else {}
        )
    base = {
        key: text
        for key, text in extra.get(BASE_PROMPT, {}).items()
        if isinstance(text, str)
    }
    verified = {
        key: text
        for key, text in extra.get(TUNE_PROMPT, {}).items()
        if isinstance(text, str)
    }
    tuned = extra.get(TUNE_RESULT) is True
    for key, node in graph.items():
        metadata = node.get("_meta") or {}
        if node["class_type"] == "KSampler" and metadata.get(TUNE_RESULT) is True:
            tuned = True
        if isinstance(text := metadata.pop(BASE_PROMPT, None), str):
            base[key] = text
        if isinstance(text := metadata.pop(TUNE_PROMPT, None), str):
            verified[key] = text
        if node["class_type"] == "CLIPTextEncode" and (key in verified or key in base):
            node["inputs"]["text"] = verified[key] if key in verified else base[key]
    return graph, verified, tuned


def load_graph(path):
    return load_graph_with_base(path)[0]


def graph_nodes(graph, name):
    return [key for key, node in graph.items() if node["class_type"] == name]
