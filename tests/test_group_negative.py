import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import patch
from urllib.error import HTTPError

from PIL import Image, PngImagePlugin

from tests.bot_files import agree_to_sdxl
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
from app.translations import LANGUAGES
from app.workflow import canvas as workflow_canvas
from app.workflow import prompts as workflow_prompts
from app.workflow import settings as workflow_settings
from app.workflow import workflow_defaults


class GroupNegativeTest(unittest.TestCase):
    admin = 8
    chat = -1000000000101
    other_chat = -1000000000102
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
        agree_to_sdxl(self.root, self.admin, 11)
        stack.enter_context(patch.object(state, "DATA", self.root))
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
        self.admins = {(self.chat, self.admin), (self.other_chat, self.admin)}
        self.jobs = stack.enter_context(patch.object(Bot, "queue_job"))
        self.groups = {}
        for chat_id, suffix in ((self.chat, "a"), (self.other_chat, "b")):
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
            status = (
                "administrator"
                if (fields["chat_id"], fields["user_id"]) in self.admins
                else "member"
            )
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
        message_id=None,
    ):
        if message_id is None:
            message_id = (
                self.groups[chat_id].current_panel(thread, "settings")
                if callback
                else None
            ) or 42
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
            message["from"] = {"id": 9, "is_bot": True}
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
        updates.handle_update(
            update, self.groups, self.open_group, self.api, "TestBot", 9
        )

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

    def settings_panel(self, forum, group):
        return forum.messages[
            group.chat_id, group.current_panel(group.settings_thread(), "settings")
        ]

    def open_page(self, forum, group, page, user=admin):
        self.forum_message(
            forum, group.chat_id, group.settings_thread(), "/settings", user
        )
        self.forum_click(self.settings_panel(forum, group), f"menu:{page}", user)

    def send_reply(
        self, forum, group, user, prompt, *, text="", photo=None, thread=None
    ):
        reply = forum.add(
            group.chat_id,
            group.settings_thread() if thread is None else thread,
            sender=user,
            text=text,
            reply_to_message=prompt.copy(),
            **({"photo": [{"file_id": photo}]} if photo else {}),
        )
        self.deliver(reply)
        return reply

    def deliver(self, message):
        updates.handle_update(
            {"message": message}, self.groups, self.open_group, self.api, "TestBot", 9
        )

    def requested_prompt(self, forum, group, user, action):
        self.forum_click(self.settings_panel(forum, group), action, user)
        return forum.messages[group.chat_id, group.settings_inputs[user].prompt].copy()

    def test_activity_commits_settings_before_deleting_and_survives_reload(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        group.language = "ja"
        historical = forum.add(chat, thread, text="historical panel")
        opening = self.forum_message(forum, chat, thread, "/settings")
        self.forum_click(self.settings_panel(forum, group), "menu:main")
        panel = self.settings_panel(forum, group)["message_id"]
        text = forum.add(chat, thread, sender=11, text="hello")
        photo = forum.add(chat, thread, sender=12, photo=[{"file_id": "image"}])
        events = []

        def request(url, fields, **kwargs):
            method = url.rsplit("/", 1)[-1]
            self.assertEqual(fields["chat_id"], chat)
            if method == "sendMessage":
                self.assertEqual(fields["message_thread_id"], thread)
                heading, keyboard = group.controls_view()
                self.assertEqual(fields["text"], heading)
                self.assertEqual(fields["reply_markup"], {"inline_keyboard": keyboard})
                self.assertNotIn("reply_parameters", fields)
                events.append(method)
            elif method == "deleteMessage":
                current = group.current_panel(thread, "settings")
                self.assertEqual(
                    self.open_group(chat).current_panel(thread, "settings"), current
                )
                self.assertIn((chat, current), forum.messages)
                events.append(fields["message_id"])
            else:
                self.fail(method)
            return forum(url, fields, **kwargs)

        self.requests.side_effect = request
        try:
            self.deliver(text)
            middle = group.current_panel(thread, "settings")
            self.deliver(text)
            self.assertEqual(group.current_panel(thread, "settings"), middle)
            self.assertLess(photo["message_id"], middle)

            group = self.groups[chat] = self.open_group(chat)
            self.assertEqual(group.current_panel(thread, "settings"), middle)
            self.deliver(photo)
            latest = group.current_panel(thread, "settings")
            self.assertGreater(latest, middle)
            self.assertNotIn((chat, photo["message_id"]), forum.messages)

            group = self.groups[chat] = self.open_group(chat)
            self.assertEqual(group.current_panel(thread, "settings"), latest)
            before_replay = group.rooms_file.read_bytes()
            self.deliver(photo)
            self.deliver(text)
        finally:
            self.requests.side_effect = forum
        self.assertEqual(
            events,
            [
                "sendMessage",
                panel,
                text["message_id"],
                "sendMessage",
                middle,
                photo["message_id"],
            ],
        )
        self.assertEqual(
            forum.ids(chat, thread), {opening, historical["message_id"], latest}
        )
        self.assertEqual(group.current_panel(thread, "settings"), latest)
        self.assertEqual(group.rooms_file.read_bytes(), before_replay)
        self.assertEqual(
            [
                (topic, message_id)
                for topic, message_id, _ in group.settings_control["activity_refs"]
            ],
            [(thread, text["message_id"]), (thread, photo["message_id"])],
        )
        self.forum_click(self.settings_panel(forum, group), "menu:main", 11)
        self.assertEqual(forum.messages[chat, latest]["text"], group.settings_view()[0])

    def test_settings_activity_preserved_while_busy_stays_visible_after_restart(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "main")
        prompt = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        panel = group.current_panel(thread, "settings")
        retained = forum.add(
            chat, thread, sender=11, text="keep this during the prompt"
        )
        retained_id = retained["message_id"]
        replace_file = Path.replace
        attempts = []

        def replace_once_recovered(path, target):
            attempts.append(target)
            if len(attempts) == 1:
                raise PermissionError
            return replace_file(path, target)

        self.requests.reset_mock()
        with patch.object(Path, "replace", replace_once_recovered):
            self.deliver(retained)
        self.assertEqual(attempts, [group.rooms_file, group.rooms_file])
        self.requests.assert_not_called()
        self.assertEqual(forum.deleted, set())
        saved = group.rooms_file.read_bytes()

        group = self.groups[chat] = self.open_group(chat)
        self.assertFalse(group.settings_inputs)
        self.deliver(retained)
        self.requests.assert_not_called()
        self.assertEqual(group.current_panel(thread, "settings"), panel)
        self.assertEqual(group.rooms_file.read_bytes(), saved)
        self.assertIn((chat, retained_id), forum.messages)
        self.assertIn((chat, prompt["message_id"]), forum.messages)

    def test_failed_busy_activity_save_suppresses_replay_and_recovers_on_group_save(
        self,
    ):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "main")
        prompt = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        retained = forum.add(chat, thread, sender=11, text="visible on write failure")
        before = group.rooms_file.read_bytes()
        with (
            patch.object(Path, "replace", side_effect=PermissionError) as replace_file,
            self.assertLogs(level="WARNING"),
        ):
            self.deliver(retained)
        self.assertEqual(replace_file.call_count, 2)
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertFalse(forum.deleted)
        group.settings_inputs.clear()
        self.requests.reset_mock()
        self.deliver(retained)
        self.requests.assert_not_called()

        self.forum_message(forum, chat, thread, "/settings")
        self.groups[chat] = self.open_group(chat)
        self.requests.reset_mock()
        self.deliver(retained)
        self.requests.assert_not_called()
        self.assertIn((chat, retained["message_id"]), forum.messages)
        self.assertIn((chat, prompt["message_id"]), forum.messages)

    def test_settings_activity_references_are_bounded_and_expire(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        now = 10000
        message = forum.add(chat, thread, sender=11, text="expired reference")
        saved = json.loads(group.rooms_file.read_bytes())
        saved["settings_control"] = {
            "activity_refs": [
                [thread, message_id, now + 1] for message_id in range(100, 205)
            ]
            + [[thread, message["message_id"], now], [thread, 500, True], [thread, 501]]
        }
        group.rooms_file.write_text(json.dumps(saved), encoding="utf-8")
        with patch(
            "app.chat.bot.settings_control.time.time", return_value=now
        ) as clock:
            group = self.groups[chat] = self.open_group(chat)
            refs = group.settings_control["activity_refs"]
            self.assertEqual([ref[1] for ref in refs], list(range(105, 205)))
            clock.return_value = now + 1
            self.deliver(message)
            self.assertIn((chat, message["message_id"]), forum.deleted)
            restarted = self.open_group(chat)
            refs = restarted.settings_control["activity_refs"]
            self.assertEqual(
                [ref[:2] for ref in refs], [[thread, message["message_id"]]]
            )

    def test_settings_activity_respects_saved_group_ownership(self):
        forum = self.use_forum()
        chat, thread = self.chat, self.settings_topic
        group = self.groups[chat]
        for owner in (self.other_chat, chat, None):
            with self.subTest(owner=owner):
                old_panel = forum.add(chat, thread, text="synthetic earlier panel")
                saved = {
                    "rooms": {panels.SETTINGS: {"thread": thread}},
                    "panel_messages": [[thread, "settings", [old_panel["message_id"]]]],
                    "initialized": True,
                    "default_negative": "synthetic saved default",
                }
                if owner is not None:
                    saved["chat_id"] = owner
                group.rooms_file.write_text(json.dumps(saved), encoding="utf-8")
                before = group.rooms_file.read_bytes()
                group = self.groups[chat] = self.open_group(chat)

                message = forum.add(chat, thread, sender=11, text="ordinary activity")
                self.requests.reset_mock()
                self.deliver(message)
                if owner == self.other_chat:
                    self.requests.assert_not_called()
                    self.assertEqual(group.rooms_file.read_bytes(), before)
                    self.assertIn((chat, message["message_id"]), forum.messages)
                    self.assertIn((chat, old_panel["message_id"]), forum.messages)
                else:
                    self.assertIn((chat, message["message_id"]), forum.deleted)
                    self.assertIn((chat, old_panel["message_id"]), forum.deleted)
                    self.assertGreater(
                        group.current_panel(thread, "settings"), message["message_id"]
                    )

    def test_manual_forward_and_external_reply_refresh_existing_topic_without_panel(
        self,
    ):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        source = forum.add(chat, self.image_topic, sender=11, text="source")
        forwarded = forum.add(
            chat,
            thread,
            sender=11,
            text="37",
            forward_origin={"type": "user", "sender_user": source["from"]},
        )
        self.requests.reset_mock()
        self.deliver(forwarded)
        self.assertEqual(len(self.requests.call_args_list), 2)
        old = self.settings_panel(forum, group)
        external = forum.add(
            chat,
            thread,
            sender=12,
            sticker={"file_id": "fixture-sticker"},
            external_reply={"chat": source["chat"], "message_id": source["message_id"]},
        )
        self.deliver(external)
        self.assertEqual(
            forum.deleted,
            {(chat, item["message_id"]) for item in (forwarded, old, external)},
        )
        self.assertIn((chat, source["message_id"]), forum.messages)
        panel = self.settings_panel(forum, group)
        reply = self.send_reply(forum, group, 11, panel, text="ordinary reply")
        self.assertIn((chat, panel["message_id"]), forum.messages)
        self.assertIn((chat, reply["message_id"]), forum.deleted)
        panel = self.settings_panel(forum, group)
        forwarded_panel = forum.add(
            chat,
            thread,
            sender=11,
            text=panel["text"],
            forward_origin={"type": "user", "sender_user": panel["from"]},
        )
        self.deliver(forwarded_panel)
        self.assertIn((chat, panel["message_id"]), forum.messages)
        self.assertIn((chat, forwarded_panel["message_id"]), forum.deleted)
        current = group.current_panel(thread, "settings")
        group = self.groups[chat] = self.open_group(chat)
        self.requests.reset_mock()
        self.deliver(forwarded_panel)
        self.requests.assert_not_called()
        self.assertEqual(group.current_panel(thread, "settings"), current)
        self.jobs.assert_not_called()

    def test_settings_refresh_ignores_nonmember_service_and_commands(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "main")
        self.requests.reset_mock()
        for fields in (
            {"text": ".", "sender": 9},
            {"text": ".", "from": {"id": 11}},
            {"text": ".", "sender_chat": {"id": chat}},
            {"text": ".", "is_automatic_forward": True},
            {"text": ".", "is_topic_message": False},
            {"forum_topic_edited": {"name": "Settings"}},
            {"pinned_message": {"text": "."}},
            {"checklist_tasks_added": {"tasks": [{"id": 1, "text": "Task"}]}},
            {"checklist_tasks_done": {"marked_as_done_task_ids": [1]}},
            {"caption": ".", "reply_to_checklist_task_id": 1},
            {"text": "/chat"},
            {"text": "/jobs"},
            {"text": "/start"},
            {"text": "/other"},
        ):
            with self.subTest(fields=fields):
                self.deliver(forum.add(chat, thread, **({"sender": 11} | fields)))
        self.requests.assert_not_called()
        self.assertFalse(forum.deleted)
        with patch.object(group, "generate_from_message") as generate:
            self.forum_message(forum, chat, self.image_topic, ".", user=11)
            generate.assert_called_once()
            self.assertEqual(generate.call_args.args[1:4], (".", self.image_topic, 11))

    def test_settings_refresh_failures_keep_originals_and_canonical_panel(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "main")
        panel = self.settings_panel(forum, group)["message_id"]
        before = group.rooms_file.read_bytes()

        forum.fail_send = True
        with self.assertLogs(level="WARNING"):
            self.forum_message(forum, chat, thread, ".", user=11)
        forum.fail_send = False
        self.assertFalse(forum.deleted)
        self.assertEqual(group.rooms_file.read_bytes(), before)

        try:
            for fields in (
                {"message_id": None},
                {"message_id": True},
                {"message_id": panel},
                {"chat": None},
                {"message_thread_id": None},
                {"chat": None, "message_thread_id": None},
                {"chat": {"id": self.other_chat}},
                {"message_thread_id": self.image_topic},
                {"is_topic_message": False},
                {"from": {"id": 11, "is_bot": False}},
            ):
                with self.subTest(fields=fields), self.assertLogs(level="WARNING"):
                    trigger = forum.add(chat, thread, sender=11, text="again")
                    result = {
                        "message_id": forum.next_id + 1,
                        "chat": {"id": chat},
                        "message_thread_id": thread,
                        **fields,
                    }
                    result = {
                        key: value for key, value in result.items() if value is not None
                    }
                    self.requests.side_effect = lambda *_, **__: {
                        "ok": True,
                        "result": result,
                    }
                    self.requests.reset_mock()
                    self.deliver(trigger)
                    self.requests.assert_called_once()
        finally:
            self.requests.side_effect = forum

        trigger = forum.add(chat, thread, sender=11, text="write failure")
        expected = forum.ids(chat, thread)
        with (
            patch.object(Path, "replace", side_effect=PermissionError),
            self.assertLogs(level="WARNING"),
        ):
            self.deliver(trigger)
        self.assertEqual(forum.ids(chat, thread), expected)
        self.assertEqual(forum.deleted, {(chat, forum.next_id)})
        self.assertEqual(group.current_panel(thread, "settings"), panel)
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertFalse(group.pending_discards)

        first_replacement = forum.next_id

        def disconnected(url, fields, **kwargs):
            if url.endswith("/deleteMessage"):
                raise TimeoutError()
            return forum(url, fields, **kwargs)

        with patch(
            "app.chat.bot.panel_messages.time.monotonic", return_value=100
        ) as clock:
            self.requests.side_effect = disconnected
            with (
                patch.object(Path, "replace", side_effect=PermissionError),
                self.assertLogs(level="WARNING"),
            ):
                self.deliver(trigger)
            replacement = forum.next_id
            self.assertEqual(forum.ids(chat, thread), expected | {replacement})
            self.assertEqual(set(group.pending_discards), {replacement})

            self.requests.side_effect = forum
            clock.return_value = group.discard_after
            group.retry_discards()
        self.assertEqual(forum.ids(chat, thread), expected)
        self.assertEqual(
            forum.deleted, {(chat, first_replacement), (chat, replacement)}
        )
        self.assertEqual(group.current_panel(thread, "settings"), panel)
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertNotIn("activity_refs", group.settings_control)

        self.deliver(trigger)
        self.assertIn((chat, trigger["message_id"]), forum.deleted)
        self.assertIn((chat, panel), forum.deleted)
        self.assertEqual(group.current_panel(thread, "settings"), forum.next_id)

    def test_settings_refresh_retries_only_its_retired_panel_and_trigger(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        opening = self.forum_message(forum, chat, thread, "/settings")
        panel = group.current_panel(thread, "settings")
        unrelated = forum.add(chat, thread, text="unrelated panel")["message_id"]
        trigger = forum.add(chat, thread, sender=11, text=".")
        trigger_id = trigger["message_id"]

        def disconnected(url, fields, **kwargs):
            if url.endswith("/deleteMessage"):
                self.assertEqual(fields["message_id"], panel)
                raise TimeoutError()
            return forum(url, fields, **kwargs)

        with patch(
            "app.chat.bot.panel_messages.time.monotonic", return_value=100
        ) as clock:
            self.requests.side_effect = disconnected
            self.deliver(trigger)
            current = group.current_panel(thread, "settings")
            self.assertGreater(current, trigger_id)
            self.assertEqual(set(group.pending_discards), {panel, trigger_id})
            self.assertFalse(forum.deleted)

            self.requests.side_effect = forum
            group.retry_discards()
            self.assertFalse(forum.deleted)
            clock.return_value = group.discard_after
            group.retry_discards()
        self.assertEqual(forum.deleted, {(chat, panel), (chat, trigger_id)})
        self.assertEqual(forum.ids(chat, thread), {opening, unrelated, current})
        self.assertFalse(group.pending_discards)

    def test_settings_reference_protects_only_refresh_sources_during_backoff(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        chat, thread = group.chat_id, group.settings_thread()
        text_reply = {"text": "reference"}
        for field, source_type, content in (
            ("reply_to_message", "input", text_reply),
            (
                "reply_to_message",
                "input",
                {
                    "checklist": {
                        "title": "Synthetic list",
                        "tasks": [{"id": 1, "text": "Task"}],
                    }
                },
            ),
            (
                "reply_to_message",
                "panel",
                {"story": {"id": 5, "chat": {"id": chat, "type": "supergroup"}}},
            ),
            (
                "reply_to_message",
                "input",
                {
                    "rich_message": {
                        "blocks": [{"type": "paragraph", "text": "Reference"}]
                    }
                },
            ),
            ("reply_to_message", "input", {"widget": {"html": "<p>Reference</p>"}}),
            (
                "reply_to_message",
                "input",
                {
                    "live_photo": {"file_id": "fixture-live-photo"},
                    "photo": [{"file_id": "fixture-photo"}],
                },
            ),
            ("external_reply", "panel", text_reply),
            ("forward_origin", "panel", text_reply),
            ("external_reply", "foreign", text_reply),
            ("forward_origin", "idless", text_reply),
            ("reply_to_message", "unrelated", text_reply),
            ("reply_to_message", "other_topic", text_reply),
        ):
            with self.subTest(field=field, source=source_type, content=content):
                self.forum_message(forum, chat, thread, "/settings")
                forum.deleted.clear()
                panel = self.settings_panel(forum, group)
                trigger = forum.add(chat, thread, sender=11, text="first input")
                unrelated = forum.add(chat, thread, text="other Settings cleanup")
                panel_id, trigger_id = panel["message_id"], trigger["message_id"]
                unrelated_id = unrelated["message_id"]
                next_id = forum.next_id
                forum.next_id = (trigger_id if source_type == "input" else panel_id) - 1
                other_message = forum.add(other.chat_id, thread, text="other group")
                forum.next_id = next_id
                other_id = other_message["message_id"]

                def disconnected(url, fields, **kwargs):
                    if url.endswith(("/deleteMessage", "/deleteMessages")):
                        raise TimeoutError()
                    return forum(url, fields, **kwargs)

                with patch(
                    "app.chat.bot.panel_messages.time.monotonic",
                    return_value=max(group.discard_after, other.discard_after) + 1,
                ) as clock:
                    self.requests.side_effect = disconnected
                    self.deliver(trigger)
                    current = group.current_panel(thread, "settings")
                    group.discard(bot_ids=(unrelated_id,))
                    other.discard(bot_ids=(other_id,))
                    self.assertEqual(
                        set(group.pending_discards),
                        {panel_id, trigger_id, unrelated_id},
                    )
                    if source_type in ("input", "other_topic"):
                        source = trigger
                    elif source_type == "unrelated":
                        source = unrelated
                    elif source_type == "foreign":
                        source = {**panel, "chat": other_message["chat"]}
                    elif source_type == "idless":
                        source = {"type": "user", "sender_user": panel["from"]}
                    elif field == "forward_origin":
                        source = {**panel, "type": "channel"}
                    else:
                        source = panel
                    destination = (
                        self.image_topic if source_type == "other_topic" else thread
                    )
                    message = forum.add(
                        chat,
                        destination,
                        sender=12,
                        **content,
                        **{field: source},
                    )
                    if source_type == "other_topic":
                        with patch.object(group, "generate_from_message"):
                            self.deliver(message)
                    else:
                        self.deliver(message)
                    new_id = message["message_id"]
                    self.assertIn((chat, new_id), forum.messages)
                    self.assertFalse(forum.deleted)
                    self.assertEqual(set(other.pending_discards), {other_id})

                    self.requests.side_effect = forum
                    clock.return_value = max(group.discard_after, other.discard_after)
                    group.retry_discards()
                    other.retry_discards()

                expected = {panel_id, trigger_id, unrelated_id}
                if source_type in ("input", "panel"):
                    expected.remove(source["message_id"])
                    self.assertIn((chat, source["message_id"]), forum.messages)
                if source_type != "other_topic":
                    replacement = group.current_panel(thread, "settings")
                    self.assertGreater(replacement, new_id)
                    restarted = self.open_group(chat)
                    self.assertEqual(
                        restarted.current_panel(thread, "settings"), replacement
                    )
                    self.assertIn(
                        (thread, new_id),
                        [
                            tuple(ref[:2])
                            for ref in restarted.settings_control["activity_refs"]
                        ],
                    )
                    expected.add(new_id)
                    self.assertIn((chat, new_id), forum.deleted)
                if source_type not in ("idless", "other_topic"):
                    expected.add(current)
                self.assertEqual(
                    forum.deleted,
                    {(chat, message_id) for message_id in expected}
                    | {(other.chat_id, other_id)},
                )
                self.assertFalse(group.pending_discards)
                self.assertFalse(other.pending_discards)

    def test_settings_refresh_retry_falls_back_to_bot_owned_messages(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.forum_message(forum, chat, thread, "/settings")
        panel = group.current_panel(thread, "settings")
        with patch(
            "app.chat.bot.panel_messages.time.monotonic", return_value=100
        ) as clock:
            group.discard_after = 130
            trigger = self.forum_message(forum, chat, thread, ".", user=11)
            forum.refuse.add((chat, trigger))
            self.requests.reset_mock()
            clock.return_value = group.discard_after
            group.retry_discards()

        self.assertEqual(
            [call.args[1]["message_ids"] for call in self.requests.call_args_list],
            [[panel, trigger], [panel]],
        )
        self.assertEqual(forum.deleted, {(chat, panel)})
        self.assertIn((chat, trigger), forum.messages)
        self.assertFalse(group.pending_discards)

    def test_repeated_settings_preserve_history_and_redirect_known_old_panels(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        chat = group.chat_id
        old = forum.add(
            chat,
            self.negative_topic,
            text="Former negative panel",
            reply_markup={"inline_keyboard": [[{"callback_data": "negative:show"}]]},
        )
        group.record_panel(self.negative_topic, "negative", (old["message_id"],))
        replay = old.copy()
        user_topic = forum.add(
            chat, self.image_topic, forum_topic_created={"name": panels.SETTINGS}
        )
        history = [
            forum.add(chat, self.settings_topic, sender=11, text="history")[
                "message_id"
            ]
        ]
        self.requests.reset_mock()
        self.deliver(
            forum.add(
                chat, self.negative_topic, sender=11, sticker={"file_id": "sticker"}
            )
        )
        self.forum_message(forum, chat, self.tagger_topic, "/topic_settings", user=11)
        self.forum_message(forum, chat, self.negative_topic, "/help", user=11)
        for thread in (self.negative_topic, self.tagger_topic):
            picture = forum.add(
                chat, thread, photo=[{"file_id": "untouched"}], sender=8
            )
            self.deliver(picture)
            history.extend(
                (
                    picture["message_id"],
                    self.forum_message(forum, chat, thread, "ordinary chat"),
                )
            )
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[-1] for call in self.requests.call_args_list],
            ["editMessageText", "sendMessage"],
        )
        self.jobs.assert_not_called()

        self.forum_message(forum, chat, self.image_topic, "/settings")
        panel = self.settings_panel(forum, group)
        self.assertEqual(panel["message_thread_id"], self.settings_topic)
        self.assertIn(f"https://t.me/c/101/{self.settings_topic}", old["text"])
        self.assertEqual(
            old["reply_markup"]["inline_keyboard"][0][0]["url"],
            f"https://t.me/c/101/{self.settings_topic}",
        )
        redirects = group.settings_control["redirects"].copy()
        self.assertEqual(redirects[panels.NEGATIVE], old["message_id"])
        self.assertIn(redirects[panels.TAGGER], forum.ids(chat, self.tagger_topic))
        self.forum_click(replay, "negative:show")
        retired_tagger = {
            **forum.messages[chat, redirects[panels.TAGGER]],
            "reply_markup": {"inline_keyboard": [[{"callback_data": "threshold:0.7"}]]},
        }
        self.forum_click(retired_tagger, "threshold:0.7")
        self.assertEqual(group.tagging_threshold(), 0.35)
        self.assertTrue(
            any(
                call.args[0].endswith("/answerCallbackQuery")
                and call.args[1]
                .get("text", "")
                .endswith(f"https://t.me/c/101/{self.settings_topic}")
                for call in self.requests.call_args_list
            )
        )
        saved = group.rooms_file.read_bytes()
        restarted = self.groups[chat] = self.open_group(chat)
        self.forum_message(forum, chat, self.settings_topic, "/settings")
        self.assertEqual(restarted.rooms_file.read_bytes(), saved)
        self.assertEqual(restarted.settings_control["redirects"], redirects)
        self.requests.reset_mock()
        for thread in (self.negative_topic, self.tagger_topic):
            self.forum_message(forum, chat, thread, "already redirected", user=11)
        self.requests.assert_not_called()
        self.assertEqual(
            self.settings_panel(forum, restarted)["message_id"], panel["message_id"]
        )
        self.assertIsNone(restarted.current_panel(self.image_topic, "settings"))
        self.assertIn(user_topic["message_id"], forum.ids(chat, self.image_topic))
        self.assertTrue(all((chat, mid) in forum.messages for mid in history))
        self.assertFalse(forum.deleted)
        self.assertIsNone(other.current_panel(self.settings_topic, "settings"))
        restarted.confirm_settings_topic(987)
        self.forum_message(forum, chat, self.negative_topic, "moved", user=11)
        self.assertTrue(old["text"].endswith("https://t.me/c/101/987"))
        self.assertEqual(restarted.settings_control["redirects"], redirects)

    @staticmethod
    def telegram_failure(url, description, code=400):
        return HTTPError(
            url,
            code,
            description,
            {},
            io.BytesIO(json.dumps({"description": description}).encode()),
        )

    def test_settings_topic_recovery_distinguishes_deleted_panel_closed_topic_and_timeout(
        self,
    ):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, old_thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "main")
        old_panel = self.settings_panel(forum, group).copy()
        settings = group.generation_settings.copy()
        self.assertTrue(group.save_topic_settings(self.image_topic, {"cfg": 2.5}))
        initial_topics = group.topic_settings.copy()
        del forum.messages[chat, old_panel["message_id"]]
        created = []
        state_of_thread = "closed"

        def request(url, fields, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if (
                method == "editMessageText"
                and (chat, fields["message_id"]) not in forum.messages
            ):
                raise self.telegram_failure(
                    url, "Bad Request: message to edit not found"
                )
            if (
                method == "sendMessage"
                and fields.get("message_thread_id") == old_thread
            ):
                if state_of_thread == "closed":
                    raise self.telegram_failure(url, "Bad Request: TOPIC_CLOSED")
                if state_of_thread == "deleted":
                    raise self.telegram_failure(
                        url, "Bad Request: message thread not found"
                    )
                if state_of_thread == "offline":
                    raise TimeoutError()
            if method == "createForumTopic":
                created.append(fields.copy())
                return {"result": {"message_thread_id": 881}}
            return forum(url, fields, **kwargs)

        self.requests.side_effect = request
        for state_of_thread in ("closed", "offline"):
            with self.assertLogs(level="WARNING"):
                self.forum_message(forum, chat, None, "/settings")
            self.assertEqual(group.settings_thread(), old_thread)
            self.assertFalse(created)
        state_of_thread = "open"
        self.forum_message(forum, chat, None, "/settings")
        new_panel = self.settings_panel(forum, group)
        self.assertNotEqual(old_panel["message_id"], new_panel["message_id"])
        self.assertEqual(group.settings_thread(), old_thread)
        self.assertFalse(created)

        del forum.messages[chat, new_panel["message_id"]]
        state_of_thread = "deleted"
        self.forum_message(forum, chat, None, "/settings", user=11)
        self.assertIsNone(group.settings_thread())
        self.assertFalse(created)
        self.assertIn(
            group.tr("group_activation_denied"),
            forum.messages[chat, forum.next_id]["text"],
        )
        group = self.groups[chat] = self.open_group(chat)
        self.assertTrue(group.is_control_topic(old_thread))
        self.forum_message(forum, chat, None, "/settings")
        self.assertEqual(created, [{"chat_id": chat, "name": "settings"}])
        self.assertEqual(group.settings_thread(), 881)
        self.assertEqual(group.topic_settings, initial_topics)
        self.assertEqual(group.topic_overrides(self.image_topic), {"cfg": 2.5})
        self.assertEqual(group.generation_settings, settings)
        self.assertEqual(self.open_group(chat).settings_thread(), 881)
        self.forum_click(old_panel, "ask:Steps")
        self.forum_message(forum, chat, old_thread, "a late replay")
        self.jobs.assert_not_called()
        self.assertEqual(group.settings_inputs, {})
        self.assertTrue(
            any(
                "https://t.me/c/101/881" in message.get("text", "")
                for message in forum.messages.values()
            )
        )

    def test_confirmed_settings_id_survives_failed_canonical_save(self):
        forum = self.use_forum()
        for chat, persistent_failure in ((self.chat, False), (self.other_chat, True)):
            with self.subTest(persistent_failure=persistent_failure):
                group = self.groups[chat]
                group.rooms.pop(panels.SETTINGS)
                group.save_rooms()
                created = []
                service = None
                save = group.save_rooms

                def request(url, fields, **kwargs):
                    nonlocal service
                    if url.endswith("/createForumTopic"):
                        thread = forum.next_id + 1
                        service = forum.add(
                            chat,
                            thread,
                            is_topic_message=True,
                            date=group.settings_control["create_started"],
                            forum_topic_created={
                                "name": panels.SETTINGS,
                                "icon_color": 0x6FB9F0,
                            },
                        )
                        created.append(thread)
                        return {"result": {"message_thread_id": thread}}
                    return forum(url, fields, **kwargs)

                def fail_confirmation(**kwargs):
                    if created and (
                        persistent_failure or group.settings_thread() == created[0]
                    ):
                        raise PermissionError()
                    return save(**kwargs)

                self.requests.side_effect = request
                with (
                    patch.object(group, "save_rooms", side_effect=fail_confirmation),
                    self.assertLogs(level="WARNING"),
                ):
                    self.forum_message(forum, chat, None, "/settings")
                (thread,) = created
                restarted = self.open_group(chat)
                self.assertTrue(restarted.settings_control["creating"])
                self.assertEqual(
                    restarted.settings_control.get("pending_thread"),
                    None if persistent_failure else thread,
                )
                self.assertIsNone(restarted.settings_thread())
                self.assertEqual(group.settings_control["pending_thread"], thread)
                self.assertIsNone(group.settings_thread())

                if not persistent_failure:
                    self.groups[chat] = restarted
                self.forum_message(forum, chat, thread, "pending text", user=11)
                self.deliver(
                    forum.add(chat, thread, sender=11, photo=[{"file_id": "pending"}])
                )
                self.jobs.assert_not_called()
                if persistent_failure:
                    group.save_rooms()
                    self.groups[chat] = self.open_group(chat)
                    self.assertEqual(
                        self.groups[chat].settings_control["pending_thread"], thread
                    )
                    self.assertIsNone(self.groups[chat].settings_thread())
                self.forum_message(forum, chat, None, "/settings")
                for sender, evidence in (
                    (self.admin, {**service, "from": {"id": 99, "is_bot": True}}),
                    (11, service),
                ):
                    self.deliver(
                        forum.add(
                            chat,
                            thread,
                            sender=sender,
                            text="/settings",
                            date=service["date"] + 1,
                            reply_to_message=evidence,
                        )
                    )
                    self.assertIsNone(self.groups[chat].settings_thread())
                self.deliver(
                    forum.add(
                        chat,
                        thread,
                        sender=self.admin,
                        text="/settings",
                        date=service["date"] + 1,
                        reply_to_message=service,
                    )
                )
                self.assertEqual(self.open_group(chat).settings_thread(), thread)
                self.assertEqual(created, [thread])

    def test_ignored_commands_record_genuine_settings_proof(self):
        forum = self.use_forum()
        for chat, command, legacy in (
            (self.chat, "/chat", self.negative_topic),
            (self.other_chat, "/jobs@TestBot", self.tagger_topic),
        ):
            with self.subTest(command=command):
                group = self.groups[chat]
                self.requests.reset_mock()
                self.forum_message(forum, chat, self.image_topic, command, user=11)
                unknown_chat = -1000000000999
                self.forum_message(
                    forum, unknown_chat, self.image_topic, command, user=11
                )
                self.assertNotIn(unknown_chat, self.groups)
                self.requests.assert_not_called()
                self.forum_message(forum, chat, legacy, command, user=11)
                link = group.settings_link()
                redirects = [
                    message
                    for (group_id, _), message in forum.messages.items()
                    if group_id == chat and link in message.get("text", "")
                ]
                self.assertEqual(len(redirects), 1)
                self.groups[chat] = group = self.open_group(chat)
                self.requests.reset_mock()
                self.forum_message(forum, chat, legacy, command, user=11)
                self.requests.assert_not_called()

                group.rooms.pop(panels.SETTINGS)
                group.save_rooms()
                service = None

                def request(url, fields, **kwargs):
                    nonlocal service
                    if url.endswith("/createForumTopic"):
                        thread = forum.next_id + 1
                        service = forum.add(
                            chat,
                            thread,
                            is_topic_message=True,
                            date=group.settings_control["create_started"],
                            forum_topic_created={
                                "name": panels.SETTINGS,
                                "icon_color": 0x6FB9F0,
                            },
                        )
                        raise TimeoutError()
                    return forum(url, fields, **kwargs)

                self.requests.side_effect = request
                self.forum_message(forum, chat, None, "/settings")
                thread = service["message_thread_id"]
                self.groups[chat] = group = self.open_group(chat)
                for text, proof in (
                    (command.split("@")[0] + "@OtherBot", service),
                    (command, {**service, "is_topic_message": False}),
                    (command, {**service, "forward_origin": {"type": "user"}}),
                ):
                    self.deliver(
                        forum.add(
                            chat,
                            thread,
                            sender=11,
                            text=text,
                            reply_to_message=proof,
                            date=service["date"] + 1,
                        )
                    )
                    self.assertFalse(group.is_control_topic(thread))
                self.deliver(
                    forum.add(
                        chat,
                        thread,
                        sender=11,
                        text=command,
                        sender_chat=service["chat"],
                        reply_to_message=service,
                        date=service["date"] + 1,
                    )
                )
                restarted = self.groups[chat] = self.open_group(chat)
                self.assertTrue(restarted.is_control_topic(thread))
                self.assertIsNone(restarted.settings_thread())
                self.forum_message(forum, chat, thread, "pending text", user=11)
                self.deliver(
                    forum.add(chat, thread, sender=11, photo=[{"file_id": "pending"}])
                )
                self.jobs.assert_not_called()

    def test_recovers_applied_creation_after_restart_without_retrying_ambiguous_sends(
        self,
    ):
        forum = self.use_forum()
        first, second = self.groups.values()
        first.rooms.pop(panels.SETTINGS)
        first.save_rooms()
        created = []
        posted = []
        definite = True
        service = None
        settings = first.generation_settings.copy()
        negative = first.default_negative

        def request(url, fields, **kwargs):
            nonlocal service
            method = url.rsplit("/", 1)[-1]
            if method == "createForumTopic":
                created.append(fields.copy())
                if definite:
                    raise self.telegram_failure(url, "Forbidden", 403)
                thread = forum.next_id + 1
                service = forum.add(
                    first.chat_id,
                    thread,
                    is_topic_message=True,
                    date=first.settings_control["create_started"],
                    forum_topic_created={
                        "name": panels.SETTINGS,
                        "icon_color": 0x6FB9F0,
                    },
                )
                raise TimeoutError()
            if (
                method == "sendMessage"
                and service is not None
                and fields.get("message_thread_id") == service["message_thread_id"]
                and fields["text"] == first.tr("settings")
            ):
                self.assertEqual(
                    self.open_group(first.chat_id).settings_thread(),
                    service["message_id"],
                )
            if (
                method == "sendMessage"
                and fields.get("message_thread_id") == self.tagger_topic
            ):
                posted.append(fields.copy())
                raise TimeoutError()
            if (
                method == "sendMessage"
                and fields.get("message_thread_id") == self.negative_topic
            ):
                raise self.telegram_failure(url, "Forbidden", 403)
            return forum(url, fields, **kwargs)

        self.requests.side_effect = request
        self.forum_message(forum, first.chat_id, None, "/settings")
        self.assertFalse(first.settings_control["creating"])
        definite = False
        self.forum_message(forum, first.chat_id, None, "/settings")
        self.assertTrue(first.settings_control["creating"])
        thread = service["message_thread_id"]
        for patch_fields in (
            {"is_topic_message": False},
            {"from": {"id": 77, "is_bot": True}},
            {"from": {"id": self.admin, "is_bot": False}},
            {"date": service["date"] - 1},
            {"forward_origin": {"type": "user"}},
        ):
            self.deliver({**service, **patch_fields})
            self.assertFalse(first.is_control_topic(thread))
        first = self.groups[first.chat_id] = self.open_group(first.chat_id)
        # The first input can supply the service as a nested reply after a restart.
        message = forum.add(
            first.chat_id,
            thread,
            sender=11,
            date=service["date"] + 1,
            photo=[{"file_id": "first-pending-photo"}],
            reply_to_message=service.copy(),
            sender_chat=service["chat"],
        )
        for fields in (
            {"is_topic_message": False},
            {"forward_origin": {"type": "user"}},
            {"message_id": thread},
            {"message_thread_id": thread + 1},
            {"sender_chat": {"id": second.chat_id}},
            {"reply_to_message": {**service, "is_topic_message": False}},
        ):
            self.deliver({**message, **fields, "photo": []})
            self.assertFalse(first.is_control_topic(thread))
        self.deliver(message)
        self.assertEqual(first.settings_control["pending_thread"], thread)
        self.assertIsNone(first.settings_thread())
        self.jobs.assert_not_called()
        self.deliver(service)

        def ordinary_inputs():
            self.forum_message(
                forum, first.chat_id, thread, "ordinary pending text", user=11
            )
            self.deliver(
                forum.add(
                    first.chat_id, thread, sender=11, photo=[{"file_id": "pending"}]
                )
            )
            stale = forum.add(
                first.chat_id,
                thread,
                reply_markup={"inline_keyboard": [[{"callback_data": "ask:Steps"}]]},
            )
            self.forum_click(stale, "ask:Steps")
            self.assertFalse(first.settings_inputs)
            self.jobs.assert_not_called()

        ordinary_inputs()
        first = self.groups[first.chat_id] = self.open_group(first.chat_id)
        self.assertTrue(first.is_control_topic(thread))
        ordinary_inputs()
        self.forum_message(forum, first.chat_id, None, "/settings")
        self.assertEqual(len(created), 2)
        self.assertIsNone(first.settings_thread())
        self.assertIn(
            first.tr("settings_setup_uncertain"),
            forum.messages[first.chat_id, forum.next_id]["text"],
        )

        thread = service["message_thread_id"]
        started = first.settings_control["create_started"]

        def reply(proof, *, destination=thread, user=self.admin, **fields):
            command = forum.add(
                first.chat_id,
                destination,
                sender=user,
                text="/settings",
                date=started + 3600,
                reply_to_message=proof,
                **fields,
            )
            self.deliver(command)
            return command

        wrong_proofs = (
            ({**service, "date": started - 1}, {}),
            ({**service, "is_topic_message": False}, {}),
            (service, {"is_topic_message": False}),
            ({**service, "date": started + 61}, {}),
            ({**service, "from": {"id": 77, "is_bot": True}}, {}),
            ({**service, "chat": {**service["chat"], "id": second.chat_id}}, {}),
            ({**service, "message_thread_id": thread + 1}, {}),
            ({**service, "message_id": thread + 1}, {}),
            ({**service, "forum_topic_created": {"name": panels.SETTINGS}}, {}),
            ({**service, "forum_topic_created": None}, {}),
            ({**service, "forward_origin": {"type": "user"}}, {}),
            (service, {"external_reply": {"origin": {"type": "user"}}}),
            (service, {"destination": self.image_topic}),
        )
        pending = first.rooms_file.read_bytes()
        for proof, options in wrong_proofs:
            with self.subTest(proof=proof, options=options):
                reply(proof, **options)
                self.assertEqual(first.rooms_file.read_bytes(), pending)
                self.assertIn(
                    first.tr("settings_setup_uncertain"),
                    forum.messages[first.chat_id, forum.next_id]["text"],
                )

        with patch.dict(first.topic_sessions.sessions, {thread: object()}):
            reply(service)
            self.assertIsNone(first.settings_thread())
        with patch.dict(first.topic_settings, {str(thread): {"values": {"cfg": 8}}}):
            reply(service)
            self.assertIsNone(first.settings_thread())
        with patch.dict(first.settings_control, {"retired": [thread]}):
            reply(service)
            self.assertIsNone(first.settings_thread())
        reply(service, sender_chat=service["chat"])
        self.assertIsNone(first.settings_thread())
        reply(service, user=11)
        self.assertIsNone(first.settings_thread())
        self.assertEqual(first.rooms_file.read_bytes(), pending)
        self.assertIn(
            first.tr("group_activation_denied"),
            forum.messages[first.chat_id, forum.next_id]["text"],
        )
        self.assertEqual(len(created), 2)

        with self.assertLogs(level="WARNING"):
            recovered = reply(service)
        self.assertEqual(first.settings_thread(), thread)
        self.assertEqual(self.settings_panel(forum, first)["message_thread_id"], thread)
        self.assertFalse(first.settings_control.get("creating"))
        self.assertNotIn("pending_thread", first.settings_control)
        self.assertEqual(first.generation_settings, settings)
        self.assertEqual(first.default_negative, negative)
        first = self.groups[first.chat_id] = self.open_group(first.chat_id)
        with self.assertLogs(level="WARNING"):
            self.deliver(recovered)
        self.assertEqual(first.settings_thread(), thread)
        self.assertEqual(len(created), 2)
        posted.clear()

        with self.assertLogs(level="WARNING"):
            self.forum_message(forum, second.chat_id, None, "/settings")
        second = self.groups[second.chat_id] = self.open_group(second.chat_id)
        with self.assertLogs(level="WARNING"):
            self.forum_message(forum, second.chat_id, None, "/settings")
        self.assertEqual(len(posted), 1)
        self.assertEqual(
            second.settings_control["redirects"], {panels.TAGGER: "pending"}
        )
        self.assertEqual(forum.ids(second.chat_id, self.negative_topic), set())

    def test_external_settings_replies_do_not_render_or_tag(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        self.open_page(forum, group, "main")
        number = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        newer = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        self.open_page(forum, group, "tagger")
        photo = self.requested_prompt(forum, group, 11, "group-tagger:tag")
        original_steps = group.generation_settings["steps"]

        def external(prompt, payload, *, chat=None, sender=9, mid=None):
            self.deliver(
                forum.add(
                    group.chat_id,
                    self.image_topic,
                    sender=11,
                    external_reply={
                        "origin": {
                            "type": "user",
                            "sender_user": {"id": sender, "is_bot": True},
                        },
                        "chat": {"id": chat if chat is not None else group.chat_id},
                        "message_id": mid if mid is not None else prompt["message_id"],
                    },
                    **payload,
                )
            )

        for prompt in (number, newer):
            external(prompt, {"text": "73"})
        image = {"photo": [{"file_id": "synthetic-external"}]}
        external(photo, image)
        self.jobs.assert_not_called()
        self.assertEqual(group.generation_settings["steps"], original_steps)
        self.send_reply(forum, group, 11, photo, photo="synthetic-valid")
        external(photo, image)
        self.jobs.assert_called_once()
        external(number, {"text": "unrelated thread"}, chat=other.chat_id)
        external(photo, image, sender=8)
        external(photo, image, mid=photo["message_id"] + 100)
        self.assertEqual(self.jobs.call_count, 4)

        self.assertIn((group.chat_id, photo["message_id"]), forum.deleted)
        references = group.settings_control["prompt_refs"]
        self.assertEqual(
            {prompt for prompt, _ in references},
            {item["message_id"] for item in (number, newer, photo)},
        )
        self.open_page(forum, other, "main")
        # Telegram message IDs are independent in each group.
        next_id = forum.next_id
        forum.next_id = newer["message_id"] - 1
        collision = self.requested_prompt(forum, other, self.admin, "ask:Steps")
        forum.next_id = next_id
        self.assertEqual(collision["message_id"], newer["message_id"])

        group = self.groups[group.chat_id] = self.open_group(group.chat_id)
        self.assertEqual(group.settings_control["prompt_refs"], references)
        external(newer, {"text": "after restart"})
        external(photo, image)
        self.send_reply(forum, group, self.admin, newer, text="75")
        self.send_reply(forum, group, 11, photo, photo="replayed member photo")
        self.assertEqual(group.generation_settings["steps"], original_steps)
        self.assertFalse(group.settings_inputs)
        self.assertEqual(self.jobs.call_count, 4)
        external(
            collision, {"text": "unrelated source after restart"}, chat=other.chat_id
        )
        self.assertEqual(self.jobs.call_count, 5)

        expires = max(expiry for _, expiry in references)
        with patch("app.chat.bot.settings_control.time.time", return_value=expires):
            external(newer, {"text": "expired external provenance"})
            self.assertEqual(self.jobs.call_count, 6)
            self.send_reply(
                forum, group, self.admin, number, text="76", thread=self.image_topic
            )
            self.assertEqual(self.jobs.call_count, 6)
            group = self.groups[group.chat_id] = self.open_group(group.chat_id)
            self.assertNotIn("prompt_refs", group.settings_control)
            self.open_page(forum, group, "main")
            latest = self.requested_prompt(forum, group, self.admin, "ask:Steps")
            current = [[latest["message_id"], expires + 86400]]
            self.assertEqual(group.settings_control["prompt_refs"], current)
            self.assertEqual(
                json.loads(group.rooms_file.read_bytes())["settings_control"][
                    "prompt_refs"
                ],
                current,
            )
            external(latest, {"text": "still covered"})
            self.assertEqual(self.jobs.call_count, 6)

            with (
                patch.object(group, "save_rooms", side_effect=PermissionError),
                self.assertLogs(level="WARNING") as logs,
            ):
                failed = self.requested_prompt(forum, group, self.admin, "ask:Steps")
            self.assertIn("Could not save Settings prompt reference", logs.output[0])
            self.jobs.reset_mock()
            external(failed, {"text": "reference write failed"})
            self.jobs.assert_not_called()
            self.assertEqual(
                self.open_group(group.chat_id).settings_control["prompt_refs"], current
            )
            current.append([failed["message_id"], expires + 86400])
            self.assertEqual(group.settings_control["prompt_refs"], current)
            group.save_rooms()
            self.assertEqual(
                self.open_group(group.chat_id).settings_control["prompt_refs"], current
            )
            saved = json.loads(group.rooms_file.read_bytes())
            saved["settings_control"]["prompt_refs"].extend(
                [
                    [True, expires + 86400],
                    [123, "invalid"],
                    [456, expires + 86401],
                    [789, expires],
                ]
            )
            group.rooms_file.write_text(json.dumps(saved))
            self.assertEqual(
                self.open_group(group.chat_id).settings_control["prompt_refs"], current
            )

    def test_filter_prompt_external_replies_stay_isolated_after_restart(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        self.open_page(forum, group, "main")
        panel = self.settings_panel(forum, group)
        scope = f"filter:{group.chat_id:x}:"
        self.forum_click(panel, scope + "menu")
        self.forum_click(panel, scope + "edit")
        (prompt,) = group.panel_ids(self.settings_topic, "filter_prompts")
        self.assertIn(prompt, dict(group.settings_control["prompt_refs"]))

        self.open_page(forum, other, "main")
        other_panel = self.settings_panel(forum, other)
        other_scope = f"filter:{other.chat_id:x}:"
        self.forum_click(other_panel, other_scope + "menu")
        next_id = forum.next_id
        forum.next_id = prompt - 1
        self.forum_click(other_panel, other_scope + "edit")
        forum.next_id = next_id
        self.assertIn(prompt, dict(other.settings_control["prompt_refs"]))

        def external(payload, *, source=group.chat_id, author=9):
            self.deliver(
                forum.add(
                    group.chat_id,
                    self.image_topic,
                    sender=self.admin,
                    external_reply={
                        "origin": {
                            "type": "user",
                            "sender_user": {"id": author, "is_bot": True},
                        },
                        "chat": {"id": source},
                        "message_id": prompt,
                    },
                    **payload,
                )
            )

        photo = {"photo": [{"file_id": "external-filter-photo"}]}
        for dispatch_group in (group, self.open_group(group.chat_id)):
            self.groups[group.chat_id] = dispatch_group
            external({"text": "filter response outside settings"})
            external(photo)
            self.jobs.assert_not_called()
        external({"text": "ordinary unrelated reply"}, source=other.chat_id)
        external(photo, author=77)
        self.assertEqual(self.jobs.call_count, 2)
        self.assertNotIn(
            "content_filter_terms", self.open_group(group.chat_id).generation_settings
        )

    def test_group_language_requires_admin_on_the_save_button(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        before = group.language
        self.open_page(forum, group, "main", user=11)
        panel = self.settings_panel(forum, group)
        self.forum_click(panel, "menu:language", user=11)
        self.forum_click(panel, "lang:settings:ja", user=11)
        self.assertEqual(
            (group.language, self.open_group(self.chat).language), (before, before)
        )
        self.forum_click(panel, "lang:settings:ja")
        self.assertEqual(
            (group.language, self.open_group(self.chat).language), ("ja", "ja")
        )
        start = forum.add(self.chat, self.image_topic, sender=self.admin, text="/start")
        group.send_start_panel(start)
        language_panel = forum.messages[self.chat, group.initial_gpu_panel[1]]
        with patch.object(group, "refresh_commands") as refresh:
            self.forum_click(language_panel, "lang:en", user=11)
            self.assertEqual(self.open_group(self.chat).language, "ja")
            refresh.assert_not_called()
            self.forum_click(language_panel, "lang:en")
            self.assertEqual(self.open_group(self.chat).language, "en")
            refresh.assert_called_once_with()

    def test_panel_replacement_invalidates_requests_at_the_write(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        self.open_page(forum, group, "main")
        old = self.settings_panel(forum, group)["message_id"]
        prompt = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        del forum.messages[self.chat, old]
        before = group.generation_settings["steps"]

        def request(url, fields, **kwargs):
            if url.endswith("/editMessageText") and fields["message_id"] == old:
                raise self.telegram_failure(
                    url, "Bad Request: message to edit not found"
                )
            return forum(url, fields, **kwargs)

        self.requests.side_effect = request
        check = group.is_admin

        def replace_during_admin_check(user):
            self.forum_message(forum, self.chat, self.settings_topic, "/settings")
            return check(user)

        with patch.object(group, "is_admin", side_effect=replace_during_admin_check):
            self.send_reply(forum, group, self.admin, prompt, text="77")
        self.assertNotEqual(old, self.settings_panel(forum, group)["message_id"])
        self.send_reply(forum, group, self.admin, prompt, text="77")
        self.assertEqual(
            self.open_group(self.chat).generation_settings["steps"], before
        )
        self.jobs.assert_not_called()
        self.forum_click(self.settings_panel(forum, group), "menu:main")
        fresh = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        self.forum_message(forum, self.chat, self.settings_topic, "/settings")
        self.send_reply(forum, group, self.admin, fresh, text="78")
        self.assertEqual(self.open_group(self.chat).generation_settings["steps"], 78)

    def test_general_status_cleanup_still_retries_after_disconnect(self):
        forum = self.use_forum()
        chat, group, api_request = self.chat, self.groups[self.chat], forum.__call__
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

    def test_exact_replies_survive_navigation_and_are_consumed_once(self):
        forum = self.use_forum()
        group, other = self.groups.values()
        admin, member = self.admin, 11
        self.open_page(forum, group, "main")
        number = self.requested_prompt(forum, group, admin, "ask:Steps")
        self.forum_click(self.settings_panel(forum, group), "menu:controls", member)
        self.forum_click(self.settings_panel(forum, group), "menu:tagger", member)
        photo = self.requested_prompt(forum, group, member, "group-tagger:tag")
        panel = group.current_panel(self.settings_topic, "settings")
        pending_before = group.settings_inputs.copy()
        before = group.generation_settings.copy()
        self.open_page(forum, other, "main")
        other_number = self.requested_prompt(forum, other, admin, "ask:Steps")

        invalid = [
            self.send_reply(forum, group, member, number, text="37"),
            self.send_reply(forum, other, admin, number, text="37"),
            self.send_reply(
                forum, group, admin, number, text="37", thread=self.image_topic
            ),
            self.send_reply(
                forum,
                group,
                admin,
                {**number, "from": {"id": 17, "is_bot": True}},
                text="37",
            ),
            self.send_reply(forum, group, member, number, photo="wrong-prompt"),
        ]
        self.forum_message(forum, group.chat_id, self.settings_topic, "37")
        self.send_reply(forum, group, admin, number, text="invalid number")
        forwarded = forum.add(
            group.chat_id,
            self.settings_topic,
            sender=admin,
            text="37",
            forward_origin={"type": "user", "sender_user": {"id": member}},
            reply_to_message=number,
        )
        self.deliver(forwarded)
        self.assertEqual(group.settings_inputs, pending_before)
        self.assertEqual(group.current_panel(self.settings_topic, "settings"), panel)
        self.assertEqual(group.generation_settings, before)
        self.jobs.assert_not_called()
        self.assertFalse(forum.deleted)
        self.assertEqual(
            other.settings_inputs[admin].prompt, other_number["message_id"]
        )

        submitted = self.send_reply(forum, group, admin, number, text="37")
        busy_message = self.forum_message(
            forum, group.chat_id, self.settings_topic, ".", user=member
        )
        self.assertIn((group.chat_id, busy_message), forum.messages)
        self.assertEqual(group.current_panel(self.settings_topic, "settings"), panel)
        tagged = self.send_reply(forum, group, member, photo, photo="fixture-photo")
        self.assertEqual(group.generation_settings["steps"], 37)
        self.jobs.assert_called_once()
        self.assertEqual(self.jobs.call_args.args[2], ("fixture-photo", 0.35))
        self.assertEqual(
            self.jobs.call_args.args[0]["message_thread_id"], self.settings_topic
        )
        self.assertEqual(
            forum.deleted,
            {
                (group.chat_id, item["message_id"])
                for item in (submitted, tagged, number, photo)
            },
        )
        saved = group.rooms_file.read_bytes()
        for item in (submitted, tagged):
            self.deliver(item)
        self.jobs.assert_called_once()
        self.assertEqual(group.rooms_file.read_bytes(), saved)
        self.assertTrue(
            all(
                (item["chat"]["id"], item["message_id"]) in forum.messages
                for item in invalid
            )
        )
        refreshed = self.forum_message(
            forum, group.chat_id, self.settings_topic, ".", user=member
        )
        self.assertNotEqual(group.current_panel(self.settings_topic, "settings"), panel)
        self.assertIn((group.chat_id, refreshed), forum.deleted)
        self.assertIn((group.chat_id, busy_message), forum.messages)

        self.open_page(forum, group, "main")
        old = self.requested_prompt(forum, group, admin, "ask:Steps")
        current = self.requested_prompt(forum, group, admin, "ask:Steps")
        self.send_reply(forum, group, admin, old, text="38")
        pending = group.settings_inputs[admin]
        group.settings_inputs[admin] = replace(pending, expires=0)
        self.send_reply(forum, group, admin, current, text="38")
        self.assertEqual(group.generation_settings["steps"], 37)
        self.forum_message(forum, group.chat_id, self.settings_topic, ".", user=member)
        self.assertNotEqual(
            group.current_panel(self.settings_topic, "settings"), pending.panel
        )

        self.open_page(forum, group, "main")
        current = self.requested_prompt(forum, group, admin, "ask:Steps")
        self.admins.remove((group.chat_id, admin))
        self.send_reply(forum, group, admin, current, text="39")
        self.assertEqual(group.generation_settings["steps"], 37)
        self.forum_click(self.settings_panel(forum, group), "menu:controls", member)
        self.forum_click(self.settings_panel(forum, group), "menu:tagger", member)
        photo = self.requested_prompt(forum, group, member, "group-tagger:tag")
        self.send_reply(forum, group, member, photo, photo="after-demotion")
        self.assertEqual(self.jobs.call_count, 2)

        self.admins.add((group.chat_id, admin))
        self.open_page(forum, group, "main")
        current = self.requested_prompt(forum, group, admin, "ask:Steps")
        restarted = self.groups[group.chat_id] = self.open_group(group.chat_id)
        self.send_reply(forum, restarted, admin, current, text="40")
        self.assertEqual(restarted.generation_settings["steps"], 37)

    def test_settings_cleanup_and_storage_errors_leave_unrelated_messages(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        chat, thread = group.chat_id, group.settings_thread()
        self.open_page(forum, group, "negative")
        pending = self.requested_prompt(forum, group, self.admin, "group-negative:edit")
        before = group.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            reply = self.send_reply(forum, group, self.admin, pending, text="unsaved")
        self.assertEqual(group.rooms_file.read_bytes(), before)
        self.assertEqual(group.default_negative, "shared baseline")
        self.assertIn((chat, reply["message_id"]), forum.messages)
        self.assertIn(
            group.tr("negative_save_failed"), self.settings_panel(forum, group)["text"]
        )

        self.open_page(forum, group, "main")
        pending = self.requested_prompt(forum, group, self.admin, "ask:Steps")
        unrelated = self.forum_message(forum, chat, thread, "leave this message")
        forum.refuse.add((chat, forum.next_id + 1))
        reply = self.send_reply(forum, group, self.admin, pending, text="38")
        self.assertEqual(group.generation_settings["steps"], 38)
        self.assertIn((chat, pending["message_id"]), forum.deleted)
        self.assertIn((chat, reply["message_id"]), forum.messages)
        self.assertIn((chat, unrelated), forum.messages)

        saved = json.loads(group.rooms_file.read_bytes())
        saved["panel_messages"].extend(
            [[thread, "settings", "invalid"], [thread, "threshold", [True]], {}]
        )
        group.rooms_file.write_text(json.dumps(saved))
        self.assertEqual(self.open_group(chat).panel_messages, group.panel_messages)

    def test_negative_clear_and_tagger_setup_have_four_language_pages(self):
        forum = self.use_forum()
        group = self.groups[self.chat]
        group.default_negative = None
        self.tagger.unlink()
        for language in LANGUAGES:
            with self.subTest(language=language):
                group.language = language
                self.forum_message(
                    forum, group.chat_id, self.settings_topic, "/settings"
                )
                panel = self.settings_panel(forum, group)
                root = panel["reply_markup"]["inline_keyboard"]
                self.assertEqual(
                    [[item["text"] for item in row] for row in root],
                    [
                        [group.tr(key)]
                        for key in ("settings_page", "negative", "settings_tagger")
                    ],
                )
                for page in ("main", "negative", "tagger"):
                    self.forum_click(panel, f"menu:{page}")
                    if page == "negative":
                        self.assertIn(
                            group.tr("settings_negative_inherited"), panel["text"]
                        )
                    if page == "tagger":
                        self.assertIn(
                            group.tr("tagger_disabled", command="bot.py --install"),
                            panel["text"],
                        )
                    self.forum_click(panel, "menu:controls")
                    self.assertEqual(panel["reply_markup"]["inline_keyboard"], root)
                with (
                    patch.object(state, "desktop_mode", return_value=True),
                    patch(
                        "app.chat.bot.settings_control.tagger_readiness",
                        return_value="setup_desktop_tagger_workflow",
                    ),
                ):
                    self.forum_click(panel, "menu:tagger")
                    self.assertIn(
                        group.tr("setup_desktop_tagger_workflow"), panel["text"]
                    )
                    self.forum_click(panel, "menu:controls")
        self.forum_click(panel, "menu:negative")
        prompt = self.requested_prompt(forum, group, self.admin, "group-negative:clear")
        self.send_reply(forum, group, self.admin, prompt, text="-")
        self.assertEqual(group.default_negative, "")
        self.assertIn(group.tr("settings_negative_cleared"), panel["text"])
        self.assertEqual(self.open_group(group.chat_id).default_negative, "")
        self.update(self.chat, self.image_topic, photo="outside")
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

        forum = self.use_forum()
        for chat_id, suffix in ((self.chat, "a"), (self.other_chat, "b")):
            with self.subTest(chat_id=chat_id):
                self.groups[chat_id].forced_prompts["positive"] = f"positive {suffix}"
                expected = f"force {suffix}, group {suffix}"
                group = self.groups[chat_id]
                self.open_page(forum, group, "negative")
                prompt = self.requested_prompt(
                    forum, group, self.admin, "group-negative:edit"
                )
                self.send_reply(
                    forum, group, self.admin, prompt, text=f"group {suffix}"
                )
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
        group = self.groups[self.chat]
        group.shared_prompts = shared
        group.default_negative = "blurry, nsfw, (nsfw:1.2), hat, hat"
        group.forced_prompts = {"positive": "best, sharp", "negative": "Nsfw, blurry"}
        shared.save_forced_prompts({"positive": "Best"})
        typed = "sharp, cat, (best, cat), BEST, cat"
        self.update(self.chat, self.image_topic, text=typed)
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
        self.update(self.chat, self.image_topic, callback="again:typed.png")
        replay = self.jobs.call_args.args[2]
        self.assertEqual(replay[positive]["inputs"]["text"], typed.lower())
        self.assertEqual(replay[negative]["inputs"]["text"], group.default_negative)

    def test_generation_settings_initialize_and_edit_per_group(self):
        first, second = self.groups.values()
        forum = self.use_forum()
        self.open_page(forum, first, "main")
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
            prompt = self.requested_prompt(forum, first, self.admin, f"ask:{name}")
            self.send_reply(forum, first, self.admin, prompt, text=value)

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
        forum = self.use_forum()
        self.open_page(forum, first, "tagger")
        self.open_page(forum, second, "tagger")
        preset = self.requested_prompt(forum, first, self.admin, "threshold:0.55")
        self.assertEqual(first.tagging_threshold(), 0.35)
        self.send_reply(forum, first, self.admin, preset, text="0.55")
        prompt = self.requested_prompt(
            forum, second, self.admin, "group-tagger:threshold"
        )
        self.send_reply(forum, second, self.admin, prompt, text="0.25")
        self.update(first.chat_id, self.image_topic, photo="first-image")
        first_request = self.jobs.call_args.args[2]
        self.update(second.chat_id, self.image_topic, photo="second-image")
        self.assertEqual(self.jobs.call_args.args[2], ("second-image", 0.25))
        preset = self.requested_prompt(forum, first, self.admin, "threshold:0.7")
        self.send_reply(forum, first, self.admin, preset, text="0.7")
        self.assertEqual(first_request, ("first-image", 0.55))
        self.assertEqual(first.tagging_threshold(), 0.7)
        self.assertEqual(self.open_group(second.chat_id).tagging_threshold(), 0.25)
        preset = self.requested_prompt(forum, second, self.admin, "threshold:0.7")
        saved = second.rooms_file.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.send_reply(forum, second, self.admin, preset, text="0.7")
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
