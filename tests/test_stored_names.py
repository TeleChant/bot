"""Names that saved files contain. Changing one breaks the files that people have."""

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, PngImagePlugin

import tests  # noqa: F401  Installs the guard.
from app.workflow import canvas as workflow_canvas
from app.workflow import upscale as workflow_upscale


class StoredNamesTest(unittest.TestCase):
    def test_saved_image_and_workflow_keep_telecomfy_metadata(self):
        def graph():
            return {
                "1": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": "group words, a cat"},
                    "_meta": {},
                },
                "2": {"class_type": "KSampler", "inputs": {}, "_meta": {}},
            }

        for marker, verified, place in (
            ("telecomfy_base_prompt", {}, "graph"),
            ("telecomfy_verified_prompt", {"1": "a cat"}, "canvas"),
        ):
            with self.subTest(marker=marker, place=place):
                prompt, extra = graph(), {}
                if place == "canvas":
                    extra = {marker: {"1": "a cat"}, "telecomfy_tuned": True}
                else:
                    prompt["1"]["_meta"][marker] = "a cat"
                    prompt["2"]["_meta"]["telecomfy_tuned"] = True
                info = PngImagePlugin.PngInfo()
                info.add_text("prompt", json.dumps(prompt))
                info.add_text("workflow", json.dumps({"extra": extra}))
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "image.png"
                    Image.new("RGB", (8, 8)).save(path, pnginfo=info)
                    loaded = workflow_canvas.load_graph_with_base(path)
                self.assertEqual(loaded[0]["1"]["inputs"]["text"], "a cat")
                self.assertEqual(loaded[1:], (verified, True))

        workflow = {
            "nodes": [],
            "links": [],
            "extra": {"telecomfy_upscaler": "mine.pth"},
        }
        self.assertEqual(workflow_upscale.dynamic_upscaler(workflow), "mine.pth")


if __name__ == "__main__":
    unittest.main()
