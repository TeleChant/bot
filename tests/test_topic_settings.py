import json
import tempfile
import unittest
from contextlib import ExitStack
from http.client import IncompleteRead
from pathlib import Path
from queue import SimpleQueue
from threading import Event
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin

import bot
import telegram_api
from tests.fake_telegram import FakeTransport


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
        self.workflow = (
            Path(bot.__file__).with_name("examples") / "text-to-image-hires.json"
        )
        stack.enter_context(patch.object(bot, "WORKFLOW", self.workflow))
        stack.enter_context(patch.object(bot, "TAG_WORKFLOW", None))
        stack.enter_context(patch.object(bot, "ROOMS_FILE", self.root / "rooms.json"))
        stack.enter_context(patch.object(bot, "OUTPUT", self.root))
        stack.enter_context(
            patch.object(
                bot, "checkpoints", return_value={"choice": "topic.safetensors"}
            )
        )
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
        for chat_id, label in ((self.first_chat, "a"), (self.second_chat, "b")):
            group = self.groups[chat_id] = self.open_group(chat_id)
            group.initialized = True
            group.rooms = {bot.SETTINGS: {"thread": 17}, bot.NEGATIVE: {"thread": 18}}
            group.default_negative = f"default {label}"
            group.forced_prompts = {"negative": f"private {label}"}
            group.save_rooms()
            group.initialize_generation_settings()

    def open_group(self, chat_id):
        return bot.Bot(self.api, chat_id, None, None, SimpleQueue())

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
        return bot.handle_update(
            event, self.groups, self.open_group, self.api, "TeleComfyBot"
        )

    def click(self, action, *, chat=first_chat, thread=topic, user=admin):
        control, _, value = action.partition(":")
        field = value if control == "inherit" else bot.TOPIC_CONTROLS.get(control)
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

    def test_group_command_sync_hides_settings_but_keeps_manual_command(self):
        updates = SimpleQueue()
        bot.queue_commands(updates)
        group = self.groups[self.first_chat]
        group.command_updates = updates
        for language in bot.LANGUAGES:
            group.language = language
            group.refresh_commands()
        updates.put(None)
        self.requests.reset_mock()
        bot.run_command_updates(self.api, updates, Event())
        calls = self.requests.call_args_list
        self.assertEqual(len(calls), 1 + len(bot.LANGUAGES))
        for index, call in enumerate(calls):
            url, fields = call.args
            self.assertEqual(url, self.api + "/setMyCommands")
            scope = {"type": "all_group_chats"}
            if index:
                scope = {"type": "chat", "chat_id": self.first_chat}
            self.assertEqual(fields["scope"], scope)
            self.assertEqual(
                [entry["command"] for entry in fields["commands"]],
                ["start", "topic_settings", "help"],
            )

        self.update(self.first_chat, self.topic, text="/settings@TeleComfyBot")
        url, fields = self.requests.call_args.args
        self.assertEqual(url, self.api + "/sendMessage")
        self.assertEqual(fields["message_thread_id"], self.topic)
        self.assertEqual(fields["text"], group.settings_view()[0])
        self.assertIn("inline_keyboard", fields["reply_markup"])

    def test_panel_replacement_deletes_only_the_callers_previous_panel(self):
        def show(chat, thread, user, *, sender_chat=None):
            self.update(
                chat, thread, user=user, text="/topic_settings", sender_chat=sender_chat
            )
            return 100 + self.requests.call_count

        first = show(self.first_chat, self.topic, self.admin)
        show(self.first_chat, self.topic, self.second_admin)
        show(self.first_chat, self.other_topic, self.admin)
        show(self.second_chat, self.topic, self.admin)
        show(self.first_chat, 18, self.admin)  # reserved settings Topic, no panel
        for user, sender_chat in ((None, None), (self.admin, self.first_chat)):
            show(self.first_chat, self.topic, user, sender_chat=sender_chat)
            show(self.first_chat, self.topic, user, sender_chat=sender_chat)
        self.input_prompt("Steps", self.admin)
        self.assertFalse(
            any(
                call.args[0].endswith("/deleteMessage")
                for call in self.requests.call_args_list
            )
        )

        before = self.requests.call_count
        self.update(self.first_chat, self.topic, text="/topic_settings")
        send, delete = self.requests.call_args_list[before:]
        self.assertEqual(send.args[0], self.api + "/sendMessage")
        self.assertEqual(send.args[1]["message_thread_id"], self.topic)
        self.assertEqual(
            delete.args,
            (
                self.api + "/deleteMessage",
                {"chat_id": self.first_chat, "message_id": first},
            ),
        )

    def test_panel_send_or_delete_failure_preserves_latest_successful_panel(self):
        self.update(self.first_chat, self.topic, text="/topic_settings")
        first = 100 + self.requests.call_count
        self.requests.reset_mock(side_effect=True)
        self.requests.side_effect = IncompleteRead(b"partial")
        with self.assertLogs(level="WARNING"):
            self.update(self.first_chat, self.topic, text="/topic_settings")
        self.requests.assert_called_once()
        self.assertTrue(self.requests.call_args.args[0].endswith("/sendMessage"))

        self.requests.side_effect = [
            {"result": {"message_id": 201}},
            HTTPError(self.api + "/deleteMessage", 400, "not found", {}, None),
        ]
        with self.assertLogs(level="WARNING"):
            self.update(self.first_chat, self.topic, text="/topic_settings")
        self.assertEqual(self.requests.call_args.args[1]["message_id"], first)

        self.requests.side_effect = [
            {"result": {"message_id": 202}},
            {"result": True},
        ]
        self.update(self.first_chat, self.topic, text="/topic_settings")
        self.assertEqual(self.requests.call_args.args[1]["message_id"], 201)

    def test_panel_older_than_telegram_delete_window_is_skipped(self):
        with patch.object(bot.time, "monotonic", return_value=100):
            self.update(self.first_chat, self.topic, text="/topic_settings")
        self.requests.reset_mock()
        with patch.object(bot.time, "monotonic", return_value=100 + 48 * 60 * 60):
            self.update(self.first_chat, self.topic, text="/topic_settings")
        self.requests.assert_called_once()
        self.assertTrue(self.requests.call_args.args[0].endswith("/sendMessage"))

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

    def test_copy_button_uses_current_topic_negative_only(self):
        first, second = self.groups.values()

        def copy_values(chat, thread):
            fields = self.press_topic_button(
                chat,
                thread,
                self.groups[chat].topic_settings_view(thread),
                "menu:negative",
                user=self.member,
            )
            self.assertNotIn("private", str(fields))
            copied = []
            for row in fields["reply_markup"]["inline_keyboard"]:
                for entry in row:
                    if "copy_text" in entry:
                        self.assertEqual(set(entry), {"text", "copy_text"})
                        copied.append(entry["copy_text"]["text"])
            return copied

        first.save_topic_settings(self.topic, {"negative": "細" * 255 + "🎨"})
        self.assertEqual(copy_values(first.chat_id, self.topic), ["細" * 255 + "🎨"])
        self.assertEqual(copy_values(first.chat_id, self.other_topic), ["default a"])
        self.assertEqual(copy_values(second.chat_id, self.topic), ["default b"])
        first.save_topic_settings(self.topic, {"negative": "細"})
        self.assertEqual(copy_values(first.chat_id, self.topic), ["細"])

        first.save_topic_settings(self.topic, {"negative": ""})
        self.assertEqual(copy_values(first.chat_id, self.topic), [])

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
        with patch.object(bot, "upload") as upload:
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
        self.assertEqual(bot.workflow_size(snapshot), [768, 1152, 1536, 2304])
        self.assertEqual(
            bot.get_widget(
                bot.find_node(snapshot, "CheckpointLoaderSimple"), "ckpt_name"
            ),
            "topic.safetensors",
        )
        sampler = bot.find_node(snapshot, "KSampler")
        self.assertEqual(bot.get_widget(sampler, "sampler_name"), "heun")
        self.assertEqual(bot.get_widget(sampler, "cfg"), 8.25)
        self.assertEqual(bot.get_widget(sampler, "steps"), 29)
        self.assertEqual(
            bot.get_widget(bot.find_node(snapshot, "EmptyLatentImage"), "batch_size"), 3
        )
        self.assertTrue(
            bot.get_widget(bot.hires_node(snapshot, bot.HIRES_SWITCH), "switch")
        )
        self.assertEqual(
            bot.workflow_size(first.generation_workflow(self.other_topic)),
            [512, 512, 1536, 1536],
        )
        self.assertEqual(second.topic_overrides(self.topic), {})
        self.assertEqual(
            bot.get_widget(
                bot.find_node(second.generation_workflow(self.topic), "KSampler"),
                "steps",
            ),
            38,
        )

        self.click("inherit:steps")
        first.save_generation_settings(steps=25)
        self.assertEqual(bot.get_widget(sampler, "steps"), 29)
        self.assertEqual(
            bot.get_widget(
                bot.find_node(first.generation_workflow(self.topic), "KSampler"),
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

    def test_interleaved_admin_replies_and_failed_save_preserve_other_fields(self):
        first = self.groups[self.first_chat]
        steps = self.input_prompt("Steps", self.admin)
        negative = self.input_prompt("negative", self.second_admin)
        self.update(
            first.chat_id,
            self.topic,
            user=self.admin,
            text="wrong owner",
            prompt=negative,
        )
        self.update(
            first.chat_id, self.other_topic, user=self.admin, text="33", prompt=steps
        )
        self.assertEqual(first.topic_overrides(self.topic), {})
        self.jobs.assert_not_called()
        self.update(
            first.chat_id, self.topic, user=self.second_admin, text="-", prompt=negative
        )
        saved = first.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.update(
                first.chat_id, self.topic, user=self.admin, text="33", prompt=steps
            )
        self.assertEqual(first.rooms_file.read_bytes(), saved)
        self.assertEqual(first.topic_overrides(self.topic), {"negative": ""})
        self.assertEqual(
            self.requests.call_args.args[1]["text"], first.tr("settings_save_failed")
        )
        self.update(first.chat_id, self.topic, user=self.admin, text="33", prompt=steps)
        self.assertEqual(
            first.topic_overrides(self.topic), {"negative": "", "steps": 33}
        )
        self.update(first.chat_id, self.topic, user=self.admin, text="33", prompt=steps)
        self.jobs.assert_not_called()

        first = self.groups[first.chat_id] = self.open_group(first.chat_id)
        self.assertEqual(first.get_default_negative(thread_id=self.topic), "")
        self.assertEqual(
            first.get_default_negative(thread_id=self.other_topic), "default a"
        )
        self.update(first.chat_id, self.topic, text="a cat")
        workflow = self.jobs.call_args.args[2]
        self.assertEqual(
            bot.get_widget(bot.prompt_node(workflow, "negative"), "text"), "private a"
        )
        self.click("inherit:negative")
        self.assertEqual(first.get_default_negative(thread_id=self.topic), "default a")
        self.assertEqual(first.topic_overrides(self.topic), {"steps": 33})

    def test_selective_prompts_and_stale_reset_do_not_override_another_admin(self):
        first = self.groups[self.first_chat]
        first.save_topic_settings(self.topic, {"steps": 21})
        stale_reset = next(
            entry["callback_data"]
            for row in first.topic_settings_view(self.topic, "inherit")["reply_markup"][
                "inline_keyboard"
            ]
            for entry in row
            if ":inherit:all:" in entry["callback_data"]
        )
        negative = self.input_prompt("negative", self.second_admin)
        fields = self.requests.call_args.args[1]
        self.assertEqual(
            fields["reply_markup"], {"force_reply": True, "selective": True}
        )
        self.assertIn(f"tg://user?id={self.second_admin}", fields["text"])
        self.update(
            first.chat_id, self.topic, user=self.admin, text="wrong", prompt=negative
        )
        self.assertEqual(
            self.requests.call_args.args[1]["text"], first.tr("topic_input_denied")
        )
        self.update(
            first.chat_id,
            self.topic,
            user=self.second_admin,
            text="blur",
            prompt=negative,
        )
        self.update(first.chat_id, self.topic, callback=stale_reset)
        self.assertEqual(
            first.topic_overrides(self.topic), {"steps": 21, "negative": "blur"}
        )
        self.assertIn(
            first.tr("topic_settings_changed"), self.requests.call_args.args[1]["text"]
        )

        old_steps = self.input_prompt("Steps", self.admin)
        cfg = self.input_prompt("CFG", self.second_admin)
        self.click("inherit:steps")
        self.update(first.chat_id, self.topic, text="22", prompt=old_steps)
        self.assertEqual(
            self.requests.call_args.args[1]["text"], first.tr("topic_settings_changed")
        )
        self.update(
            first.chat_id, self.topic, user=self.second_admin, text="8", prompt=cfg
        )
        self.assertEqual(
            first.topic_overrides(self.topic), {"negative": "blur", "cfg": 8}
        )

        old_steps = self.input_prompt("Steps", self.admin)
        new_steps = self.input_prompt("Steps", self.second_admin)
        self.update(
            first.chat_id,
            self.topic,
            user=self.second_admin,
            text="25",
            prompt=new_steps,
        )
        self.update(first.chat_id, self.topic, text="26", prompt=old_steps)
        self.assertEqual(first.topic_overrides(self.topic)["steps"], 25)
        self.assertEqual(
            self.requests.call_args.args[1]["text"], first.tr("topic_settings_changed")
        )
        self.jobs.assert_not_called()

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
        with patch.object(bot, "checkpoints", return_value=models):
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

    def test_replays_keep_original_model_and_use_current_topic_negative(self):
        first = self.groups[self.first_chat]
        first.save_topic_settings(
            self.topic, {"negative": "topic negative", "ckpt_name": "other.safetensors"}
        )

        def node(kind, **inputs):
            return {"class_type": kind, "inputs": inputs}

        graph = {
            "4": node("CheckpointLoaderSimple", ckpt_name="original.safetensors"),
            "5": node("CLIPTextEncode", text="cat"),
            "7": node("CLIPTextEncode", text="stale negative, old force"),
            "6": node("KSampler", positive=["5", 0], negative=["7", 0], steps=52),
            "8": node("VAEDecode", samples=["6", 0]),
            "10": node("EmptyLatentImage", batch_size=3),
            "11": node("ImageScale", image=["108", 0]),
            "102": node("ImageUpscaleWithModel", image=["8", 0]),
            "103": node("ImageScale", width=96, height=96),
            "105": node("KSampler", positive=["5", 0], negative=["7", 0]),
            "108": node("ComfySwitchNode", switch=False, on_false=["8", 0]),
        }
        graph["7"]["_meta"] = {bot.BASE_PROMPT: "stale negative"}
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("prompt", json.dumps(graph))
        Image.new("RGB", (8, 8)).save(self.root / "selected.png", pnginfo=metadata)
        for action, count in (("again", 1), ("again4", 4), ("hires", 1)):
            self.jobs.reset_mock()
            self.update(first.chat_id, self.topic, callback=f"{action}:selected.png")
            self.assertEqual(self.jobs.call_count, count)
            for entry in self.jobs.call_args_list:
                reply, _, graph_job = entry.args
                self.assertEqual(
                    (reply["chat_id"], reply["message_thread_id"]),
                    (first.chat_id, self.topic),
                )
                self.assertEqual(
                    graph_job["4"]["inputs"]["ckpt_name"], "original.safetensors"
                )
                self.assertEqual(graph_job["6"]["inputs"]["steps"], 52)
                self.assertEqual(
                    graph_job["7"]["inputs"]["text"], "private a, topic negative"
                )
                if action == "hires":
                    source = graph_job["102"]["inputs"]["image"][0]
                    self.assertEqual(
                        graph_job[source]["inputs"]["image"], "selected.png [output]"
                    )
