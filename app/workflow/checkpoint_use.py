"""Find explicit checkpoint selections on paths to image outputs."""

from app.setup.assets import CHECKPOINT
from app.workflow.canvas import canvas_sources
from app.workflow.tune_graph import reference
from app.workflow.workflow_defaults import get_widget

IMAGE_OUTPUTS = {
    "SaveImage",
    "PreviewImage",
    "SaveAnimatedPNG",
    "SaveAnimatedWEBP",
    "SaveVideo",
}
CHECKPOINT_LOADERS = {
    "CheckpointLoaderSimple",
    "CheckpointLoader",
    "unCLIPCheckpointLoader",
}


def uses_builtin_checkpoint(workflow, outputs=IMAGE_OUTPUTS):
    canvas = "nodes" in workflow
    if canvas:
        nodes = {node["id"]: node for node in workflow["nodes"]}
        kind = "type"
        # Comfy CLI follows input link IDs even if a canvas has stale reverse slots.
        source = canvas_sources(workflow)

        def inputs(node):
            return {
                slot["name"]: parent["id"]
                for slot in node.get("inputs", ())
                if slot.get("link") is not None
                and (parent := source(node, slot["name"])) is not None
            }

        def widget(node, name):
            if node["type"] in ("CheckpointLoader", "unCLIPCheckpointLoader"):
                # The full loader's first widget is its config, followed by the model.
                values = node.get("widgets_values", ())
                if isinstance(values, dict):
                    return values.get(name)
                index = 1 if node["type"] == "CheckpointLoader" else 0
                return values[index] if len(values) > index else None
            return get_widget(node, name)

        def checkpoint(node, upstream):
            if "ckpt_name" not in upstream:
                return widget(node, "ckpt_name")
            parent = nodes[upstream["ckpt_name"]]
            if parent["type"] == "PrimitiveNode" and parent.get("mode", 0) == 0:
                values = parent.get("widgets_values")
                if isinstance(values, list) and values:
                    return values[0]

    else:
        nodes = workflow
        kind = "class_type"

        def inputs(node):
            return {
                name: parent
                for name, value in node.get("inputs", {}).items()
                if (parent := reference(value)) is not None
            }

        def widget(node, name):
            return node.get("inputs", {}).get(name)

        def checkpoint(node, upstream):
            if "ckpt_name" not in upstream:
                return widget(node, "ckpt_name")

    pending = [key for key, node in nodes.items() if node.get(kind) in outputs]
    seen = set()
    while pending:
        key = pending.pop()
        if key in seen or key not in nodes:
            continue
        seen.add(key)
        node = nodes[key]
        mode = node.get("mode", 0) if canvas else 0
        if mode == 2:
            continue
        try:
            upstream = inputs(node)
            if mode != 4:
                if (
                    node.get(kind) in CHECKPOINT_LOADERS
                    and checkpoint(node, upstream) == CHECKPOINT.name
                ):
                    return True
                if node.get(kind) == "ComfySwitchNode" and "switch" not in upstream:
                    switch = widget(node, "switch")
                    if type(switch) is bool:
                        upstream.pop("on_false" if switch else "on_true", None)
        except (KeyError, IndexError, StopIteration, TypeError, ValueError):
            # Invalid links or widget layouts are handled by normal workflow validation.
            continue
        pending.extend(upstream.values())
    return False
