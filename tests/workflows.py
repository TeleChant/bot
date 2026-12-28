"""Workflow files that the tests share."""

import json
from pathlib import Path

from workflow_defaults import fill_models

EXAMPLES = Path(__file__).parents[1] / "examples"


def filled_example(folder, upscaler="upscale.pth"):
    """Write the example as setup does for a host with an upscaler."""
    workflow = json.loads((EXAMPLES / "text-to-image-hires.json").read_bytes())
    fill_models(workflow, upscaler=upscaler)
    path = Path(folder) / "filled-workflow.json"
    path.write_text(json.dumps(workflow), encoding="utf-8")
    return path
