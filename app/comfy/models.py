"""Discover available ComfyUI models and resolve workflow model choices."""

import json
from copy import deepcopy
from hashlib import blake2s
from http.client import HTTPException
from zlib import crc32

from app.comfy import state
from app.comfy.api import ComfyError, request_json
from app.comfy.desktop import DesktopError, node_options, without_inactive_hires
from app.comfy.folders import verify_desktop
from app.comfy.process import preview_workflow
from app.workflow.canvas import TUNE_RESULT, graph_nodes
from app.workflow.checkpoint_use import (
    CHECKPOINT_LOADERS,
    IMAGE_OUTPUTS,
    uses_builtin_checkpoint,
)
from app.workflow.upscale import (
    apply_upscalers,
    dynamic_upscaler,
    upscale_assignments,
    upscale_names,
)
from app.workflow.workflow_defaults import (
    CHECKPOINT_PLACEHOLDER,
    SHIPPED_NODES,
    UPSCALER_PLACEHOLDER,
    find_node,
    get_widget,
    set_widget,
    upscale_loaders,
)


def load_workflow(path=None):
    return json.loads((path or state.WORKFLOW).read_text(encoding="utf-8"))


def used_nodes(graph, name, outputs=("SaveImage",)):
    """Return the nodes of one kind that feed the requested output types."""
    pending = [key for kind in outputs for key in graph_nodes(graph, kind)]
    seen = set()
    while pending:
        key = pending.pop()
        if key in seen or key not in graph:
            continue
        seen.add(key)
        for value in graph[key]["inputs"].values():
            if isinstance(value, list) and value and isinstance(value[0], str):
                pending.append(value[0])
    return [graph[key] for key in seen if graph[key]["class_type"] == name]


def uses_builtin_checkpoint_in_custom_output(workflow):
    """Confirm custom output classes against the running engine's catalog."""
    if "nodes" in workflow:
        kinds = {node["type"] for node in workflow["nodes"]}
    else:
        kinds = {node["class_type"] for node in workflow.values()}
    custom = kinds - IMAGE_OUTPUTS - SHIPPED_NODES - CHECKPOINT_LOADERS
    if not custom or not uses_builtin_checkpoint(workflow, custom):
        return False
    try:
        catalog = (
            verify_desktop().catalog()
            if state.desktop_mode()
            else request_json(
                f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info", timeout=5
            )
        )
        outputs = {
            kind for kind in custom if catalog.get(kind, {}).get("output_node") is True
        }
    except (HTTPException, OSError, AttributeError, ValueError, DesktopError):
        return False
    return bool(outputs) and uses_builtin_checkpoint(workflow, outputs)


def uses_builtin_checkpoint_in_native_subgraph(workflow):
    """Check a native checkpoint subgraph using the public, non-submitting preview."""
    definitions = workflow.get("definitions")
    if not isinstance(definitions, dict) or "nodes" not in workflow:
        return False
    subgraphs = definitions.get("subgraphs")
    if not isinstance(subgraphs, list) or not subgraphs:
        return False
    try:
        definition_types = {definition["id"] for definition in subgraphs}
        root_types = {node["type"] for node in workflow["nodes"]}
        if not root_types & definition_types:
            return False
        # Only expand checkpoint subgraphs and TeleChant's standard image pipeline.
        if root_types - SHIPPED_NODES - CHECKPOINT_LOADERS - definition_types:
            return False
        if any(
            node["type"] not in CHECKPOINT_LOADERS | definition_types
            for definition in subgraphs
            for node in definition["nodes"]
        ):
            return False

        preview_input = deepcopy(workflow)
        for node in preview_input["nodes"]:
            if node["type"] == "CLIPTextEncode":
                set_widget(node, "text", "")
        graph = preview_workflow(preview_input)
        # Linked or custom switches can select a branch only at execution time.
        if any(
            type(graph[key]["inputs"].get("switch")) is not bool
            for key in graph_nodes(graph, "ComfySwitchNode")
        ):
            return False
        return uses_builtin_checkpoint(graph)
    except (AttributeError, DesktopError, ComfyError, KeyError, TypeError, ValueError):
        return False


