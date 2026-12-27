import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

import bot
from translations import translate


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


class SeedDisplayTest(unittest.TestCase):
    reply = {
        "chat_id": -123,
        "message_thread_id": 34,
        "reply_parameters": {"message_id": 56},
    }

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(bot, "OUTPUT", self.root))
        self.real_upload = bot.upload
        self.upload = stack.enter_context(patch.object(bot, "upload"))

    @staticmethod
    def tr(key, **values):
        return translate("en", key, **values)

    def png(self, name, graph=None):
        path = self.root / name
        metadata = PngImagePlugin.PngInfo()
        if graph is not None:
            metadata.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(path, pnginfo=metadata)
        return path

    @staticmethod
    def graph(seed, batch_size=1):
        return {
            "1": node("EmptyLatentImage", batch_size=batch_size),
            "2": node("KSampler", seed=seed, latent_image=["1", 0]),
            "3": node("VAEDecode", samples=["2", 0]),
            "9": node("SaveImage", images=["3", 0]),
        }

    def fields(self):
        return self.upload.call_args.args[2]

    @staticmethod
    def copies(fields):
        return [
            button["copy_text"]["text"]
            for row in fields["reply_markup"]["inline_keyboard"]
            for button in row
            if "copy_text" in button
        ]

    def test_single_reroll_batch_disabled_and_missing_seed(self):
        graph = self.graph(0)
        path = self.png("single.png", graph)
        before = path.read_bytes()
        bot.send_photo("api", self.reply, path, self.tr)
        self.assertEqual(self.fields()["caption"], "Seed: 0")
        self.assertEqual(self.copies(self.fields()), ["0"])
        self.assertEqual(path.read_bytes(), before)

        with patch.object(bot.random, "randrange", return_value=2**64 - 1):
            rerolled = bot.reroll(graph)
        path = self.png("reroll.png", rerolled)
        bot.send_photo("api", self.reply, path, self.tr)
        self.assertEqual(self.copies(self.fields()), [str(2**64 - 1)])

        path = self.png("batch.png", self.graph(17, batch_size=3))
        bot.send_photo("api", self.reply, path, self.tr)
        self.assertEqual(self.fields()["caption"], "Seed: 17 (shared batch)")
        self.assertEqual(self.copies(self.fields()), ["17"])
        bot.send_photo("api", self.reply, path, self.tr, show_seed=False)
        self.assertNotIn("caption", self.fields())
        self.assertEqual(self.copies(self.fields()), [])
        self.assertEqual(
            self.fields()["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
            "again:batch.png",
        )

        for missing in (
            self.png("unknown.png", self.graph(None)),
            self.png("dynamic.png", self.graph(["10", 0])),
            self.png("absent.png"),
        ):
            bot.send_photo("api", self.reply, missing, self.tr)
            self.assertNotIn("caption", self.fields())
            self.assertEqual(self.copies(self.fields()), [])

    def test_hires_reads_only_active_seed_and_preserves_image_actions(self):
        graph = self.graph(42, batch_size=3)
        graph.update(
            {
                "6": node("LoadImage", image="selected.png [output]"),
                "11": node("VAEEncode", pixels=["6", 0]),
                "7": node("KSampler", seed=71, latent_image=["11", 0]),
                "8": node("VAEDecode", samples=["7", 0]),
                "108": node(
                    "ComfySwitchNode", switch=True, on_false=["3", 0], on_true=["8", 0]
                ),
                "9": node("SaveImage", images=["108", 0]),
            }
        )
        path = self.png("hires.png", graph)
        bot.send_photo("api", self.reply, path, self.tr)
        self.assertEqual(self.fields()["caption"], "Seed: 71")
        self.assertEqual(self.copies(self.fields()), ["71"])
        keyboard = self.fields()["reply_markup"]["inline_keyboard"]
        self.assertIn(
            "original:hires.png",
            [item.get("callback_data") for row in keyboard for item in row],
        )

        graph["11"]["inputs"]["pixels"] = ["3", 0]
        path = self.png("direct-hires.png", graph)
        bot.send_photo("api", self.reply, path, self.tr)
        self.assertEqual(self.copies(self.fields()), ["42", "71"])

    def test_job_history_associates_each_output_with_its_seed(self):
        graph = self.graph(19)
        graph["4"] = node("KSampler", seed=29, latent_image=["1", 0])
        graph["10"] = node("SaveImage", images=["4", 0])
        paths = [self.png(name, graph) for name in ("a.png", "b.png")]
        with patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"):
            group = bot.Bot("api", -123, None, None, None)
        history = {
            "status": {"status_str": "success"},
            "outputs": {
                output: {
                    "images": [
                        {"filename": path.name, "subfolder": "", "type": "output"}
                    ]
                }
                for output, path in zip(("9", "10"), paths)
            },
        }
        progress = Mock()
        with (
            patch.object(
                bot,
                "run_workflow",
                return_value={"outputs": list(map(str, paths)), "prompt_id": "job"},
            ),
            patch.object(bot, "request_json", return_value={"job": history}),
        ):
            group.render_and_reply(self.reply, {}, progress)
        self.assertEqual(self.upload.call_count, 2)
        for call, seed in zip(self.upload.call_args_list, (19, 29)):
            fields = call.args[2]
            self.assertEqual(fields["caption"], f"Seed: {seed}")
            self.assertEqual(self.copies(fields), [str(seed)])
            for key, value in self.reply.items():
                self.assertEqual(fields[key], value)
        progress.close.assert_called_once()

    def test_single_save_node_resolves_each_image_batch_member(self):
        graph = self.graph(71)
        graph.update(
            {
                "4": node("KSampler", seed=19, latent_image=["1", 0]),
                "5": node("VAEDecode", samples=["4", 0]),
                "6": node("LoadImage", image="existing.png"),
                "7": node("ImageBatch", image1=["3", 0], image2=["6", 0]),
                "9": node("SaveImage", images=["7", 0]),
            }
        )
        for inputs, expected in (
            ({"image1": ["3", 0], "image2": ["6", 0]}, (["71"], [])),
            ({"image1": ["6", 0], "image2": ["3", 0]}, ([], ["71"])),
            ({"image1": ["3", 0], "image2": ["5", 0]}, (["71"], ["19"])),
        ):
            with self.subTest(inputs=inputs):
                graph["7"]["inputs"] = inputs
                paths = [self.png(f"combined-{index}.png", graph) for index in range(2)]
                history = {
                    "status": {"status_str": "success"},
                    "outputs": {
                        "9": {
                            "images": [
                                {
                                    "filename": path.name,
                                    "subfolder": "",
                                    "type": "output",
                                }
                                for path in paths
                            ],
                        }
                    },
                }
                refs = bot.history_result("job", history)["output_refs"]
                for path, seeds in zip(paths, expected):
                    bot.send_photo(
                        "api", self.reply, path, self.tr, output_ref=refs[str(path)]
                    )
                    self.assertEqual(self.copies(self.fields()), seeds)
                    if seeds:
                        self.assertEqual(self.fields()["caption"], f"Seed: {seeds[0]}")
                    else:
                        self.assertNotIn("caption", self.fields())
                bot.send_photo("api", self.reply, paths[0], self.tr)
                self.assertNotIn("caption", self.fields())

    def test_multipart_caption_is_plain_text(self):
        with patch.object(bot, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = io.BytesIO(b'{"ok":true}')
            self.real_upload(
                "https://telegram.test/bot",
                "sendPhoto",
                {"caption": "Seed: 5"},
                "photo",
                "example.jpg",
                b"example",
            )
        request = open_url.call_args.args[0]
        self.assertIn(b"\r\n\r\nSeed: 5\r\n", request.data)
