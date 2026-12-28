import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch

from comfy_cli.workflow_to_api import convert_ui_to_api
from PIL import Image, PngImagePlugin

import bot
import telegram_api
from tests.fake_telegram import FakeTransport


class GroupNegativeTest(unittest.TestCase):
    admin = 8
    settings_topic = 17
    negative_topic = 22
    tagger_topic = 27
    image_topic = 33
    api = "https://telegram.test/bot"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.template = self.root / "workflow.json"
        example = Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        workflow = bot.load_workflow(example)
        bot.set_widget(bot.prompt_node(workflow, "negative"), "text", "shared baseline")
        self.template.write_text(json.dumps(workflow), encoding="utf-8")
        self.template_bytes = self.template.read_bytes()
        self.tagger = self.root / "tagger.json"
        self.tagger.write_text(
            json.dumps(
                {"nodes": [{"id": 1, "type": "WDTagger", "widgets_values": [0.35]}]}
            ),
            encoding="utf-8",
        )
        self.tagger_bytes = self.tagger.read_bytes()

        stack.enter_context(patch.object(bot, "WORKFLOW", self.template))
        stack.enter_context(patch.object(bot, "TAG_WORKFLOW", self.tagger))
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(bot, "OUTPUT", self.root))
        stack.enter_context(patch.object(bot, "INPUT", self.root))
        stack.enter_context(patch.object(bot, "comfy_queue", return_value=None))
        stack.enter_context(
            patch.object(
                bot, "checkpoints", return_value={"test": "group-a.safetensors"}
            )
        )
        for name in (
            "SETUP_CHECKPOINT",
            "SETUP_MISSING_CHECKPOINT",
            "SETUP_UPSCALER",
            "HIRES_MODEL",
        ):
            stack.enter_context(patch.object(bot, name, None))
        self.requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.groups = {}
        for chat_id, suffix in ((-101, "a"), (-102, "b")):
            bot.group_rooms_file(chat_id).write_text(
                json.dumps(
                    {
                        "rooms": {
                            bot.NEGATIVE: {"thread": self.negative_topic},
                            bot.SETTINGS: {
                                "thread": self.settings_topic,
                                "messages": [42],
                            },
                            bot.TAGGER: {"thread": self.tagger_topic},
                        },
                        "initialized": True,
                        "forced_prompts": {"negative": f"force {suffix}"},
                    }
                ),
                encoding="utf-8",
            )
            self.groups[chat_id] = self.open_group(chat_id)

    def open_group(self, chat_id):
        return bot.Bot(self.api, chat_id, bot.IdleTimer(15), None, SimpleQueue())

    def request(self, url, fields, **kwargs):
        if url.endswith("/getChatMember"):
            status = "administrator" if fields["user_id"] == self.admin else "member"
            return {"result": {"status": status}}
        if url.endswith("/createForumTopic"):
            return {"result": {"message_thread_id": 100 + self.requests.call_count}}
        return {"result": {"message_id": 99}}

    def update(
        self, chat_id, thread, *, text="", callback=None, photo=None, user=admin
    ):
        message = {
            "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
            "message_id": 42,
            "message_thread_id": thread,
            "from": {"id": user},
        }
        if callback is None:
            if photo is not None:
                message["photo"] = [{"file_id": photo}]
            update = {"message": {**message, "text": text}}
        else:
            message["reply_markup"] = {
                "inline_keyboard": [[{"callback_data": callback}]]
            }
            update = {
                "callback_query": {
                    "id": "test",
                    "from": {"id": user},
                    "message": message,
                    "data": callback,
                }
            }
        bot.handle_update(update, self.groups, self.open_group, self.api, "TestBot")

    def test_default_survives_restart_and_does_not_change_other_group(self):
        first, second = self.groups.values()
        self.assertEqual(first.get_default_negative(), "shared baseline")
        untouched = second.rooms_file.read_bytes()
        self.update(first.chat_id, self.negative_topic, text="Group A")
        self.assertEqual(first.get_default_negative(), "group a")
        self.assertEqual(second.get_default_negative(), "shared baseline")
        self.assertEqual(second.rooms_file.read_bytes(), untouched)
        self.update(second.chat_id, self.image_topic, text="a cat")
        _, _, workflow = self.jobs.call_args.args
        prompt = bot.prompt_node(workflow, "negative")
        self.assertEqual(bot.get_widget(prompt, "text"), "force b, shared baseline")
        self.update(second.chat_id, self.negative_topic, text="Group B")
        self.update(second.chat_id, self.negative_topic, callback="negative:show")
        response = self.requests.call_args.args[1]
        self.assertEqual(response["chat_id"], second.chat_id)
        self.assertIn("<code>group b</code>", response["text"])

        self.update(first.chat_id, self.negative_topic, text="Member edit", user=9)
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.update(first.chat_id, self.negative_topic, text="Failed edit")
        self.assertEqual(first.get_default_negative(), "group a")
        self.assertEqual(
            self.open_group(first.chat_id).get_default_negative(), "group a"
        )
        self.update(first.chat_id, self.negative_topic, text="-")
        first.save_rooms(forced_prompts={"negative": "updated force"})
        first = self.open_group(first.chat_id)
        self.assertEqual(first.get_default_negative(), "")
        self.assertEqual(first.forced_prompts, {"negative": "updated force"})
        self.assertEqual(
            self.open_group(second.chat_id).get_default_negative(), "group b"
        )
        self.assertEqual(self.template.read_bytes(), self.template_bytes)

    def test_new_and_replayed_images_use_request_group_and_topic(self):
        def node(kind, **inputs):
            return {"class_type": kind, "inputs": inputs}

        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name="original.safetensors"),
            "5": node("CLIPTextEncode", text="landscape, old positive force"),
            "7": node("CLIPTextEncode", text="stale default, old force"),
            "70": node("CLIPTextEncode", text="stale hires negative"),
            "6": node("KSampler", positive=["5", 0], negative=["7", 0], cfg=5, seed=7),
            "8": node("VAEDecode", samples=["6", 0]),
            "10": node("EmptyLatentImage", width=64, height=64, batch_size=3),
            "11": node("ImageScale", image=["108", 0]),
            "102": node("ImageUpscaleWithModel", image=["8", 0]),
            "103": node("ImageScale", width=96, height=96),
            "105": node("KSampler", positive=["5", 0], negative=["70", 0], seed=7),
            "108": node("ComfySwitchNode", switch=False, on_false=["8", 0]),
        }
        graph["5"]["_meta"] = {bot.BASE_PROMPT: "landscape"}
        graph["7"]["_meta"] = {bot.BASE_PROMPT: "stale default"}
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(
            self.root / "selected-second.png", pnginfo=metadata
        )

        for chat_id, suffix in ((-101, "a"), (-102, "b")):
            with self.subTest(chat_id=chat_id):
                self.groups[chat_id].forced_prompts["positive"] = f"positive {suffix}"
                expected = f"force {suffix}, group {suffix}"
                self.update(chat_id, self.negative_topic, text=f"group {suffix}")
                self.update(chat_id, self.image_topic, text="a cat")
                reply, _, workflow = self.jobs.call_args.args
                self.assertEqual(reply["chat_id"], chat_id)
                self.assertEqual(reply["message_thread_id"], self.image_topic)
                for sampler in (
                    bot.find_node(workflow, "KSampler"),
                    bot.hires_node(workflow, bot.HIRES_SAMPLER),
                ):
                    prompt = bot.prompt_node(workflow, "negative", sampler)
                    self.assertEqual(bot.get_widget(prompt, "text"), expected)
                    positive = bot.prompt_node(workflow, "positive", sampler)
                    self.assertEqual(
                        bot.get_widget(positive, "text"), f"positive {suffix}, a cat"
                    )
                for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
                    self.jobs.reset_mock()
                    self.update(
                        chat_id,
                        self.image_topic,
                        callback=f"{action}:selected-second.png",
                    )
                    self.assertEqual(self.jobs.call_count, count)
                    for call in self.jobs.call_args_list:
                        reply, _, replay = call.args
                        self.assertEqual(reply["chat_id"], chat_id)
                        self.assertEqual(reply["message_thread_id"], self.image_topic)
                        self.assertEqual(
                            replay["5"]["inputs"]["text"],
                            f"positive {suffix}, landscape",
                        )
                        self.assertEqual(replay["7"]["inputs"]["text"], expected)
                        self.assertEqual(replay["70"]["inputs"]["text"], expected)
                        self.assertEqual(
                            replay["4"]["inputs"]["ckpt_name"], "original.safetensors"
                        )
                        self.assertEqual(replay["6"]["inputs"]["cfg"], 5)
                        if action == "hires":
                            source = replay["102"]["inputs"]["image"][0]
                            self.assertEqual(
                                replay[source]["inputs"]["image"],
                                "selected-second.png [output]",
                            )
                        else:
                            self.assertEqual(replay["10"]["inputs"]["batch_size"], 1)
        self.assertEqual(self.template.read_bytes(), self.template_bytes)

    def test_shared_prompts_come_first_and_never_stack_on_replayed_images(self):
        shared = bot.SharedPrompts(self.root / "forced-prompts.local.json")
        first, second = self.groups.values()
        for group in (first, second):
            group.shared_prompts = shared
        first.forced_prompts = {"positive": "group pos", "negative": "group neg"}
        second.forced_prompts = {}

        def node(kind, **inputs):
            return {"class_type": kind, "inputs": inputs}

        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name="original.safetensors"),
            "5": node("CLIPTextEncode", text="old bot, old group, landscape"),
            "7": node("CLIPTextEncode", text="old bot, old group, stale default"),
            "6": node(
                "KSampler",
                model=["4", 0],
                positive=["5", 0],
                negative=["7", 0],
                latent_image=["10", 0],
                sampler_name="euler",
                scheduler="normal",
                denoise=1,
                steps=20,
                cfg=5,
                seed=7,
            ),
            "8": node("VAEDecode", samples=["6", 0], vae=["4", 2]),
            "10": node("EmptyLatentImage", width=64, height=64, batch_size=1),
            "11": node("ImageScale", image=["8", 0], width=64, height=64),
            "12": node("SaveImage", images=["11", 0]),
        }
        graph["5"]["_meta"] = {bot.BASE_PROMPT: "landscape"}
        graph["7"]["_meta"] = {bot.BASE_PROMPT: "stale default"}

        def save_image(value):
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("prompt", json.dumps(value))
            Image.new("RGB", (8, 8)).save(self.root / "layers.png", pnginfo=metadata)

        save_image(graph)
        baseline = "shared baseline"
        # Each round replays the image from the round before it.
        for prompts, group, positive, negative in (
            (
                {"positive": "bot pos", "negative": "bot neg"},
                first,
                "bot pos, group pos, ",
                "bot neg, group neg, ",
            ),
            (
                {"positive": "bot new", "negative": ""},
                first,
                "bot new, group pos, ",
                "group neg, ",
            ),
            ({"positive": "", "negative": "bot neg"}, second, "", "bot neg, "),
            ({"negative": ""}, second, "", ""),
            # A side the owner never set uses its default.
            ({"positive": "bot pos"}, second, "bot pos, ", "NSFW, "),
            ({}, first, "group pos, ", "NSFW, group neg, "),
        ):
            with self.subTest(prompts=prompts, chat=group.chat_id):
                queued = [call.args[2] for call in self.jobs.call_args_list]
                frozen = json.dumps(queued)
                shared.save_forced_prompts(prompts)
                self.assertEqual(json.dumps(queued), frozen)
                self.jobs.reset_mock()
                self.update(group.chat_id, self.image_topic, text="a cat")
                self.assertEqual(self.jobs.call_count, 1)
                workflow = self.jobs.call_args.args[2]
                hires = bot.hires_node(workflow, bot.HIRES_SAMPLER)
                self.assertIsNotNone(hires)
                for sampler in (bot.find_node(workflow, "KSampler"), hires):
                    for side, text in (
                        ("positive", f"{positive}a cat"),
                        ("negative", f"{negative}{baseline}"),
                    ):
                        prompt = bot.prompt_node(workflow, side, sampler)
                        self.assertEqual(bot.get_widget(prompt, "text"), text)
                with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
                    for action in ("hires", "again"):
                        self.jobs.reset_mock()
                        self.update(
                            group.chat_id,
                            self.image_topic,
                            callback=f"{action}:layers.png",
                        )
                        self.assertEqual(self.jobs.call_count, 1)
                        replay = self.jobs.call_args.args[2]
                        self.assertEqual(
                            replay["5"]["inputs"]["text"], f"{positive}landscape"
                        )
                        self.assertEqual(
                            replay["7"]["inputs"]["text"], f"{negative}{baseline}"
                        )
                save_image(replay)

    def test_forced_layers_reach_separate_hires_prompts(self):
        def node(kind, **inputs):
            return {"class_type": kind, "inputs": inputs}

        graph = {
            "5": node("CLIPTextEncode", text="cat"),
            "7": node("CLIPTextEncode", text="old"),
            "13": node("CLIPTextEncode", text="sharp cat"),
            "17": node("CLIPTextEncode", text="old hires"),
            "6": node("KSampler", positive=["5", 0], negative=["7", 0]),
            "105": node("KSampler", positive=["13", 0], negative=["17", 0]),
        }
        canvas = bot.load_workflow(self.template)
        nodes = {item["id"]: item for item in canvas["nodes"]}
        for source, copy, link in ((5, 205, 21), (7, 207, 22)):
            canvas["nodes"].append(
                {**json.loads(json.dumps(nodes[source])), "id": copy}
            )
            next(item for item in canvas["links"] if item[0] == link)[1] = copy
            text = "sharp cat" if source == 5 else "old hires"
            bot.set_widget(canvas["nodes"][-1], "text", text)
        bot.set_widget(nodes[5], "text", "cat")
        forced = {"positive": ["bot", "group"], "negative": ["NSFW", ""]}
        for workflow in (graph, canvas):
            bot.apply_group_prompts(workflow, "blurry", forced)
        positive = {"5": "bot, group, cat", "13": "bot, group, sharp cat"}
        for key, text in {
            **positive,
            "7": "NSFW, blurry",
            "17": "NSFW, blurry",
        }.items():
            self.assertEqual(graph[key]["inputs"]["text"], text)
        for sampler, text in (
            (bot.find_node(canvas, "KSampler"), positive["5"]),
            (bot.hires_node(canvas, bot.HIRES_SAMPLER), positive["13"]),
        ):
            for side, expected in (("positive", text), ("negative", "NSFW, blurry")):
                prompt = bot.prompt_node(canvas, side, sampler)
                self.assertEqual(bot.get_widget(prompt, "text"), expected)

    def test_repeated_terms_are_sent_once_and_return_when_layers_are_cleared(self):
        shared = bot.SharedPrompts(self.root / "forced-prompts.local.json")
        group = self.groups[-101]
        group.shared_prompts = shared
        group.default_negative = "blurry, nsfw, (nsfw:1.2), hat, hat"
        group.forced_prompts = {"positive": "best, sharp", "negative": "Nsfw, blurry"}
        shared.save_forced_prompts({"positive": "Best"})
        typed = "sharp, cat, (best, cat), BEST, cat"
        self.update(-101, self.image_topic, text=typed)
        workflow = self.jobs.call_args.args[2]
        text = {
            side: bot.get_widget(bot.prompt_node(workflow, side), "text")
            for side in ("positive", "negative")
        }
        self.assertEqual(
            text,
            {
                "positive": "Best, sharp, cat, (best, cat), cat",
                "negative": "NSFW, blurry, (nsfw:1.2), hat, hat",
            },
        )
        self.assertEqual(shared.forced_prompts, {"positive": "Best"})
        self.assertEqual(group.forced_prompts["negative"], "Nsfw, blurry")

        # Save the image as ComfyUI does, with the canvas that holds the full prompt.
        graph = {
            str(node["id"]): {
                "class_type": "CLIPTextEncode",
                "inputs": {"text": bot.get_widget(node, "text")},
            }
            for node in (
                bot.prompt_node(workflow, "positive"),
                bot.prompt_node(workflow, "negative"),
            )
        }
        positive, negative = graph
        graph["90"] = {
            "class_type": "KSampler",
            "inputs": {"positive": [positive, 0], "negative": [negative, 0], "seed": 1},
        }
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(graph))
        metadata.add_text("workflow", json.dumps(workflow))
        Image.new("RGB", (8, 8)).save(self.root / "typed.png", pnginfo=metadata)
        shared.save_forced_prompts({"positive": "", "negative": ""})
        group.forced_prompts = {}
        self.update(-101, self.image_topic, callback="again:typed.png")
        replay = self.jobs.call_args.args[2]
        self.assertEqual(replay[positive]["inputs"]["text"], typed.lower())
        self.assertEqual(replay[negative]["inputs"]["text"], group.default_negative)

    def test_first_start_and_upgrade_seed_defaults_without_resetting_existing_values(
        self,
    ):
        first = self.groups[-101]
        first.save_rooms(default_negative="", generation_settings={"steps": 37})
        first = self.open_group(first.chat_id)
        before = first.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            first.initialize_generation_settings()
        self.assertEqual(first.rooms_file.read_bytes(), before)
        self.assertEqual(first.generation_settings, {"steps": 37})
        self.assertEqual(first.default_negative, "")

        first.initialize_generation_settings()
        self.assertEqual(first.generation_settings["steps"], 37)
        self.assertEqual(first.default_negative, "")
        self.update(-103, self.image_topic, text="/start")
        new = self.open_group(-103)
        self.assertTrue(new.initialized)
        self.assertEqual(new.default_negative, "shared baseline")
        self.assertEqual(new.generation_settings["tag_threshold"], 0.35)
        self.assertNotEqual(new.generation_settings["steps"], 37)
        self.assertEqual(
            new.generation_settings["size"], bot.workflow_size(bot.load_workflow())
        )

    def test_start_retries_activation_after_defaults_fail_to_save(self):
        chat_id = -104
        replace = Path.replace

        def fail_activation(temporary, target):
            pending = json.loads(temporary.read_text(encoding="utf-8"))
            if pending["generation_settings"]:
                raise PermissionError("Could not save defaults")
            return replace(temporary, target)

        with patch.object(Path, "replace", fail_activation):
            self.update(chat_id, self.image_topic, text="/start")

        group = self.groups[chat_id]
        self.assertFalse(group.initialized)
        self.assertEqual(group.generation_settings, {})
        saved = self.open_group(chat_id)
        self.assertFalse(saved.initialized)
        self.assertEqual(saved.generation_settings, {})
        rooms = {name: room["thread"] for name, room in saved.rooms.items()}
        self.assertIn(bot.SETTINGS, rooms)
        self.assertIn(bot.NEGATIVE, rooms)
        self.assertEqual(
            self.requests.call_args.args[1]["text"], group.tr("settings_save_failed")
        )
        self.jobs.reset_mock()
        self.update(chat_id, self.image_topic, text="prompt before initialization")
        self.update(chat_id, rooms[bot.SETTINGS], callback="sampler:heun")
        self.jobs.assert_not_called()
        self.assertEqual(self.open_group(chat_id).generation_settings, {})

        self.groups[chat_id] = saved
        self.update(chat_id, self.image_topic, text="/start")
        activated = self.open_group(chat_id)
        self.assertTrue(activated.initialized)
        self.assertEqual(activated.default_negative, "shared baseline")
        self.assertEqual(activated.generation_settings["tag_threshold"], 0.35)
        self.assertEqual(
            {name: room["thread"] for name, room in activated.rooms.items()}, rooms
        )
        self.assertEqual(
            self.requests.call_args.args[1]["text"], group.tr("choose_language")
        )
        source = bot.load_workflow()
        bot.set_widget(bot.prompt_node(source, "negative"), "text", "edited template")
        bot.set_widget(bot.find_node(source, "KSampler"), "steps", 99)
        self.template.write_text(json.dumps(source), encoding="utf-8")
        self.groups[chat_id] = activated = self.open_group(chat_id)
        activated.initialize_generation_settings()
        self.update(chat_id, self.image_topic, text="prompt after initialization")
        _, _, workflow = self.jobs.call_args.args
        for sampler in (
            bot.find_node(workflow, "KSampler"),
            bot.hires_node(workflow, bot.HIRES_SAMPLER),
        ):
            prompt = bot.prompt_node(workflow, "negative", sampler)
            self.assertEqual(bot.get_widget(prompt, "text"), "shared baseline")
        self.assertEqual(
            bot.get_widget(bot.find_node(workflow, "KSampler"), "steps"),
            activated.generation_settings["steps"],
        )
        self.assertNotEqual(activated.generation_settings["steps"], 99)

    def test_upgrade_keeps_effective_named_model_when_tagger_cannot_be_read(self):
        first = self.groups[-101]
        workflow = bot.load_workflow()
        model = bot.find_node(workflow, "CheckpointLoaderSimple")
        model["widgets_values"] = ["stale.safetensors"]
        model["widgets_values_named"] = {"ckpt_name": "effective.safetensors"}
        self.template.write_text(json.dumps(workflow), encoding="utf-8")
        self.tagger.write_text("{", encoding="utf-8")
        schema = {
            "CheckpointLoaderSimple": {
                "input": {
                    "required": {
                        "ckpt_name": [["stale.safetensors", "effective.safetensors"]]
                    }
                },
                "input_order": {"required": ["ckpt_name"]},
            }
        }

        def convert_checkpoint(node):
            graph = convert_ui_to_api({"nodes": [node], "links": []}, schema)
            return graph[str(node["id"])]["inputs"]["ckpt_name"]

        self.assertEqual(convert_checkpoint(model), "effective.safetensors")
        first.initialize_generation_settings()
        saved = self.open_group(first.chat_id)
        self.assertEqual(
            saved.generation_settings["ckpt_name"], "effective.safetensors"
        )
        self.assertEqual(saved.default_negative, "shared baseline")
        self.assertNotIn("tag_threshold", saved.generation_settings)
        self.assertEqual(
            convert_checkpoint(
                bot.find_node(saved.generation_workflow(), "CheckpointLoaderSimple")
            ),
            "effective.safetensors",
        )

        model["widgets_values_named"]["ckpt_name"] = "stale.safetensors"
        self.template.write_text(json.dumps(workflow), encoding="utf-8")
        self.tagger.write_bytes(self.tagger_bytes)
        self.assertEqual(saved.tagging_threshold(), 0.35)
        saved = self.open_group(first.chat_id)
        self.assertEqual(saved.generation_settings["tag_threshold"], 0.35)
        self.assertEqual(
            saved.generation_settings["ckpt_name"], "effective.safetensors"
        )

    def test_generation_settings_initialize_and_edit_per_group(self):
        first, second = self.groups.values()
        first.initialize_generation_settings()
        second.initialize_generation_settings()
        initial = second.generation_settings.copy()
        untouched = second.rooms_file.read_bytes()
        self.assertEqual(first.generation_settings, initial)
        self.assertEqual(first.default_negative, "shared baseline")

        for callback in (
            "model:test",
            "sampler:heun",
            "size:768x1152",
            "scale:2",
            "direct:on",
        ):
            self.update(first.chat_id, self.settings_topic, callback=callback)
        for name, value in (("CFG", "8.5"), ("Steps", "36"), ("batch_size", "3")):
            self.update(first.chat_id, self.settings_topic, callback=f"ask:{name}")
            self.update(first.chat_id, self.settings_topic, text=value)

        self.update(first.chat_id, self.settings_topic, callback="model:missing")
        _, fields = self.requests.call_args.args
        self.assertEqual(fields["chat_id"], first.chat_id)
        buttons = fields["reply_markup"]["inline_keyboard"]
        self.assertTrue(
            any("✅ group-a" == button["text"] for row in buttons for button in row)
        )

        updated = first.generation_settings.copy()
        first.rooms[bot.SETTINGS]["messages"].clear()
        first.save_rooms()
        saved = first.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.update(first.chat_id, self.settings_topic, callback="sampler:euler")
        self.assertEqual(first.rooms_file.read_bytes(), saved)
        self.assertEqual(first.generation_settings, updated)
        self.assertEqual(first.rooms[bot.SETTINGS]["messages"], [])
        self.assertIn(
            first.tr("settings_save_failed"), self.requests.call_args.args[1]["text"]
        )
        self.update(first.chat_id, self.settings_topic, callback="scale:3", user=9)
        self.assertEqual(first.generation_settings, updated)

        self.update(first.chat_id, self.image_topic, text="mountains")
        reply, _, workflow = self.jobs.call_args.args
        self.assertEqual(reply["chat_id"], first.chat_id)
        self.assertEqual(reply["message_thread_id"], self.image_topic)
        self.assertEqual(bot.workflow_size(workflow), [768, 1152, 1536, 2304])
        self.assertEqual(
            bot.get_widget(
                bot.find_node(workflow, "CheckpointLoaderSimple"), "ckpt_name"
            ),
            "group-a.safetensors",
        )
        sampler = bot.find_node(workflow, "KSampler")
        self.assertEqual(bot.get_widget(sampler, "cfg"), 8.5)
        self.assertEqual(bot.get_widget(sampler, "steps"), 36)
        self.assertEqual(bot.get_widget(sampler, "sampler_name"), "heun")
        self.assertEqual(
            bot.get_widget(bot.find_node(workflow, "EmptyLatentImage"), "batch_size"), 3
        )
        self.assertTrue(
            bot.get_widget(bot.hires_node(workflow, bot.HIRES_SWITCH), "switch")
        )
        self.assertEqual(
            bot.get_widget(bot.hires_node(workflow, bot.HIRES_SAMPLER), "steps"), 18
        )

        self.update(second.chat_id, self.image_topic, text="mountains")
        _, _, other_workflow = self.jobs.call_args.args
        self.assertEqual(bot.workflow_size(other_workflow), initial["size"])
        self.assertEqual(
            bot.get_widget(bot.find_node(other_workflow, "KSampler"), "steps"),
            initial["steps"],
        )
        self.assertEqual(second.rooms_file.read_bytes(), untouched)
        self.update(first.chat_id, self.settings_topic, callback="lang:settings:ja")
        self.update(first.chat_id, self.settings_topic, text="/start")
        reloaded = self.open_group(first.chat_id)
        reloaded.initialize_generation_settings()
        self.assertEqual(reloaded.generation_settings, updated)
        self.assertEqual(reloaded.language, "ja")
        self.assertEqual(reloaded.forced_prompts, {"negative": "force a"})
        self.assertEqual(self.template.read_bytes(), self.template_bytes)

    def test_tagging_uses_threshold_snapshot_from_the_request_group(self):
        first, second = self.groups.values()
        first.initialize_generation_settings()
        second.initialize_generation_settings()
        self.update(first.chat_id, self.tagger_topic, callback="threshold:0.55")
        self.update(second.chat_id, self.tagger_topic, text="0.25")
        self.update(first.chat_id, self.image_topic, photo="first-image")
        first_request = self.jobs.call_args.args[2]
        self.update(second.chat_id, self.image_topic, photo="second-image")
        self.assertEqual(self.jobs.call_args.args[2], ("second-image", 0.25))
        self.update(first.chat_id, self.tagger_topic, text="0.7")
        self.assertEqual(first_request, ("first-image", 0.55))
        self.assertEqual(first.tagging_threshold(), 0.7)
        self.assertEqual(self.open_group(second.chat_id).tagging_threshold(), 0.25)
        saved = second.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.update(second.chat_id, self.tagger_topic, callback="threshold:0.7")
        self.assertEqual(second.tagging_threshold(), 0.25)
        self.assertEqual(second.rooms_file.read_bytes(), saved)

        with (
            patch.object(
                bot, "run_workflow", return_value={"prompt_id": "test"}
            ) as run,
            patch.object(
                bot,
                "request_json",
                return_value={
                    "test": {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {"3": {"text": ["tag"]}},
                    }
                },
            ),
        ):
            self.assertEqual(bot.describe(b"image data", first_request[1], None), "tag")
            self.assertEqual(run.call_args.args[0]["2"]["inputs"]["threshold"], 0.55)
        self.assertEqual(self.tagger.read_bytes(), self.tagger_bytes)
