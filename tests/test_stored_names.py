"""Names that saved files contain. Changing one breaks the files that people have."""

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, PngImagePlugin

import bot
import tests  # Installs the guard.
import upgrade
import workflow_defaults


class StoredNamesTest(unittest.TestCase):
    def test_images_from_before_the_new_name_keep_their_prompts(self):
        def graph():
            return {
                "1": {
                    "class_type": "CLIPTextEncode",
                    "inputs": {"text": "group words, a cat"},
                    "_meta": {},
                },
                "2": {"class_type": "KSampler", "inputs": {}, "_meta": {}},
            }

        for marker, verified in (
            ("telecomfy_base_prompt", {}),
            ("telecomfy_verified_prompt", {"1": "a cat"}),
        ):
            for place in ("canvas", "graph"):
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
                        loaded = bot.load_graph_with_base(path)
                    self.assertEqual(loaded[0]["1"]["inputs"]["text"], "a cat")
                    self.assertEqual(loaded[1:], (verified, True))

    def test_workflows_from_before_the_new_name_keep_their_upscaler(self):
        self.assertEqual(workflow_defaults.HIRES_UPSCALER, "telecomfy_upscaler")
        workflow = {
            "nodes": [],
            "links": [],
            "extra": {"telecomfy_upscaler": "mine.pth"},
        }
        workflow_defaults.rename_upscaler(workflow, "mine.pth", "other.pth")
        self.assertEqual(workflow["extra"], {"telecomfy_upscaler": "other.pth"})

    def test_settings_of_old_versions_are_still_recognized(self):
        for name in ("TELECOMFY_SETUP_ADMINS", "TELECOMFY_TELEGRAM_TRANSPORT"):
            self.assertIn(name, upgrade.REMOVED)


if __name__ == "__main__":
    unittest.main()
