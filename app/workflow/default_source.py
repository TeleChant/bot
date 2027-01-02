"""Recognize supported copies and image metadata of the shipped workflow."""

import json
import re
from copy import deepcopy
from math import isfinite

from PIL import Image

from app.paths import ASSETS
from app.storage.output_folders import CODE, EARLIER, ROOT, split_output
from app.workflow.canvas import BASE_PROMPT, TUNE_PROMPT, TUNE_RESULT
from app.workflow.tune_graph import MAX_SEED
from app.workflow.upscale import sync_hires
from app.workflow.workflow_defaults import (
    HIRES_UPSCALER,
    WIDGETS,
    earlier_example,
    get_widget,
    omit_example_hires,
    set_widget,
)

EXAMPLE = ASSETS / "examples" / "text-to-image-hires.json"
EDITABLE = {
    4: ("ckpt_name",),
    5: ("text",),
    6: ("seed", "steps", "cfg", "sampler_name"),
    7: ("text",),
    10: ("width", "height", "batch_size"),
    11: ("width", "height"),
    101: ("model_name",),
    108: ("switch",),
}
PROMPT_IDS = {"5", "7"}
PLACED_STEM = re.compile(rf"(?:{ROOT}|{EARLIER})(?:-[0-9a-f]{{12}})?(?:~~{CODE})?")


def same_json(left, right):
    """Keep JSON types distinct, including numbers and booleans in links."""
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def setting_value(name, value):
    if name == "switch":
        return type(value) is bool
    if name == "seed":
        return type(value) is int and 0 <= value <= MAX_SEED
    if name in ("steps", "width", "height", "batch_size"):
        return type(value) is int and value > 0
    if name == "cfg":
        return type(value) in (int, float) and isfinite(value) and value >= 0
    return isinstance(value, str) and (name == "text" or bool(value))


def placed_prefix(prefix):
    if not isinstance(prefix, str) or "\\" in prefix:
        return False
    parts = prefix.split("/")
    if len(parts) != 4 or any(part in ("", ".", "..") for part in parts):
        return False
    place = split_output(prefix)
    return place is not None and PLACED_STEM.fullmatch(place[2]) is not None


def apply_expected_edits(example, workflow, *, rendered):
    """Reproduce only edits made by setup, settings, prompting and output placement."""
    actual = {node["id"]: node for node in workflow["nodes"]}
    for node in example["nodes"]:
        source = actual[node["id"]]
        for name in EDITABLE.get(node["id"], ()):
            value = get_widget(source, name)
            if not setting_value(name, value):
                return False
            set_widget(node, name, value)
        if rendered and node["id"] == 9:
            prefix = get_widget(source, "filename_prefix")
            if placed_prefix(prefix):
                set_widget(node, "filename_prefix", prefix)

    extra = workflow["extra"]
    expected_extra = example["extra"]
    upscaler = extra.get(HIRES_UPSCALER)
    if 101 not in actual and isinstance(upscaler, str) and upscaler:
        expected_extra[HIRES_UPSCALER] = upscaler
    if extra.get(TUNE_RESULT) is True:
        expected_extra[TUNE_RESULT] = True
    for key in (BASE_PROMPT, TUNE_PROMPT):
        if key in extra:
            prompts = extra[key]
            if (
                not isinstance(prompts, dict)
                or not prompts
                or prompts.keys() - PROMPT_IDS
                or not all(isinstance(text, str) for text in prompts.values())
            ):
                return False
            expected_extra[key] = prompts
    return True


def is_shipped_workflow(workflow, *, rendered=False):
    """Match a complete stock canvas before submission or with its placed output."""
    if not isinstance(workflow, dict) or "nodes" not in workflow:
        return False
    try:
        full = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        plain = deepcopy(full)
        omit_example_hires(plain)
        for example in (full, earlier_example(full), plain, earlier_example(plain)):
            if len(example["nodes"]) != len(workflow["nodes"]):
                continue
            if not apply_expected_edits(example, workflow, rendered=rendered):
                return False
            if same_json(example, workflow):
                return True
            # Group settings may have been applied before build_workflow syncs Hires.
            sync_hires(example)
            if same_json(example, workflow):
                return True
    except (
        AttributeError,
        LookupError,
        OSError,
        OverflowError,
        StopIteration,
        TypeError,
        ValueError,
    ):
        return False
    return False


def matches_stock_api(workflow, graph):
    """Compare the exact nodes, socket connections and executable widget inputs."""
    nodes = {str(node["id"]): node for node in workflow["nodes"]}
    if not isinstance(graph, dict) or graph.keys() != nodes.keys():
        return False
    edges = {edge[0]: [str(edge[1]), edge[2]] for edge in workflow["links"]}
    for key, node in nodes.items():
        prompt_node = graph[key]
        if prompt_node.keys() - {"class_type", "inputs", "_meta"}:
            return False
        kind = node["type"]
        if prompt_node["class_type"] != kind:
            return False
        if "_meta" in prompt_node and prompt_node["_meta"] != {
            "title": node.get("title", kind)
        }:
            return False
        inputs = prompt_node["inputs"]
        expected = {
            slot["name"]: edges[slot["link"]]
            for slot in node["inputs"]
            if slot["link"] is not None
        }
        for name in WIDGETS.get(kind, ()):
            if name == "text":
                # The CLI settles prompt syntax before recording the API prompt.
                if not isinstance(inputs.get(name), str):
                    return False
                expected[name] = inputs[name]
            elif name != "control_after_generate":
                expected[name] = get_widget(node, name)
        if not same_json(expected, inputs):
            return False
    return True


def is_shipped_image(path, graph):
    """Recognize a PNG with both matching stock canvas and API evidence."""
    try:
        with Image.open(path) as image:
            if image.format != "PNG":
                return False
            workflow = json.loads(image.info["workflow"])
            prompt = json.loads(image.info["prompt"])
        if not is_shipped_workflow(workflow, rendered=True) or not matches_stock_api(
            workflow, prompt
        ):
            return False
        if same_json(prompt, graph):
            return True
        # The image-button loader restores verified/base prompt text from the canvas.
        extra = workflow["extra"]
        original = {**extra.get(BASE_PROMPT, {}), **extra.get(TUNE_PROMPT, {})}
        for key, text in original.items():
            prompt[key]["inputs"]["text"] = text
        return same_json(prompt, graph)
    except (
        AttributeError,
        Image.DecompressionBombError,
        LookupError,
        OSError,
        OverflowError,
        SyntaxError,
        TypeError,
        ValueError,
    ):
        return False


def stock_checkpoint(workflow):
    """Read the fixed checkpoint loader of an already verified canvas or API graph."""
    try:
        if "nodes" in workflow:
            node = next(node for node in workflow["nodes"] if node["id"] == 4)
            if node["type"] != "CheckpointLoaderSimple":
                return None
            value = get_widget(node, "ckpt_name")
        else:
            node = workflow["4"]
            if node["class_type"] != "CheckpointLoaderSimple":
                return None
            value = node["inputs"]["ckpt_name"]
        return value if isinstance(value, str) and value else None
    except (AttributeError, LookupError, StopIteration, TypeError, ValueError):
        return None
