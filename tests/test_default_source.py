"""Stock canvas and PNG proof for the built-in checkpoint terms."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from PIL import Image, PngImagePlugin

import tests  # noqa: F401  Install the test guard.
from app.setup.assets import CHECKPOINT
from app.workflow.canvas import (
    BASE_PROMPT,
    TUNE_PROMPT,
    TUNE_RESULT,
    load_graph_with_base,
)
from app.workflow.default_source import (
    EXAMPLE,
    is_shipped_image,
    is_shipped_workflow,
    stock_checkpoint,
)
from app.workflow.prompts import build_workflow
from app.workflow.settings import fill_settings, set_size
from app.workflow.workflow_defaults import (
    earlier_example,
    fill_models,
    find_node,
    omit_example_hires,
    set_widget,
)


def fixture_canvas():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def save_png(path, workflow, graph):
    info = PngImagePlugin.PngInfo()
    if workflow is not None:
        info.add_text("workflow", json.dumps(workflow))
    info.add_text("prompt", json.dumps(graph))
    Image.new("RGB", (4, 4)).save(path, pnginfo=info)


class DefaultSourceTest(unittest.TestCase):
    def test_full_and_plain_settings_keep_the_shipped_source(self):
        full = fixture_canvas()
        self.assertTrue(is_shipped_workflow(full))
        fill_models(full, checkpoint=CHECKPOINT.name, upscaler="upscale.pth")
        settings = {"steps": 33, "cfg": 7.5, "batch_size": 2, "direct": True}
        fill_settings(full, settings, "upscale.pth")
        set_size(full, 640, 768, 2)
        self.assertTrue(is_shipped_workflow(full))
        build_workflow(full, "A synthetic image")
        full["extra"][TUNE_RESULT] = True
        self.assertTrue(is_shipped_workflow(full))
        self.assertEqual(stock_checkpoint(full), CHECKPOINT.name)

        plain = fixture_canvas()
        omit_example_hires(plain)
        fill_models(plain, checkpoint=CHECKPOINT.name, upscaler="upscale.pth")
        self.assertTrue(is_shipped_workflow(plain))
        self.assertTrue(is_shipped_workflow(earlier_example(plain)))

        altered = deepcopy(full)
        altered["links"][0][2] = 1
        self.assertFalse(is_shipped_workflow(altered))
        altered = deepcopy(full)
        altered["nodes"].append({"id": 990, "type": "Note"})
        self.assertFalse(is_shipped_workflow(altered))
        altered = deepcopy(full)
        find_node(altered, "KSampler")["widgets_values_named"]["scheduler"] = "normal"
        self.assertFalse(is_shipped_workflow(altered))

    def test_png_needs_matching_canvas_and_executable_api_evidence(self):
        workflow = fixture_canvas()
        omit_example_hires(workflow)
        fill_models(workflow, checkpoint=CHECKPOINT.name)
        prefix = "TeleChant/Fixture (100)/General (1)/TeleChant~~ab3"
        set_widget(find_node(workflow, "SaveImage"), "filename_prefix", prefix)
        workflow["extra"][BASE_PROMPT] = {"5": "Synthetic prompt"}
        workflow["extra"][TUNE_PROMPT] = {"5": "Synthetic verified prompt"}
        nodes = {
            "4": ("CheckpointLoaderSimple", {"ckpt_name": CHECKPOINT.name}),
            "5": (
                "CLIPTextEncode",
                {"clip": ["4", 1], "text": "Synthetic rendered text"},
            ),
            "6": (
                "KSampler",
                {
                    "model": ["4", 0],
                    "positive": ["5", 0],
                    "negative": ["7", 0],
                    "latent_image": ["10", 0],
                    "seed": 0,
                    "steps": 40,
                    "cfg": 5.0,
                    "sampler_name": "euler_ancestral",
                    "scheduler": "simple",
                    "denoise": 1,
                },
            ),
            "7": (
                "CLIPTextEncode",
                {"clip": ["4", 1], "text": "Synthetic negative text"},
            ),
            "8": ("VAEDecode", {"samples": ["6", 0], "vae": ["4", 2]}),
            "9": ("SaveImage", {"images": ["11", 0], "filename_prefix": prefix}),
            "10": (
                "EmptyLatentImage",
                {"width": 1024, "height": 1024, "batch_size": 1},
            ),
            "11": (
                "ImageScale",
                {
                    "image": ["8", 0],
                    "upscale_method": "lanczos",
                    "width": 4096,
                    "height": 4096,
                    "crop": "disabled",
                },
            ),
        }
        graph = {
            key: {"class_type": kind, "inputs": inputs}
            for key, (kind, inputs) in nodes.items()
        }
        self.assertFalse(is_shipped_workflow(workflow))
        self.assertTrue(is_shipped_workflow(workflow, rendered=True))
        self.assertEqual(stock_checkpoint(graph), CHECKPOINT.name)
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory) / "fixture.png"
            save_png(png, workflow, graph)
            self.assertTrue(is_shipped_image(png, graph))
            restored, _, _ = load_graph_with_base(png)
            self.assertTrue(is_shipped_image(png, restored))

            altered = deepcopy(graph)
            altered["6"]["inputs"]["model"] = ["4", 1]
            self.assertFalse(is_shipped_image(png, altered))
            save_png(png, workflow, altered)
            self.assertFalse(is_shipped_image(png, altered))
            altered = deepcopy(graph)
            altered["4"]["inputs"]["ckpt_name"] = "other.safetensors"
            save_png(png, workflow, altered)
            self.assertFalse(is_shipped_image(png, altered))
            save_png(png, None, graph)
            self.assertFalse(is_shipped_image(png, graph))
