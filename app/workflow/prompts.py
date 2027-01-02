"""Build and update workflow prompts and reroll settings."""

import random
import re

from app.workflow.canvas import (
    BASE_PROMPT,
    HIRES_SAMPLER,
    HIRES_SWITCH,
    PROMPT_COMMENT,
    TUNE_PROMPT,
    graph_nodes,
    hires_node,
    prompt_node,
)
from app.workflow.tune_graph import IMAGE_INPUTS
from app.workflow.tune_graph import link as graph_link
from app.workflow.upscale import is_hires, sync_hires
from app.workflow.workflow_defaults import (
    HIRES_NODES,
    find_node,
    get_widget,
    set_widget,
)


def tidy_prompt(text):
    """整理成 "aaa, bbb, ccc"：小寫，換行與全形逗號當成逗號，去掉多餘的空白與逗號。"""
    text = re.sub(r"([(\[])\s+|\s+(?=[)\]])", r"\1", text.lower())
    tags = (" ".join(tag.split()) for tag in re.split(r"[,，、\r\n]", text))
    return ", ".join(tag for tag in tags if tag)


def prompt_parts(text):
    """Split into (term, separator, key) at commas and line breaks outside brackets.

    Terms with brackets or escapes have no key and are always kept. Return an empty
    list if comments or unmatched brackets make the boundaries uncertain.
    """
    if PROMPT_COMMENT.search(text):
        return []
    parts, open_brackets = [], []
    start, plain = 0, True
    token = r"\\.?|[(\[{)\]}]|\r\n|[,，、\r\n]|\Z"
    for match in re.finditer(token, text, re.DOTALL):
        mark = match[0]
        if mark.startswith("\\"):
            plain = False
        elif mark and mark in "([{":
            open_brackets.append(")]}"["([{".index(mark)])
            plain = False
        elif mark and mark in ")]}":
            if not open_brackets or open_brackets.pop() != mark:
                return []
        elif not open_brackets:
            term = text[start : match.start()]
            parts.append((term, mark, term.strip().casefold() if plain else None))
            start, plain = match.end(), True
    return [] if open_brackets else parts


def close_braces(text):
    """Close open choice groups, which would otherwise absorb the next layer."""
    depth, mark = 0, ""
    for mark in re.findall(r"\\.?|[{}]", text, re.DOTALL):
        if mark == "{":
            depth += 1
        elif mark == "}" and depth:
            depth -= 1
    if depth and mark == "\\":  # Keep a final backslash from escaping the brace.
        text += " "
    return text + "}" * depth


def merge_prompts(forced, text):
    """Put forced layers before the prompt and send each repeated plain term once."""
    # Comments never reach the model, but they could hide the layers that follow.
    # A space disables an opening marker that has no end.
    layers = [
        PROMPT_COMMENT.sub("", layer).replace("/*", "/ *").strip() for layer in forced
    ]
    sent, merged = set(), []
    for index, layer in enumerate([*layers, text]):
        parts = prompt_parts(layer)
        kept = [part for part in parts if not part[2] or part[2] not in sent]
        if not any(term.strip() for term, _, _ in kept):
            layer = "" if parts else layer
        elif len(kept) < len(parts):
            tail_dropped = kept[-1] is not parts[-1]
            while tail_dropped and not kept[-1][0].strip():
                kept.pop()
            layer = "".join(term + separator for term, separator, _ in kept)
            if tail_dropped:
                layer = layer.removesuffix(kept[-1][1])
            if kept[0] is not parts[0]:
                layer = layer.lstrip()
        if index < len(layers):
            layer = close_braces(layer)
        if layer.strip():
            merged.append(layer)
        sent.update(key for _, _, key in parts if key)
    return ", ".join(merged)


def build_workflow(workflow, text):
    set_widget(prompt_node(workflow, "positive"), "text", tidy_prompt(text))
    negative = prompt_node(workflow, "negative")  # 網頁也能改負向詞，送出前再整理一次
    set_widget(negative, "text", tidy_prompt(get_widget(negative, "text")))
    sampler = find_node(workflow, "KSampler")
    # comfy CLI 會照存檔的 seed 執行，不會自己套用 randomize
    if get_widget(sampler, "control_after_generate") == "randomize":
        set_widget(sampler, "seed", random.randrange(2**64))
    sync_hires(workflow)
    return workflow


