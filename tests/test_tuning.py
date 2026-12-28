import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from comfy_cli.workflow_to_api import process_dynamic_prompt
from PIL import Image, PngImagePlugin

import bot
import telegram_api
import topic_sessions
from tune_graph import MAX_SEED


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


def graph(seed=21, count=1):
    return {
        "4": node("CheckpointLoaderSimple", ckpt_name="source.safetensors"),
        "5": node("CLIPTextEncode", text="cat, old-force", clip=["4", 1]),
        "7": node("CLIPTextEncode", text="blur, old-negative", clip=["4", 1]),
        "6": node(
            "KSampler",
            model=["4", 0],
            positive=["5", 0],
            negative=["7", 0],
            latent_image=["10", 0],
            seed=seed,
            steps=25,
            cfg=5.5,
            sampler_name="euler",
        ),
        "8": node("VAEDecode", samples=["6", 0], vae=["4", 2]),
        "10": node("EmptyLatentImage", width=512, height=640, batch_size=count),
        "11": node("ImageScale", image=["8", 0], width=1024, height=1280),
        "12": node("SaveImage", images=["11", 0], filename_prefix="test"),
    }


class TuningTest(unittest.TestCase):
    api = "https://telegram.test/bot"
    bot_id = 999
    chat = -1000000000101
    other_chat = -1000000000102
    topic = 45
    other_topic = 46
    alice, bob = 51, 52
    source_id = 37

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        workflow = Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        stack.enter_context(patch.object(bot, "WORKFLOW", workflow))
        stack.enter_context(patch.object(bot, "TAG_WORKFLOW", None))
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(bot, "OUTPUT", self.root))
        stack.enter_context(
            patch.object(
                bot, "checkpoints", return_value={"ab123456": "preferred.safetensors"}
            )
        )
        stack.enter_context(
            patch.object(bot, "all_samplers", return_value=(["euler", "heun"], True))
        )
        self.requests = stack.enter_context(
            patch.object(bot, "request_json", side_effect=self.request)
        )
        stack.enter_context(patch.object(telegram_api, "_request_json", self.requests))
        self.jobs = stack.enter_context(patch.object(bot.Bot, "queue_job"))
        self.now = stack.enter_context(
            patch.object(bot.time, "monotonic", return_value=5000)
        )
        self.clock = stack.enter_context(
            patch.object(bot.time, "time", return_value=5000)
        )
        self.next_id, self.next_query = 100, 0
        self.next_thread = {self.chat: 300, self.other_chat: 300}
        self.fail_send = False
        self.fail_entry = False
        self.edit_errors = []
        self.unconfirmed_panel = None
        self.deliveries, self.messages = [], {}
        self.panels = []
        self.deletions, self.deleted_topics = [], []
        self.input_cleanups = []
        self.groups = {
            chat: self.make_group(chat) for chat in (self.chat, self.other_chat)
        }

    def make_group(self, chat):
        group = bot.Bot(self.api, chat, None, None, SimpleQueue())
        group.initialized = True
        group.default_negative = "group-negative"
        group.forced_prompts = {
            "positive": "current-force",
            "negative": "current-negative",
        }
        group.save_rooms()
        return group

    def request(self, url, args=None, **kwargs):
        action = url.rpartition("/")[2]
        if action == "getChatMember":
            return {
                "result": {
                    "status": "administrator",
                    "can_manage_topics": True,
                    "can_delete_messages": True,
                }
            }
        if action == "createForumTopic":
            chat = args["chat_id"]
            self.next_thread[chat] += 1
            return {"result": {"message_thread_id": self.next_thread[chat]}}
        if action == "deleteMessage":
            self.deletions.append(args.copy())
        if action == "deleteMessages":
            self.input_cleanups.append(args.copy())
        if action == "deleteForumTopic":
            self.deleted_topics.append(args.copy())
        if action == "sendMessage":
            if self.fail_send or (
                self.fail_entry and args["message_thread_id"] == self.topic
            ):
                self.fail_send = False
                self.fail_entry = False
                data = json.dumps({"parameters": {"retry_after": 60}}).encode()
                raise HTTPError(url, 429, "", {}, io.BytesIO(data))
            self.next_id += 1
            message = self.message(
                args["chat_id"], args["message_thread_id"], self.next_id, self.bot_id
            )
            message["text"] = args["text"]
            message["entities"] = args.get("entities", [])
            if "reply_markup" in args:
                message["reply_markup"] = args["reply_markup"]
            self.messages[self.next_id] = message
            self.deliveries.append(message)
            if any(
                entry.get("callback_data", "").startswith("u:")
                for row in args.get("reply_markup", {}).get("inline_keyboard", [])
                for entry in row
            ):
                self.panels.append(message)
            return {"result": {"message_id": self.next_id}}
        if action == "editMessageText":
            error = self.edit_errors.pop(0) if self.edit_errors else None
            if error is not None and not error[1]:
                raise self.edit_error(url, error[0])
            original = self.messages[args["message_id"]]
            self.messages[args["message_id"]] = {
                **original,
                "text": args["text"],
                "entities": args.get("entities", []),
                "reply_markup": args["reply_markup"],
            }
            if error is not None:
                self.unconfirmed_panel = self.messages[args["message_id"]]
                raise self.edit_error(url, error[0])
        return {"result": True}

    @staticmethod
    def edit_error(url, code):
        payload = json.dumps({"parameters": {"retry_after": 60}}).encode()
        return HTTPError(url, code, "edit failed", {}, io.BytesIO(payload))

    def message(self, chat, thread, msg_id, user):
        return {
            "chat": {"id": chat, "type": "supergroup", "is_forum": True},
            "message_id": msg_id,
            "message_thread_id": thread,
            "from": {"id": user, "first_name": "Name"},
        }

    def update(self, **event):
        bot.handle_update(
            event, self.groups, self.make_group, self.api, "TestBot", self.bot_id
        )

    def write_png(self, name, workflow, proven=True):
        info = PngImagePlugin.PngInfo()
        if workflow is not None:
            if proven:
                for key, entry in workflow.items():
                    if entry["class_type"] == "CLIPTextEncode":
                        entry["_meta"] = {
                            bot.TUNE_PROMPT: entry["inputs"]["text"].split(", old")[0],
                        }
            info.add_text("prompt", json.dumps(workflow))
        Image.new("RGB", (8, 8)).save(self.root / name, pnginfo=info)

    def source(
        self, name, *, chat=chat, thread=topic, ref=None, sender=bot_id, native=True
    ):
        message = self.message(chat, thread, self.source_id, sender)
        message["photo"] = [{"file_id": "preview"}]
        toolbar = [[bot.button("Original", f"original:{name}")]]
        if native:
            toolbar.append(
                [bot.button("Tune", "tune:" + ":".join(map(str, ref or ())))]
            )
        message["reply_markup"] = {"inline_keyboard": toolbar}
        return message

    def button(self, message, operation, *, user=alice, query_id=None):
        if query_id is None:
            self.next_query += 1
            query_id = str(self.next_query)
        data = next(
            entry["callback_data"]
            for row in message["reply_markup"]["inline_keyboard"]
            for entry in row
            if entry.get("callback_data", "").endswith(operation)
        )
        self.update(
            callback_query={
                "id": query_id,
                "message": message,
                "from": {"id": user, "first_name": "Name"},
                "data": data,
            }
        )

    def press(self, panel, action, *, user=alice):
        self.button(self.messages[panel], ":" + action, user=user)

    def reply(self, quoted, text, *, user=alice, chat=chat, thread=None, **fields):
        self.next_id += 1
        thread = quoted["message_thread_id"] if thread is None else thread
        message = self.message(chat, thread, self.next_id, user)
        self.update(
            message={**message, "text": text, "reply_to_message": quoted, **fields}
        )
        return message["message_id"]

    def enter(self, panel, field, text, *, user=alice, **fields):
        if field in ("positive", "negative"):
            self.press(panel, "menu:" + field, user=user)
        self.press(panel, "ask:" + field, user=user)
        self.reply(self.deliveries[-1], text, user=user, **fields)

    def test_two_people_tune_same_source_and_submit_independent_snapshots(self):
        self.write_png("source.png", graph(count=3))
        group = self.groups[self.chat]
        group.save_topic_settings(
            self.topic, {"steps": 49, "negative": "topic-negative"}
        )
        original_rooms = group.rooms_file.read_bytes()
        original_png = (self.root / "source.png").read_bytes()
        source = self.source("source.png", ref=("12", 1, 3))
        self.button(source, "tune:12:1:3", query_id="open-a")
        a = self.panels[-1]["message_id"]
        self.button(source, "tune:12:1:3", query_id="open-a")
        self.assertEqual(len(self.panels), 1)
        self.button(source, "tune:12:1:3", user=self.bob)
        b = self.panels[-1]["message_id"]
        for panel in (a, b):
            text = self.messages[panel]["text"]
            self.assertIn("Steps: 25", text)
            self.assertIn("Seed: 21", text)
            self.assertIn(group.tr("tune_batch"), text)
            self.assertNotIn("force", text)
        self.press(a, "menu:seed")
        self.press(a, "ask:seed")
        a_prompt = self.deliveries[-1]
        self.press(b, "menu:ckpt_name", user=self.bob)
        self.press(b, "pick:ab123456", user=self.bob)
        self.reply(a_prompt, "99", user=self.bob)  # cannot complete A's edit
        self.reply(a_prompt, str(MAX_SEED))
        stale_b = self.messages[b]
        self.press(b, "submit", user=self.alice)
        self.jobs.assert_not_called()
        self.press(b, "submit", user=self.bob)
        self.button(stale_b, ":submit", user=self.bob)
        self.press(a, "submit")
        self.assertEqual(self.jobs.call_count, 2)
        submitted_b, submitted_a = [call.args[2] for call in self.jobs.call_args_list]
        self.assertEqual(submitted_a["6"]["inputs"]["seed"], MAX_SEED)
        self.assertEqual(submitted_b["6"]["inputs"]["seed"], 21)
        self.assertEqual(submitted_a["4"]["inputs"]["ckpt_name"], "source.safetensors")
        self.assertEqual(
            submitted_b["4"]["inputs"]["ckpt_name"], "preferred.safetensors"
        )
        for call in self.jobs.call_args_list:
            reply, _, workflow = call.args
            self.assertEqual(
                reply,
                {
                    "chat_id": self.chat,
                    "message_thread_id": self.topic,
                    "reply_parameters": {"message_id": self.source_id},
                },
            )
            self.assertEqual(workflow["10"]["inputs"]["batch_size"], 1)
            self.assertEqual(workflow["5"]["inputs"]["text"], "current-force, cat")
            self.assertEqual(workflow["7"]["inputs"]["text"], "current-negative, blur")
        self.assertEqual(group.rooms_file.read_bytes(), original_rooms)
        self.assertEqual((self.root / "source.png").read_bytes(), original_png)

    def test_expired_cross_topic_cross_group_and_cancelled_controls(self):
        self.write_png("source.png", graph())
        self.button(self.source("source.png"), "tune:")
        a = self.panels[-1]
        for chat, thread in (
            (self.other_chat, self.topic),
            (self.chat, self.other_topic),
        ):
            self.button(
                {**a, **self.message(chat, thread, a["message_id"], self.bot_id)},
                ":submit",
            )
        self.button(self.source("source.png"), "tune:", user=self.bob)
        b = self.panels[-1]
        self.button(a, ":cancel")
        self.button(a, ":submit")
        self.button(b, ":submit", user=self.bob)
        self.assertEqual(self.jobs.call_count, 1)
        self.button(self.source("source.png"), "tune:")
        self.clock.return_value += topic_sessions.START_WINDOW
        self.button(self.panels[-1], ":submit")
        self.assertEqual(self.jobs.call_count, 1)

    def test_old_photo_unverified_prompts_and_no_metadata_defaults(self):
        group = self.groups[self.chat]
        old = graph()
        old["5"]["_meta"] = {bot.BASE_PROMPT: "ambiguous old prompt"}
        self.write_png("old.png", old, proven=False)
        self.reply(self.source("old.png", native=False), "/tune")
        old_panel = self.panels[-1]["message_id"]
        panel = self.messages[old_panel]["text"]
        self.assertIn("Seed: 21", panel)
        self.assertIn(group.tr("tune_prompt_unknown"), panel)
        for unsafe in ("old-force", "old-negative", "ambiguous old prompt"):
            self.assertNotIn(unsafe, panel)
        self.press(old_panel, "submit")
        self.jobs.assert_not_called()
        self.write_png("blank.png", None)
        group.save_topic_settings(
            self.topic, {"steps": 31, "negative": "topic-negative"}
        )
        self.reply(self.source("blank.png", native=False), "/tune@TestBot")
        panel_id = self.panels[-1]["message_id"]
        self.press(panel_id, "defaults")
        self.assertIn("Steps: 31", self.messages[panel_id]["text"])
        self.assertNotIn("topic-negative", self.messages[panel_id]["text"])
        self.enter(panel_id, "positive", "new cat")
        self.enter(panel_id, "negative", "-")
        self.press(panel_id, "submit")
        reply, _, workflow = self.jobs.call_args.args
        self.assertEqual(reply["reply_parameters"]["message_id"], self.source_id)
        self.assertEqual(
            bot.get_widget(bot.prompt_node(workflow, "positive"), "text"),
            "current-force, new cat",
        )
        self.assertEqual(
            bot.get_widget(bot.prompt_node(workflow, "negative"), "text"),
            "current-negative",
        )

    def test_rerender_keeps_only_verified_positive_per_sampler(self):
        group = self.groups[self.chat]
        for forced in (
            {},
            {"positive": "current-force", "negative": "current-negative"},
        ):
            group.forced_prompts = forced
            original = graph(count=3)
            original["5"]["_meta"] = {bot.TUNE_PROMPT: "cat"}
            with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
                original = bot.add_hires(original, self.root / "selected.png")
            original["13"] = node("CLIPTextEncode", text="unknown-high", clip=["4", 1])
            original["105"]["inputs"]["positive"] = ["13", 0]
            original["108"] = node(
                "ComfySwitchNode", switch=False, on_false=["8", 0], on_true=["107", 0]
            )
            original["11"]["inputs"]["image"] = ["108", 0]
            self.write_png("selected.png", original, proven=False)
            for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
                with self.subTest(forced=bool(forced), action=action):
                    self.jobs.reset_mock()
                    group.handle_image(
                        action, self.source("selected.png"), self.root / "selected.png"
                    )
                    self.assertEqual(self.jobs.call_count, count)
                    for call in self.jobs.call_args_list:
                        reply, _, queued = call.args
                        self.assertEqual(reply["chat_id"], self.chat)
                        self.assertEqual(reply["message_thread_id"], self.topic)
                        self.assertEqual(
                            reply["reply_parameters"]["message_id"], self.source_id
                        )
                        self.assertEqual(queued["5"]["_meta"][bot.TUNE_PROMPT], "cat")
                        self.assertEqual(
                            queued["5"]["inputs"]["text"],
                            "current-force, cat" if forced else "cat",
                        )
                        self.assertNotIn(bot.TUNE_PROMPT, queued["13"].get("_meta", {}))
                        if action == "hires":
                            selection = queued[queued["102"]["inputs"]["image"][0]]
                            self.assertEqual(
                                selection["inputs"]["image"], "selected.png [output]"
                            )
                        else:
                            self.assertEqual(queued["10"]["inputs"]["batch_size"], 1)
                    self.write_png("rerender.png", queued, proven=False)
                    self.button(
                        self.source("rerender.png", ref=("12", 0, 1)), "tune:12:0:1"
                    )
                    panel = self.panels[-1]["text"]
                    self.assertNotIn("unknown-high", panel)
                    self.assertNotIn("current-force", panel)
                    if action == "hires":
                        self.assertIn(group.tr("tune_prompt_unknown"), panel)
                    else:
                        self.assertIn("cat", panel)

    def test_tuning_keeps_a_hidden_source_hidden_and_uses_the_topic_default(self):
        group = self.groups[self.chat]
        self.write_png("blank.png", None)
        for hidden, default, expected in (
            (False, False, False),
            (True, False, True),
            (False, True, True),
        ):
            with self.subTest(hidden=hidden, default=default):
                group.save_topic_settings(self.topic, {"spoiler": default})
                source = self.source("blank.png", native=False)
                if hidden:
                    source["has_media_spoiler"] = True
                self.reply(source, "/tune@TestBot")
                panel_id = self.panels[-1]["message_id"]
                self.press(panel_id, "defaults")
                self.enter(panel_id, "positive", "cat")
                self.enter(panel_id, "negative", "-")
                self.jobs.reset_mock()
                self.press(panel_id, "submit")
                self.jobs.assert_called_once()
                self.assertIs(self.jobs.call_args.kwargs["spoiler"], expected)
                self.assertEqual(self.jobs.call_args.kwargs["owner"], self.alice)

    def test_spoiler_formatting_on_a_tuned_prompt_hides_the_image(self):
        self.write_png("blank.png", None)

        def spoiler(offset, length):
            return [{"type": "spoiler", "offset": offset, "length": length}]

        whole, part = spoiler(0, 7), spoiler(4, 3)
        for name, hidden_source, inputs, expected in (
            ("whole", False, [("positive", whole)], True),
            ("part", False, [("positive", part)], True),
            ("other formatting", False, [("positive", [{"type": "bold"}])], False),
            ("entered again", False, [("positive", whole), ("positive", [])], False),
            ("hidden source", True, [("positive", whole), ("positive", [])], True),
            ("negative", False, [("positive", []), ("negative", whole)], False),
            ("later field", False, [("positive", whole), ("steps", [])], True),
        ):
            with self.subTest(name=name):
                source = self.source("blank.png", native=False)
                if hidden_source:
                    source["has_media_spoiler"] = True
                self.reply(source, "/tune@TestBot")
                panel_id = self.panels[-1]["message_id"]
                self.press(panel_id, "defaults")
                self.enter(panel_id, "negative", "-")
                for field, entities in inputs:
                    text = "30" if field == "steps" else "red hat"
                    self.enter(panel_id, field, text, entities=entities)
                self.jobs.reset_mock()
                self.press(panel_id, "submit")
                self.jobs.assert_called_once()
                self.assertIs(self.jobs.call_args.kwargs["spoiler"], expected)
                prompt = bot.prompt_node(self.jobs.call_args.args[2], "positive")
                self.assertTrue(bot.get_widget(prompt, "text").endswith("red hat"))

    def shown(self, panel_id):
        """Return a panel's visible text and its hidden parts."""
        message = self.messages[panel_id]
        data = message["text"].encode("utf-16-le")
        hidden, visible, position = [], b"", 0
        for entity in message["entities"]:
            self.assertEqual(entity["type"], "spoiler")
            start = 2 * entity["offset"]
            end = start + 2 * entity["length"]
            self.assertLessEqual(end, len(data))
            visible += data[position:start]
            hidden.append(data[start:end].decode("utf-16-le"))
            position = end
        return (visible + data[position:]).decode("utf-16-le"), hidden

    def test_panels_show_hidden_prompts_as_spoilers_on_every_page(self):
        self.write_png("source.png", graph())
        mark = [{"type": "spoiler", "offset": 0, "length": 1}]
        long = "😀 red hat, " * 320 + "end"  # Fills several pages.
        fields = ("positive", "negative")
        cases = [
            # The photo's own cover never says which prompts were hidden.
            (covered, marked, marked)
            for covered in (False, True)
            for marked in ((), ("positive",), ("negative",), fields)
        ]
        # Older photos do not say either, so both prompts are hidden.
        cases += [(False, None, fields), (True, None, fields)]
        for covered, marked, hide in cases:
            with self.subTest(covered=covered, marked=marked):
                source = self.source("source.png", ref=("12", 0, 1))
                if covered:
                    source["has_media_spoiler"] = True
                if marked is not None:
                    source["reply_markup"]["inline_keyboard"].append(
                        [bot.cover_button(str, covered, 7, frozenset(marked))]
                    )
                self.button(source, "tune:12:0:1")
                panel = self.panels[-1]["message_id"]
                draft = list(self.groups[self.chat].tuning.drafts.values())[-1]
                expected = [
                    draft.source.values[field] for field in fields if field in hide
                ]
                self.assertEqual(self.shown(panel)[1], expected)
                self.press(panel, "menu:source")
                self.assertEqual(self.shown(panel)[1], expected)
                self.press(panel, "menu:source:positive")
                shown = [draft.source.values["positive"]] if "positive" in hide else []
                self.assertEqual(self.shown(panel)[1], shown)
                self.press(panel, "menu:source")
                self.press(panel, "menu:main")

                self.enter(panel, "positive", long, entities=mark)
                visible, hidden = self.shown(panel)
                self.assertEqual(hidden[0], bot.tidy_prompt(long)[:100] + "…")
                self.assertNotIn("red hat", visible)
                self.press(panel, "menu:positive")
                pages = []
                while True:
                    visible, hidden = self.shown(panel)
                    self.assertNotIn("red hat", visible)
                    pages += hidden
                    current = f"page:{len(pages)}"
                    if not any(
                        entry.get("callback_data", "").endswith(current)
                        for row in self.messages[panel]["reply_markup"][
                            "inline_keyboard"
                        ]
                        for entry in row
                    ):
                        break
                    self.press(panel, current)
                self.assertGreater(len(pages), 1)
                self.assertEqual("".join(pages), bot.tidy_prompt(long))

                # A failed update shows the same panel again under a notice.
                self.press(panel, "menu:main")
                self.enter(panel, "negative", "blue shoe", entities=mark)
                self.edit_errors = [(403, False)]
                self.press(panel, "menu:seed")
                self.assertEqual(self.edit_errors, [])
                visible, hidden = self.shown(panel)
                self.assertIn(self.groups[self.chat].tr("tune_panel_retry"), visible)
                self.assertEqual(hidden[1], "blue shoe")
                self.assertNotIn("red hat", visible)

                for field, text in (("positive", "cat"), ("negative", "dog")):
                    self.enter(panel, field, text, entities=[])
                visible, hidden = self.shown(panel)
                self.assertEqual(hidden, [])
                self.assertIn("cat", visible)
                self.enter(panel, "positive", "-", entities=mark)
                self.assertEqual(self.shown(panel)[1], [])
                self.press(panel, "menu:source")
                self.assertEqual(self.shown(panel)[1], expected)
                self.press(panel, "menu:main")
                self.press(panel, "cancel")

    def test_failed_panel_update_keeps_the_previous_spoiler_choice(self):
        self.write_png("blank.png", None)
        entities = [{"type": "spoiler", "offset": 0, "length": 3}]
        for first, second in ((entities, []), ([], entities)):
            with self.subTest(first=bool(first)):
                self.reply(self.source("blank.png", native=False), "/tune@TestBot")
                panel_id = self.panels[-1]["message_id"]
                self.press(panel_id, "defaults")
                self.enter(panel_id, "negative", "-")
                self.enter(panel_id, "positive", "cat", entities=first)
                self.press(panel_id, "menu:positive")
                self.press(panel_id, "ask:positive")
                prompt = self.deliveries[-1]
                self.edit_errors = [(403, False)]
                self.reply(prompt, "dog", entities=second)
                self.assertEqual(self.edit_errors, [])
                (draft,) = self.groups[self.chat].tuning.drafts.values()
                self.assertEqual(draft.values["positive"], "cat")
                self.press(panel_id, "menu:main")
                self.jobs.reset_mock()
                self.press(panel_id, "submit")
                self.jobs.assert_called_once()
                self.assertIs(self.jobs.call_args.kwargs["spoiler"], bool(first))

    def test_tuning_applies_shared_prompts_without_showing_them(self):
        group = self.groups[self.chat]
        group.shared_prompts = bot.SharedPrompts(self.root / "shared.local.json")
        group.shared_prompts.save_forced_prompts(
            {"positive": "bot-force", "negative": "bot-negative"}
        )
        self.write_png("blank.png", None)
        self.reply(self.source("blank.png", native=False), "/tune@TestBot")
        panel_id = self.panels[-1]["message_id"]
        self.press(panel_id, "defaults")
        self.enter(panel_id, "positive", "new cat, bot-force")
        self.assertIn("new cat, bot-force", self.messages[panel_id]["text"])
        self.enter(panel_id, "positive", "new cat")
        self.enter(panel_id, "negative", "-")
        self.assertNotIn("bot-", self.messages[panel_id]["text"])
        self.press(panel_id, "submit")
        workflow = self.jobs.call_args.args[2]
        for side, text in (
            ("positive", "bot-force, current-force, new cat"),
            ("negative", "bot-negative, current-negative"),
        ):
            prompt = bot.prompt_node(workflow, side)
            self.assertEqual(bot.get_widget(prompt, "text"), text)

    def test_rerender_does_not_promote_legacy_positive(self):
        group = self.groups[self.chat]
        for marker in ({}, {bot.BASE_PROMPT: "legacy base"}):
            original = graph()
            original["5"]["_meta"] = marker
            self.write_png("old.png", original, proven=False)
            group.handle_image("again", self.source("old.png"), self.root / "old.png")
            rerender = self.jobs.call_args.args[2]
            self.assertNotIn(bot.TUNE_PROMPT, rerender["5"]["_meta"])
            self.write_png("rerender.png", rerender, proven=False)
            self.button(self.source("rerender.png"), "tune:")
            panel = self.panels[-1]["text"]
            self.assertIn(group.tr("tune_prompt_unknown"), panel)
            for unsafe in ("old-force", "current-force", "legacy base"):
                self.assertNotIn(unsafe, panel)

    def test_filter_checks_positive_and_freezes_group_rules_before_uploading_batch(
        self,
    ):
        group = self.groups[self.chat]
        other = self.groups[self.other_chat]
        group.save_generation_settings(
            content_filter_enabled=True,
            content_filter_terms=["blocked subject"],
            tag_threshold=0.55,
        )
        group.forced_prompts = {"negative": "blocked subject"}
        tag_workflow = self.root / "tag-workflow.json"
        tag_workflow.touch()

        def generate(text, *, chat=self.chat):
            message = self.message(chat, self.topic, 301, self.alice)
            self.update(message={**message, "text": text})

        with patch.object(bot, "TAG_WORKFLOW", tag_workflow):
            generate("(BLOCKED_subject:1.2)")
            self.jobs.assert_not_called()
            self.assertEqual(
                self.deliveries[-1]["text"], group.tr("filter_prompt_blocked")
            )
            group.forced_prompts["positive"] = "blocked subject"
            generate("unrelated")
            self.jobs.assert_not_called()
            del group.forced_prompts["positive"]
            shared = bot.SharedPrompts(self.root / "shared.local.json")
            shared.save_forced_prompts({"positive": "blocked subject"})
            group.shared_prompts = shared
            generate("unrelated")
            self.jobs.assert_not_called()
            shared.save_forced_prompts({"negative": "blocked subject"})
            generate("approved")
            reply, job, workflow = self.jobs.call_args.args
            group.save_generation_settings(
                content_filter_terms=["other term"], tag_threshold=0.9
            )
            generate("blocked subject", chat=self.other_chat)
            self.assertEqual(self.jobs.call_args.args[1], other.render_and_reply)

        paths = []
        for index in range(2):
            path = self.root / f"image-{index}.png"
            path.touch()
            output = next(
                str(node["id"])
                for node in workflow["nodes"]
                if node["type"] == "SaveImage"
            )
            paths.append((path, (output, index, 2)))
        for responses, notice in (
            (["fine", "blocked_subject"], "filter_image_blocked"),
            (["fine", OSError("tagging failed")], "filter_unavailable"),
            (["fine", ""], None),
        ):
            with self.subTest(notice=notice):
                progress = Mock(cover=bot.JobState(False))
                with (
                    patch.object(bot, "render", return_value=paths),
                    patch.object(bot, "tag_image", side_effect=responses) as tag,
                    patch.object(bot, "send_photo") as upload,
                ):

                    def send(*args, **kwargs):
                        self.assertEqual(tag.call_count, 2)
                        return {"message_id": 1}, False

                    upload.side_effect = send
                    job(reply, workflow, progress)
                self.assertEqual(
                    [call.args[1] for call in tag.call_args_list], [0.55, 0.55]
                )
                if notice:
                    upload.assert_not_called()
                    progress.show.assert_called_with(group.tr(notice), final=True)
                else:
                    self.assertEqual(upload.call_count, 2)
                    for call in upload.call_args_list:
                        destination = call.args[1]
                        self.assertEqual(destination["chat_id"], self.chat)
                        self.assertEqual(destination["message_thread_id"], self.topic)
                        self.assertEqual(
                            destination["reply_parameters"]["message_id"], 301
                        )

    def test_filter_checks_the_prompt_that_is_sent(self):
        group = self.groups[self.chat]
        group.forced_prompts = {}
        group.save_generation_settings(
            content_filter_terms=["sunflower"], content_filter_output_enabled=False
        )

        def generate(text):
            self.jobs.reset_mock()
            message = self.message(self.chat, self.topic, 301, self.alice)
            self.update(message={**message, "text": text})
            if not self.jobs.called:
                return self.deliveries[-1]["text"], None
            workflow = self.jobs.call_args.args[2]
            return None, workflow

        def widget(workflow):
            return bot.get_widget(bot.prompt_node(workflow, "positive"), "text")

        blocked = group.tr("filter_prompt_blocked")
        unavailable = group.tr("filter_unavailable")
        for text, first, last in (
            ("sunflower", blocked, blocked),
            ("sun{flower}, cat", blocked, blocked),
            ("sun/* x */flower, cat", blocked, blocked),
            ("{cat|{hat|sun}flower}", "cat", blocked),
            ("{sunflower|cat}, hat", blocked, "cat, hat"),
            ("cat // sunflower", "cat ", "cat "),
            ("(cat:1.2), \\(big\\), a | b", "(cat:1.2), \\(big\\), a | b", None),
            ("\\{cat\\|hat\\}", "{cat|hat}", None),
            ("{" * 2000 + "cat", unavailable, None),
        ):
            for pick, expected in ((0, first), (-1, last or first)):
                with (
                    self.subTest(text=text[:30], pick=pick),
                    patch("random.choice", lambda options: options[pick]),
                ):
                    group.save_generation_settings(content_filter_enabled=True)
                    notice, workflow = generate(text)
                    if expected in (blocked, unavailable):
                        self.assertEqual(notice, expected)
                        continue
                    sent = widget(workflow)
                    # Conversion gives the checked text, whichever option it picks.
                    for other in (0, -1):
                        with patch("random.choice", lambda options: options[other]):
                            self.assertEqual(process_dynamic_prompt(sent), expected)
                    for sampler in (None, bot.hires_node(workflow, bot.HIRES_SAMPLER)):
                        node = bot.prompt_node(workflow, "positive", sampler)
                        self.assertEqual(bot.get_widget(node, "text"), sent)
                    node = str(bot.prompt_node(workflow, "positive")["id"])
                    self.assertEqual(
                        workflow["extra"][bot.TUNE_PROMPT][node], text.lower()
                    )
                    group.save_generation_settings(content_filter_enabled=False)
                    _, workflow = generate(text)
                    self.assertEqual(widget(workflow), text.lower())

    def test_filter_leaves_the_rest_of_a_custom_workflow_to_the_host(self):
        group = self.groups[self.chat]
        group.forced_prompts = {}
        group.save_generation_settings(
            content_filter_terms=["blocked"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )
        other = {
            "50": node("ImageAdapter", model=["4", 0], image=["51", 0]),
            "51": node("VAEDecode", samples=["52", 0]),
            "52": node("KSampler", positive=["53", 0], negative=["7", 0]),
            "53": node("CLIPTextEncode", text="blocked by the host"),
            "54": node("ThirdParty", text="blocked"),
        }
        workflow = {**graph(), **other}
        workflow["6"]["inputs"]["model"] = ["50", 0]
        group.prepare_render(workflow)
        workflow["5"]["inputs"]["text"] = "blocked"
        with self.assertRaisesRegex(bot.ComfyError, "filter_prompt_blocked"):
            group.prepare_render(workflow)

        for route in ("known", "third party"):
            for text, error in (("cat", None), ("blocked", "filter_prompt_blocked")):
                with self.subTest(route=route, text=text):
                    canvas = bot.load_workflow()
                    canvas["nodes"].append(
                        {
                            "id": 500,
                            "type": "ThirdParty",
                            "inputs": [],
                            "widgets_values": ["blocked"],
                        }
                    )
                    if route == "third party":
                        bot.find_node(canvas, "ImageScale")["type"] = "ThirdParty"
                    prompt = bot.prompt_node(canvas, "positive")
                    bot.set_widget(prompt, "text", text)
                    if error is None:
                        group.prepare_render(canvas)
                    else:
                        with self.assertRaisesRegex(bot.ComfyError, error):
                            group.prepare_render(canvas)

    def test_filter_finds_the_main_prompt_of_an_image(self):
        group = self.groups[self.chat]
        group.forced_prompts = {}
        group.save_generation_settings(
            content_filter_terms=["blocked"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )
        hires = {
            str(bot.HIRES_SAMPLER): node(
                "KSampler", positive=["205", 0], negative=["7", 0]
            ),
            "205": node("CLIPTextEncode", text="host"),
        }
        for user, host, error in (
            ("cat", "blocked", None),
            ("blocked", "host", "filter_prompt_blocked"),
        ):
            for hires_first in (False, True):
                with self.subTest(user=user, hires_first=hires_first):
                    main, stage = graph(), json.loads(json.dumps(hires))
                    main["5"]["inputs"]["text"] = user
                    stage["205"]["inputs"]["text"] = host
                    order = (stage, main) if hires_first else (main, stage)
                    workflow = {**order[0], **order[1]}
                    if error is None:
                        group.prepare_render(workflow)
                    else:
                        with self.assertRaisesRegex(bot.ComfyError, error):
                            group.prepare_render(workflow)

        # Conversion can put the samplers of a subgraph before the main one.
        for user, host, error in (
            ("cat", "blocked", None),
            ("blocked", "host", "filter_prompt_blocked"),
        ):
            with self.subTest(subgraph=True, user=user):
                main = graph()
                main["5"]["inputs"]["text"] = user
                workflow = {
                    "300:6": node("KSampler", positive=["300:5", 0], negative=["7", 0]),
                    "300:5": node("CLIPTextEncode", text=host),
                    **main,
                }
                if error is None:
                    group.prepare_render(workflow)
                else:
                    with self.assertRaisesRegex(bot.ComfyError, error):
                        group.prepare_render(workflow)

        # The prompts that made the image count, whatever the IDs of its samplers.
        def made_by(sampler, prompt, others=()):
            """Return an image's workflow whose output comes from this sampler."""
            workflow = {
                key: node("KSampler", positive=[f"{key}p", 0], negative=["7", 0])
                for key in others
            }
            workflow.update(
                (f"{key}p", node("CLIPTextEncode", text="unused blocked"))
                for key in others
            )
            main = graph()
            sampler_node, text_node = main.pop("6"), main.pop("5")
            text_node["inputs"]["text"] = prompt
            sampler_node["inputs"]["positive"] = [f"{sampler}p", 0]
            workflow |= main | {sampler: sampler_node, f"{sampler}p": text_node}
            workflow["8"]["inputs"]["samples"] = [sampler, 0]
            return workflow

        for sampler, others in (
            ("300:6", ("6",)),
            ("105", ("300:6",)),
            ("101", ("300:6", "6")),
            ("9:3", ("105",)),
        ):
            with self.subTest(sampler=sampler, others=others):
                group.prepare_render(made_by(sampler, "cat", others))
                with self.assertRaisesRegex(bot.ComfyError, "filter_prompt_blocked"):
                    group.prepare_render(made_by(sampler, "blocked", others))

        # A stage without its own text has nothing for the Bot to check.
        workflow = graph()
        workflow["60"] = node("KSampler", positive=["61", 0], negative=["7", 0])
        workflow["61"] = node("ConditioningZeroOut", conditioning=["5", 0])
        workflow["5"]["inputs"]["text"] = "cat"
        group.prepare_render(workflow)

    def test_filter_checks_text_saved_behind_a_link(self):
        """The CLI sends the saved text if the linked node is bypassed."""
        from comfy_cli.workflow_to_api import convert_ui_to_api

        text_input = {"text": ["STRING", {"dynamicPrompts": True}], "clip": ["CLIP"]}
        schema = {
            "CLIPTextEncode": {
                "name": "CLIPTextEncode",
                "input": {"required": text_input},
                "input_order": {"required": ["text", "clip"]},
                "output": ["CONDITIONING"],
                "output_name": ["CONDITIONING"],
            }
        }
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_terms=["blocked"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )
        for linked in ("hires", "main"):
            for bypassed in (True, False):
                with self.subTest(linked=linked, bypassed=bypassed):
                    canvas = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
                    main = bot.prompt_node(canvas, "positive")
                    hires = json.loads(json.dumps(main))
                    hires["id"] = 205
                    canvas["nodes"].append(hires)
                    next(link for link in canvas["links"] if link[0] == 21)[1] = 205
                    bot.build_workflow(canvas, "cat")
                    group.forced_prompts = {"positive": "block{ed|ed}"}
                    bot.apply_group_prompts(canvas, "", group.forced_layers())
                    if linked == "hires":
                        bot.set_widget(main, "text", "cat")
                    target = hires if linked == "hires" else main
                    names = [slot["name"] for slot in target["inputs"]]
                    if "text" not in names:
                        names.append("text")
                        target["inputs"].append({"name": "text", "type": "STRING"})
                    index = names.index("text")
                    target["inputs"][index]["link"] = 900
                    link = [900, 500, 0, target["id"], index, "STRING"]
                    canvas["links"].append(link)
                    canvas["nodes"].append(
                        {
                            "id": 500,
                            "type": "PrimitiveNode",
                            "mode": 4 if bypassed else 0,
                            "inputs": [],
                            "outputs": [
                                {"name": "STRING", "type": "STRING", "links": [900]}
                            ],
                            "properties": {},
                            "widgets_values": ["from the host"],
                        }
                    )
                    api = convert_ui_to_api(json.loads(json.dumps(canvas)), schema)
                    sent = api[str(target["id"])]["inputs"]["text"]
                    self.assertEqual("blocked" in sent, bypassed)
                    # An active node hides the Bot's text, but it is still checked.
                    error = "blocked" if linked == "hires" else "unavailable"
                    with self.assertRaisesRegex(bot.ComfyError, f"filter_.*{error}"):
                        group.prepare_render(canvas)

    def test_filter_accepts_choices_that_complete_a_comment_mark(self):
        from comfy_cli.workflow_to_api import process_dynamic_prompt

        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_terms=["sunflower"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )
        allowed = {
            "red/{blue|}/green": {"red/blue/green", "red//green"},
            "sign {http:/|https:/}/example.com": {
                "sign http://example.com",
                "sign https://example.com",
            },
            "cat {/|/}* dog": {"cat /* dog"},
            "a{/}{/}{/}b": {"a///b"},
        }
        for hires in (False, True):
            for source in ("typed", "forced", "tuned"):
                for text, results in (*allowed.items(), ("{sun|sun}flower/{/}x", None)):
                    with self.subTest(hires=hires, source=source, text=text):
                        canvas = bot.load_workflow()
                        control = bot.hires_node(canvas, bot.HIRES_SWITCH)
                        bot.set_widget(control, "switch", hires)
                        forced = source == "forced"
                        group.forced_prompts = {"positive": text} if forced else {}
                        bot.build_workflow(canvas, "end" if forced else text)
                        if source == "tuned":
                            for node in bot.prompt_nodes(canvas, "positive").values():
                                bot.set_widget(node, "text", text)
                        bot.apply_group_prompts(canvas, "", group.forced_layers())
                        if results is None:
                            with self.assertRaisesRegex(
                                bot.ComfyError, "filter_prompt_blocked"
                            ):
                                group.prepare_render(canvas)
                            continue
                        group.prepare_render(canvas)
                        end = ", end" if forced else ""
                        for node in bot.prompt_nodes(canvas, "positive").values():
                            fixed = bot.get_widget(node, "text")
                            sent = {process_dynamic_prompt(fixed) for _ in range(20)}
                            self.assertEqual(len(sent), 1)
                            self.assertIn(sent.pop(), {r + end for r in results})

    def test_filter_reads_only_bot_text_in_a_separate_hires_prompt(self):
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_terms=["sunflower"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )

        def separate(host_text, switch):
            """Give the hires stage its own prompt, as a host might."""
            canvas = json.loads(bot.WORKFLOW.read_text(encoding="utf-8"))
            prompt = json.loads(json.dumps(bot.prompt_node(canvas, "positive")))
            prompt["id"] = 205
            bot.set_widget(prompt, "text", host_text)
            canvas["nodes"].append(prompt)
            next(link for link in canvas["links"] if link[0] == 21)[1] = 205
            control = bot.hires_node(canvas, bot.HIRES_SWITCH)
            bot.set_widget(control, "switch", switch == "on")
            if switch == "linked":
                slot = next(s for s in control["inputs"] if s["name"] == "switch")
                slot["link"] = 1
            return canvas

        def submit(forced, typed, canvas, *, tuned=False):
            group.forced_prompts = {"positive": forced}
            bot.build_workflow(canvas, typed)
            if tuned:
                stage = bot.hires_node(canvas, bot.HIRES_SAMPLER)
                node = bot.prompt_node(canvas, "positive", stage)
                bot.set_widget(node, "text", typed)
            bot.apply_group_prompts(canvas, "", group.forced_layers())
            group.prepare_render(canvas)
            return [
                bot.get_widget(node, "text")
                for node in bot.prompt_nodes(canvas, "positive").values()
            ]

        # Without forced prompts, the host's text is left alone, even if it cannot
        # be fixed.
        _, hires = submit("", "cat", separate("a/{}/b", "on"))
        self.assertEqual(hires, "a/{}/b")

        host = "blocked sunflower, {a|b}"
        for switch in ("off", "on", "linked"):
            for image_node in ("ImageScale", "ThirdParty"):
                with self.subTest(switch=switch, image_node=image_node):

                    def canvas(text=host):
                        workflow = separate(text, switch)
                        for item in workflow["nodes"]:
                            if item["type"] == "ImageScale" and item["id"] != 103:
                                item["type"] = image_node
                        return workflow

                    for pick in (0, -1):
                        with patch("random.choice", lambda options: options[pick]):
                            main, hires = submit("{rose|lily}", "cat", canvas())
                        flower = ("rose", "lily")[pick]
                        self.assertEqual(main, f"{flower}, cat")
                        letter = ("a", "b")[pick]
                        self.assertEqual(
                            hires, f"{flower}, blocked sunflower, {letter}"
                        )
                    # Each stage picks its own option, so each pick is checked.
                    for forced, typed, tuned in (
                        ("{rose|sunflower}", "cat", False),
                        ("rose", "{cat|sunflower}", True),
                    ):
                        for first, second in ((0, -1), (-1, 0)):
                            picks = iter((first, second, 0, 0, 0))
                            with (
                                patch(
                                    "random.choice",
                                    lambda options: options[next(picks)],
                                ),
                                self.assertRaisesRegex(
                                    bot.ComfyError, "filter_prompt_blocked"
                                ),
                            ):
                                submit(forced, typed, canvas("dog"), tuned=tuned)

    def test_filter_refuses_prompts_the_bot_cannot_determine(self):
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_terms=["blocked"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )

        def linked(workflow):
            slots = bot.prompt_node(workflow, "positive")["inputs"]
            next(slot for slot in slots if slot["name"] == "text")["link"] = 1

        def without(workflow, kind, name):
            for item in workflow["nodes"]:
                if item["type"] == kind:
                    item["inputs"] = [s for s in item["inputs"] if s["name"] != name]

        for name, change, refused in (
            ("linked text", linked, True),
            ("no sampler prompt", lambda w: without(w, "KSampler", "positive"), True),
            ("no encoder inputs", lambda w: w["nodes"].clear(), True),
            ("no image input", lambda w: without(w, "SaveImage", "images"), False),
            ("no decoder input", lambda w: without(w, "VAEDecode", "samples"), False),
        ):
            with self.subTest(name=name):
                canvas = bot.load_workflow()
                change(canvas)
                if refused:
                    with self.assertRaisesRegex(bot.ComfyError, "filter_unavailable"):
                        group.prepare_render(canvas)
                else:
                    group.prepare_render(canvas)
        workflow = graph()
        workflow["5"]["inputs"]["text"] = ["4", 0]
        with self.assertRaisesRegex(bot.ComfyError, "filter_unavailable"):
            group.prepare_render(workflow)

    def test_hires_reports_a_workflow_it_cannot_extend(self):
        group = self.groups[self.chat]
        workflow = graph()
        workflow["52"] = node("KSampler", positive=["5", 0], negative=["7", 0])
        self.write_png("custom.png", workflow)
        with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
            group.handle_image(
                "hires", self.source("custom.png"), self.root / "custom.png"
            )
        self.assertEqual(self.deliveries[-1]["text"], group.tr("workflow_failed"))
        self.jobs.assert_not_called()

    def test_filter_checks_the_tuned_prompt_that_is_sent(self):
        group = self.groups[self.chat]
        group.forced_prompts = {"positive": "{sun|sun}"}
        group.save_generation_settings(
            content_filter_terms=["sunflower"],
            content_filter_enabled=True,
            content_filter_output_enabled=False,
        )
        self.write_png("blank.png", None)
        self.reply(self.source("blank.png", native=False), "/tune@TestBot")
        panel_id = self.panels[-1]["message_id"]
        self.press(panel_id, "defaults")
        self.enter(panel_id, "negative", "-")
        self.enter(panel_id, "positive", "sun{flower}")
        self.press(panel_id, "submit")
        self.jobs.assert_not_called()
        self.enter(panel_id, "positive", "{cat|cat}")
        self.press(panel_id, "submit")
        workflow = self.jobs.call_args.args[2]
        text = bot.get_widget(bot.prompt_node(workflow, "positive"), "text")
        self.assertEqual(text, "sun, cat")

    def test_filter_gates_rerender_hires_and_tune_without_consuming_rejected_draft(
        self,
    ):
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_enabled=True,
            content_filter_terms=["cat"],
            tag_threshold=0.55,
        )
        self.write_png("filter-source.png", graph(count=3))
        source = self.source("filter-source.png")
        tag_workflow = self.root / "tag-workflow.json"
        tag_workflow.touch()
        with (
            patch.object(bot, "TAG_WORKFLOW", tag_workflow),
            patch.object(bot, "HIRES_MODEL", "upscale.pth"),
        ):
            for action in ("again", "again4", "hires"):
                before = len(self.deliveries)
                group.handle_image(action, source, self.root / "filter-source.png")
                self.assertEqual(len(self.deliveries), before + 1)
                self.assertEqual(
                    self.deliveries[-1]["text"], group.tr("filter_prompt_blocked")
                )
            self.button(source, "tune:")
            panel = self.panels[-1]["message_id"]
            self.press(panel, "submit")
            self.jobs.assert_not_called()
            self.enter(panel, "positive", "owl")
            self.press(panel, "submit")
            self.jobs.assert_called_once()
            self.assertEqual(
                self.jobs.call_args.args[0]["message_thread_id"], self.topic
            )

    def test_filter_fails_closed_if_tagger_or_image_route_is_unknown(self):
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_enabled=True,
            content_filter_terms=["blocked"],
            tag_threshold=0.55,
        )
        workflow = graph()
        with self.assertRaisesRegex(bot.ComfyError, "^filter_unavailable$"):
            group.prepare_render(workflow)
        tag_workflow = self.root / "tag-workflow.json"
        tag_workflow.touch()
        with patch.object(bot, "TAG_WORKFLOW", tag_workflow):
            workflow["11"]["class_type"] = "UnknownImageNode"
            with self.assertRaisesRegex(bot.ComfyError, "^filter_unavailable$"):
                group.prepare_render(workflow)
            workflow["11"]["class_type"] = "ImageScale"
            job = group.prepare_render(workflow)
        progress = Mock()
        with (
            patch.object(
                bot, "render", return_value=[(self.root / "unverified.png", None)]
            ),
            patch.object(bot, "send_photo") as upload,
        ):
            job({}, workflow, progress)
        upload.assert_not_called()
        progress.show.assert_called_with(group.tr("filter_unavailable"), final=True)

    def test_filter_only_examines_the_effective_image_switch_branch(self):
        workflow = graph()
        with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
            workflow = bot.add_hires(workflow, self.root / "unused.png")
        workflow["13"] = node("CLIPTextEncode", text="only hires")
        workflow["105"]["inputs"]["positive"] = ["13", 0]
        workflow["108"] = node(
            "ComfySwitchNode", switch=False, on_false=["8", 0], on_true=["107", 0]
        )
        workflow["11"]["inputs"]["image"] = ["108", 0]
        self.assertEqual(
            bot.positive_prompts(workflow)[0], [workflow["5"]["inputs"]["text"]]
        )
        workflow["108"]["inputs"]["switch"] = True
        self.assertIn("only hires", bot.positive_prompts(workflow)[0])

    def test_filter_does_not_upload_partial_or_malformed_wdtagger_history(self):
        group = self.groups[self.chat]
        group.save_generation_settings(
            content_filter_enabled=True,
            content_filter_terms=["blocked"],
            tag_threshold=0.55,
        )
        clean = graph(count=3)
        tag_workflow = self.root / "tag-workflow.json"
        tag_workflow.touch()
        with patch.object(bot, "TAG_WORKFLOW", tag_workflow):
            job = group.prepare_render(clean)
        paths = []
        for index in range(3):
            path = self.root / f"test-{index}.png"
            path.touch()
            paths.append((path, ("12", index, 3)))
        success = {"status_str": "success", "completed": True}
        for name, status, texts, uploads in (
            (
                "failed with partial output",
                {"status_str": "error", "completed": False},
                ["fine"],
                0,
            ),
            (
                "incomplete despite success",
                {"status_str": "success", "completed": False},
                ["fine"],
                0,
            ),
            ("missing completion status", {"status_str": "success"}, ["fine"], 0),
            ("scalar text", success, "blocked", 0),
            ("extra text", success, ["fine", "blocked"], 0),
            ("one empty string", success, [""], 3),
        ):
            with self.subTest(name=name):
                progress = Mock(cover=bot.JobState(False))
                histories = [
                    {"status": success, "outputs": {"3": {"text": ["fine"]}}},
                    {"status": success, "outputs": {"3": {"text": ["fine"]}}},
                    {"status": status, "outputs": {"3": {"text": texts}}},
                ]
                with (
                    patch.object(bot, "render", return_value=paths),
                    patch.object(
                        bot,
                        "run_workflow",
                        side_effect=[{"prompt_id": str(i)} for i in range(3)],
                    ) as run,
                    patch.object(
                        bot,
                        "request_json",
                        side_effect=[
                            {str(i): history} for i, history in enumerate(histories)
                        ],
                    ),
                    patch.object(
                        bot, "send_photo", return_value=({"message_id": 1}, False)
                    ) as upload,
                ):
                    job(
                        {"reply_parameters": {"message_id": self.source_id}},
                        clean,
                        progress,
                    )
                    self.assertEqual(upload.call_count, uploads)
                self.assertEqual(
                    [
                        call.args[0]["1"]["inputs"]["image"]
                        for call in run.call_args_list
                    ],
                    [f"test-{i}.png [output]" for i in range(3)],
                )
                if not uploads:
                    progress.show.assert_called_with(
                        group.tr("filter_unavailable"), final=True
                    )

    def test_old_photo_reply_requires_own_bot_and_same_topic(self):
        self.write_png("source.png", graph())
        for source in (
            self.source("source.png", sender=77),
            self.source("source.png", thread=self.other_topic),
            self.source("source.png", chat=self.other_chat),
        ):
            self.reply(source, "/tune", thread=self.topic)
            self.assertEqual(
                self.deliveries[-1]["text"], self.groups[self.chat].tr("tune_source")
            )
        self.reply(self.source("gone.png", native=False), "/tune")
        self.assertEqual(
            self.deliveries[-1]["text"], self.groups[self.chat].tr("image_missing")
        )

    def test_selected_hires_keeps_source_and_edits_only_active_stage(self):
        original = graph(count=4)
        self.write_png("selected.png", original)
        with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
            hires = bot.add_hires(original, self.root / "selected.png")
        hires["105"]["inputs"]["seed"] = 42
        self.write_png("hires.png", hires)
        self.button(self.source("hires.png", ref=("12", 0, 1)), "tune:12:0:1")
        panel = self.panels[-1]["message_id"]
        self.assertIn("Seed: 42", self.messages[panel]["text"])
        self.assertIn(
            self.groups[self.chat].tr("tune_hires_stage"), self.messages[panel]["text"]
        )
        self.enter(panel, "size", "768 × 1024")
        self.press(panel, "submit")
        workflow = self.jobs.call_args.args[2]
        self.assertEqual(bot.graph_nodes(workflow, "KSampler"), ["105"])
        self.assertEqual(workflow["103"]["inputs"]["width"], 768)
        self.assertEqual(workflow["103"]["inputs"]["height"], 1024)
        selection = workflow[workflow["102"]["inputs"]["image"][0]]
        self.assertEqual(selection["inputs"]["image"], "selected.png [output]")
        (self.root / "selected.png").unlink()
        self.button(self.source("hires.png"), "tune:")
        self.assertEqual(
            self.deliveries[-1]["text"],
            self.groups[self.chat].tr("tune_selected_missing"),
        )
        self.assertEqual(self.jobs.call_count, 1)

    def test_tuned_standard_result_keeps_its_builtin_hires_action_and_parameters(self):
        original = graph()
        original["6"]["inputs"]["scheduler"] = "simple"
        with patch.object(bot, "HIRES_MODEL", "upscale.pth"):
            original = bot.add_hires(original, self.root / "source.png")
        original["108"] = node(
            "ComfySwitchNode", switch=False, on_false=["8", 0], on_true=["107", 0]
        )
        original["11"]["inputs"]["image"] = ["108", 0]
        self.write_png("source.png", original)
        group = self.groups[self.chat]
        group.save_topic_settings(self.topic, {"negative": "topic-negative"})

        with patch.object(bot, "HIRES_MODEL", None):
            self.button(self.source("source.png"), "tune:")
            panel = self.panels[-1]["message_id"]
            self.press(panel, "menu:ckpt_name")
            self.press(panel, "pick:ab123456")
            self.press(panel, "menu:sampler_name")
            self.press(panel, f"pick:{bot.crc32(b'heun'):08x}")
            self.press(panel, "menu:seed")
            self.press(panel, "ask:seed")
            self.reply(self.deliveries[-1], "71")
            for field, value in (
                ("steps", "36"),
                ("cfg", "8.25"),
                ("size", "768×1024"),
                ("positive", "owl"),
                ("negative", "mist"),
            ):
                self.enter(panel, field, value)
            self.press(panel, "submit")

            tuned = self.jobs.call_args.args[2]
            self.assertFalse(tuned["108"]["inputs"]["switch"])
            self.assertEqual(tuned["11"]["inputs"]["image"], ["108", 0])
            self.write_png("tuned.png", tuned, proven=False)
            with patch.object(bot, "upload") as upload:
                bot.send_photo(
                    self.api,
                    {"chat_id": self.chat, "message_thread_id": self.topic},
                    self.root / "tuned.png",
                    group.tr,
                )
            image = self.source("tuned.png")
            image["reply_markup"] = upload.call_args.args[2]()["reply_markup"]
            group.forced_prompts = {
                "positive": "later-force",
                "negative": "later-negative",
            }
            self.button(image, "hires:tuned.png")

        self.assertEqual(self.jobs.call_count, 2)
        reply, _, hires = self.jobs.call_args.args
        self.assertEqual(reply["reply_parameters"]["message_id"], self.source_id)
        self.assertTrue(hires["108"]["inputs"]["switch"])
        self.assertEqual(hires["10"]["inputs"]["batch_size"], 1)
        self.assertEqual(hires["4"]["inputs"]["ckpt_name"], "preferred.safetensors")
        for key, steps in (("6", 36), ("105", 18)):
            sampler = hires[key]["inputs"]
            self.assertEqual(
                (
                    sampler["seed"],
                    sampler["cfg"],
                    sampler["sampler_name"],
                    sampler["steps"],
                ),
                (71, 8.25, "heun", steps),
            )
        self.assertEqual(
            [hires["103"]["inputs"][axis] for axis in ("width", "height")],
            bot.hires_size(768, 1024),
        )
        self.assertEqual(hires["5"]["inputs"]["text"], "later-force, owl")
        self.assertEqual(hires["7"]["inputs"]["text"], "later-negative, mist")
        self.assertEqual(
            group.topic_overrides(self.topic)["negative"], "topic-negative"
        )

    def test_combined_batch_uses_history_index_and_single_output(self):
        left, right = graph(seed=17, count=2), graph(seed=92, count=3)
        for key, entry in right.items():
            for field, value in entry["inputs"].items():
                if isinstance(value, list):
                    entry["inputs"][field] = [str(int(value[0]) + 20), value[1]]
            left[str(int(key) + 20)] = entry
        del left["32"]
        left["55"] = node("ImageBatch", image1=["11", 0], image2=["31", 0])
        left["12"]["inputs"]["images"] = ["55", 0]
        self.write_png("right.png", left)
        image_list = [
            {"filename": name, "subfolder": "", "type": "output"}
            for name in (
                "left1.png",
                "left2.png",
                "right.png",
                "right1.png",
                "right2.png",
            )
        ]
        history = bot.history_result(
            "test",
            {
                "status": {"status_str": "success"},
                "outputs": {"12": {"images": image_list}},
            },
        )
        ref = history["output_refs"][str(self.root / "right.png")]
        self.assertEqual(ref, ("12", 2, 5))
        self.button(self.source("right.png", ref=ref), "tune:12:2:5")
        panel = self.panels[-1]["message_id"]
        self.assertIn("Seed: 92", self.messages[panel]["text"])
        self.press(panel, "submit")
        workflow = self.jobs.call_args.args[2]
        self.assertEqual(bot.graph_nodes(workflow, "SaveImage"), ["12"])
        self.assertEqual(bot.graph_nodes(workflow, "KSampler"), ["26"])
        self.assertEqual(workflow["30"]["inputs"]["batch_size"], 1)
        self.assertNotIn("55", workflow)

    def test_rendered_photo_keyboard_opens_exact_output_with_canvas_provenance(self):
        actual = graph(seed=313)
        plan = bot.build_workflow(bot.load_workflow(), "owl")
        bot.apply_group_prompts(
            plan,
            "soft focus",
            {"positive": ["opaque force"], "negative": []},
            record_base=("positive", "negative"),
        )
        self.assertNotIn(bot.TUNE_PROMPT, bot.load_workflow().get("extra", {}))
        actual["5"]["inputs"]["text"] = "owl, opaque force"
        actual["7"]["inputs"]["text"] = "soft focus"
        positive_id = str(bot.prompt_node(plan, "positive")["id"])
        mapped_base = {
            "5": plan["extra"][bot.TUNE_PROMPT][positive_id],
            "7": "soft focus",
        }
        info = PngImagePlugin.PngInfo()
        info.add_text("prompt", json.dumps(actual))
        info.add_text("workflow", json.dumps({"extra": {bot.TUNE_PROMPT: mapped_base}}))
        path = self.root / "canvas.png"
        Image.new("RGB", (8, 8)).save(path, pnginfo=info)
        with (
            patch.object(bot, "upload") as upload,
            patch.object(bot, "HIRES_MODEL", "scale.pth"),
        ):
            bot.send_photo(
                self.api,
                {"chat_id": self.chat, "message_thread_id": self.topic},
                path,
                self.groups[self.chat].tr,
                ("12", 0, 1),
            )
        args = upload.call_args.args
        self.assertEqual(args[1], "sendPhoto")
        keyboard = args[2]()["reply_markup"]
        self.assertEqual(
            {
                entry["callback_data"].split(":")[0]
                for row in keyboard["inline_keyboard"]
                for entry in row
            },
            {"again", "again4", "hires", "original", "tune", "cover"},
        )
        source = self.source("canvas.png")
        source["reply_markup"] = keyboard
        self.button(source, "tune:12:0:1")
        card = self.panels[-1]["text"]
        for value in ("313", "owl", "soft focus"):
            self.assertIn(value, card)
        self.assertNotIn("opaque force", card)

    def test_retry_after_and_seed_boundaries(self):
        self.write_png("source.png", graph())
        self.fail_send = True
        self.button(self.source("source.png"), "tune:")
        tuning = self.groups[self.chat].tuning
        self.assertEqual(tuning.poll_timeout(), 60)
        self.assertEqual(self.deliveries, [])
        self.now.return_value += 59
        tuning.pump()
        self.assertEqual(self.deliveries, [])
        self.now.return_value += 1
        tuning.pump()
        panel = self.panels[-1]["message_id"]
        self.press(panel, "menu:seed")
        self.press(panel, "ask:seed")
        prompt = self.deliveries[-1]
        for invalid in ("-1", str(MAX_SEED + 1)):
            self.reply(prompt, invalid)
            self.assertIn(str(MAX_SEED), self.deliveries[-1]["text"])
        self.reply(prompt, "0")
        self.press(panel, "submit")
        self.assertEqual(self.jobs.call_args.args[2]["6"]["inputs"]["seed"], 0)

    def test_rate_limited_origin_link_retries_without_creating_another_panel(self):
        self.write_png("source.png", graph())
        self.fail_entry = True
        self.button(self.source("source.png"), "tune:", query_id="limited")
        registry = self.groups[self.chat].topic_sessions
        tuning = self.groups[self.chat].tuning
        self.assertEqual(len(self.panels), 1)
        workspace = self.panels[0]["message_thread_id"]
        self.assertEqual(registry.sessions[workspace].state, "opening")
        self.assertEqual(tuning.poll_timeout(), 60)
        self.button(self.source("source.png"), "tune:", query_id="limited")
        self.now.return_value += 59
        tuning.pump()
        self.assertEqual(len(self.deliveries), 1)
        self.now.return_value += 1
        tuning.pump()
        self.assertEqual(len(self.deliveries), 2)
        self.assertEqual(len(self.panels), 1)
        self.assertEqual(registry.sessions[workspace].state, "waiting")
        self.assertEqual(self.deliveries[-1]["message_thread_id"], self.topic)
        self.assertEqual(self.deleted_topics, [])

    def test_failed_menu_edit_leaves_the_visible_panel_usable(self):
        self.write_png("source.png", graph())
        self.button(self.source("source.png"), "tune:")
        panel = self.panels[-1]
        panel_id = panel["message_id"]
        self.edit_errors = [(502, False)]
        self.press(panel_id, "menu:seed")
        self.assertIn(
            self.groups[self.chat].tr("tune_panel_retry"),
            self.messages[panel_id]["text"],
        )
        self.assertEqual(self.messages[panel_id]["reply_markup"], panel["reply_markup"])
        self.button(panel, ":cancel")
        session = self.groups[self.chat].topic_sessions.sessions[
            panel["message_thread_id"]
        ]
        self.assertEqual(session.state, "closing")
        self.jobs.assert_not_called()

    def test_failed_input_edit_cannot_submit_unconfirmed_values_or_reuse_revision(self):
        self.write_png("source.png", graph())
        self.button(self.source("source.png"), "tune:")
        panel_id = self.panels[-1]["message_id"]
        self.press(panel_id, "ask:steps")
        prompt = self.deliveries[-1]
        original = self.messages[panel_id]
        self.edit_errors = [
            (502, True)
        ]  # the server showed the edit but its response failed
        self.reply(prompt, "41")
        self.assertEqual(self.input_cleanups, [])
        uncertain = self.unconfirmed_panel
        self.assertIn("Steps: 41", uncertain["text"])
        self.assertIn("Steps: 25", self.messages[panel_id]["text"])
        self.assertEqual(
            original["reply_markup"], self.messages[panel_id]["reply_markup"]
        )
        self.button(uncertain, ":submit")
        self.jobs.assert_not_called()
        reply = self.reply(prompt, "42")
        self.assertEqual(
            self.input_cleanups,
            [{"chat_id": self.chat, "message_ids": [prompt["message_id"], reply]}],
        )
        self.assertIn("Steps: 42", self.messages[panel_id]["text"])
        self.button(uncertain, ":submit")
        self.button(original, ":submit")
        self.jobs.assert_not_called()
        visible = self.messages[panel_id]
        self.button(visible, ":submit")
        self.button(visible, ":submit")
        self.assertEqual(self.jobs.call_count, 1)
        self.assertEqual(self.jobs.call_args.args[2]["6"]["inputs"]["steps"], 42)

    def test_input_confirmations_and_cleanup_are_scoped_to_accepted_replies(self):
        self.write_png("source.png", graph())
        group = self.groups[self.chat]
        self.button(self.source("source.png"), "tune:")
        panel = self.panels[-1]["message_id"]
        self.press(panel, "ask:cfg")
        prompt = self.deliveries[-1]
        self.reply(prompt, "6", user=self.bob)
        self.assertEqual(self.input_cleanups, [])
        for field, value in (
            ("cfg", "6"),
            ("cfg", "6"),
            ("positive", "new subject"),
            ("negative", "-"),
        ):
            if self.input_cleanups:
                if field in ("positive", "negative"):
                    self.press(panel, "menu:" + field)
                self.press(panel, "ask:" + field)
                prompt = self.deliveries[-1]
            deliveries = len(self.deliveries)
            reply = self.reply(prompt, value)
            self.assertEqual(len(self.deliveries), deliveries)
            note = group.input_confirmation(
                group.tuning.label(field), "" if value == "-" else value
            )
            self.assertTrue(self.messages[panel]["text"].startswith(note + "\n"))
            self.assertNotIn(
                "new subject", self.messages[panel]["text"].splitlines()[0]
            )
            self.assertEqual(
                self.input_cleanups[-1],
                {"chat_id": self.chat, "message_ids": [prompt["message_id"], reply]},
            )
        self.reply(prompt, "irrelevant")
        self.assertEqual(len(self.input_cleanups), 4)
        self.jobs.assert_not_called()

    def test_exhausted_429_edits_restore_previous_panel_without_submitting_hidden_values(
        self,
    ):
        self.write_png("source.png", graph())
        self.button(self.source("source.png"), "tune:")
        panel_id = self.panels[-1]["message_id"]
        self.press(panel_id, "ask:steps")
        old_panel = self.messages[panel_id]
        self.edit_errors = [(429, False)] * 4
        self.reply(self.deliveries[-1], "41")
        tuning = self.groups[self.chat].tuning
        self.button(old_panel, ":submit")
        self.jobs.assert_not_called()
        for _ in range(4):
            self.now.return_value += 60
            self.clock.return_value += 60
            tuning.pump()
        self.assertEqual(self.edit_errors, [])
        self.assertEqual(tuning.pending_edits, {})
        self.assertEqual(self.input_cleanups, [])
        self.assertEqual(
            self.messages[panel_id]["reply_markup"], old_panel["reply_markup"]
        )
        self.assertIn("Steps: 25", self.messages[panel_id]["text"])
        self.button(old_panel, ":submit")
        self.button(old_panel, ":submit")
        self.assertEqual(self.jobs.call_count, 1)
        self.assertEqual(self.jobs.call_args.args[2]["6"]["inputs"]["steps"], 25)

    def test_source_card_stays_original_and_cleanup_never_targets_photo_or_command(
        self,
    ):
        self.write_png("source.png", graph(seed=19))
        source = self.source("source.png", native=False)
        command = self.reply(source, "/tune@TestBot")
        panel = self.panels[-1]["message_id"]
        workspace = self.panels[-1]["message_thread_id"]
        entry = self.deliveries[-1]
        self.assertNotEqual(workspace, self.topic)
        self.assertEqual(entry["message_thread_id"], self.topic)
        entry_request = next(
            call.args[1]
            for call in reversed(self.requests.call_args_list)
            if call.args[0].endswith("/sendMessage")
        )
        self.assertNotIn("reply_parameters", entry_request)
        source_url = self.messages[panel]["reply_markup"]["inline_keyboard"][0][0][
            "url"
        ]
        self.assertEqual(
            source_url, f"https://t.me/c/101/{self.topic}/{self.source_id}?single"
        )
        self.press(panel, "menu:seed")
        self.press(panel, "ask:seed")
        self.reply(self.deliveries[-1], "81")
        self.assertIn("Seed: 81", self.messages[panel]["text"])
        self.press(panel, "menu:source")
        self.assertIn("Seed: 19", self.messages[panel]["text"])
        self.assertNotIn("81", self.messages[panel]["text"])
        self.assertNotIn("old-force", self.messages[panel]["text"])
        self.press(panel, "menu:source:positive")
        self.assertTrue(self.messages[panel]["text"].endswith("cat"))
        self.press(panel, "menu:source")
        self.press(panel, "menu:main")
        self.press(panel, "submit")
        result = self.jobs.call_args.args
        self.assertEqual(
            result[0],
            {
                "chat_id": self.chat,
                "message_thread_id": self.topic,
                "reply_parameters": {"message_id": self.source_id},
            },
        )
        self.assertEqual(result[2]["6"]["inputs"]["seed"], 81)
        self.assertEqual(
            self.messages[panel]["reply_markup"]["inline_keyboard"][0][0]["url"],
            f"https://t.me/c/101/{self.topic}",
        )
        self.clock.return_value += topic_sessions.RETURN_WINDOW
        self.groups[self.chat].topic_sessions.tick()
        self.assertEqual(self.jobs.call_count, 1)
        self.assertEqual(self.jobs.call_args.args, result)
        self.assertEqual(
            self.deleted_topics,
            [{"chat_id": self.chat, "message_thread_id": workspace}],
        )
        self.assertEqual(
            [item["message_id"] for item in self.deletions], [entry["message_id"]]
        )
        self.assertNotIn(command, [item["message_id"] for item in self.deletions])

    def test_tune_workspaces_share_activity_and_restart_cleanup_but_not_dispatch(self):
        self.write_png("source.png", graph())
        self.button(self.source("source.png"), "tune:")
        mine = self.panels[-1]
        self.button(self.source("source.png"), "tune:", user=self.bob)
        theirs = self.panels[-1]
        group = self.groups[self.chat]
        registry = group.topic_sessions
        a = registry.sessions[mine["message_thread_id"]]
        b = registry.sessions[theirs["message_thread_id"]]
        initial_b = b.deadline
        self.clock.return_value += 180
        self.button(mine, ":menu:seed")
        self.assertEqual(
            a.deadline, self.clock.return_value + topic_sessions.IDLE_WINDOW
        )
        self.assertEqual(b.deadline, initial_b)
        for cmd in ("owl", "/topic_settings", "/tune"):
            self.next_id += 1
            self.update(
                message={
                    **self.message(self.chat, a.workspace, self.next_id, self.alice),
                    "text": cmd,
                }
            )
        self.update(
            message={
                **self.message(self.chat, a.workspace, self.next_id + 1, self.alice),
                "photo": [{"file_id": "photo"}],
            }
        )
        for action in (
            "again:source.png",
            "hires:source.png",
            "tune:",
            f"s:{self.chat:x}:{a.workspace:x}:chat_mode:on:0",
        ):
            forged = {
                **mine,
                "reply_markup": {"inline_keyboard": [[bot.button("Image", action)]]},
                "photo": [{"file_id": "photo"}],
            }
            self.button(forged, action)
        self.jobs.assert_not_called()
        self.assertEqual(group.chat_only_topics, set())
        self.assertEqual(len(self.panels), 2)

        self.clock.return_value = initial_b
        registry.tick()
        self.assertEqual(
            [item["message_thread_id"] for item in self.deleted_topics], [b.workspace]
        )
        self.groups[self.chat] = bot.Bot(self.api, self.chat, None, None, SimpleQueue())
        registry = self.groups[self.chat].topic_sessions
        registry.tick()
        restored = registry.sessions[a.workspace]
        self.assertEqual(restored.state, "closing")
        self.assertEqual(
            self.messages[mine["message_id"]]["reply_markup"]["inline_keyboard"][0][0][
                "url"
            ],
            f"https://t.me/c/101/{self.topic}",
        )
        self.clock.return_value += topic_sessions.RETURN_WINDOW
        registry.tick()
        self.assertEqual(
            [item["message_thread_id"] for item in self.deleted_topics],
            [b.workspace, a.workspace],
        )
        self.assertNotIn(
            self.source_id, [item["message_id"] for item in self.deletions]
        )
        self.jobs.assert_not_called()

    def test_long_prompt_pages_use_one_message_and_preserve_the_full_value(self):
        workflow = graph()
        expected = "畫" * 1800 + "光" * 1800 + "山" * 700
        workflow["5"]["inputs"]["text"] = expected
        self.write_png("long.png", workflow)
        self.button(self.source("long.png"), "tune:")
        panel = self.panels[-1]["message_id"]
        self.press(panel, "menu:positive")
        pieces = [self.messages[panel]["text"].partition("\n\n")[2]]
        for page in (1, 2):
            self.press(panel, f"page:{page}")
            pieces.append(self.messages[panel]["text"].partition("\n\n")[2])
        self.assertEqual("".join(pieces), expected)
        self.assertEqual(len(self.panels), 1)
        self.press(panel, "menu:main")
        self.press(panel, "submit")
        self.assertEqual(
            self.jobs.call_args.args[2]["5"]["inputs"]["text"],
            "current-force, " + expected,
        )


if __name__ == "__main__":
    unittest.main()
