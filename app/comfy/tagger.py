"""Check tagger readiness and run image tagging workflows."""

import io
import tempfile
from http.client import HTTPException
from pathlib import Path

from PIL import Image

from app.comfy import state
from app.comfy.api import ComfyError, request_json, tagger_loaded
from app.comfy.desktop import DESKTOP_TAGGER, DesktopError, tagger_available
from app.comfy.folders import verify_desktop
from app.comfy.jobs import run_workflow
from app.comfy.models import load_workflow
from app.comfy.process import start_comfy
from app.status import status
from app.workflow.workflow_defaults import find_node, get_widget


def get_threshold():
    return get_widget(
        find_node(load_workflow(state.TAG_WORKFLOW), "WDTagger"), "threshold"
    )


def tag_workflow_configured():
    try:
        threshold = get_threshold()
    except (
        OSError,
        AttributeError,
        KeyError,
        IndexError,
        StopIteration,
        TypeError,
        ValueError,
    ):
        return False
    return type(threshold) in (int, float) and 0.05 <= threshold <= 1


def tagger_readiness():
    """Check the workflow and the registered nodes without starting ComfyUI."""
    if state.desktop_mode():
        try:
            if not tagger_available(verify_desktop().catalog()):
                return "setup_desktop_option"
        except (ComfyError, DesktopError) as error:
            return str(error)
    if not tag_workflow_configured():
        return (
            "setup_desktop_tagger_workflow"
            if state.desktop_mode()
            else "filter_requires_tagger"
        )
    if state.desktop_mode():
        return None
    try:
        for name in ("WDTagger", "PreviewAny"):
            if not request_json(
                f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/object_info/{name}",
                timeout=2,
            ).get(name):
                return "filter_tagger_unavailable"
    except (HTTPException, OSError, AttributeError, TypeError, ValueError):
        return "filter_tagger_unavailable"
    return None


def startup_node_types(workflow, catalog):
    # Use the locked CLI converter so native subgraphs, virtual widgets and
    # bypassed nodes are treated the same way as a real submission.
    from comfy_cli.workflow_to_api import WorkflowConversionError, convert_ui_to_api

    try:
        graph = convert_ui_to_api(workflow, catalog, report_widget_disagreements=False)
    except WorkflowConversionError as error:
        raise ValueError("Workflow conversion failed") from error
    return {node["class_type"] for node in graph.values()}


def startup_model_catalog(catalog, node, field):
    try:
        entry = catalog[node]["input"]["required"][field]
        choices = entry[0] if isinstance(entry[0], list) else entry[1]["options"]
        if isinstance(choices, list) and all(isinstance(name, str) for name in choices):
            return set(choices)
    except (KeyError, IndexError, TypeError):
        pass
    return None


class TaggerProbeProgress:
    prompt_id = None
    process = None

    @staticmethod
    def tr(key):
        return key

    def check(self):
        pass

    def show(self, text):
        pass

    def on_event(self, event):
        if event.get("type") == "queued":
            self.prompt_id = event["prompt_id"]


def verify_tagger(threshold):
    sample = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(sample, format="PNG")
    # A successful, well-formed empty result also proves the node ran.
    describe(sample.getvalue(), threshold, TaggerProbeProgress())


def describe(data, threshold, progress):
    """Generate image tags using the optional WDTagger node."""
    path = None
    start_comfy(progress)
    input_dir = state.INPUT
    if state.desktop_mode():
        instance = verify_desktop()
        try:
            available = tagger_available(instance.catalog())
        except DesktopError as error:
            raise ComfyError(str(error)) from None
        if not available:
            raise ComfyError("setup_desktop_option", option=DESKTOP_TAGGER)
        input_dir = instance.folders[0]
    try:
        # ComfyUI opens the image in another process, including on Windows.
        with tempfile.NamedTemporaryFile(
            dir=input_dir, prefix="telegram-", suffix=".png", delete=False
        ) as file:
            path = Path(file.name)
            file.write(data)
        return tag_image(path.name, threshold, progress)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


@status.doing("notes")
def tag_image(name, threshold, progress):
    workflow = {
        "1": {"class_type": "LoadImage", "inputs": {"image": name}},
        "2": {
            "class_type": "WDTagger",
            "inputs": {"image": ["1", 0], "threshold": threshold},
        },
        "3": {"class_type": "PreviewAny", "inputs": {"source": ["2", 0]}},
    }
    try:
        result = run_workflow(workflow, progress)
    except (RuntimeError, ValueError) as error:
        if state.desktop_mode() or (
            isinstance(error, ComfyError) and str(error) == "comfy_other_workspace"
        ):
            raise
        if tagger_loaded() is False:  # It was installed while ComfyUI was running.
            raise ComfyError("tagger_not_loaded") from None
        raise
    prompt_id = result["prompt_id"]
    if state.desktop_mode():
        verify_desktop()
    history = request_json(
        f"http://{state.COMFY_HOST}:{state.COMFY_PORT}/history/{prompt_id}"
    )
    return tag_result(history.get(prompt_id))


def tag_result(record):
    try:
        status = record["status"]
        texts = record["outputs"]["3"]["text"]
        if (
            status["status_str"] == "success"
            and status["completed"] is True
            and isinstance(texts, list)
            and len(texts) == 1
            and isinstance(texts[0], str)
        ):
            return texts[0]
    except (KeyError, TypeError):
        pass
    raise ComfyError("generation_failed")