def prompt_nodes(workflow, side):
    """Return the prompt nodes that the Bot writes, by ID."""
    if "nodes" in workflow:
        samplers = [find_node(workflow, "KSampler")]
        if second := hires_node(workflow, HIRES_SAMPLER):
            samplers.append(second)
        nodes = [prompt_node(workflow, side, sampler) for sampler in samplers]
        return {str(node["id"]): node for node in nodes}
    return {
        key: workflow[key]
        for key in {
            workflow[sampler]["inputs"][side][0]
            for sampler in graph_nodes(workflow, "KSampler")
        }
    }


CHOICE_DELIMITER = re.compile(r"(\\+)([{}|])?|([{}|])")
LITERAL_DELIMITER = re.compile(r"\\([{}|])")


def process_dynamic_prompt(text):
    """Resolve the canvas prompt syntax before a job reaches ComfyUI."""
    text = PROMPT_COMMENT.sub("", text)
    root = []
    levels = [[root]]
    start = 0
    for match in CHOICE_DELIMITER.finditer(text):
        slashes, escaped, bare = match.groups()
        mark = escaped or bare
        if mark is None:
            continue
        slashes = slashes or ""
        parts = levels[-1][-1]
        parts.append(text[start : match.start()])
        if len(slashes) % 2 or (len(levels) == 1 and mark != "{"):
            parts.append(match[0])
        else:
            parts.append(slashes)
            if mark == "{":
                options = [[]]
                parts.append(options)
                levels.append(options)
            elif mark == "|":
                levels[-1].append([])
            else:
                levels.pop()
        start = match.end()
    levels[-1][-1].append(text[start:])

    def render(parts):
        fragments = []
        for item in parts:
            if isinstance(item, str):
                fragments.append(item)
            else:
                option = item[0] if len(item) == 1 else random.choice(item)
                fragments.append(render(option))
        return LITERAL_DELIMITER.sub(r"\1", "".join(fragments))

    return render(root)


def settle_prompt(text):
    """Return the text that is sent, and a form that always converts to it."""
    sent = process_dynamic_prompt(text)
    settled = re.sub(r"([{}|])", r"\\\1", sent)
    # A chosen option can complete // or /*. A single choice keeps it from being read
    # as a comment.
    settled = re.sub(r"(?<=/)([/*])", r"{\1}", settled)
    if process_dynamic_prompt(settled) != sent:
        raise ValueError("Conversion would change the prompt again")
    return sent, settled


def settle_bot_prompts(workflow, forced):
    """Fix the positive prompts that the Bot wrote and return its text in them.

    The first sampler's prompt is the user's. Other prompts belong to the host, so
    only the forced prompts before them count.
    """
    canvas = "nodes" in workflow
    if not canvas:
        # An image's workflow is sent as it is, so check the prompts that made it.
        try:
            traced, _ = positive_prompts(workflow)
        except (LookupError, StopIteration, RuntimeError, TypeError, ValueError):
            traced = []  # Another node hides the path. Use the rules below.
        if traced and all(isinstance(text, str) for text in traced):
            return traced
    written = prompt_nodes(workflow, "positive")
    if canvas:
        main = str(prompt_node(workflow, "positive")["id"])
    else:
        # Use the same rule as find_node: the hires stage is never the main sampler.
        hires = set(map(str, HIRES_NODES))
        samplers = graph_nodes(workflow, "KSampler")
        sampler = next(
            # Conversion gives nodes inside a subgraph an ID with a colon.
            (key for key in samplers if key not in hires and ":" not in key),
            samplers[0],
        )
        main = workflow[sampler]["inputs"]["positive"][0]

    def read(node):
        return get_widget(node, "text") if canvas else node["inputs"].get("text")

    main_text = read(written[main])
    prefix = merge_prompts(forced, "")
    prompts = []
    for key, node in written.items():
        text = read(node)
        linked = canvas and any(
            slot["name"] == "text" and slot.get("link") is not None
            for slot in node["inputs"]
        )
        # A link can be bypassed, which sends the text saved in the node instead.
        if not isinstance(text, str) or (linked and key == main):
            if key == main:
                raise ValueError("Another node supplies the prompt")
            continue
        if key != main and text != main_text and not prefix:
            continue  # The Bot wrote nothing here.
        parts = [text]
        # Tuning writes the user's prompt to every stage.
        if key != main and text != main_text and text.startswith(prefix):
            parts = [prefix, text[len(prefix) :]]
        if canvas:
            settled = [settle_prompt(part) for part in parts]
            fixed = "".join(part for _, part in settled)
            if settle_prompt(fixed)[0] != "".join(sent for sent, _ in settled):
                raise ValueError("Conversion would join the prompt's parts")
            set_widget(node, "text", fixed)
            parts = [sent for sent, _ in settled]
        prompts.append(parts[0])
    return prompts


