import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

from PIL import Image, PngImagePlugin

from tests.fake_telegram import FakeTransport, ForumMessages
from tests.patches import patch_comfy_requests, patch_settings_checkpoints
from tests.workflows import filled_example
from app.chat import panels, shared_prompts, updates
from app.chat.bot import Bot
from app.chat.bot import messages as bot_messages
from app.chat.bot.rooms import group_rooms_file
from app.comfy import idle as comfy_idle
from app.comfy import models as comfy_models
from app.comfy import state
from app.comfy import tagger as comfy_tagger
from app.messaging import telegram_api
from app.workflow import canvas as workflow_canvas
from app.workflow import prompts as workflow_prompts
from app.workflow import settings as workflow_settings
from app.workflow import workflow_defaults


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
        stack.enter_context(patch.object(comfy_tagger, "start_comfy"))
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.template = self.root / "workflow.json"
        workflow = comfy_models.load_workflow(filled_example(self.root))
        workflow_defaults.set_widget(
            workflow_canvas.prompt_node(workflow, "negative"), "text", "shared baseline"
        )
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

        stack.enter_context(patch.object(state, "WORKFLOW", self.template))
        stack.enter_context(patch.object(state, "TAG_WORKFLOW", self.tagger))
        stack.enter_context(patch.object(state, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(state, "OUTPUT", self.root))
        stack.enter_context(patch.object(state, "INPUT", self.root))
        stack.enter_context(
            patch_settings_checkpoints(
                bot_messages, return_value={"test": "group-a.safetensors"}
            )
        )
        self.requests = stack.enter_context(
            patch_comfy_requests(side_effect=self.request)
        )
        stack.enter_context(
            patch.object(
                telegram_api, "_active_transport", FakeTransport(self.requests)
            )
        )
        self.jobs = stack.enter_context(patch.object(Bot, "queue_job"))
        self.groups = {}
        for chat_id, suffix in ((-101, "a"), (-102, "b")):
            group_rooms_file(chat_id).write_text(
                json.dumps(
                    {
                        "rooms": {
                            panels.NEGATIVE: {"thread": self.negative_topic},
                            panels.SETTINGS: {
                                "thread": self.settings_topic,
                                "messages": [42],
                            },
                            panels.TAGGER: {"thread": self.tagger_topic},
                        },
                        "initialized": True,
                        "forced_prompts": {"negative": f"force {suffix}"},
                    }
                ),
                encoding="utf-8",
            )
            self.groups[chat_id] = self.open_group(chat_id)

    def open_group(self, chat_id):
        return Bot(self.api, chat_id, comfy_idle.IdleTimer(15), None, SimpleQueue())

    def request(self, url, fields, **kwargs):
        if url.endswith("/getChatMember"):
            status = "administrator" if fields["user_id"] == self.admin else "member"
            return {"result": {"status": status}}
        if url.endswith("/createForumTopic"):
            return {"result": {"message_thread_id": 100 + self.requests.call_count}}
        return {"result": {"message_id": 99}}

    def update(
        self,
        chat_id,
        thread,
        *,
        text="",
        callback=None,
        photo=None,
        user=admin,
        message_id=42,
    ):
        message = {
            "chat": {"id": chat_id, "type": "supergroup", "is_forum": True},
            "message_id": message_id,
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
        updates.handle_update(update, self.groups, self.open_group, self.api, "TestBot")

    def use_forum(self):
        forum = ForumMessages(self.request)
        self.requests.side_effect = forum
        for group in self.groups.values():
            group.rooms[panels.STATUS] = {"thread": None}
            group.initialize_generation_settings()
        return forum

    def forum_message(self, forum, chat, thread, text, user=admin):
        message = forum.add(chat, thread, sender=user, text=text)
        updates.handle_update(
            {"message": message}, self.groups, self.open_group, self.api, "TestBot", 9
        )
        return message["message_id"]

    def forum_click(self, message, action, user=admin):
        self.assertIn(
            action,
            [
                button.get("callback_data")
                for row in message["reply_markup"]["inline_keyboard"]
                for button in row
            ],
        )
        updates.handle_update(
            {
                "callback_query": {
                    "id": "click",
                    "from": {"id": user},
                    "message": message,
                    "data": action,
                }
            },
            self.groups,
            self.open_group,
            self.api,
            "TestBot",
            9,
        )

    def test_repeated_setting_messages_replace_only_their_panels(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        chat = group.chat_id
        custom = self.image_topic
        self.forum_message(forum, other.chat_id, custom, "/settings")
        self.forum_message(forum, chat, custom + 1, "/settings")
        settings_photo = forum.add(
            chat, self.settings_topic, photo=[{"file_id": "photo"}], sender=8
        )
        updates.handle_update(
            {"message": settings_photo},
            self.groups,
            self.open_group,
            self.api,
            "TestBot",
            9,
        )
        self.assertIn((chat, settings_photo["message_id"]), forum.deleted)
        picture = forum.add(
            chat,
            self.settings_topic,
            document={"file_id": "image-file", "mime_type": "image/png"},
            sender=8,
        )
        updates.handle_update(
            {"message": picture}, self.groups, self.open_group, self.api, "TestBot", 9
        )
        self.assertIn((chat, picture["message_id"]), forum.deleted)
        refreshed = self.forum_message(forum, chat, self.settings_topic, "refresh")
        self.assertIn((chat, refreshed), forum.deleted)
        untouched = [
            (other.chat_id, other.current_panel(custom, "settings")),
            (chat, group.current_panel(custom + 1, "settings")),
            (chat, self.forum_message(forum, chat, custom, "a drawing of a cat")),
            (chat, forum.add(chat, custom, text="Progress")["message_id"]),
            (chat, forum.add(chat, custom, photo=[{"file_id": "image"}])["message_id"]),
            (
                chat,
                self.forum_message(
                    forum, chat, self.negative_topic, "not authorized", user=10
                ),
            ),
            (chat, self.forum_message(forum, chat, self.tagger_topic, "0.52", user=10)),
            (chat, self.forum_message(forum, chat, custom, "/settings", user=10)),
            (chat, self.forum_message(forum, chat, custom, "/start", user=10)),
        ]
        triggers = []
        general = []
        with patch.object(Bot, "status_view", return_value=("Online", [])):
            for index in range(3):
                general.append(self.forum_message(forum, chat, None, f"Hi {index}"))
                for thread, value in (
                    (custom, "/settings"),
                    (self.settings_topic, "/settings"),
                    (self.negative_topic, f"negative {index}"),
                    (self.tagger_topic, "invalid" if index == 2 else "0.5"),
                    (custom, "/start"),
                ):
                    triggers.append(self.forum_message(forum, chat, thread, value))
            current = group.current_panel(None, "status")
            with patch.object(Bot, "status_view", return_value=("Busy", [])):
                group.refresh_status()
            self.assertEqual(forum.messages[chat, current]["text"], "Busy")
        self.assertEqual(forum.ids(chat, None), {*general, current})
        self.assertTrue(all((chat, trigger) in forum.deleted for trigger in triggers))
        for thread, kinds in (
            (custom, ("settings", "started")),
            (self.settings_topic, ("settings",)),
            (self.negative_topic, ("negative",)),
            (self.tagger_topic, ("threshold",)),
        ):
            current = {group.current_panel(thread, kind) for kind in kinds}
            remaining = {key[1] for key in untouched if key[0] == chat}
            self.assertEqual(forum.ids(chat, thread) - remaining, current)
            self.assertTrue(
                all(
                    "reply_parameters" not in forum.messages[chat, mid]
                    for mid in current
                )
            )
        self.assertTrue(
            all(key in forum.messages and key not in forum.deleted for key in untouched)
        )

    def test_delete_denied_removes_buttons_and_stale_callbacks_are_ignored(self):
        forum = self.use_forum()
        group = self.groups[-101]
        chat, thread = group.chat_id, self.tagger_topic
        self.forum_message(forum, chat, thread, "0.5")
        old = forum.messages[chat, group.current_panel(thread, "threshold")].copy()
        key = chat, old["message_id"]
        forum.refuse.update({key, (chat, forum.next_id + 1)})
        trigger = self.forum_message(forum, chat, thread, "0.6")
        self.assertIn((chat, trigger), forum.messages)
        self.assertEqual(forum.messages[key]["reply_markup"], {"inline_keyboard": []})
        self.forum_click(old, "threshold:0.7")
        self.assertEqual(group.tagging_threshold(), 0.6)

        latest = forum.messages[chat, group.current_panel(thread, "threshold")].copy()
        key = chat, latest["message_id"]
        forum.refuse.add(key)
        forum.refuse_markup.add(key)
        self.forum_message(forum, chat, thread, "0.55")
        self.assertEqual(forum.messages[key]["reply_markup"], latest["reply_markup"])
        self.forum_click(latest, "threshold:0.7")
        self.assertEqual(group.tagging_threshold(), 0.55)

        self.assertFalse(group.pending_discards)
        retry_id = group.current_panel(thread, "threshold")
        api_request = forum.__call__

        def limited(url, fields=None, **kwargs):
            if url.endswith("/deleteMessage"):
                raise HTTPError(
                    url,
                    429,
                    "Too Many Requests",
                    {},
                    io.BytesIO(b'{"parameters":{"retry_after":1}}'),
                )
            return api_request(url, fields, **kwargs)

        self.requests.side_effect = limited
        delayed = self.forum_message(forum, chat, thread, "0.45")
        self.assertIn(retry_id, group.pending_discards)
        self.assertIn(delayed, group.pending_discards)
        self.assertIn((chat, retry_id), forum.messages)
        group.discard_after = 0
        self.requests.side_effect = forum
        self.forum_message(forum, chat, thread, "0.35")
        self.assertTrue({(chat, retry_id), (chat, delayed)} <= forum.deleted)
        self.assertFalse(group.pending_discards)
        self.assertIn(key, forum.messages)

        settings = self.settings_topic
        forum.refuse.add((chat, forum.next_id + 1))
        help_command = self.forum_message(forum, chat, settings, "/help")
        help_answer = forum.next_id
        self.forum_message(forum, chat, settings, "/settings")
        self.assertIn((chat, help_answer), forum.deleted)
        self.assertIn((chat, help_command), forum.messages)
        forum.refuse.remove((chat, help_command))
        self.forum_message(forum, chat, settings, "/settings")
        self.assertIn((chat, help_command), forum.deleted)

        with patch.object(Bot, "status_view", return_value=("Online", [])):
            self.forum_message(forum, chat, None, "General chat")
            retry_id = group.current_panel(None, "status")
            attempts = []

            def disconnected(url, fields=None, **kwargs):
                if url.endswith(
                    ("/deleteMessage", "/deleteMessages", "/editMessageReplyMarkup")
                ):
                    attempts.append(url)
                    raise TimeoutError()
                return api_request(url, fields, **kwargs)

            self.requests.side_effect = disconnected
            with patch(
                "app.chat.bot.panel_messages.time.monotonic", return_value=100
            ) as clock:
                for _ in range(5):
                    self.forum_message(forum, chat, None, "General chat")
                self.assertEqual(len(attempts), 1)
                self.assertIn(retry_id, group.pending_discards)
                self.requests.side_effect = forum
                clock.return_value = group.discard_after
                self.forum_message(forum, chat, None, "General chat")
            self.assertIn((chat, retry_id), forum.deleted)
            self.assertFalse(group.pending_discards)

    def test_numeric_waits_survive_replacement_by_another_admin(self):
        forum = self.use_forum()
        forum.fallback = lambda url, fields, **kwargs: (
            {"result": {"status": "administrator"}}
            if url.endswith("/getChatMember") and fields["user_id"] == 11
            else self.request(url, fields, **kwargs)
        )
        group = self.groups[-101]
        chat, thread = group.chat_id, self.image_topic
        self.forum_message(forum, chat, thread, "/settings")
        old = group.current_panel(thread, "settings")
        self.forum_click(forum.messages[chat, old], "ask:Steps")
        prompt = next(iter(forum.ids(chat, self.settings_topic)))
        self.forum_message(forum, chat, thread, "/settings", user=11)
        latest = group.current_panel(thread, "settings")
        self.assertNotEqual(old, latest)
        self.assertIn((chat, prompt), forum.messages)
        self.forum_click(forum.messages[chat, latest], "ask:CFG", user=11)
        other_prompt = group.asking[11][2]
        before = group.generation_settings.copy()

        def answer(prompt_id, value):
            reply = forum.add(
                chat,
                self.settings_topic,
                sender=self.admin,
                text=value,
                reply_to_message=forum.messages[chat, prompt_id].copy(),
            )
            updates.handle_update(
                {"message": reply}, self.groups, self.open_group, self.api, "TestBot", 9
            )
            return reply["message_id"]

        answer(other_prompt, "7")
        self.assertEqual(group.generation_settings, before)
        self.assertEqual(group.asking[self.admin][2], prompt)
        submitted = answer(prompt, "37")
        self.assertEqual(group.asking[11][2], other_prompt)
        self.assertIn((chat, other_prompt), forum.messages)
        self.forum_message(forum, chat, thread, "/settings", user=11)
        latest = group.current_panel(thread, "settings")
        self.assertEqual(group.generation_settings["steps"], 37)
        settings_panel = group.current_panel(self.settings_topic, "settings")
        self.assertIn("37", forum.messages[chat, settings_panel]["text"])
        self.assertTrue(
            any(
                "37" in button["text"]
                for row in forum.messages[chat, latest]["reply_markup"][
                    "inline_keyboard"
                ]
                for button in row
                if button["callback_data"] == "ask:Steps"
            )
        )
        self.assertNotIn((chat, submitted), forum.messages)
        self.assertNotIn((chat, prompt), forum.messages)

        self.forum_click(forum.messages[chat, latest], "ask:Steps")
        prompt = group.asking[self.admin][2]
        forum.refuse.add((chat, forum.next_id + 1))
        submitted = self.forum_message(forum, chat, self.settings_topic, "38")
        self.assertIn((chat, submitted), forum.messages)
        self.assertIn((chat, prompt), forum.deleted)
        self.assertEqual(group.generation_settings["steps"], 38)

        for cancel in ("spoiler:on", "/settings"):
            latest = group.current_panel(thread, "settings")
            self.forum_click(forum.messages[chat, latest], "ask:Steps")
            prompt = group.asking[self.admin][2]
            if cancel.startswith("/"):
                self.forum_message(forum, chat, thread, cancel)
            else:
                self.forum_click(forum.messages[chat, latest], cancel)
            self.assertNotIn(self.admin, group.asking)
            self.assertIn((chat, prompt), forum.deleted)
        latest = group.current_panel(thread, "settings")
        self.forum_click(forum.messages[chat, latest], "ask:Steps")
        prompt = group.asking[self.admin][2]
        self.forum_message(forum, chat, self.settings_topic, "/settings", user=11)
        self.assertIn((chat, prompt), forum.messages)
        self.assertIn(prompt, group.rooms[panels.SETTINGS]["messages"])
        self.groups[chat] = self.open_group(chat)
        self.forum_message(forum, chat, self.settings_topic, "/settings")
        self.assertIn((chat, prompt), forum.deleted)

    def test_panel_records_restart_and_save_or_send_failure(self):
        forum = self.use_forum()
        group = self.groups[-101]
        chat, thread = group.chat_id, self.image_topic
        self.forum_message(forum, chat, thread, "/settings")
        old = group.current_panel(thread, "settings")
        restarted = self.groups[chat] = self.open_group(chat)
        self.forum_message(forum, chat, thread, "/settings")
        current = restarted.current_panel(thread, "settings")
        self.assertNotEqual(current, old)
        self.assertEqual(forum.ids(chat, thread), {current})
        forum.fail_send = True
        with self.assertLogs(level="WARNING"):
            failed_command = self.forum_message(forum, chat, thread, "/settings")
        forum.fail_send = False
        self.assertEqual(forum.ids(chat, thread), {current, failed_command})
        self.forum_click(forum.messages[chat, current], "spoiler:on")
        self.assertTrue(restarted.generation_settings["spoiler"])
        with patch.object(Bot, "save_rooms", side_effect=OSError):
            with self.assertLogs(level="WARNING"):
                negative = self.forum_message(
                    forum, chat, self.negative_topic, "unsaved negative"
                )
        self.assertIn((chat, negative), forum.messages)
        with patch.object(Bot, "save_generation_settings", return_value=False):
            threshold_input = self.forum_message(forum, chat, self.tagger_topic, "0.59")
        self.assertIn((chat, threshold_input), forum.messages)

        save = restarted.save_rooms

        def fail_panel_record(*args, **kwargs):
            if not kwargs:
                raise PermissionError()
            return save(*args, **kwargs)

        with patch.object(restarted, "save_rooms", side_effect=fail_panel_record):
            with self.assertLogs(level="WARNING") as warnings:
                self.forum_message(forum, chat, self.tagger_topic, "0.58")
        self.assertEqual(len(warnings.records), 1)
        self.assertEqual(self.open_group(chat).tagging_threshold(), 0.58)
        threshold = restarted.current_panel(self.tagger_topic, "threshold")
        self.assertIn("0.58", forum.messages[chat, threshold]["text"])

        def missing_topic(*args, **kwargs):
            raise HTTPError(
                self.api,
                400,
                "Bad Request",
                {},
                io.BytesIO(b'{"description":"Bad Request: message thread not found"}'),
            )

        with patch.object(forum, "add", side_effect=missing_topic):
            with self.assertLogs(level="WARNING"):
                restarted.show_settings(
                    message=forum.messages[chat, current],
                )
        self.assertIsNone(restarted.current_panel(thread, "settings"))
        self.assertEqual(
            restarted.current_panel(self.tagger_topic, "threshold"), threshold
        )
        saved = json.loads(restarted.rooms_file.read_bytes())
        saved["panel_messages"].extend(
            [[thread, "settings", "invalid"], [thread, "threshold", [True]], {}]
        )
        restarted.rooms_file.write_text(json.dumps(saved))
        self.assertEqual(self.open_group(chat).panel_messages, restarted.panel_messages)

    def test_photo_in_tagger_topic_explains_missing_tagger_setup(self):
        self.tagger.unlink()
        self.requests.reset_mock()

        self.update(-101, self.tagger_topic, photo="fixture-photo")

        replies = [
            call.args[1]
            for call in self.requests.call_args_list
            if call.args[0].endswith("/sendMessage")
        ]
        self.assertEqual(
            [reply["text"] for reply in replies],
            [
                "Image tagging is not set up. Run bot.py --install --tagger on the host, "
                "or add your own tagger.local.json."
            ],
        )
        self.assertEqual(replies[0]["message_thread_id"], self.tagger_topic)
        self.jobs.assert_not_called()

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
        graph["5"]["_meta"] = {workflow_canvas.BASE_PROMPT: "landscape"}
        graph["7"]["_meta"] = {workflow_canvas.BASE_PROMPT: "stale default"}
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
                    workflow_defaults.find_node(workflow, "KSampler"),
                    workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SAMPLER),
                ):
                    prompt = workflow_canvas.prompt_node(workflow, "negative", sampler)
                    self.assertEqual(
                        workflow_defaults.get_widget(prompt, "text"), expected
                    )
                    positive = workflow_canvas.prompt_node(
                        workflow, "positive", sampler
                    )
                    self.assertEqual(
                        workflow_defaults.get_widget(positive, "text"),
                        f"positive {suffix}, a cat",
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
        shared = shared_prompts.SharedPrompts(self.root / "forced-prompts.local.json")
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
        graph["5"]["_meta"] = {workflow_canvas.BASE_PROMPT: "landscape"}
        graph["7"]["_meta"] = {workflow_canvas.BASE_PROMPT: "stale default"}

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
                hires = workflow_canvas.hires_node(
                    workflow, workflow_canvas.HIRES_SAMPLER
                )
                self.assertIsNotNone(hires)
                for sampler in (
                    workflow_defaults.find_node(workflow, "KSampler"),
                    hires,
                ):
                    for side, text in (
                        ("positive", f"{positive}a cat"),
                        ("negative", f"{negative}{baseline}"),
                    ):
                        prompt = workflow_canvas.prompt_node(workflow, side, sampler)
                        self.assertEqual(
                            workflow_defaults.get_widget(prompt, "text"), text
                        )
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
        canvas = comfy_models.load_workflow(self.template)
        nodes = {item["id"]: item for item in canvas["nodes"]}
        for source, copy, link in ((5, 205, 21), (7, 207, 22)):
            canvas["nodes"].append(
                {**json.loads(json.dumps(nodes[source])), "id": copy}
            )
            next(item for item in canvas["links"] if item[0] == link)[1] = copy
            text = "sharp cat" if source == 5 else "old hires"
            workflow_defaults.set_widget(canvas["nodes"][-1], "text", text)
        workflow_defaults.set_widget(nodes[5], "text", "cat")
        forced = {"positive": ["bot", "group"], "negative": ["NSFW", ""]}
        for workflow in (graph, canvas):
            workflow_prompts.apply_group_prompts(workflow, "blurry", forced)
        positive = {"5": "bot, group, cat", "13": "bot, group, sharp cat"}
        for key, text in {
            **positive,
            "7": "NSFW, blurry",
            "17": "NSFW, blurry",
        }.items():
            self.assertEqual(graph[key]["inputs"]["text"], text)
        for sampler, text in (
            (workflow_defaults.find_node(canvas, "KSampler"), positive["5"]),
            (
                workflow_canvas.hires_node(canvas, workflow_canvas.HIRES_SAMPLER),
                positive["13"],
            ),
        ):
            for side, expected in (("positive", text), ("negative", "NSFW, blurry")):
                prompt = workflow_canvas.prompt_node(canvas, side, sampler)
                self.assertEqual(workflow_defaults.get_widget(prompt, "text"), expected)

    def test_repeated_terms_are_sent_once_and_return_when_layers_are_cleared(self):
        shared = shared_prompts.SharedPrompts(self.root / "forced-prompts.local.json")
        group = self.groups[-101]
        group.shared_prompts = shared
        group.default_negative = "blurry, nsfw, (nsfw:1.2), hat, hat"
        group.forced_prompts = {"positive": "best, sharp", "negative": "Nsfw, blurry"}
        shared.save_forced_prompts({"positive": "Best"})
        typed = "sharp, cat, (best, cat), BEST, cat"
        self.update(-101, self.image_topic, text=typed)
        workflow = self.jobs.call_args.args[2]
        text = {
            side: workflow_defaults.get_widget(
                workflow_canvas.prompt_node(workflow, side), "text"
            )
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
                "inputs": {"text": workflow_defaults.get_widget(node, "text")},
            }
            for node in (
                workflow_canvas.prompt_node(workflow, "positive"),
                workflow_canvas.prompt_node(workflow, "negative"),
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
            self.update(
                first.chat_id,
                self.settings_topic,
                callback=f"ask:{name}",
                message_id=first.current_panel(self.settings_topic, "settings", 42),
            )
            self.update(first.chat_id, self.settings_topic, text=value)

        self.update(
            first.chat_id,
            self.settings_topic,
            callback="model:missing",
            message_id=first.current_panel(self.settings_topic, "settings", 42),
        )
        _, fields = self.requests.call_args.args
        self.assertEqual(fields["chat_id"], first.chat_id)
        buttons = fields["reply_markup"]["inline_keyboard"]
        self.assertTrue(
            any("✅ group-a" == button["text"] for row in buttons for button in row)
        )

        updated = first.generation_settings.copy()
        first.rooms[panels.SETTINGS]["messages"].clear()
        first.save_rooms()
        saved = first.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.update(
                first.chat_id,
                self.settings_topic,
                callback="sampler:euler",
                message_id=first.current_panel(self.settings_topic, "settings", 42),
            )
        self.assertEqual(first.rooms_file.read_bytes(), saved)
        self.assertEqual(first.generation_settings, updated)
        self.assertEqual(first.rooms[panels.SETTINGS]["messages"], [])
        self.assertIn(
            first.tr("settings_save_failed"), self.requests.call_args.args[1]["text"]
        )
        self.update(
            first.chat_id,
            self.settings_topic,
            callback="scale:3",
            message_id=first.current_panel(self.settings_topic, "settings", 42),
            user=9,
        )
        self.assertEqual(first.generation_settings, updated)

        self.update(first.chat_id, self.image_topic, text="mountains")
        reply, _, workflow = self.jobs.call_args.args
        self.assertEqual(reply["chat_id"], first.chat_id)
        self.assertEqual(reply["message_thread_id"], self.image_topic)
        self.assertEqual(
            workflow_settings.workflow_size(workflow), [768, 1152, 1536, 2304]
        )
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(workflow, "CheckpointLoaderSimple"),
                "ckpt_name",
            ),
            "group-a.safetensors",
        )
        sampler = workflow_defaults.find_node(workflow, "KSampler")
        self.assertEqual(workflow_defaults.get_widget(sampler, "cfg"), 8.5)
        self.assertEqual(workflow_defaults.get_widget(sampler, "steps"), 36)
        self.assertEqual(workflow_defaults.get_widget(sampler, "sampler_name"), "heun")
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(workflow, "EmptyLatentImage"), "batch_size"
            ),
            3,
        )
        self.assertTrue(
            workflow_defaults.get_widget(
                workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SWITCH),
                "switch",
            )
        )
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_canvas.hires_node(workflow, workflow_canvas.HIRES_SAMPLER),
                "steps",
            ),
            18,
        )

        self.update(second.chat_id, self.image_topic, text="mountains")
        _, _, other_workflow = self.jobs.call_args.args
        self.assertEqual(
            workflow_settings.workflow_size(other_workflow), initial["size"]
        )
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(other_workflow, "KSampler"), "steps"
            ),
            initial["steps"],
        )
        self.assertEqual(second.rooms_file.read_bytes(), untouched)
        self.update(
            first.chat_id,
            self.settings_topic,
            callback="lang:settings:ja",
            message_id=first.current_panel(self.settings_topic, "settings", 42),
        )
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
                comfy_tagger, "run_workflow", return_value={"prompt_id": "test"}
            ) as run,
            patch.object(
                comfy_tagger,
                "request_json",
                return_value={
                    "test": {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {"3": {"text": ["tag"]}},
                    }
                },
            ),
        ):
            self.assertEqual(
                comfy_tagger.describe(b"image data", first_request[1], None), "tag"
            )
            self.assertEqual(run.call_args.args[0]["2"]["inputs"]["threshold"], 0.55)
        self.assertEqual(self.tagger.read_bytes(), self.tagger_bytes)
