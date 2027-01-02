import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from tests.bot_files import agree_to_sdxl
from tests.fake_telegram import FakeTransport
from tests.patches import patch_comfy_requests, patch_settings_checkpoints
from tests.workflows import filled_example
from app.chat import panels, updates
from app.chat.bot import Bot
from app.chat.bot import topic_input, topic_panel
from app.comfy import state
from app.host.live import width
from app.messaging import telegram_api
from app.translations import LANGUAGES
from app.workflow import canvas as workflow_canvas
from app.workflow import settings as workflow_settings
from app.workflow import workflow_defaults


class TopicSettingsTest(unittest.TestCase):
    first_chat = -101
    second_chat = -102
    topic = 45
    other_topic = 46
    admin = 8
    second_admin = 9
    member = 10
    api = "https://telegram.test/bot"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        agree_to_sdxl(self.root, self.admin)
        stack.enter_context(patch.object(state, "DATA", self.root))
        self.workflow = filled_example(self.root)
        stack.enter_context(patch.object(state, "WORKFLOW", self.workflow))
        stack.enter_context(patch.object(state, "TAG_WORKFLOW", Path("no-tagger.json")))
        stack.enter_context(patch.object(state, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(state, "OUTPUT", self.root))
        stack.enter_context(
            patch.object(
                topic_input, "checkpoints", return_value={"choice": "topic.safetensors"}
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
        for chat_id, label in ((self.first_chat, "a"), (self.second_chat, "b")):
            group = self.groups[chat_id] = self.open_group(chat_id)
            group.initialized = True
            group.rooms = {
                panels.SETTINGS: {"thread": 17},
                panels.NEGATIVE: {"thread": 18},
            }
            group.default_negative = f"default {label}"
            group.forced_prompts = {"negative": f"private {label}"}
            group.save_rooms()
            group.initialize_generation_settings()

    def open_group(self, chat_id):
        return Bot(self.api, chat_id, None, None, SimpleQueue())

    def request(self, url, fields=None, **kwargs):
        if url.endswith("/getChatMember"):
            member = fields["user_id"] in (self.admin, self.second_admin)
            return {"result": {"status": "administrator" if member else "member"}}
        return {"result": {"message_id": 100 + self.requests.call_count}}

    def update(
        self,
        chat_id,
        thread,
        *,
        user=admin,
        text="",
        callback=None,
        keyboard=None,
        prompt=None,
        sender_chat=None,
    ):
        message = {
            "chat": {"id": chat_id, "is_forum": True, "type": "supergroup"},
            "message_id": 7,
            "message_thread_id": thread,
        }
        if user is not None:
            message["from"] = {"id": user}
        if sender_chat is not None:
            message["sender_chat"] = {"id": sender_chat}
        if callback is None:
            message["text"] = text
            if prompt is not None:
                message["reply_to_message"] = {
                    "message_id": prompt,
                    "text": "Edit topic default",
                    "from": {"is_bot": True},
                }
            event = {"message": message}
        else:
            message["reply_markup"] = {
                "inline_keyboard": (
                    [[{"callback_data": callback}]] if keyboard is None else keyboard
                )
            }
            event = {
                "callback_query": {
                    "message": message,
                    "from": {"id": user},
                    "data": callback,
                    "id": "test",
                }
            }
        return updates.handle_update(
            event, self.groups, self.open_group, self.api, "TeleChantBot"
        )

    def click(self, action, *, chat=first_chat, thread=topic, user=admin):
        control, _, value = action.partition(":")
        field = value if control == "inherit" else panels.TOPIC_CONTROLS.get(control)
        if field is not None:
            action += ":" + self.groups[chat].topic_version(thread, field)
        self.update(chat, thread, user=user, callback=f"t:{chat:x}:{thread:x}:{action}")

    def input_prompt(self, field, user):
        self.click(f"ask:{field}", user=user)
        group = self.groups[self.first_chat]
        return next(
            key for key, pending in group.topic_inputs.items() if pending.owner == user
        )

    def press_topic_button(self, chat, thread, fields, action, *, user=admin):
        keyboard = fields["reply_markup"]["inline_keyboard"]
        scoped_action = f"t:{chat:x}:{thread:x}:{action}"
        callback = next(
            data
            for row in keyboard
            for entry in row
            if (data := entry.get("callback_data", "")) == scoped_action
            or data.startswith(scoped_action + ":")
        )
        self.update(chat, thread, user=user, callback=callback, keyboard=keyboard)
        return self.requests.call_args.args[1]

    def test_negative_card_fits_action_rows_in_every_language(self):
        group = self.groups[self.first_chat]
        for language in LANGUAGES:
            with self.subTest(language=language):
                group.language = language
                fields = group.topic_settings_view(self.topic, "negative")
                keyboard = fields["reply_markup"]["inline_keyboard"]
                expected = [1, 1, 1, 1] if language in ("en", "ja") else [1, 2, 1]
                self.assertEqual(list(map(len, keyboard)), expected)
                for row in keyboard:
                    if len(row) > 1:
                        self.assertLessEqual(
                            max(width(entry["text"]) for entry in row), 18
                        )

    def test_negative_card_edits_the_original_panel_and_keeps_admin_controls_versioned(
        self,
    ):
        first = self.groups[self.first_chat]
        chat, thread = first.chat_id, self.topic
        self.update(chat, thread, user=self.member, text="/topic_settings")
        main = self.requests.call_args.args[1]
        self.assertNotIn("default a", str(main))
        self.assertNotIn("copy_text", str(main))
        self.assertNotIn(":ask:negative", str(main))

        inherited = self.press_topic_button(
            chat, thread, main, "menu:negative", user=self.member
        )
        self.assertEqual(self.requests.call_args.args[0], self.api + "/editMessageText")
        self.assertEqual(inherited["message_id"], 7)
        self.assertIn(first.tr("topic_negative_inherited"), inherited["text"])
        self.assertIn("default a", inherited["text"])
        self.assertNotIn("private a", str(inherited))
        returned = self.press_topic_button(
            chat, thread, inherited, "menu:main", user=self.member
        )
        self.assertEqual(returned["message_id"], inherited["message_id"])
        self.assertEqual(returned["text"], main["text"])

        for action in ("ask:negative", "clear:negative"):
            self.press_topic_button(chat, thread, inherited, action, user=self.member)
            self.assertTrue(self.requests.call_args.args[0].endswith("/getChatMember"))
            self.assertEqual(first.topic_overrides(thread), {})

        self.press_topic_button(chat, thread, inherited, "ask:negative")
        prompt = next(iter(first.topic_inputs))
        before = self.requests.call_count
        self.update(chat, thread, text="blur", prompt=prompt)
        edit, cleanup = self.requests.call_args_list[before:][-2:]
        self.assertTrue(edit.args[0].endswith("/editMessageText"))
        self.assertEqual(edit.args[1]["message_id"], inherited["message_id"])
        self.assertIn(first.tr("topic_negative_custom"), edit.args[1]["text"])
        self.assertIn(
            first.input_confirmation(first.topic_field_label("negative"), "blur"),
            edit.args[1]["text"],
        )
        self.assertTrue(cleanup.args[0].endswith("/deleteMessages"))
        self.assertEqual(cleanup.args[1], {"chat_id": chat, "message_ids": [prompt, 7]})

        updated = self.press_topic_button(chat, thread, inherited, "clear:negative")
        self.assertIn(first.tr("topic_settings_changed"), updated["text"])
        self.assertEqual(first.get_default_negative(thread_id=thread), "blur")
        cleared = self.press_topic_button(chat, thread, updated, "clear:negative")
        self.assertIn(first.tr("topic_negative_custom"), cleared["text"])
        self.assertNotIn("copy_text", str(cleared))
        self.assertEqual(first.topic_overrides(thread), {"negative": ""})

        restored = self.press_topic_button(chat, thread, cleared, "inherit:negative")
        self.assertIn(first.tr("topic_negative_inherited"), restored["text"])
        self.assertIn("default a", restored["text"])
        self.assertEqual(first.topic_overrides(thread), {})

    def test_full_negative_callback_uses_real_panel_scope_and_falls_back_to_file(self):
        first, second = self.groups.values()
        first.save_topic_settings(self.topic, {"negative": "甲" * 4096 + "🎨"})
        for length in (257, 4096):
            with self.subTest(length=length):
                negative = "<>&" + "乙" * (length - 3)
                second.save_topic_settings(self.topic, {"negative": negative})
                fields = second.topic_settings_view(self.topic, "negative")
                keyboard = fields["reply_markup"]["inline_keyboard"]
                callback = next(
                    entry["callback_data"]
                    for row in keyboard
                    for entry in row
                    if entry.get("callback_data", "").endswith(":negative:show")
                )
                self.assertNotIn("copy_text", str(keyboard))
                self.update(
                    second.chat_id,
                    self.topic,
                    user=self.member,
                    callback=callback,
                    keyboard=keyboard,
                )
                self.assertEqual(
                    self.requests.call_args.args,
                    (
                        self.api + "/sendMessage",
                        {
                            "chat_id": second.chat_id,
                            "message_thread_id": self.topic,
                            "reply_parameters": {"message_id": 7},
                            "text": negative,
                        },
                    ),
                )

        for chat, thread, markup in (
            (first.chat_id, self.topic, keyboard),
            (second.chat_id, self.other_topic, keyboard),
            (
                second.chat_id,
                self.topic,
                [[{"text": "Native", "copy_text": {"text": "text"}}]],
            ),
        ):
            with self.subTest(chat=chat, thread=thread):
                self.requests.reset_mock()
                self.update(
                    chat, thread, user=self.member, callback=callback, keyboard=markup
                )
                self.requests.assert_called_once()
                self.assertTrue(
                    self.requests.call_args.args[0].endswith("/answerCallbackQuery")
                )

        keyboard = first.topic_settings_view(self.topic, "negative")["reply_markup"][
            "inline_keyboard"
        ]
        callback = next(
            entry["callback_data"]
            for row in keyboard
            for entry in row
            if entry.get("callback_data", "").endswith(":negative:show")
        )
        first.transfers = Mock()
        with patch.object(topic_panel, "upload") as upload:
            self.update(
                first.chat_id,
                self.topic,
                user=self.member,
                callback=callback,
                keyboard=keyboard,
            )
            first.transfers.submit.assert_called_once()
            send, *args = first.transfers.submit.call_args.args
            send(*args)
        upload.assert_called_once_with(
            self.api,
            "sendDocument",
            {
                "chat_id": first.chat_id,
                "message_thread_id": self.topic,
                "reply_parameters": {"message_id": 7},
            },
            "document",
            "negative-prompt.txt",
            ("甲" * 4096 + "🎨").encode("utf-8"),
        )

    def test_overrides_inherit_per_field_and_stay_in_their_chat_and_topic(self):
        first, second = self.groups.values()
        first.save_generation_settings(steps=21, cfg=7.0, size=[512, 512, 1024, 1024])
        second.save_generation_settings(steps=38)
        self.update(first.chat_id, self.topic, user=self.member, text="/topic_settings")
        fields = self.requests.call_args.args[1]
        self.assertNotIn("default a", fields["text"])
        self.assertNotIn("private a", str(fields))
        self.click("model:choice", user=self.member)
        self.assertEqual(first.topic_overrides(self.topic), {})

        self.click("model:choice")
        self.click("sampler:heun")
        self.click("size:768x1152")
        self.click("direct:on")
        for field, value in (("CFG", "8.25"), ("Steps", "29"), ("batch_size", "3")):
            prompt = self.input_prompt(field, self.admin)
            self.update(first.chat_id, self.topic, text=value, prompt=prompt)
        self.click("scale:3", thread=self.other_topic)
        scope = f"t:{first.chat_id:x}:{self.topic:x}:"
        self.update(second.chat_id, self.topic, callback=scope + "inherit:all")
        self.update(first.chat_id, self.other_topic, callback=scope + "inherit:all")

        self.update(first.chat_id, self.topic, text="a cat")
        reply, _, snapshot = self.jobs.call_args.args
        self.assertEqual(
            (reply["chat_id"], reply["message_thread_id"]), (first.chat_id, self.topic)
        )
        self.assertEqual(
            workflow_settings.workflow_size(snapshot), [768, 1152, 1536, 2304]
        )
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(snapshot, "CheckpointLoaderSimple"),
                "ckpt_name",
            ),
            "topic.safetensors",
        )
        sampler = workflow_defaults.find_node(snapshot, "KSampler")
        self.assertEqual(workflow_defaults.get_widget(sampler, "sampler_name"), "heun")
        self.assertEqual(workflow_defaults.get_widget(sampler, "cfg"), 8.25)
        self.assertEqual(workflow_defaults.get_widget(sampler, "steps"), 29)
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(snapshot, "EmptyLatentImage"), "batch_size"
            ),
            3,
        )
        self.assertTrue(
            workflow_defaults.get_widget(
                workflow_canvas.hires_node(snapshot, workflow_canvas.HIRES_SWITCH),
                "switch",
            )
        )
        self.assertEqual(
            workflow_settings.workflow_size(
                first.generation_workflow(self.other_topic)
            ),
            [512, 512, 1536, 1536],
        )
        self.assertEqual(second.topic_overrides(self.topic), {})
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(
                    second.generation_workflow(self.topic), "KSampler"
                ),
                "steps",
            ),
            38,
        )

        self.click("inherit:steps")
        first.save_generation_settings(steps=25)
        self.assertEqual(workflow_defaults.get_widget(sampler, "steps"), 29)
        self.assertEqual(
            workflow_defaults.get_widget(
                workflow_defaults.find_node(
                    first.generation_workflow(self.topic), "KSampler"
                ),
                "steps",
            ),
            25,
        )
        self.update(first.chat_id, self.topic, text="/start")
        first = self.groups[first.chat_id] = self.open_group(first.chat_id)
        self.assertEqual(
            first.topic_overrides(self.topic)["ckpt_name"], "topic.safetensors"
        )
        self.click("inherit:all")
        self.assertEqual(first.topic_overrides(self.topic), {})
        self.assertEqual(first.topic_overrides(self.other_topic), {"scale": 3.0})

    def test_button_versions_reject_same_field_replays_and_keep_independent_changes(
        self,
    ):
        chat_id = self.first_chat

        def callback(page, action):
            group = self.groups[chat_id]
            fields = group.topic_settings_view(self.topic, page)
            prefix = f"t:{chat_id:x}:{self.topic:x}:{action}:"
            return next(
                entry["callback_data"]
                for row in fields["reply_markup"]["inline_keyboard"]
                for entry in row
                if entry["callback_data"].startswith(prefix)
            )

        first = self.groups[chat_id]
        self.click("direct:off")
        scale = callback("scale", "scale:3")
        direct = callback("main", "direct:on")
        self.update(chat_id, self.topic, callback=scale)
        self.update(chat_id, self.topic, user=self.second_admin, callback=direct)
        self.assertEqual(first.topic_overrides(self.topic)["scale"], 3.0)
        self.assertTrue(first.topic_overrides(self.topic)["direct"])
        self.click("direct:off")

        models = {"choice": "a.safetensors", "other": "b.safetensors"}
        with patch_settings_checkpoints(topic_input, return_value=models):
            for page, field, old, new, expected in (
                ("model", "ckpt_name", "model:choice", "model:other", "b.safetensors"),
                ("sampler", "sampler_name", "sampler:heun", "sampler:euler", "euler"),
                ("size", "resolution", "size:768x1152", "size:832x1216", [832, 1216]),
                ("scale", "scale", "scale:3", "scale:4", 4.0),
                ("main", "direct", "direct:on", "direct:off", False),
            ):
                with self.subTest(field=field):
                    old_callback = callback(page, old)
                    self.update(chat_id, self.topic, callback=old_callback)
                    new_callback = callback(page, new)
                    self.update(
                        chat_id,
                        self.topic,
                        user=self.second_admin,
                        callback=new_callback,
                    )
                    reopened = self.groups[chat_id] = self.open_group(chat_id)
                    saved = reopened.rooms_file.read_bytes()
                    self.update(chat_id, self.topic, callback=old_callback)
                    self.assertEqual(
                        reopened.topic_overrides(self.topic)[field], expected
                    )
                    self.assertEqual(reopened.rooms_file.read_bytes(), saved)
                    fields = self.requests.call_args.args[1]
                    self.assertIn(reopened.tr("topic_settings_changed"), fields["text"])
                    self.assertIn("inline_keyboard", fields["reply_markup"])

        old_inherit = callback("inherit", "inherit:scale")
        self.click("inherit:all", user=self.second_admin)
        self.click("scale:3", user=self.second_admin)
        self.update(chat_id, self.topic, callback=old_inherit)
        self.assertEqual(
            self.groups[chat_id].topic_overrides(self.topic), {"scale": 3.0}
        )