def positive_prompts(workflow):
    canvas = "nodes" in workflow
    kind = "type" if canvas else "class_type"
    nodes = workflow
    if canvas:
        nodes = {
            str(node["id"]): node
            for node in workflow["nodes"]
            if node.get("mode", 0) not in (2, 4)
        }
        links = {link[0]: str(link[1]) for link in workflow["links"]}

    def source(node, name):
        if canvas:
            slot = next(slot for slot in node["inputs"] if slot["name"] == name)
            return links[slot["link"]]
        return graph_link(node, name)

    def value(node, name):
        return get_widget(node, name) if canvas else node["inputs"][name]

    outputs = frozenset(key for key, node in nodes.items() if node[kind] == "SaveImage")
    pending, seen, prompts = list(outputs), set(), []
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        node = nodes[key]
        node_type = node[kind]
        if node_type in ("LoadImage", "EmptyLatentImage"):
            continue
        if node_type in ("KSampler", "KSamplerAdvanced"):
            prompt = nodes[source(node, "positive")]
            if prompt[kind] != "CLIPTextEncode":
                raise ValueError("Unrecognized positive conditioning")
            prompts.append(value(prompt, "text"))
            inputs = ("latent_image",)
        elif node_type == "ComfySwitchNode":
            switch = value(node, "switch")
            if type(switch) is not bool:
                raise ValueError("Unrecognized image switch")
            inputs = ("on_true" if switch else "on_false",)
        elif node_type == "ImageBatch":
            inputs = ("image1", "image2")
        else:
            inputs = (IMAGE_INPUTS[node_type],)
        pending.extend(source(node, name) for name in inputs)
    return prompts, outputs


def apply_group_prompts(
    workflow, default_negative, forced_prompts, *, record_base=(), verified_positive=()
):
    """Record each original prompt in full, then add the forced layers before it."""
    for side in ("positive", "negative"):
        forced = [text for text in forced_prompts[side] if text]
        if side == "positive" and not (
            forced or side in record_base or verified_positive
        ):
            continue
        if "nodes" in workflow:
            for node_id, node in prompt_nodes(workflow, side).items():
                text = (
                    default_negative if side == "negative" else get_widget(node, "text")
                )
                if forced or side in record_base:
                    if workflow.get("extra") is None:
                        workflow["extra"] = {}
                    if forced:
                        workflow["extra"].setdefault(BASE_PROMPT, {})[node_id] = text
                    if side in record_base:
                        workflow["extra"].setdefault(TUNE_PROMPT, {})[node_id] = text
                set_widget(node, "text", merge_prompts(forced, text))
        else:
            for key, node in prompt_nodes(workflow, side).items():
                verified = side in record_base or (
                    side == "positive" and key in verified_positive
                )
                if side == "positive" and not (forced or verified):
                    continue
                if node["class_type"] != "CLIPTextEncode":
                    raise ValueError(
                        f"The KSampler {side} input must come from CLIPTextEncode"
                    )
                text = (
                    default_negative if side == "negative" else node["inputs"]["text"]
                )
                if forced or verified:
                    metadata = node.get("_meta") or {}
                    if forced:
                        metadata[BASE_PROMPT] = text
                    if verified:
                        metadata[TUNE_PROMPT] = text
                    node["_meta"] = metadata
                node["inputs"]["text"] = merge_prompts(forced, text)


def reroll(graph):
    seed = random.randrange(2**64)
    for key in graph_nodes(graph, "KSampler"):
        graph[key]["inputs"]["seed"] = seed
    # 再來 1 張／4 張的按鈕以單張為一個工作。
    latents = graph_nodes(graph, "EmptyLatentImage")
    for key in latents:
        graph[key]["inputs"]["batch_size"] = 1
    if latents and is_hires(graph) and "102" in graph:
        inputs = graph["102"]["inputs"]
        source, _ = inputs["image"]
        image = graph[source]
        if image["class_type"] == "LoadImage" and image["inputs"]["image"].endswith(
            " [output]"
        ):
            if str(HIRES_SWITCH) in graph:
                inputs["image"] = graph[str(HIRES_SWITCH)]["inputs"]["on_false"]
            else:
                [decode] = [
                    key for key in graph_nodes(graph, "VAEDecode") if key != "106"
                ]
                inputs["image"] = [decode, 0]
            del graph[source]
    return graph