def host_models():
    """Return the checkpoint and the upscalers of the host's own workflow."""
    try:
        workflow = load_workflow()
        node = find_node(workflow, "CheckpointLoaderSimple")
        upscalers = {
            loader["id"]: get_widget(loader, "model_name")
            for loader in upscale_loaders(workflow, include_custom_outputs=True)
        }
        return get_widget(node, "ckpt_name"), upscalers
    except (OSError, LookupError, StopIteration, TypeError, ValueError):
        return None, {}


def short_name(name):
    """Fit a model name into a message, which has a limited length."""
    return name if len(name) <= 200 else f"{name[:100]}…{name[-99:]}"


def use_available_models(workflow, progress):
    """Use the host's models if ComfyUI no longer has the ones that a group chose.

    Settings do not change, so a model that comes back is used again. Images keep the
    checkpoint of their source, so a missing one is reported instead.
    """
    canvas = "nodes" in workflow
    if canvas:
        loaders = [
            n for n in workflow["nodes"] if n["type"] == "CheckpointLoaderSimple"
        ]
        if len(loaders) != 1:
            loaders = []  # Not a workflow that the Bot fills in.
        tuned = (workflow.get("extra") or {}).get(TUNE_RESULT) is True or getattr(
            progress, "fixed_models", False
        ) is True
        names = [get_widget(node, "ckpt_name") for node in loaders]
    else:
        tuned = True
        names = [
            node["inputs"].get("ckpt_name")
            for node in used_nodes(workflow, "CheckpointLoaderSimple")
        ]
    checkpoints = online_checkpoints() if names else None
    desktop = state.desktop_mode()

    def required_upscalers():
        required = set(upscale_names(workflow))
        if desktop and not canvas:
            required.update(
                node["inputs"]["model_name"]
                for node in used_nodes(
                    workflow, "UpscaleModelLoader", ("PreviewImage",)
                )
            )
        return required

    models = required_upscalers()
    upscalers = online_upscalers() if models else None
    progress.check()  # A press on Cancel comes before any problem with a model.
    missing = [
        name for name in names if checkpoints is not None and name not in checkpoints
    ]
    if missing and desktop and not checkpoints:
        raise ComfyError("setup_desktop_models")
    if missing and tuned:
        raise ComfyError("source_model_missing", model=short_name(str(missing[0])))
    notes = []

    def note(key, old, new):
        text = progress.tr(key, old=short_name(old), new=short_name(new))
        if text not in notes:
            notes.append(text)

    checkpoint, host_upscalers = (None, {}) if tuned else host_models()
    if missing:
        if checkpoint not in checkpoints:
            raise ComfyError("host_model_missing", model=short_name(missing[0]))
        set_widget(loaders[0], "ckpt_name", checkpoint)
        note("model_replaced", missing[0], checkpoint)
    if upscalers is not None:
        retained = set()
        if desktop and set(upscale_names(workflow)).difference(upscalers):
            plain = without_inactive_hires(workflow)
            if plain is not workflow:
                if not canvas:
                    # A consumer outside the optional branch can keep its loader.
                    retained.update(
                        name
                        for key, name in upscale_assignments(workflow).items()
                        if key in plain
                    )
                workflow.clear()
                workflow.update(plain)
        if not tuned:
            for node in upscale_loaders(workflow, include_custom_outputs=True):
                chosen = get_widget(node, "model_name")
                if chosen in upscalers:
                    continue
                if desktop and chosen != UPSCALER_PLACEHOLDER:
                    continue
                default = host_upscalers.get(node["id"])
                if default not in upscalers:
                    if desktop:
                        raise ComfyError(
                            "setup_desktop_option", option=progress.tr("setup_upscaler")
                        )
                    raise ComfyError("host_upscaler_missing", model=short_name(chosen))
                set_widget(node, "model_name", default)
                note("upscaler_replaced", chosen, default)
        if not (required_upscalers() | retained).issubset(upscalers):
            if desktop:
                raise ComfyError(
                    "setup_desktop_option", option=progress.tr("setup_upscaler")
                )
            raise ComfyError("upscale_model_missing")
    if notes:  # The check of a finished image must not clear them.
        progress.note = "\n".join(notes)


