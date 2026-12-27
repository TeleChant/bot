import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin

import bot


class GroupNegativeTest(unittest.TestCase):
    admin = 8
    negative_topic = 22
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
        bot.save_workflow(workflow, self.template)
        self.template_bytes = self.template.read_bytes()

        stack.enter_context(patch.object(bot, "WORKFLOW", self.template))
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(bot, "OUTPUT", self.root))
        self.requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.groups = {}
        for chat_id, suffix in ((-101, "a"), (-102, "b")):
            bot.group_rooms_file(chat_id).write_text(
                json.dumps(
                    {
                        "rooms": {bot.NEGATIVE: {"thread": self.negative_topic}},
                        "initialized": True,
                        "forced_prompts": {"negative": f"force {suffix}"},
                    }
                ),
                encoding="utf-8",
            )
            self.groups[chat_id] = self.open_group(chat_id)

    def open_group(self, chat_id):
        return bot.Bot(self.api, chat_id, None, None, None)

    def request(self, url, fields, **kwargs):
        if url.endswith("/getChatMember"):
            status = "administrator" if fields["user_id"] == self.admin else "member"
            return {"result": {"status": status}}
        return {"result": {"message_id": 99}}

    def update(self, chat_id, thread, *, text="", callback=None, user=admin):
        message = {
            "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
            "message_id": 42,
            "message_thread_id": thread,
            "from": {"id": user},
        }
        if callback is None:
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
        bot.handle_update(update, self.groups, None, self.api, "TestBot")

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
        self.assertEqual(bot.get_widget(prompt, "text"), "shared baseline, force b")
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
            "5": node("CLIPTextEncode", text="landscape"),
            "7": node("CLIPTextEncode", text="stale default, old force"),
            "70": node("CLIPTextEncode", text="stale hires negative"),
            "6": node("KSampler", positive=["5", 0], negative=["7", 0], seed=7),
            "10": node("EmptyLatentImage", batch_size=1),
            "11": node("ImageScale", image=["108", 0]),
            "103": node("ImageScale", width=96, height=96),
            "105": node("KSampler", positive=["5", 0], negative=["70", 0], seed=7),
            "108": node("ComfySwitchNode", switch=False, on_false=["8", 0]),
        }
        graph["7"]["_meta"] = {bot.BASE_PROMPT: "stale default"}
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(self.root / "old.png", pnginfo=metadata)

        for chat_id, suffix in ((-101, "a"), (-102, "b")):
            with self.subTest(chat_id=chat_id):
                expected = f"group {suffix}, force {suffix}"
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
                for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
                    self.jobs.reset_mock()
                    self.update(chat_id, self.image_topic, callback=f"{action}:old.png")
                    self.assertEqual(self.jobs.call_count, count)
                    for call in self.jobs.call_args_list:
                        reply, _, replay = call.args
                        self.assertEqual(reply["chat_id"], chat_id)
                        self.assertEqual(reply["message_thread_id"], self.image_topic)
                        self.assertEqual(replay["7"]["inputs"]["text"], expected)
                        self.assertEqual(replay["70"]["inputs"]["text"], expected)
        self.assertEqual(self.template.read_bytes(), self.template_bytes)
