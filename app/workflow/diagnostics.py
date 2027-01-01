"""Explain structural failures in the editable canvas used for new prompts."""

from app.workflow.canvas import HIRES_SAMPLER, canvas_sources, hires_node
from app.workflow.workflow_defaults import main_nodes

ALTERNATIVES = {
    "KSampler": {"KSamplerAdvanced", "SamplerCustom", "SamplerCustomAdvanced"},
    "CheckpointLoaderSimple": {
        "CheckpointLoader",
        "unCLIPCheckpointLoader",
        "DiffusersLoader",
        "UNETLoader",
        "UnetLoaderGGUF",
        "UnetLoaderGGUFAdvanced",
        "CLIPLoader",
        "DualCLIPLoader",
        "TripleCLIPLoader",
        "VAELoader",
    },
    "EmptyLatentImage": {"EmptySD3LatentImage", "EmptyFlux2LatentImage"},
    "ImageScale": set(),
}
MODEL_FAMILIES = {
    "workflow_structure_flux": {
        "CLIPTextEncodeFlux",
        "FluxGuidance",
        "FluxDisableGuidance",
        "ModelSamplingFlux",
        "EmptyFlux2LatentImage",
    },
    "workflow_structure_sd3": {"CLIPTextEncodeSD3", "ModelSamplingSD3"},
}
# Recognition lists can include custom nodes. Only these built-in names are public.
SAFE_TYPES = {
    "KSampler",
    "KSamplerAdvanced",
    "SamplerCustom",
    "SamplerCustomAdvanced",
    "CheckpointLoaderSimple",
    "CheckpointLoader",
    "unCLIPCheckpointLoader",
    "DiffusersLoader",
    "UNETLoader",
    "CLIPLoader",
    "DualCLIPLoader",
    "TripleCLIPLoader",
    "VAELoader",
    "EmptyLatentImage",
    "EmptySD3LatentImage",
    "EmptyFlux2LatentImage",
    "ImageScale",
    "CLIPTextEncode",
    "CLIPTextEncodeSDXL",
    "CLIPTextEncodeFlux",
    "CLIPTextEncodeSD3",
    "ConditioningCombine",
    "ConditioningConcat",
    "ConditioningSetArea",
    "ConditioningSetMask",
    "ConditioningZeroOut",
    "FluxGuidance",
    "FluxDisableGuidance",
    "ModelSamplingFlux",
    "ModelSamplingSD3",
    "Reroute",
}


def node_label(node, tr):
    kind, node_id = node["type"], node["id"]
    label = kind if kind in SAFE_TYPES else ""
    if type(node_id) is int and 0 <= node_id < 2**53:
        label = f"{label} #{node_id}".lstrip()
    return label or tr("workflow_structure_node")


def node_list(labels, tr, limit):
    # Leave room for every finding in a single Telegram message.
    visible, length = [], 0
    for label in labels:
        length += len(label) + 2
        if length > limit:
            visible.append(
                tr("workflow_structure_more", count=len(labels) - len(visible))
            )
            break
        visible.append(label)
    return ", ".join(visible)


def generation_diagnostic(workflow, tr, *, needs_image_scale):
    if not isinstance(workflow.get("nodes"), list) or not isinstance(
        workflow.get("links"), list
    ):
        return None
    nodes = workflow["nodes"]
    findings = []

    def labels(matches):
        return [node_label(node, tr) for node in matches]

    for kind, alternatives in ALTERNATIVES.items():
        if kind == "ImageScale" and not needs_image_scale:
            continue
        matches = main_nodes(workflow, kind)
        if len(matches) > 1:
            findings.append(
                ("workflow_structure_multiple", labels(matches), {"kind": kind})
            )
        elif not matches:
            candidates = alternatives | {kind}
            other = [node for node in nodes if node["type"] in candidates]
            key = (
                "workflow_structure_alternative"
                if other
                else "workflow_structure_missing"
            )
            findings.append((key, labels(other), {"kind": kind}))

    samplers = main_nodes(workflow, "KSampler")
    if second := hires_node(workflow, HIRES_SAMPLER):
        samplers.append(second)
    source = canvas_sources(workflow, validate_link=True)
    for side in ("positive", "negative"):
        unlinked, indirect = [], []
        for sampler in samplers:
            upstream = source(sampler, side)
            if upstream is None:
                unlinked.append(node_label(sampler, tr))
            elif upstream["type"] != "CLIPTextEncode":
                indirect.append(
                    f"{node_label(sampler, tr)} ← {node_label(upstream, tr)}"
                )
        if unlinked:
            findings.append(("workflow_structure_unlinked", unlinked, {"side": side}))
        if indirect:
            findings.append(
                ("workflow_structure_conditioning", indirect, {"side": side})
            )

    if not findings:
        return None
    present = {node["type"] for node in nodes}
    for key, kinds in MODEL_FAMILIES.items():
        if (
            key == "workflow_structure_sd3"
            and {"TripleCLIPLoader", "EmptySD3LatentImage"} <= present
            and not present & MODEL_FAMILIES["workflow_structure_flux"]
        ):
            kinds = kinds | {"TripleCLIPLoader", "EmptySD3LatentImage"}
        matches = [node for node in nodes if node["type"] in kinds]
        if matches:
            findings.append((key, labels(matches), {}))

    def render(limit):
        lines = [
            tr(key, nodes=node_list(nodes, tr, limit), **values)
            for key, nodes, values in findings
        ]
        return "\n\n".join(
            [
                tr("workflow_structure_title"),
                "\n".join(f"• {line}" for line in lines),
                tr("workflow_structure_help"),
            ]
        )

    message = render(float("inf"))
    return message if len(message) <= 4096 else render(260)