def restore_hires_upscalers(graph, template):
    """Resolve inherited loaders against the current workflow, not the old image."""
    current = {
        key: None if name == UPSCALER_PLACEHOLDER else name
        for key, name in upscale_assignments(template).items()
    }
    fallback = dynamic_upscaler(template)
    has_current = any(current.values()) or fallback is not None
    for key, original in upscale_assignments(graph).items():
        name = current.get(key) or fallback
        if not name and not has_current and original != UPSCALER_PLACEHOLDER:
            name = original
        if not name:
            raise ComfyError("upscale_model_choose")
        graph[key]["inputs"]["model_name"] = name


def use_current_upscalers(graph, model):
    """Give an older image the upscaler of the settings, or else of the workflow."""
    if not model and "nodes" not in graph:
        try:
            template = load_workflow()
            current, fallback = upscale_assignments(template), dynamic_upscaler(
                template
            )
        except (OSError, LookupError, AttributeError, TypeError, ValueError):
            return  # The image still has its own.
        for key in upscale_assignments(graph):
            name = current.get(key, UPSCALER_PLACEHOLDER)
            if name == UPSCALER_PLACEHOLDER:
                name = fallback
            if name:
                graph[key]["inputs"]["model_name"] = name
            elif any(name != UPSCALER_PLACEHOLDER for name in current.values()):
                raise ComfyError("upscale_model_choose")  # There are several.
    apply_upscalers(graph, model)


def host_upscaler():
    """Return the upscaler of the host's workflow, even for an image without one."""
    try:
        return dynamic_upscaler(load_workflow())
    except (OSError, LookupError, TypeError, ValueError):
        return None


def desktop_options(node, field):
    try:
        return node_options(verify_desktop().catalog(), node, field)
    except (ComfyError, DesktopError):
        return None


def online_checkpoints():
    if state.desktop_mode():
        return desktop_options("CheckpointLoaderSimple", "ckpt_name")
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/CheckpointLoaderSimple",
            timeout=5,
        )
        names = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
        if not isinstance(names, list) or not all(
            isinstance(name, str) for name in names
        ):
            return None
        return names
    except (HTTPException, OSError, KeyError, IndexError, TypeError, ValueError):
        return None


def checkpoints():
    """代號：模型檔名。按鈕資料上限 64 bytes，檔名可能太長，所以用代號。"""
    names = online_checkpoints()
    if names is None and state.desktop_mode():
        return {}
    if names is None:
        names = sorted(
            str(path.relative_to(state.CHECKPOINTS))
            for path in state.CHECKPOINTS.rglob("*")
            if path.suffix in (".safetensors", ".ckpt")
            and not path.name.startswith(".")
        )
        # Extra model folders are unknown until ComfyUI runs.
        try:
            node = find_node(load_workflow(), "CheckpointLoaderSimple")
            current = get_widget(node, "ckpt_name")
        except (OSError, LookupError, TypeError, ValueError):
            current = CHECKPOINT_PLACEHOLDER
        if current not in (*names, CHECKPOINT_PLACEHOLDER):
            names.append(current)
    return {f"{crc32(name.encode()):08x}": name for name in names}


def online_upscalers():
    if state.desktop_mode():
        return desktop_options("UpscaleModelLoader", "model_name")
    try:
        info = request_json(
            f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/UpscaleModelLoader",
            timeout=5,
        )
        entry = info["UpscaleModelLoader"]["input"]["required"]["model_name"]
        names = entry[0] if isinstance(entry[0], list) else entry[1]["options"]
        if isinstance(names, list) and all(isinstance(name, str) for name in names):
            return tuple(dict.fromkeys(names))
    except (HTTPException, OSError, KeyError, IndexError, TypeError, ValueError):
        pass
    return None


def upscaler_id(name):
    return blake2s(name.encode(), digest_size=8).hexdigest()


def selected_upscaler(key):
    return next(
        (name for name in online_upscalers() or () if upscaler_id(name) == key), None
    )
